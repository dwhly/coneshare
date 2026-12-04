#!/usr/bin/env bash
# build-image.sh <worktree> <sha|WORKTREE> <tag>
# Builds fleet-dealroom/send-web:<tag> from `git archive <sha> backend` (the committed tree). WORKTREE builds the current
# working tree's backend/ instead (candidate images for the throwaway e2e project only; never deployed).
set -euo pipefail
tree=$1 rev=$2 tag=$3
ctx=$(mktemp -d "${TMPDIR:-/tmp}/send-build-XXXXXX")
trap 'rm -rf "$ctx"' EXIT
if [ "$rev" = WORKTREE ]; then
  label=worktree-$(git -C "$tree" rev-parse --short=8 HEAD)
  (cd "$tree" && tar --exclude=__pycache__ --exclude='*.pyc' -cf - backend) | tar -xf - -C "$ctx"
else
  [ "$(git -C "$tree" rev-parse "$rev")" = "$(git -C "$tree" rev-parse HEAD)" ] || { echo "HEAD is not $rev" >&2; exit 2; }
  [ -z "$(git -C "$tree" status --porcelain -- backend)" ] || { echo "backend/ has uncommitted changes" >&2; exit 2; }
  label=$(git -C "$tree" rev-parse "$rev")
  git -C "$tree" archive "$rev" backend | tar -xf - -C "$ctx"
fi
cp "$tree/docs/implementation/release-sign-delegation-2/Dockerfile.send" "$ctx/Dockerfile"
docker build --build-arg REVISION="$label" -t "fleet-dealroom/send-web:$tag" "$ctx"
docker image inspect -f '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "fleet-dealroom/send-web:$tag"
