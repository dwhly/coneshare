#!/usr/bin/env bash
# run.sh <runtime dir> <send image> [pytest args...]: run the pinned-image e2e in the fleet-e2e-dg2 project against the
# pinned Sign image (by digest). Output: <runtime>/out/run-<ts>.log plus the test's own JSON/PDF evidence in <runtime>/out.
set -uo pipefail
run=${1:?runtime dir}; send=${2:?send image}; shift 2
export SEND_IMAGE=$send
export SIGN_IMAGE=${SIGN_IMAGE:-fleet-dealroom/sign@sha256:f81e3066dde9d52f606bb36974fb24f53bb3d858b8d141c9143623bcc76ef4db}
export SIGN_IMAGE_ID=$(docker image inspect -f '{{.Id}}' "$SIGN_IMAGE")
log=$run/out/run-$(date -u +%Y%m%dT%H%M%SZ).log
cd "$run"
# Bind the run to the RUNNING Sign container (review r1): a previously started container could serve another image.
running=$(docker inspect -f '{{.Image}}' "$(docker compose -p fleet-e2e-dg2 ps -q sign)")
if [ "$running" != "$SIGN_IMAGE_ID" ]; then
  echo "running sign container image $running != $SIGN_IMAGE_ID: recreate it first (docker compose up -d --force-recreate sign)" >&2
  exit 3
fi
docker compose -p fleet-e2e-dg2 --profile e2e run --rm -T \
  -e SEND_REVISION="$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$send")" \
  send-e2e python -m pytest -q -p no:cacheprovider dealroom_sign/tests/test_pinned_image_e2e.py "$@" > "$log" 2>&1
code=$?
echo "log=$log exit=$code sign=$SIGN_IMAGE_ID send=$send"
exit $code
