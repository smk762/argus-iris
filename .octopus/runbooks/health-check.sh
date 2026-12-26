#!/usr/bin/env bash
# Runbook "Health check" (#65), scheduled hourly against production: verify.sh with no expected version. A runbook
# has no release, so VRAMSTOKER_TAG (bound to the release's package version) is skipped, not blanked: under Octopus a blank
# variable falls through to the project's own value.
VRAMSTOKER_ENV=${VRAMSTOKER_ENV:-production} VRAMSTOKER_SKIP_VERSION=1 exec bash "$(dirname "$0")/../../scripts/deploy/verify.sh"
