# Report unused workbenches

HTTP Cloud Function that lists every Vertex AI Workbench instance in a Google Cloud project, keeps the ones last updated at least two months ago, and writes a CSV to Cloud Storage.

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
- A service account that can list workbenches and create objects in that bucket:
  - `roles/notebooks.viewer` on the project
  - `roles/storage.objectCreator` on the bucket

## Configure

Put the settings in `.env` in this directory. The file is already created, and it is not committed.

```env
PROJECT_ID=your-gcp-project
GOOGLE_CLOUD_PROJECT=your-gcp-project
BUCKET_NAME=your-report-bucket
STALE_MONTHS=2
```

`BUCKET_NAME` is required. Set `PROJECT_ID` or `GOOGLE_CLOUD_PROJECT` to the project that owns the workbenches. `STALE_MONTHS` defaults to `2` when it is omitted.

The function loads `.env` on startup and does not replace variables that are already set. Cloud Functions sets `GOOGLE_CLOUD_PROJECT` itself. `.env` is listed in `.gcloudignore`, so the file is not uploaded with the source. Deploy passes the same values as function environment variables.

## Deploy

Replace `YOUR_PROJECT`, `YOUR_REGION`, and the service account email. Bucket, project, and age come from `.env`.

```bash
set -a
source .env
set +a

gcloud config set project YOUR_PROJECT

gcloud services enable notebooks.googleapis.com cloudfunctions.googleapis.com \
  run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  storage.googleapis.com

gcloud functions deploy report-unused-workbenches \
  --gen2 \
  --runtime=python312 \
  --region=YOUR_REGION \
  --source=. \
  --entry-point=report_unused_workbenches \
  --trigger-http \
  --no-allow-unauthenticated \
  --service-account=report-workbenches@YOUR_PROJECT.iam.gserviceaccount.com \
  --set-env-vars="BUCKET_NAME=${BUCKET_NAME},STALE_MONTHS=${STALE_MONTHS},PROJECT_ID=${PROJECT_ID}"
```

## Run it

```bash
URL=$(gcloud functions describe report-unused-workbenches \
  --gen2 \
  --region=YOUR_REGION \
  --format='value(serviceConfig.uri)')

curl -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$URL"
```

A successful response includes the bucket, object name, `gs://` URI, how many stale workbenches were written, and the cutoff time.

## Schedule it

```bash
gcloud scheduler jobs create http report-unused-workbenches \
  --location=YOUR_REGION \
  --schedule="0 6 * * 1" \
  --uri="$URL" \
  --http-method=GET \
  --oidc-service-account-email=report-workbenches@YOUR_PROJECT.iam.gserviceaccount.com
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
| `STALE_MONTHS` | no | `2` | How many calendar months back the cutoff sits |
| `PROJECT_ID` | no | `GOOGLE_CLOUD_PROJECT` | Project whose workbenches are listed |
| `GOOGLE_CLOUD_PROJECT` | no | set by Cloud Functions | Used when `PROJECT_ID` is empty |
