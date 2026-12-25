#!/usr/bin/env bash
# Runbook "Restart agent" (#65): restart vramstoker-agent on the target Octopus runs it on, then wait for its health.
# shellcheck source=../../scripts/deploy/lib.sh source-path=SCRIPTDIR
source "$(dirname "$0")/../../scripts/deploy/lib.sh"

name=vramstoker-agent
if ! has_container "$name" && has_container iris-agent; then name=iris-agent; fi  # not redeployed since the rename
docker restart "$name"
health=$(wait_health "http://$(local_ip):9110/health" 60)
echo "vramstoker-agent $(json_get version <<<"$health") healthy"
