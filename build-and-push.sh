#!/usr/bin/env bash
set -euo pipefail

if [[ -f env ]]; then
  set -a
  # shellcheck disable=SC1091
  source env
  set +a
fi

dockerhub_user="${DOCKERHUB_USER:-mohamedharoon0}"
image="docker.io/${dockerhub_user}/report-unused-workbenches:latest"

docker build -t "${image}" .
docker push "${image}"

echo "Pushed ${image}"
echo "Set PROJECT_ID, BUCKET_NAME, and STALE_MONTHS as environment variables when the container runs."
