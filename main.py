"""Report Vertex AI Workbench instances that have not been updated in 2 months.

Lists every Workbench instance in the project, keeps those whose update time
is at least STALE_MONTHS old, and writes a CSV to Cloud Storage with:

    name, last_modified, owner

"Last modified" is the instance updateTime from the Notebooks API (the last
time the Workbench resource changed), not the last edit inside a notebook file.
Owner is instanceOwners when the API returns it, otherwise the creator email.
"""

import csv
import io
import logging
import os
from datetime import datetime, timedelta, timezone

import functions_framework
from dotenv import load_dotenv
from google.api_core.exceptions import GoogleAPICallError
from google.cloud import notebooks_v2
from google.cloud import storage

# A settings file fills in only what the process environment did not already set.
load_dotenv(override=False)
load_dotenv("env", override=False)

logger = logging.getLogger(__name__)

CSV_HEADER = ("name", "last_modified", "owner")
DEFAULT_STALE_MONTHS = 2


def subtract_months(moment: datetime, months: int) -> datetime:
    """Return the same clock time, shifted back by a number of calendar months."""
    if months < 0:
        raise ValueError("months must be >= 0")

    year = moment.year
    month = moment.month - months
    while month <= 0:
        month += 12
        year -= 1

    if month == 12:
        month_after = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        month_after = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    last_day = (month_after - timedelta(days=1)).day
    day = min(moment.day, last_day)
    return moment.replace(year=year, month=month, day=day)


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def instance_display_name(resource_name: str) -> str:
    """projects/{project}/locations/{location}/instances/{instance_id} -> instance_id."""
    parts = resource_name.split("/")
    if len(parts) >= 2 and parts[-2] == "instances":
        return parts[-1]
    return resource_name


def instance_owner(instance) -> str:
    owners = [owner for owner in (instance.instance_owners or []) if owner]
    if owners:
        return ";".join(owners)
    return instance.creator or ""


def last_modified(instance) -> datetime | None:
    timestamp = instance.update_time or instance.create_time
    if timestamp is None:
        return None
    return as_utc(timestamp)


def select_stale_workbenches(instances, cutoff: datetime) -> list[dict]:
    """Keep workbenches last modified on or before cutoff."""
    rows = []
    for instance in instances:
        modified = last_modified(instance)
        if modified is None or modified > cutoff:
            continue
        rows.append(
            {
                "name": instance_display_name(instance.name),
                "last_modified": modified.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "owner": instance_owner(instance),
                "_sort": modified,
            }
        )
    rows.sort(key=lambda row: row["_sort"])
    for row in rows:
        del row["_sort"]
    return rows


def render_csv(rows: list[dict]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_HEADER, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def list_workbenches(project_id: str):
    client = notebooks_v2.NotebookServiceClient()
    parent = f"projects/{project_id}/locations/-"
    return client.list_instances(parent=parent)


def upload_csv(bucket_name: str, object_name: str, contents: str) -> str:
    client = storage.Client()
    blob = client.bucket(bucket_name).blob(object_name)
    blob.upload_from_string(contents, content_type="text/csv")
    return f"gs://{bucket_name}/{object_name}"


def build_report(project_id: str, bucket_name: str, stale_months: int, now: datetime | None = None) -> dict:
    now = as_utc(now or datetime.now(timezone.utc))
    cutoff = subtract_months(now, stale_months)
    instances = list(list_workbenches(project_id))
    rows = select_stale_workbenches(instances, cutoff)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    object_name = f"workbenches/unused-workbenches-{stamp}.csv"
    uri = upload_csv(bucket_name, object_name, render_csv(rows))
    return {
        "bucket": bucket_name,
        "object": object_name,
        "uri": uri,
        "workbench_count": len(rows),
        "scanned_count": len(instances),
        "cutoff": cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stale_months": stale_months,
    }


def _settings() -> tuple[str, str, int]:
    project_id = os.environ.get("PROJECT_ID") or os.environ.get("GOOGLE_CLOUD_PROJECT")
    bucket_name = os.environ.get("BUCKET_NAME")
    stale_months = int(os.environ.get("STALE_MONTHS", DEFAULT_STALE_MONTHS))
    if not project_id:
        raise ValueError("PROJECT_ID or GOOGLE_CLOUD_PROJECT must be set")
    if not bucket_name:
        raise ValueError("BUCKET_NAME must be set")
    if stale_months < 0:
        raise ValueError("STALE_MONTHS must be >= 0")
    return project_id, bucket_name, stale_months


@functions_framework.http
def report_unused_workbenches(request):
    """HTTP entry point for the Cloud Run service. Intended to be called by Cloud Scheduler."""
    del request  # The report uses environment config, not the request body.
    try:
        project_id, bucket_name, stale_months = _settings()
        report = build_report(project_id, bucket_name, stale_months)
    except (ValueError, GoogleAPICallError) as exc:
        logger.exception("Failed to build unused workbench report")
        return {"error": str(exc)}, 500

    logger.info(
        "Wrote %s stale workbenches (scanned %s) to %s",
        report["workbench_count"],
        report["scanned_count"],
        report["uri"],
    )
    return report, 200
