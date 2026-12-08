#!/bin/bash
#
# Prepares an extracted actions/runner directory for use: removes the bundled
# end-of-life Node 20 (JavaScript actions run on Node 24 through
# FORCE_JAVASCRIPT_ACTIONS_TO_NODE24) and fails if the bundled Node 24 is older
# than $RUNNER_MIN_NODE24_VERSION. Used at image build time and by the runner's
# start-time self-update, so both paths produce the same layout.
#
set -u -e -o pipefail

dir="${1:?usage: actions-runner-check <runner-dir>}"
min="${RUNNER_MIN_NODE24_VERSION:?RUNNER_MIN_NODE24_VERSION must be set}"

rm -rf "$dir"/externals/node20 "$dir"/externals/node20_alpine

node="$dir/externals/node24/bin/node"
if [[ ! -x "$node" ]]; then
  echo >&2 "actions-runner-check: $node is missing"
  exit 1
fi

version=$("$node" --version)
version="${version#v}"
lowest=$(printf '%s\n%s\n' "$min" "$version" | sort -V | head -n1)
if [[ "$lowest" != "$min" ]]; then
  echo >&2 "actions-runner-check: bundled Node $version is older than the required $min"
  exit 1
fi

echo "actions-runner-check: Node $version (>= $min), node20 and node20_alpine removed"
