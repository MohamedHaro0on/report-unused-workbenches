"""Report Vertex AI Workbench instances that have been stopped for STALE_DAYS.

Lists every Workbench instance with its newest stop audit log, then lists
the ones that must be deleted: still stopped, with that stop at least
STALE_DAYS old and no later start. The CSV contains two titled sections. The first is titled
"workbenches found in the project." and lists every instance. The second
is titled "must be deleted workbenches:" and lists the deletion candidates.
Columns are:

    name, last_stop, owner

The stop time comes from Cloud Audit Logs (instances.stop or StopInstance),
including stops made by a user and by the notebooks service account.
Owner is instanceOwners when the API returns it, otherwise the creator email.
"""

import csv
import io
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import functions_framework
from dotenv import dotenv_values
from dotenv import load_dotenv
from google.api_core.exceptions import GoogleAPICallError
from google.cloud import logging_v2
from google.cloud import notebooks_v2
from google.cloud import storage

_ENV_FILE = Path(__file__).resolve().parent / ".env"
# Command Prompt leaves these in place when the name was not expanded at deploy time.
_UNEXPANDED = re.compile(r"^%[A-Za-z_][A-Za-z0-9_]*%$|^\${[A-Za-z_][A-Za-z0-9_]*}$")


def _unexpanded(value: str) -> bool:
    return bool(_UNEXPANDED.match(value.strip()))


def _load_env_file() -> None:
    """Load .env, and let it replace deploy values that are still %NAME% or ${NAME}."""
    load_dotenv(_ENV_FILE, override=False)
    if not _ENV_FILE.is_file():
        return
    for key, value in dotenv_values(_ENV_FILE).items():
        if not key or value is None:
            continue
        current = os.environ.get(key, "").strip()
        if current and not _unexpanded(current):
            continue
        os.environ[key] = value


_load_env_file()

logger = logging.getLogger(__name__)

CSV_HEADER = ("name", "last_stop", "owner")
DEFAULT_STALE_DAYS = 60
STOP_METHODS = '(protoPayload.methodName:"instances.stop" OR protoPayload.methodName:"StopInstance")'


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


def is_stopped(instance) -> bool:
    state = instance.state
    return getattr(state, "name", "") == "STOPPED"


def latest_stop_for_instance(client, instance_id: str) -> tuple[str, datetime | None]:
    """One indexed lookup for the newest stop of a single instance."""
    log_filter = (
        f'{STOP_METHODS} AND protoPayload.resourceName=~"/instances/{re.escape(instance_id)}$"'
    )
    entries = client.list_entries(
        filter_=log_filter,
        order_by=logging_v2.DESCENDING,
        page_size=1,
    )
    entry = next(iter(entries), None)
    if entry is None or entry.timestamp is None:
        return instance_id, None
    return instance_id, as_utc(entry.timestamp)


def latest_stop_times(project_id: str, instance_ids: list[str]) -> dict[str, datetime]:
    if not instance_ids:
        return {}
    client = logging_v2.Client(project=project_id)
    stops: dict[str, datetime] = {}
    workers = min(8, len(instance_ids))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(latest_stop_for_instance, client, instance_id)
            for instance_id in instance_ids
        ]
        for future in futures:
            instance_id, stopped_at = future.result()
            if stopped_at is not None:
                stops[instance_id] = stopped_at
    return stops


def workbench_rows(instances, stops: dict[str, datetime]) -> list[dict]:
    rows = []
    for instance in instances:
        name = instance_display_name(instance.name)
        stopped_at = stops.get(name)
        rows.append(
            {
                "name": name,
                "last_stop": "" if stopped_at is None else stopped_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "owner": instance_owner(instance),
                "_stopped": is_stopped(instance),
                "_stopped_at": stopped_at,
            }
        )
    rows.sort(key=lambda row: (row["_stopped_at"] is None, row["_stopped_at"] or row["name"], row["name"]))
    return rows


def must_delete_rows(rows: list[dict], cutoff: datetime) -> list[dict]:
    """Stopped workbenches whose newest stop is on or before cutoff."""
    return [
        row
        for row in rows
        if row["_stopped"] and row["_stopped_at"] is not None and row["_stopped_at"] <= cutoff
    ]


def render_csv(all_rows: list[dict], delete_rows: list[dict]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["workbenches found in the project."])
    writer.writerow(CSV_HEADER)
    for row in all_rows:
        writer.writerow([row["name"], row["last_stop"], row["owner"]])
    writer.writerow(["must be deleted workbenches:"])
    writer.writerow(CSV_HEADER)
    for row in delete_rows:
        writer.writerow([row["name"], row["last_stop"], row["owner"]])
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


def build_report(project_id: str, bucket_name: str, stale_days: int, now: datetime | None = None) -> dict:
    now = as_utc(now or datetime.now(timezone.utc))
    cutoff = now - timedelta(days=stale_days)
    instances = list(list_workbenches(project_id))
    instance_ids = [instance_display_name(instance.name) for instance in instances]
    stops = latest_stop_times(project_id, instance_ids)
    all_rows = workbench_rows(instances, stops)
    delete_rows = must_delete_rows(all_rows, cutoff)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    object_name = f"workbenches/unused-workbenches-{stamp}.csv"
    uri = upload_csv(bucket_name, object_name, render_csv(all_rows, delete_rows))
    return {
        "bucket": bucket_name,
        "object": object_name,
        "uri": uri,
        "workbench_count": len(delete_rows),
        "scanned_count": len(instances),
        "cutoff": cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stale_days": stale_days,
    }


def _setting(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if _unexpanded(value):
        return ""
    return value


def _stale_days() -> int:
    days = _setting("STALE_DAYS")
    if days:
        return int(days)
    months = _setting("STALE_MONTHS")
    if months:
        return int(months) * 30
    return DEFAULT_STALE_DAYS


def _settings() -> tuple[str, str, int]:
    project_id = _setting("PROJECT_ID") or _setting("GOOGLE_CLOUD_PROJECT")
    bucket_name = _setting("BUCKET_NAME") or _setting("BUKET_NAME")
    stale_days = _stale_days()
    if not project_id:
        raise ValueError("PROJECT_ID or GOOGLE_CLOUD_PROJECT must be set")
    if not bucket_name:
        raise ValueError("BUCKET_NAME must be set")
    if stale_days < 0:
        raise ValueError("STALE_DAYS must be >= 0")
    return project_id, bucket_name, stale_days


@functions_framework.http
def report_unused_workbenches(request):
    """HTTP entry point. Intended to be called by Cloud Scheduler."""
    del request  # The report uses environment config, not the request body.
    try:
        project_id, bucket_name, stale_days = _settings()
        report = build_report(project_id, bucket_name, stale_days)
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
