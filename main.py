"""Report Vertex AI Workbench instances that have been stopped for STALE_DAYS.

Lists every Workbench instance with its newest stop audit log, then lists
the ones that must be deleted. A candidate is still stopped, and neither a
stop nor a start was logged inside STALE_DAYS. A missing log counts: the
power change is older than the retained window. The CSV contains two titled
sections. The first is titled "workbenches found in the project." and lists
every instance. The second is titled "must be deleted workbenches:" and
lists the deletion candidates.
Columns are:

    name, last_stop, days_stopped, owner

The stop time comes from Cloud Audit Logs (instances.stop or StopInstance),
including stops made by a user and by the notebooks service account.
Owner is instanceOwners when the API returns it, otherwise the creator email.
"""

import csv
import io
import logging
import os
import re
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

CSV_HEADER = ("name", "last_stop", "days_stopped", "owner")
DEFAULT_STALE_DAYS = 60
# Admin Activity logs are kept for about 400 days. The logging client searches
# only the last 24 hours unless the filter itself contains a timestamp.
LOG_LOOKBACK_DAYS = 400
STOP_METHODS = '(protoPayload.methodName:"instances.stop" OR protoPayload.methodName:"StopInstance")'
START_METHODS = '(protoPayload.methodName:"instances.start" OR protoPayload.methodName:"StartInstance")'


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


_INSTANCE_IN_RESOURCE = re.compile(r"/instances/([^/]+)")


def _payload_dict(entry) -> dict:
    payload = getattr(entry, "payload", None)
    if isinstance(payload, dict):
        return payload
    if payload is not None and hasattr(payload, "items"):
        return dict(payload)
    if hasattr(entry, "to_api_repr"):
        proto = entry.to_api_repr().get("protoPayload") or {}
        if isinstance(proto, dict):
            return proto
    return {}


def _payload_field(payload: dict, *names: str) -> str:
    for name in names:
        value = payload.get(name)
        if value:
            return str(value)
    return ""


def _event_kind(method_name: str) -> str | None:
    if "StopInstance" in method_name or "instances.stop" in method_name:
        return "stop"
    if "StartInstance" in method_name or "instances.start" in method_name:
        return "start"
    return None


def instance_id_from_resource(resource_name: str, known: set[str]) -> str | None:
    """Return the workbench id when the audit resource names one of the known instances."""
    found = None
    for match in _INSTANCE_IN_RESOURCE.finditer(resource_name or ""):
        candidate = match.group(1)
        if candidate in known:
            found = candidate
    return found


def log_time_filter(now: datetime | None = None) -> str:
    """Return a timestamp bound so the client does not default to the last 24 hours."""
    start = as_utc(now or datetime.now(timezone.utc)) - timedelta(days=LOG_LOOKBACK_DAYS)
    return f'timestamp>="{start.strftime("%Y-%m-%dT%H:%M:%SZ")}"'


def _resource_filter(instance_ids: list[str]) -> str:
    parts = [f'protoPayload.resourceName:"/instances/{instance_id}"' for instance_id in instance_ids]
    return "(" + " OR ".join(parts) + ")"


def collect_power_times(entries, instance_ids: list[str]) -> tuple[dict[str, datetime], dict[str, datetime]]:
    """Keep the newest stop and start. Entries must already be newest first."""
    known = set(instance_ids)
    need_stop = set(known)
    need_start = set(known)
    stops: dict[str, datetime] = {}
    starts: dict[str, datetime] = {}
    for entry in entries:
        if not need_stop and not need_start:
            break
        if getattr(entry, "timestamp", None) is None:
            continue
        payload = _payload_dict(entry)
        instance_id = instance_id_from_resource(
            _payload_field(payload, "resourceName", "resource_name"),
            known,
        )
        if instance_id is None:
            continue
        kind = _event_kind(_payload_field(payload, "methodName", "method_name"))
        happened_at = as_utc(entry.timestamp)
        if kind == "stop" and instance_id in need_stop:
            stops[instance_id] = happened_at
            need_stop.remove(instance_id)
        elif kind == "start" and instance_id in need_start:
            starts[instance_id] = happened_at
            need_start.remove(instance_id)
    return stops, starts


def latest_power_times(
    project_id: str, instance_ids: list[str], now: datetime | None = None
) -> tuple[dict[str, datetime], dict[str, datetime]]:
    """One Logging query for every workbench. Google returns the matching audit rows."""
    if not instance_ids:
        return {}, {}
    log_filter = (
        f"({STOP_METHODS} OR {START_METHODS}) AND {_resource_filter(instance_ids)} "
        f"AND {log_time_filter(now)}"
    )
    client = logging_v2.Client(project=project_id)
    entries = client.list_entries(
        filter_=log_filter,
        order_by=logging_v2.DESCENDING,
        page_size=1000,
    )
    return collect_power_times(entries, instance_ids)


def days_stopped_value(
    stopped: bool,
    stopped_at: datetime | None,
    started_at: datetime | None,
    now: datetime,
) -> str:
    """Whole days since the newest stop, while the workbench is still stopped."""
    if not stopped:
        return ""
    if stopped_at is not None and (started_at is None or started_at <= stopped_at):
        return str((now - stopped_at).days)
    if stopped_at is None and started_at is None:
        return f"{LOG_LOOKBACK_DAYS}+"
    return ""


def workbench_rows(
    instances,
    stops: dict[str, datetime],
    starts: dict[str, datetime],
    now: datetime,
) -> list[dict]:
    rows = []
    for instance in instances:
        name = instance_display_name(instance.name)
        stopped_at = stops.get(name)
        started_at = starts.get(name)
        rows.append(
            {
                "name": name,
                "last_stop": "" if stopped_at is None else stopped_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "days_stopped": days_stopped_value(is_stopped(instance), stopped_at, started_at, now),
                "owner": instance_owner(instance),
                "_stopped": is_stopped(instance),
                "_stopped_at": stopped_at,
                "_started_at": started_at,
            }
        )
    rows.sort(key=lambda row: (row["_stopped_at"] is None, row["_stopped_at"] or row["name"], row["name"]))
    return rows


def _older_than_cutoff(happened_at: datetime | None, cutoff: datetime) -> bool:
    """No log, or a log on or before cutoff, means nothing happened inside the window."""
    return happened_at is None or happened_at <= cutoff


def must_delete_rows(rows: list[dict], cutoff: datetime) -> list[dict]:
    """Stopped workbenches with no start and no stop inside the stale window.

    A missing stop log is included. The instance is still stopped, and no start
    was logged inside the window either, so the last power change is older than
    STALE_DAYS.
    """
    return [
        row
        for row in rows
        if row["_stopped"]
        and _older_than_cutoff(row["_stopped_at"], cutoff)
        and _older_than_cutoff(row["_started_at"], cutoff)
    ]


def render_csv(all_rows: list[dict], delete_rows: list[dict]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["workbenches found in the project."])
    writer.writerow(CSV_HEADER)
    for row in all_rows:
        writer.writerow([row["name"], row["last_stop"], row["days_stopped"], row["owner"]])
    writer.writerow(["must be deleted workbenches:"])
    writer.writerow(CSV_HEADER)
    for row in delete_rows:
        writer.writerow([row["name"], row["last_stop"], row["days_stopped"], row["owner"]])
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
    stops, starts = latest_power_times(project_id, instance_ids, now)
    all_rows = workbench_rows(instances, stops, starts, now)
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
