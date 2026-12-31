import time
import datetime
from api_aws import (
    DRY_RUN_MSG,
    aws_autoscaling_describe_auto_scaling_group,
    aws_autoscaling_terminate_instance,
    aws_region,
)
from api_gh import gh_runner_ensure_absent, gh_runner_remove_if_idle
from helpers import (
    AsgHandler,
    AsgSpec,
    Runner,
    RunnersRegistry,
    log,
    logged_result,
)
from storage import StorageFactory

REVISIT_TERMINATED_INSTANCE_SEC = datetime.timedelta(minutes=10).total_seconds()


class HandlerIdleRunners(AsgHandler):
    def __init__(
        self,
        *,
        asg_spec: AsgSpec,
        max_idle_age_sec: int,
        storage: StorageFactory,
    ):
        super().__init__(asg_spec=asg_spec)
        self.max_idle_age_sec = max_idle_age_sec
        self.idle_runners = RunnersRegistry()
        self.terminated_instance_ids = storage.create(
            bool,
            ttl=REVISIT_TERMINATED_INSTANCE_SEC,
            name="terminated-instance-ids",
        )
        # Instances whose runner was removed from GitHub, but whose termination
        # failed: nothing else would find them, so retry for a while.
        self.pending_terminations: dict[str, tuple[Runner, float]] = {}

    def handle(self, runners: list[Runner]) -> None:
        self.retry_pending_terminations(runners)
        self.idle_runners.assign_if_not_exists(
            runner
            for runner in runners
            if not runner.busy and runner.status == "online"
        )
        old_idle_runners = sorted(
            [
                runner
                for runner in self.idle_runners.values()
                if runner.id not in self.terminated_instance_ids
                and time.time() > runner.loaded_at + self.max_idle_age_sec
            ],
            key=lambda runner: -runner.loaded_at,  # oldest runners last
        )

        asg_description = aws_autoscaling_describe_auto_scaling_group(
            asg_name=self.asg_spec.asg_name
        )
        min_size = asg_description.min_size if asg_description else 1

        for runner in old_idle_runners[min_size:]:
            if (
                asg_description
                and runner.instance_id() not in asg_description.instance_ids
            ):
                # This is a weird GitHub bug: sometimes the runner exists and is
                # idle, but the corresponding instance is NOT in ASG (and not in
                # AWS) anymore. How could it disappear, and the runner remains
                # idle for many days? Mystery. So in this case, instead of
                # trying to delete the disappeared instance from ASG and fail,
                # we try to remove that sick runner from GitHub.
                with logged_result(
                    swallow=True,
                    doing=f"instance {runner.instance_id()} for old idle runner {runner.name} "
                    + f"is not in ASG {self.asg_spec} (GitHub bug?), so just removing the runner from GitHub"
                    + (f" {DRY_RUN_MSG}" if not aws_region() else ""),
                ):
                    gh_runner_ensure_absent(
                        repository=self.asg_spec.repository,
                        runner_id=runner.id,
                    )
                    self.terminated_instance_ids[runner.id] = True
            else:
                # The runners list may be stale by now, so remove the runner from
                # GitHub first: that fails if a job was assigned to it meanwhile.
                if aws_region() and not self.remove_runner(runner):
                    continue
                instance_id = runner.instance_id()
                if aws_region():
                    self.pending_terminations[instance_id] = (runner, time.time())
                with logged_result(
                    swallow=True,
                    doing=f"terminating instance {instance_id} for old idle runner {runner.name} "
                    + f"in {self.asg_spec}"
                    + (f" {DRY_RUN_MSG}" if not aws_region() else ""),
                ):
                    aws_autoscaling_terminate_instance(instance_id=instance_id)
                    self.terminated_instance_ids[runner.id] = True
                    self.pending_terminations.pop(instance_id, None)

    def retry_pending_terminations(self, runners: list[Runner]) -> None:
        for instance_id, (removed, since) in list(self.pending_terminations.items()):
            prefix = f"ci-storage-{instance_id.removeprefix('i-')}-"
            # Terminated by the other host, given up on, or back with a new
            # runner (which is then reaped the usual way).
            if (
                removed.id in self.terminated_instance_ids
                or time.time() > since + REVISIT_TERMINATED_INSTANCE_SEC
                or any(runner.name.startswith(prefix) for runner in runners)
            ):
                del self.pending_terminations[instance_id]
                continue
            with logged_result(
                swallow=True,
                doing=f"retrying to terminate instance {instance_id} of removed runner {removed.name} "
                + f"in {self.asg_spec}",
            ):
                aws_autoscaling_terminate_instance(instance_id=instance_id)
                self.terminated_instance_ids[removed.id] = True
                del self.pending_terminations[instance_id]

    def remove_runner(self, runner: Runner) -> bool:
        with logged_result(
            swallow=True,
            failure=f"removing old idle runner {runner.name} from GitHub failed, not terminating instance {runner.instance_id()}",
        ):
            if gh_runner_remove_if_idle(
                repository=self.asg_spec.repository,
                runner_id=runner.id,
            ):
                return True
            log(
                f"not terminating instance {runner.instance_id()}: old idle runner {runner.name} "
                + f"in {self.asg_spec} picked up a job after the runners list was fetched"
            )
        return False
