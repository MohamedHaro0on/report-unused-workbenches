# Report unused workbenches

Cloud Run service that lists every Vertex AI Workbench instance in a Google Cloud project, keeps the ones last updated at least two months ago, and writes a CSV to Cloud Storage.

The CSV columns are:

```csv
name,last_modified,owner
old-nb,2026-09-01T00:00:00Z,a@example.com
```

`last_modified` is the instance `updateTime` from the Notebooks API: the last time the workbench resource changed (start, stop, or a configuration change). It is not the last edit inside a notebook file. A workbench is included when that time is on or before two calendar months ago. Owner is the instance owner email when the API returns one, otherwise the account that created the workbench.

Each run writes a new object, for example `gs://BUCKET/workbenches/unused-workbenches-20261130T134200Z.csv`. An empty result still uploads a file that contains only the header.

## What you need

- A Google Cloud project with billing enabled
- `gcloud` authenticated against that project
- A Cloud Storage bucket for the CSV
- A runtime service account that can list workbenches and create objects in that bucket:
  - `roles/notebooks.viewer` on the project
  - `roles/storage.objectCreator` on the bucket

## Configure

Put the settings in a file named `env` in this directory. Vertex AI Workbench cannot create a file whose name starts with a dot, so use `env` instead of `.env`. The service reads either file. Neither file is committed.

The image build does not need that file or any other dotfile. The Dockerfile copies only `requirements.txt` and `main.py`. Pass `BUCKET_NAME`, `STALE_MONTHS`, and `PROJECT_ID` with `--set-env-vars` when you deploy.

```env
PROJECT_ID=your-gcp-project
GOOGLE_CLOUD_PROJECT=your-gcp-project
REGION=europe-west1
BUCKET_NAME=your-report-bucket
STALE_MONTHS=2
SERVICE_ACCOUNT=1054229970714-compute@developer.gserviceaccount.com
ARTIFACT_REPOSITORY=your-artifact-registry-repo
MIRROR_PROJECT_ID=project-that-hosts-the-base-image
BASE_IMAGE=dockerhub/library/python:3.12-slim
BUILD_WORKER_POOL=projects/your-gcp-project/locations/europe-west1/workerPools/your-pool
BUILD_SERVICE_ACCOUNT=projects/your-gcp-project/serviceAccounts/cloud-build@your-gcp-project.iam.gserviceaccount.com
VPC_CONNECTOR=your-vpc-connector
VPC_EGRESS=all-traffic
INGRESS=internal
```

`BUCKET_NAME`, `PROJECT_ID`, `REGION`, and `SERVICE_ACCOUNT` are required for deploy. `STALE_MONTHS` defaults to `2` when it is omitted.

Cloud Build still rejects a source deploy that does not name an allowed worker pool. `VPC_EGRESS` is `all-traffic` or `private-ranges-only`. `INGRESS` is `all`, `internal`, or `internal-and-cloud-load-balancing`. Those are the Cloud Run names. A Cloud Functions value such as `all` for egress or `internal-only` for ingress is not accepted here.

Find the connector and worker pool in the project:

```bash
gcloud compute networks vpc-access connectors list --project="${PROJECT_ID}" --region="${REGION}"
gcloud builds worker-pools list --project="${PROJECT_ID}" --region="${REGION}"
gcloud resource-manager org-policies describe constraints/cloudbuild.allowedWorkerPools --project="${PROJECT_ID}"
```

The service loads `env` or `.env` on startup and does not replace variables that are already set. Cloud Run sets `GOOGLE_CLOUD_PROJECT` when the service runs in that project. Both settings files are left out of the image and the Cloud Run upload. Deploy passes the same report settings as service environment variables.

## Build and push the image

Workbench `gcloud` does not include the Cloud Run command group. `gcloud run deploy`, `gcloud alpha run deploy`, and `gcloud beta run deploy` all fail for that reason. Alpha and beta are not a separate install of the same command.

Build the image with Docker, tag it with the Artifact Registry host, and let `gcloud` sign Docker in. `gcloud auth configure-docker` is part of the base SDK, so it works on Workbench.

Set `ARTIFACT_REPOSITORY` to the Docker repository that already exists in the project. List repositories with:

```bash
gcloud artifacts repositories list --location="${REGION}"
```

From the Workbench terminal, in this directory:

```bash
set -a
source env
set +a

gcloud config set project "${PROJECT_ID}"
gcloud auth configure-docker "${REGION}-docker.pkg.dev" --quiet

IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPOSITORY}/report-unused-workbenches:latest"

docker build \
  --build-arg "MIRROR_PROJECT_ID=${MIRROR_PROJECT_ID}" \
  --build-arg "BASE_IMAGE=${BASE_IMAGE}" \
  -t "${IMAGE}" .
docker push "${IMAGE}"
```

`BUCKET_NAME`, `PROJECT_ID`, and `STALE_MONTHS` are not copied into the image. Set them as environment variables when the container runs. A variable already present in the environment is left as it is.

```bash
docker run --rm -p 8080:8080 \
  -e PROJECT_ID="${PROJECT_ID}" \
  -e BUCKET_NAME="${BUCKET_NAME}" \
  -e STALE_MONTHS="${STALE_MONTHS}" \
  "${IMAGE}"
```

`MIRROR_PROJECT_ID` is declared before `FROM`, so Docker can pull `europe-west1-docker.pkg.dev/${MIRROR_PROJECT_ID}/${BASE_IMAGE}`. Pass it with `--build-arg`. A shell variable is not visible inside the Dockerfile. `BASE_IMAGE` is the rest of that path, including the tag, such as `dockerhub/library/python:3.12-slim`. Sign in with `gcloud auth configure-docker` before the build, because the base image is pulled from Artifact Registry.

The tag must be the full Artifact Registry name. An example is `europe-west1-docker.pkg.dev/vf-grp-aib-dev-dna-sbx-alpha/your-repo/report-unused-workbenches:latest`.

`bash build-and-push.sh` runs those same steps.

After the push, open Cloud Run in the console and create a service from that image. The Workbench SDK cannot run `gcloud run deploy`. A laptop or Cloud Shell whose SDK includes the `run` component can deploy the image that was just pushed:

```bash
gcloud run deploy report-unused-workbenches \
  --image="${IMAGE}" \
  --region="${REGION}" \
  --no-allow-unauthenticated \
  --service-account="${SERVICE_ACCOUNT}" \
  --vpc-connector="${VPC_CONNECTOR}" \
  --vpc-egress="${VPC_EGRESS}" \
  --ingress="${INGRESS}" \
  --set-env-vars="BUCKET_NAME=${BUCKET_NAME},STALE_MONTHS=${STALE_MONTHS},PROJECT_ID=${PROJECT_ID}"
```

That command uses `--image`, so Cloud Build does not build the source and the worker-pool flag is not required.

## Run it

```bash
URL=$(gcloud run services describe report-unused-workbenches \
  --region="${REGION}" \
  --format='value(status.url)')

curl -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$URL"
```

A successful response includes the bucket, object name, `gs://` URI, how many stale workbenches were written, and the cutoff time.

## Schedule it

```bash
gcloud scheduler jobs create http report-unused-workbenches \
  --location="${REGION}" \
  --schedule="0 6 * * 1" \
  --uri="$URL" \
  --http-method=GET \
  --oidc-service-account-email="${SERVICE_ACCOUNT}"
```

That example runs every Monday at 06:00 in the scheduler location's timezone. Ingress `internal` does not accept calls from Cloud Scheduler. Use an ingress value the organization allows that Cloud Scheduler can reach, or call the service from inside the VPC.

## Run it locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
functions-framework --target=report_unused_workbenches --debug
```

The local server reads `env` or `.env` from this directory. Open `http://localhost:8080`.

## Configuration

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `BUCKET_NAME` | yes | | Cloud Storage bucket that receives the CSV |
| `STALE_MONTHS` | no | `2` | How many calendar months back the cutoff sits |
| `PROJECT_ID` | no | `GOOGLE_CLOUD_PROJECT` | Project whose workbenches are listed |
| `GOOGLE_CLOUD_PROJECT` | no | set by Cloud Run | Used when `PROJECT_ID` is empty |
| `REGION` | yes, for deploy | | Region for the service and Cloud Scheduler |
| `SERVICE_ACCOUNT` | yes, for deploy | | Runtime identity, an email address |
| `ARTIFACT_REPOSITORY` | yes, for the image push | | Docker repository name in Artifact Registry |
| `BUILD_WORKER_POOL` | yes, for this org policy | | Cloud Build private pool, `projects/PROJECT_ID/locations/REGION/workerPools/POOL_NAME` |
| `BUILD_SERVICE_ACCOUNT` | yes, for deploy | | Cloud Build identity, `projects/PROJECT_ID/serviceAccounts/EMAIL` |
| `VPC_CONNECTOR` | yes, when the network requires it | | Serverless VPC Access connector in the service region |
| `VPC_EGRESS` | yes, when a connector is set | `all-traffic` | `all-traffic` or `private-ranges-only` |
| `INGRESS` | yes, for deploy | `internal` | `all`, `internal`, or `internal-and-cloud-load-balancing` |
