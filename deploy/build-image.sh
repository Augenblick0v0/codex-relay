#!/bin/bash
# Build a network-isolated Python runtime using an already pulled base.
set -euo pipefail
cd "$(dirname "$0")"
base=python:3.11-slim
image_tag="${1:-codex-relay-runtime:python3.11-slim}"
# Resolve the local tag to a repository digest before starting the build.
# The digest is portable and follows the base selected by this installation.
digest=$(docker image inspect "$base" --format '{{range .RepoDigests}}{{println .}}{{end}}' |
  grep -E '^(docker.io/library/)?python@sha256:[0-9a-f]{64}$' | head -n1) || {
  echo 'Pull python:3.11-slim (linux/amd64) from the official registry first.' >&2
  exit 1
}
test "$(docker image inspect "$digest" --format '{{.Os}}/{{.Architecture}}')" = linux/amd64
docker build --network none --pull=false \
    --build-arg "PYTHON_BASE=$digest" -t "$image_tag" - < Dockerfile
image_id="$(docker image inspect "$image_tag" --format '{{.Id}}')"
printf 'BASE_DIGEST=%s\nIMAGE_TAG=%s\nIMAGE_ID=%s\n' "$digest" "$image_tag" "$image_id"
