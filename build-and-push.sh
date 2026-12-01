#!/usr/bin/env bash
set -euo pipefail

if [[ ! -f env ]]; then
  echo "Create a file named env with PROJECT_ID, REGION, and ARTIFACT_REPOSITORY." >&2
  exit 1
fi

set -a
# shellcheck disable=SC1091
source env
set +a

: "${PROJECT_ID:?Set PROJECT_ID in env}"
: "${REGION:?Set REGION in env}"
: "${ARTIFACT_REPOSITORY:?Set ARTIFACT_REPOSITORY in env}"

host="${REGION}-docker.pkg.dev"
image="${host}/${PROJECT_ID}/${ARTIFACT_REPOSITORY}/report-unused-workbenches:latest"

gcloud config set project "${PROJECT_ID}"
gcloud auth configure-docker "${host}" --quiet

docker build -t "${image}" .
docker push "${image}"

echo "Pushed ${image}"
