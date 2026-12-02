"""Report Vertex AI Workbench instances and how long each has been stopped.

Lists every Workbench instance with its newest stop audit log. The workbook
is titled "workbenches found in the project." Columns are:

    name, last_stop, days_stopped, owner

A days_stopped value greater than STALE_DAYS is written in bold red.
The stop time comes from Cloud Audit Logs (instances.stop or StopInstance),
including stops made by a user and by the notebooks service account.
Owner is instanceOwners when the API returns it, otherwise the creator email.
"""

import io
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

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

SHEET_TITLE = "workbenches found in the project."
SHEET_HEADERS = ("name", "last_stop", "days_stopped", "owner")
XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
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


def exceeds_stale_days(value: str, stale_days: int) -> bool:
    """True when the displayed stop age is greater than STALE_DAYS."""
    text = value.strip()
    if not text:
        return False
    if text.endswith("+"):
        return int(text[:-1]) > stale_days
    return int(text) > stale_days


def _days_cell_value(value: str):
    if not value or value.endswith("+"):
        return value
    return int(value)


def render_workbook(rows: list[dict], stale_days: int) -> bytes:
    """One styled sheet of every workbench. Over-limit day counts are bold red."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Workbenches"

    title_fill = PatternFill("solid", fgColor="154360")
    header_fill = PatternFill("solid", fgColor="1F4E79")
    band_fill = PatternFill("solid", fgColor="EAF2F8")
    plain_fill = PatternFill("solid", fgColor="FFFFFF")
    alert_fill = PatternFill("solid", fgColor="F4CCCC")
    line = Side(style="thin", color="BFBFBF")
    border = Border(left=line, right=line, top=line, bottom=line)
    title_font = Font(name="Calibri", bold=True, size=16, color="FFFFFF")
    header_font = Font(name="Calibri", bold=True, size=12, color="FFFFFF")
    body_font = Font(name="Calibri", size=11, color="1C2833")
    alert_font = Font(name="Calibri", bold=True, size=11, color="C00000")
    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center")

    last_column = len(SHEET_HEADERS)
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_column)
    title = sheet.cell(1, 1, SHEET_TITLE)
    title.font = title_font
    title.fill = title_fill
    title.alignment = center
    for column in range(1, last_column + 1):
        cell = sheet.cell(1, column)
        cell.fill = title_fill
        cell.border = border
        cell.alignment = center
    sheet.row_dimensions[1].height = 28

    for column, header in enumerate(SHEET_HEADERS, start=1):
        cell = sheet.cell(2, column, header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center
        cell.border = border
    sheet.row_dimensions[2].height = 22

    for offset, row in enumerate(rows):
        excel_row = offset + 3
        values = (
            row["name"],
            row["last_stop"],
            _days_cell_value(row["days_stopped"]),
            row["owner"],
        )
        band = band_fill if offset % 2 else plain_fill
        over_limit = exceeds_stale_days(row["days_stopped"], stale_days)
        for column, value in enumerate(values, start=1):
            cell = sheet.cell(excel_row, column, value)
            cell.border = border
            cell.alignment = center if column in (2, 3) else left
            if column == 3 and over_limit:
                cell.font = alert_font
                cell.fill = alert_fill
            else:
                cell.font = body_font
                cell.fill = band
        sheet.row_dimensions[excel_row].height = 20

    widths = (32, 26, 16, 42)
    for column, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(column)].width = width

    last_row = max(2, 2 + len(rows))
    sheet.auto_filter.ref = f"A2:{get_column_letter(last_column)}{last_row}"
    sheet.freeze_panes = "A3"
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToPage = True
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.horizontalCentered = True
    sheet.print_title_rows = "1:2"
    sheet.page_margins.left = 0.5
    sheet.page_margins.right = 0.5
    sheet.sheet_properties.tabColor = "1F4E79"
    sheet.sheet_view.showGridLines = False
    sheet.sheet_view.zoomScale = 120
    sheet.oddHeader.left.text = SHEET_TITLE

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def list_workbenches(project_id: str):
    client = notebooks_v2.NotebookServiceClient()
    parent = f"projects/{project_id}/locations/-"
    return client.list_instances(parent=parent)


def upload_workbook(bucket_name: str, object_name: str, contents: bytes) -> str:
    client = storage.Client()
    blob = client.bucket(bucket_name).blob(object_name)
    blob.upload_from_string(contents, content_type=XLSX_CONTENT_TYPE)
    return f"gs://{bucket_name}/{object_name}"


def build_report(project_id: str, bucket_name: str, stale_days: int, now: datetime | None = None) -> dict:
    now = as_utc(now or datetime.now(timezone.utc))
    cutoff = now - timedelta(days=stale_days)
    instances = list(list_workbenches(project_id))
    instance_ids = [instance_display_name(instance.name) for instance in instances]
    stops, starts = latest_power_times(project_id, instance_ids, now)
    all_rows = workbench_rows(instances, stops, starts, now)
    stale_rows = [row for row in all_rows if exceeds_stale_days(row["days_stopped"], stale_days)]
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    object_name = f"workbenches/unused-workbenches-{stamp}.xlsx"
    uri = upload_workbook(bucket_name, object_name, render_workbook(all_rows, stale_days))
    return {
        "bucket": bucket_name,
        "object": object_name,
        "uri": uri,
        "workbench_count": len(stale_rows),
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
