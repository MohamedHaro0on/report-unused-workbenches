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
: "${MIRROR_PROJECT_ID:?Set MIRROR_PROJECT_ID in env}"
: "${BASE_IMAGE:?Set BASE_IMAGE in env, for example dockerhub/library/python:3.12-slim}"

host="${REGION}-docker.pkg.dev"
image="${host}/${PROJECT_ID}/${ARTIFACT_REPOSITORY}/report-unused-workbenches:latest"

gcloud config set project "${PROJECT_ID}"
gcloud auth configure-docker "${host}" --quiet

docker build \
  --build-arg "MIRROR_PROJECT_ID=${MIRROR_PROJECT_ID}" \
  --build-arg "BASE_IMAGE=${BASE_IMAGE}" \
  -t "${image}" .
docker push "${image}"

echo "Pushed ${image}"
echo "Set PROJECT_ID, BUCKET_NAME, and STALE_MONTHS as environment variables when the container runs."
