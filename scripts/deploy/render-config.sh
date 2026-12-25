#!/usr/bin/env bash
# Write the broker's next config and policy, validate them with the release's own image, and decide whether the
# change needs a person to approve it (#65). Nothing running changes: deploy-broker.sh swaps the files in.
#   VRAMSTOKER_ENV=production VRAMSTOKER_TAG=0.2.3 VRAMSTOKER_CONFIG_BODY="$(cat vramstoker.yaml)" VRAMSTOKER_POLICY_BODY="$(cat policy.yaml)" \
#     scripts/deploy/render-config.sh
# Octopus passes VRAMSTOKER_CONFIG_B64 and VRAMSTOKER_POLICY_B64 (base64 of each file) instead of the *_BODY pair.
# Output variables: NeedsApproval (True/False) and ApprovalReasons.
# shellcheck source=lib.sh source-path=SCRIPTDIR
source "$(dirname "$0")/lib.sh"

env_name=$(var VRAMSTOKER_ENV)
tag=$(var VRAMSTOKER_TAG)
root=$(deploy_root "$env_name")
# Since 0.3.0 the image runs as uid 8120 in group argus (gid 8120), not root: the `check` below and the broker itself
# read these files, so they are root-owned, group argus, mode 640, like broker.env (deploy-broker.sh). A file rendered
# by an older release is root:root and gets the group here too; deploy-broker.sh keeps it when nothing changed.
# The root itself stays out of that group: it holds secrets/ too, and both containers mount single files, never the
# directory. A root an earlier 0.5.0 build gave the group gets this script's own group back.
gid=$(var VRAMSTOKER_SECRETS_GID 8120)
install -d -m 0750 "$root"
if [ "$(stat -c %g "$root")" = "$gid" ] && [ "$(id -g)" != "$gid" ]; then chgrp "$(id -g)" "$root"; fi

# The live config lists LAN hosts and stays out of git. With Config as Code every non-sensitive Octopus variable is
# committed to this public repo, so Octopus holds both files as sensitive variables, base64 (a sensitive value is one
# line). By hand, the plain *_BODY form is simpler.
body() {
  if [ -n "${!2:-}" ]; then printf '%s' "${!2}" | base64 -d; else var "$1" ${3+"$3"}; fi
}
adopt_old_config "$root"
# deploy-broker.sh swaps in whatever .next files it finds, so none may outlive a run that failed or was refused by the
# check, an earlier run's included.
trap 'rc=$?; if [ "$rc" -ne 0 ]; then rm -f "$root/vramstoker.yaml.next" "$root/policy.yaml.next"; fi' EXIT
config_body=$(body VRAMSTOKER_CONFIG_BODY VRAMSTOKER_CONFIG_B64)
policy_body=$(body VRAMSTOKER_POLICY_BODY VRAMSTOKER_POLICY_B64 "residents: []")
(
  umask 0027
  printf '%s\n' "$config_body" >"$root/vramstoker.yaml.next"
  printf '%s\n' "$policy_body" >"$root/policy.yaml.next"
)
for f in vramstoker.yaml.next policy.yaml.next vramstoker.yaml policy.yaml; do
  if [ -f "$root/$f" ]; then chgrp "$gid" "$root/$f"; chmod 0640 "$root/$f"; fi
done
if [ -f "$root/vramstoker.yaml" ]; then
  diff -u "$root/policy.yaml" "$root/policy.yaml.next" --label deployed --label next || true
  diff -u "$root/vramstoker.yaml" "$root/vramstoker.yaml.next" --label deployed --label next || true
fi

# Validated by the code that will read it, so a bad file fails here and the running broker is never restarted onto
# it. A clean environment: VRAMSTOKER_REPORT_ONLY would hide the enforced rules this compares.
# Docker writes pull progress to stderr, which Octopus logs as errors: pull quietly first, so only real errors reach it.
docker pull --quiet "$IMAGE_REPO:$tag" >/dev/null
# Each file is mounted on its own, so the check (uid 8120) sees these four and nothing else under the root.
mounts=() previous=()
for f in vramstoker.yaml.next policy.yaml.next; do mounts+=(-v "$root/$f:/cfg/$f:ro"); done
for pair in vramstoker.yaml:config policy.yaml:policy; do
  f=${pair%%:*}
  if [ -f "$root/$f" ]; then mounts+=(-v "$root/$f:/cfg/$f:ro"); previous+=("--previous-${pair#*:}" "/cfg/$f"); fi
done
summary=$(docker run --rm --entrypoint vramstoker "${mounts[@]}" -e ARGUS_ENV_FILE=off \
  "$IMAGE_REPO:$tag" check -c /cfg/vramstoker.yaml.next --policy /cfg/policy.yaml.next "${previous[@]}")
echo "$summary"

reasons=$(python3 -c 'import json,sys; print("; ".join(json.load(sys.stdin)["approval"]))' <<<"$summary")
if [ -n "$reasons" ]; then output NeedsApproval True; else output NeedsApproval False; fi
output ApprovalReasons "${reasons:-none}"
