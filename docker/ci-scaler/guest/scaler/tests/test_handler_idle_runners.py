import time
from api_aws import AsgDescription
from api_gh import gh_runner_remove_if_idle
from handler_idle_runners import HandlerIdleRunners
from helpers import AsgSpec, CalledProcessError, Runner
from storage import StorageFactory
from unittest import TestCase
from unittest.mock import MagicMock, patch

INSTANCE_ID = "i-0123456789abcdef0"
RUNNER_NAME = "ci-storage-0123456789abcdef0-1230-1305"


def gh_error(stderr: str) -> CalledProcessError:
    return CalledProcessError(1, ["gh", "api"], "", stderr)


def aws_error(stderr: str) -> CalledProcessError:
    return CalledProcessError(1, ["aws", "autoscaling"], "", stderr)


class TestGhRunnerRemoveIfIdle(TestCase):
    @patch("api_gh.gh_api")
    def test_removed(self, gh_api: MagicMock):
        self.assertTrue(gh_runner_remove_if_idle(repository="o/r", runner_id="1"))
        gh_api.assert_called_once_with("-XDELETE", "/repos/o/r/actions/runners/1")

    @patch("api_gh.gh_api")
    def test_busy(self, gh_api: MagicMock):
        gh_api.side_effect = gh_error(
            'gh: Bad request - Runner "x" is still running a job (HTTP 422)\n'
        )
        self.assertFalse(gh_runner_remove_if_idle(repository="o/r", runner_id="1"))

    @patch("api_gh.gh_api")
    def test_other_error_raises(self, gh_api: MagicMock):
        gh_api.side_effect = gh_error("gh: Server Error (HTTP 500)\n")
        with self.assertRaises(CalledProcessError):
            gh_runner_remove_if_idle(repository="o/r", runner_id="1")


@patch("handler_idle_runners.aws_autoscaling_terminate_instance")
@patch("handler_idle_runners.gh_runner_remove_if_idle")
@patch("handler_idle_runners.aws_autoscaling_describe_auto_scaling_group")
@patch("handler_idle_runners.aws_region")
class TestHandlerIdleRunners(TestCase):
    def setUp(self):
        self.handler = HandlerIdleRunners(
            asg_spec=AsgSpec("o/r:ci-storage:asg"),
            max_idle_age_sec=60,
            storage=StorageFactory(),
        )
        self.runner = Runner(
            id="1",
            name=RUNNER_NAME,
            status="online",
            busy=False,
            labels=["ci-storage"],
            loaded_at=int(time.time()) - 3600,
        )

    def handle(
        self,
        aws_region: MagicMock,
        describe: MagicMock,
        region: str | None = "us-west-2",
    ):
        aws_region.return_value = region
        describe.return_value = (
            AsgDescription(
                desired_capacity=1,
                min_size=0,
                max_size=10,
                instance_ids=[INSTANCE_ID],
            )
            if region
            else None
        )
        newer_runner = Runner(
            id="2",
            name="ci-storage-0fedcba9876543210-1230-1400",
            status="online",
            busy=False,
            labels=["ci-storage"],
            loaded_at=self.runner.loaded_at + 60,
        )
        # Without an ASG description (dry run), the newest idle runner is kept.
        self.handler.handle([self.runner] if region else [self.runner, newer_runner])

    def test_terminates_after_removing_runner(
        self,
        aws_region: MagicMock,
        describe: MagicMock,
        remove: MagicMock,
        terminate: MagicMock,
    ):
        remove.return_value = True
        self.handle(aws_region, describe)
        remove.assert_called_once_with(repository="o/r", runner_id="1")
        terminate.assert_called_once_with(instance_id=INSTANCE_ID)
        self.assertIn("1", self.handler.terminated_instance_ids)

    def test_keeps_instance_when_runner_picked_up_a_job(
        self,
        aws_region: MagicMock,
        describe: MagicMock,
        remove: MagicMock,
        terminate: MagicMock,
    ):
        remove.return_value = False
        self.handle(aws_region, describe)
        terminate.assert_not_called()
        self.assertNotIn("1", self.handler.terminated_instance_ids)

    def test_keeps_instance_when_removal_fails(
        self,
        aws_region: MagicMock,
        describe: MagicMock,
        remove: MagicMock,
        terminate: MagicMock,
    ):
        remove.side_effect = gh_error("gh: Server Error (HTTP 500)\n")
        self.handle(aws_region, describe)
        terminate.assert_not_called()
        self.assertNotIn("1", self.handler.terminated_instance_ids)

    def test_dry_run_does_not_touch_github(
        self,
        aws_region: MagicMock,
        describe: MagicMock,
        remove: MagicMock,
        terminate: MagicMock,
    ):
        self.handle(aws_region, describe, region=None)
        remove.assert_not_called()
        terminate.assert_called_once_with(instance_id=INSTANCE_ID)

    def test_retries_termination_after_failure(
        self,
        aws_region: MagicMock,
        describe: MagicMock,
        remove: MagicMock,
        terminate: MagicMock,
    ):
        remove.return_value = True
        terminate.side_effect = [aws_error("Rate exceeded"), True]
        self.handle(aws_region, describe)
        self.assertNotIn("1", self.handler.terminated_instance_ids)
        # The removed runner is no longer in GitHub's list on the next poll.
        self.handler.handle([])
        self.assertEqual(terminate.call_count, 2)
        terminate.assert_called_with(instance_id=INSTANCE_ID)
        self.handler.handle([])
        self.assertEqual(terminate.call_count, 2)

    def test_stops_retrying_when_instance_registers_a_new_runner(
        self,
        aws_region: MagicMock,
        describe: MagicMock,
        remove: MagicMock,
        terminate: MagicMock,
    ):
        remove.return_value = True
        terminate.side_effect = aws_error("Rate exceeded")
        self.handle(aws_region, describe)
        new_runner = Runner(
            id="3",
            name="ci-storage-0123456789abcdef0-1230-1310",
            status="online",
            busy=True,
            labels=["ci-storage"],
            loaded_at=int(time.time()),
        )
        self.handler.handle([new_runner])
        self.handler.handle([])
        terminate.assert_called_once_with(instance_id=INSTANCE_ID)

    def test_stops_retrying_when_the_other_host_terminated_it(
        self,
        aws_region: MagicMock,
        describe: MagicMock,
        remove: MagicMock,
        terminate: MagicMock,
    ):
        remove.return_value = True
        terminate.side_effect = aws_error("AccessDenied")
        self.handle(aws_region, describe)
        self.handler.terminated_instance_ids["1"] = True
        self.handler.handle([])
        terminate.assert_called_once_with(instance_id=INSTANCE_ID)

    def test_gives_up_retrying_after_a_while(
        self,
        aws_region: MagicMock,
        describe: MagicMock,
        remove: MagicMock,
        terminate: MagicMock,
    ):
        remove.return_value = True
        terminate.side_effect = aws_error("AccessDenied")
        with patch("handler_idle_runners.time.time", return_value=time.time()):
            self.handle(aws_region, describe)
        with patch("handler_idle_runners.time.time", return_value=time.time() + 3600):
            self.handler.handle([])
        terminate.assert_called_once_with(instance_id=INSTANCE_ID)
