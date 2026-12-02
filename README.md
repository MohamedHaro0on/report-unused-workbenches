# Report unused workbenches

HTTP Cloud Function that lists every Vertex AI Workbench instance in a Google Cloud project, keeps the ones that are stopped and whose last stop is at least `STALE_DAYS` old, and writes a CSV to Cloud Storage.

The CSV columns are:

```csv
workbenches found in the project.
name,last_stop,days_stopped,owner
running-nb,2026-11-20T08:15:00Z,12,a@example.com
vruushali-24,2026-03-16T15:01:53Z,260,b@example.com
must be deleted workbenches:
name,last_stop,days_stopped,owner
vruushali-24,2026-03-16T15:01:53Z,260,b@example.com
```

The first table is every workbench and its newest `instances.stop` or `StopInstance` audit log. One Cloud Logging query asks for the stop and start rows of every workbench over the last 400 days, newest first, and the function keeps the first stop and the first start for each name. The filter includes a `timestamp` bound. Without that word, the Logging client searches only the last 24 hours, which leaves `last_stop` blank for every older stop. The log may be from a user or from the notebooks service account. `last_stop` is empty only when that 400-day query returns no stop row for that instance. `days_stopped` is the number of whole days from that stop until the report runs, and it is filled only while the workbench is still stopped. A value of `400+` means the workbench is stopped and neither a stop nor a start was found in the retained logs, so it has been stopped for at least 400 days. A running workbench leaves `days_stopped` empty. After the `must be deleted workbenches:` row, the file lists workbenches that are still stopped and had neither a stop nor a start inside `STALE_DAYS`. A missing stop log is included when there is also no start log in that window: the instance has been stopped for at least that long. A stop or start newer than the cutoff keeps the workbench off the delete list. `STALE_DAYS` comes from `.env` at deploy time and defaults to 60. Owner is the instance owner email when the API returns one, otherwise the account that created the workbench. The dates in the example above are sample values. `2026-03-16T15:01:53Z` matches one real stop log that was checked earlier; the other timestamp is only an illustration.

Each run writes a new object, for example `gs://BUCKET/workbenches/unused-workbenches-20261130T134200Z.csv`. A project with no workbenches still uploads a file that contains both titles and both headers.

## What you need

- A Google Cloud project with billing enabled
- `gcloud` authenticated against that project
- A Cloud Storage bucket for the CSV
- A service account that can list workbenches and create objects in that bucket:
  - `roles/notebooks.viewer` on the project
  - `roles/logging.viewer` on the project
  - `roles/storage.objectCreator` on the bucket

## Configure

Put the settings in `.env` in this directory. The file is already created, and it is not committed.

```env
PROJECT_ID=vf-grp-aib-dev-dna-sbx-alpha
GOOGLE_CLOUD_PROJECT=vf-grp-aib-dev-dna-sbx-alpha
REGION=europe-west1
BUCKET_NAME=your-report-bucket
STALE_DAYS=60
SERVICE_ACCOUNT=1054229970714-compute@developer.gserviceaccount.com
BUILD_WORKER_POOL=projects/vf-grp-aib-dev-dna-sbx-alpha/locations/europe-west1/workerPools/workerpool
BUILD_SERVICE_ACCOUNT=projects/vf-grp-aib-dev-dna-sbx-alpha/serviceAccounts/1054229970714-compute@developer.gserviceaccount.com
VPC_CONNECTOR=cloudrun-vpc-connector
EGRESS_SETTINGS=private-ranges-only
INGRESS_SETTINGS=internal-and-gclb
```

`BUCKET_NAME`, `PROJECT_ID`, and `REGION` are required for deploy. `STALE_DAYS` defaults to `60` when it is omitted. A stopped workbench is listed when its last stop log is at least that many days old.

This project’s organization policy also requires a VPC connector, an explicit egress setting, an explicit ingress setting, and a Cloud Build worker pool. Read the allowed values, then put them in `.env`:

```bash
gcloud resource-manager org-policies describe constraints/cloudfunctions.allowedIngressSettings --project="${PROJECT_ID}"
gcloud resource-manager org-policies describe constraints/cloudfunctions.allowedVpcConnectorEgressSettings --project="${PROJECT_ID}"
gcloud resource-manager org-policies describe constraints/cloudbuild.allowedWorkerPools --project="${PROJECT_ID}"
gcloud compute networks vpc-access connectors list --project="${PROJECT_ID}" --region="${REGION}"
gcloud builds worker-pools list --project="${PROJECT_ID}" --region="${REGION}"
```

`EGRESS_SETTINGS` is `private-ranges-only` or `all`. `INGRESS_SETTINGS` is `all`, `internal-only`, or `internal-and-gclb`. Use only a value the policy lists.

The function loads `.env` from the same directory as `main.py` on startup. That file is uploaded with the function source and is not committed. `PROJECT_ID`, `GOOGLE_CLOUD_PROJECT`, `BUCKET_NAME`, and `STALE_DAYS` are read from it. `BUKET_NAME` is accepted as `BUCKET_NAME`, and `STALE_MONTHS` is accepted as that many 30-day periods when `STALE_DAYS` is absent. A value left as `%NAME%` or `${NAME}` by the deploy command is ignored, and the `.env` value is used.

## Deploy

Source `.env` first. Region, project, service account, bucket, and age all come from that file.

```bash
set -a
source .env
set +a

gcloud config set project "${PROJECT_ID}"

gcloud services enable notebooks.googleapis.com cloudfunctions.googleapis.com \
  cloudbuild.googleapis.com artifactregistry.googleapis.com storage.googleapis.com

gcloud functions deploy report-unused-workbenches \
  --no-gen2 \
  --runtime=python312 \
  --region="${REGION}" \
  --source=. \
  --entry-point=report_unused_workbenches \
  --trigger-http \
  --no-allow-unauthenticated \
  --service-account="${SERVICE_ACCOUNT}" \
  --vpc-connector="${VPC_CONNECTOR}" \
  --egress-settings="${EGRESS_SETTINGS}" \
  --ingress-settings="${INGRESS_SETTINGS}" \
  --build-worker-pool="${BUILD_WORKER_POOL}" \
  --build-service-account="${BUILD_SERVICE_ACCOUNT}" \
  --timeout=540s \
  --clear-env-vars
```

`--no-gen2` deploys a 1st gen function. `--timeout=540s` is required. Without it the console stays at the default of 60 seconds, and Cloud Functions ends the run with `Function execution took 59999 ms, finished with status: 'timeout'`. 540 seconds is the longest a 1st gen function can run. The VPC, ingress, egress, and worker-pool flags are required by the organization policy on this project. Do not pass `--set-env-vars` with `%BUCKET_NAME%` or `${BUCKET_NAME}`. Command Prompt stores that text as the value. `--clear-env-vars` removes those values from a previous deploy. The function reads `PROJECT_ID`, `GOOGLE_CLOUD_PROJECT`, `BUCKET_NAME`, and `STALE_DAYS` from the `.env` file in this directory.

On Windows Command Prompt, from the directory that contains `.env`, the same deploy is:

```bat
gcloud functions deploy report-unused-workbenches --no-gen2 --runtime=python312 --region=europe-west1 --source=. --entry-point=report_unused_workbenches --trigger-http --no-allow-unauthenticated --service-account=1054229970714-compute@developer.gserviceaccount.com --vpc-connector=cloudrun-vpc-connector --egress-settings=private-ranges-only --ingress-settings=internal-and-gclb --build-worker-pool=projects/vf-grp-aib-dev-dna-sbx-alpha/locations/europe-west1/workerPools/workerpool --build-service-account=projects/vf-grp-aib-dev-dna-sbx-alpha/serviceAccounts/1054229970714-compute@developer.gserviceaccount.com --timeout=540s --clear-env-vars
```

## Run it

```bash
URL=$(gcloud functions describe report-unused-workbenches \
  --no-gen2 \
  --region="${REGION}" \
  --format='value(httpsTrigger.url)')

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

That example runs every Monday at 06:00 in the scheduler location's timezone.

## Run it locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
functions-framework --target=report_unused_workbenches --debug
```

The local server reads `.env` from this directory. Open `http://localhost:8080`.

## Configuration

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `BUCKET_NAME` | yes | | Cloud Storage bucket that receives the CSV |
| `STALE_DAYS` | no | `60` | List stopped workbenches whose last stop is at least this many days old |
| `PROJECT_ID` | no | `GOOGLE_CLOUD_PROJECT` | Project whose workbenches are listed |
| `GOOGLE_CLOUD_PROJECT` | no | set by Cloud Functions | Used when `PROJECT_ID` is empty |
| `REGION` | yes, for deploy | | Region for the function and Cloud Scheduler, such as `us-central1` |
| `BUILD_WORKER_POOL` | yes, for this org policy | | Cloud Build private pool, `projects/PROJECT_ID/locations/REGION/workerPools/POOL_NAME` |
| `BUILD_SERVICE_ACCOUNT` | yes, for deploy | | Cloud Build identity, `projects/PROJECT_ID/serviceAccounts/EMAIL` |
| `VPC_CONNECTOR` | yes, for this org policy | | Serverless VPC Access connector in the function region |
| `EGRESS_SETTINGS` | yes, for this org policy | `private-ranges-only` | `private-ranges-only` or `all` |
| `INGRESS_SETTINGS` | yes, for this org policy | `internal-and-gclb` | `all`, `internal-only`, or `internal-and-gclb` |
