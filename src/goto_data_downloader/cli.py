from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import json
import mimetypes
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from goto_data_downloader import __version__


API_BASE = "https://api.goto.com"
TOKEN_URL = "https://authentication.logmeininc.com/oauth/token"
MAX_REPORT_DAYS = 31
DEFAULT_TIMEZONE = "UTC"
MEDIA_EXTENSIONS = {
    ".bin",
    ".flac",
    ".m4a",
    ".mp3",
    ".mp4",
    ".mpeg",
    ".mpga",
    ".ogg",
    ".wav",
    ".webm",
}
MANIFEST_FIELDS = [
    "recording_id",
    "conversation_space_id",
    "call_created",
    "call_ended",
    "recording_started",
    "participant_name",
    "participant_number",
    "transcript_enabled",
    "source",
    "file",
    "status",
    "error",
]


class AuthSession:
    def __init__(
        self,
        *,
        access_token: str | None = None,
        pat: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        token_payload: dict[str, Any] | None = None,
    ) -> None:
        self.pat = pat
        self.client_id = client_id
        self.client_secret = client_secret
        self.access_token = access_token or ""
        self.last_payload = token_payload or {}
        self.expires_at = 0.0

        if self.last_payload:
            self._apply_payload(self.last_payload)
        elif not self.access_token and self.can_refresh:
            self.refresh("initial token exchange")

    @property
    def can_refresh(self) -> bool:
        return bool(self.pat and self.client_id and self.client_secret)

    def _apply_payload(self, payload: dict[str, Any]) -> None:
        token = payload.get("access_token")
        if not token:
            raise RuntimeError("Token exchange response did not include access_token.")

        self.last_payload = payload
        self.access_token = str(token)
        expires_in = int(payload.get("expires_in") or 3600)
        # Refresh early so long downloads do not run into token expiry mid-file.
        self.expires_at = time.monotonic() + max(60, expires_in - 300)

    def get(self) -> str:
        if self.can_refresh and time.monotonic() >= self.expires_at:
            self.refresh("GoTo access token is near expiry")
        return self.access_token

    def refresh(self, reason: str = "refresh requested") -> None:
        if not self.can_refresh:
            raise RuntimeError(
                "Cannot refresh access token without GOTO_PAT, GOTO_CLIENT_ID, "
                "and GOTO_CLIENT_SECRET."
            )
        print(f"Refreshing GoTo access token ({reason}).")
        payload = exchange_pat_for_access_token(
            str(self.pat),
            str(self.client_id),
            str(self.client_secret),
        )
        self._apply_payload(payload)


def load_dotenv(path: Path = Path(".env")) -> None:
    if not path.exists():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def env_default(name: str, fallback: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is not None and value != "":
        return value
    return fallback


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    load_dotenv()
    parser = argparse.ArgumentParser(
        description="Download GoTo Connect call recordings and metadata."
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--access-token",
        default=env_default("GOTO_ACCESS_TOKEN"),
        help="OAuth access token. Defaults to GOTO_ACCESS_TOKEN.",
    )
    parser.add_argument(
        "--pat",
        default=env_default("GOTO_PAT"),
        help=(
            "GoTo personal access token. Defaults to GOTO_PAT. Used only when "
            "--access-token is omitted."
        ),
    )
    parser.add_argument(
        "--client-id",
        default=env_default("GOTO_CLIENT_ID"),
        help="OAuth client ID for PAT exchange. Defaults to GOTO_CLIENT_ID.",
    )
    parser.add_argument(
        "--client-secret",
        default=env_default("GOTO_CLIENT_SECRET"),
        help="OAuth client secret for PAT exchange. Defaults to GOTO_CLIENT_SECRET.",
    )
    parser.add_argument(
        "--account-key",
        default=env_default("GOTO_ACCOUNT_KEY"),
        help=(
            "GoTo account key. Defaults to GOTO_ACCOUNT_KEY. If omitted, "
            "/users/v1/me is used."
        ),
    )
    parser.add_argument(
        "--start",
        default=env_default("GOTO_START"),
        required=not env_default("GOTO_START"),
        help="UTC start time, inclusive. Defaults to GOTO_START.",
    )
    parser.add_argument(
        "--end",
        default=env_default("GOTO_END"),
        required=not env_default("GOTO_END"),
        help="UTC end time, exclusive. Defaults to GOTO_END.",
    )
    parser.add_argument(
        "--output",
        default=env_default("GOTO_OUTPUT_DIR", "downloads/goto"),
        help="Output directory. Defaults to GOTO_OUTPUT_DIR or downloads/goto.",
    )
    parser.add_argument(
        "--timezone",
        default=env_default(
            "GOTO_TIMEZONE",
            env_default("GOTO_FILENAME_TIMEZONE", DEFAULT_TIMEZONE),
        ),
        help=(
            "IANA timezone for filenames and local metadata columns. "
            f"Defaults to GOTO_TIMEZONE or {DEFAULT_TIMEZONE}."
        ),
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=int(env_default("GOTO_PAGE_SIZE", "1000") or "1000"),
        help="Report page size, max 1000. Default: 1000.",
    )
    parser.add_argument(
        "--summary-only",
        action="store_true",
        help=(
            "Use recording IDs from report summaries only. This is faster, "
            "but detailed reports can expose more recordings."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Collect and print recording IDs without downloading media.",
    )
    parser.add_argument(
        "--list-only",
        action="store_true",
        help="Build manifest.csv, then exit without downloading.",
    )
    parser.add_argument(
        "--download-only",
        action="store_true",
        help="Download from the existing manifest.csv only. Do not query GoTo.",
    )
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="Check token scopes, account visibility, and report access.",
    )
    parser.add_argument(
        "--metadata-only",
        action="store_true",
        help="Export call and recording metadata CSVs without downloading audio.",
    )
    parser.add_argument(
        "--rebuild-list",
        action="store_true",
        help="Ignore manifest.csv and query GoTo again for a fresh recording list.",
    )
    return parser.parse_args(argv)


def parse_utc(value: str) -> dt.datetime:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def parse_optional_utc(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        return parse_utc(value)
    except ValueError:
        return None


def iso_z(value: dt.datetime) -> str:
    return (
        value.astimezone(dt.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def chunks(start: dt.datetime, end: dt.datetime) -> list[tuple[dt.datetime, dt.datetime]]:
    ranges: list[tuple[dt.datetime, dt.datetime]] = []
    cursor = start
    max_delta = dt.timedelta(days=MAX_REPORT_DAYS)
    while cursor < end:
        chunk_end = min(cursor + max_delta, end)
        ranges.append((cursor, chunk_end))
        cursor = chunk_end
    return ranges


def timezone_from_name(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(
            f"Unknown timezone {name!r}. Use an IANA name such as UTC, "
            "America/New_York, Europe/London, or Australia/Sydney."
        ) from exc


def access_token_value(access_token: str | AuthSession) -> str:
    if isinstance(access_token, AuthSession):
        return access_token.get()
    return access_token


def can_refresh_access_token(access_token: str | AuthSession) -> bool:
    return isinstance(access_token, AuthSession) and access_token.can_refresh


def request_json(
    path: str,
    access_token: str | AuthSession,
    params: dict[str, Any] | None = None,
    auth: bool = True,
    max_attempts: int = 5,
) -> Any:
    url = API_BASE + path
    if params:
        query = urllib.parse.urlencode(params, doseq=True)
        url = f"{url}?{query}"

    for attempt in range(1, max_attempts + 1):
        headers = {"Accept": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {access_token_value(access_token)}"
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                body = response.read()
                return json.loads(body.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < max_attempts:
                retry_after = exc.headers.get("Retry-After")
                delay = int(retry_after) if retry_after and retry_after.isdigit() else attempt * 5
                time.sleep(delay)
                continue
            message = exc.read().decode("utf-8", errors="replace")
            if exc.code == 401 and can_refresh_access_token(access_token) and attempt < max_attempts:
                access_token.refresh("GoTo returned 401 while calling the API")
                continue
            raise RuntimeError(f"GET {url} failed with {exc.code}: {message}") from exc
        except urllib.error.URLError as exc:
            if attempt < max_attempts:
                time.sleep(attempt * 3)
                continue
            raise RuntimeError(f"GET {url} failed: {exc}") from exc
        except (TimeoutError, socket.timeout) as exc:
            if attempt < max_attempts:
                time.sleep(attempt * 5)
                continue
            raise RuntimeError(f"GET {url} timed out after {max_attempts} attempts") from exc

    raise RuntimeError(f"GET {url} failed after {max_attempts} attempts")


def exchange_pat_for_access_token(pat: str, client_id: str, client_secret: str) -> dict[str, Any]:
    credentials = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    body = urllib.parse.urlencode(
        {
            "grant_type": "personal_access_token",
            "pat": pat,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        TOKEN_URL,
        data=body,
        headers={
            "Accept": "application/json",
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        message = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"PAT exchange failed with {exc.code}: {message}") from exc


def discover_account_key(access_token: str | AuthSession) -> str:
    payload = request_json("/users/v1/me", access_token)
    items = payload.get("items") or []
    if not items:
        raise RuntimeError("No accountKey returned from /users/v1/me. Pass --account-key explicitly.")
    return str(items[0]["accountKey"])


def list_visible_account_keys(access_token: str | AuthSession) -> list[str]:
    payload = request_json("/users/v1/me", access_token)
    return [str(item["accountKey"]) for item in payload.get("items") or [] if item.get("accountKey")]


def explain_report_access_error(exc: RuntimeError, account_key: str) -> str:
    message = str(exc)
    if "failed with 403" not in message:
        return message
    return (
        f"Call Events Report access failed for accountKey {account_key}.\n\n"
        "Most likely fixes:\n"
        "1. Add `cr.v1.read` to both the Personal Access Token and the OAuth client, "
        "then create a fresh PAT.\n"
        "2. Make sure `GOTO_ACCOUNT_KEY` is the GoTo Connect account key visible to "
        "this token owner. Run `goto-data-downloader --preflight` to list visible "
        "account keys if your token has `users.v1.read`.\n"
        "3. Make sure the GoTo user who created the PAT can run call reports for "
        "that account.\n\n"
        f"Raw API error: {message}"
    )


def iter_report_summaries(
    access_token: str | AuthSession,
    account_key: str,
    start: dt.datetime,
    end: dt.datetime,
    page_size: int,
) -> list[dict[str, Any]]:
    all_items: list[dict[str, Any]] = []
    for chunk_start, chunk_end in chunks(start, end):
        page_marker = None
        while True:
            params: dict[str, Any] = {
                "accountKey": account_key,
                "startTime": iso_z(chunk_start),
                "endTime": iso_z(chunk_end),
                "pageSize": min(page_size, 1000),
            }
            if page_marker:
                params["pageMarker"] = page_marker
            payload = request_json("/call-events-report/v1/report-summaries", access_token, params)
            all_items.extend(payload.get("items") or [])
            page_marker = payload.get("nextPageMarker")
            if not page_marker:
                break
    return all_items


def recordings_from_summary(summary: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    participants = [summary.get("caller") or {}] + list(summary.get("participants") or [])
    for participant in participants:
        recording_id = participant.get("recordingId")
        if not recording_id:
            continue
        rows.append(
            {
                "recording_id": str(recording_id),
                "conversation_space_id": summary.get("conversationSpaceId"),
                "call_created": summary.get("callCreated"),
                "call_ended": summary.get("callEnded"),
                "recording_started": summary.get("callCreated"),
                "participant_name": participant.get("name"),
                "participant_number": participant.get("number"),
                "source": "summary",
            }
        )
    return rows


def seconds_between(start: str | None, end: str | None) -> int | None:
    start_dt = parse_optional_utc(start)
    end_dt = parse_optional_utc(end)
    if not start_dt or not end_dt:
        return None
    return max(0, round((end_dt - start_dt).total_seconds()))


def local_iso(value: str | None, timezone: ZoneInfo) -> str:
    parsed = parse_optional_utc(value)
    if not parsed:
        return ""
    return parsed.astimezone(timezone).isoformat(timespec="seconds")


def timezone_key(timezone: ZoneInfo) -> str:
    return getattr(timezone, "key", str(timezone))


def participant_type(participant: dict[str, Any]) -> str:
    type_info = participant.get("type") or {}
    return str(type_info.get("value") or "")


def participant_org_number(participant: dict[str, Any]) -> str:
    type_info = participant.get("type") or {}
    return str(type_info.get("number") or "")


def participant_extension(participant: dict[str, Any]) -> str:
    type_info = participant.get("type") or {}
    return str(type_info.get("extensionNumber") or participant.get("number") or "")


def join_values(values: list[str]) -> str:
    return "; ".join(value for value in values if value)


def call_metadata_from_summary(summary: dict[str, Any], timezone: ZoneInfo) -> dict[str, Any]:
    caller = summary.get("caller") or {}
    participants = list(summary.get("participants") or [])
    participant_numbers = [str(p.get("number") or "") for p in participants]
    participant_names = [str(p.get("name") or "") for p in participants]
    participant_types = [participant_type(p) for p in participants]
    organization_numbers = [
        participant_org_number(p)
        for p in [caller] + participants
        if participant_org_number(p)
    ]
    line_extensions = [
        participant_extension(p)
        for p in [caller] + participants
        if participant_type(p) == "LINE"
    ]
    recording_ids = [
        str(p.get("recordingId"))
        for p in [caller] + participants
        if p.get("recordingId")
    ]

    created = summary.get("callCreated")
    answered = summary.get("callAnswered")
    ended = summary.get("callEnded")
    return {
        "conversation_space_id": summary.get("conversationSpaceId"),
        "account_key": summary.get("accountKey"),
        "direction": summary.get("direction"),
        "call_initiator": summary.get("callInitiator"),
        "caller_outcome": summary.get("callerOutcome"),
        "call_created_utc": created,
        "call_answered_utc": answered,
        "call_ended_utc": ended,
        "local_timezone": timezone_key(timezone),
        "call_created_local": local_iso(created, timezone),
        "call_answered_local": local_iso(answered, timezone),
        "call_ended_local": local_iso(ended, timezone),
        "duration_seconds": seconds_between(created, ended),
        "talk_duration_seconds": seconds_between(answered, ended),
        "caller_name": caller.get("name"),
        "caller_number": caller.get("number"),
        "caller_type": participant_type(caller),
        "receiver_names": join_values(participant_names),
        "receiver_numbers": join_values(participant_numbers),
        "receiver_types": join_values(participant_types),
        "organization_numbers": join_values(sorted(set(organization_numbers))),
        "line_extensions": join_values(sorted(set(line_extensions))),
        "recording_count": len(recording_ids),
        "recording_ids": join_values(recording_ids),
    }


def recording_metadata_from_summary(summary: dict[str, Any], timezone: ZoneInfo) -> list[dict[str, Any]]:
    call_row = call_metadata_from_summary(summary, timezone)
    caller = summary.get("caller") or {}
    participants = list(summary.get("participants") or [])
    rows: list[dict[str, Any]] = []

    for role, participant in [("caller", caller)] + [("receiver", p) for p in participants]:
        recording_id = participant.get("recordingId")
        if not recording_id:
            continue
        rows.append(
            {
                **call_row,
                "recording_id": str(recording_id),
                "recording_owner_role": role,
                "recording_owner_name": participant.get("name"),
                "recording_owner_number": participant.get("number"),
                "recording_owner_type": participant_type(participant),
                "recording_owner_line_extension": participant_extension(participant)
                if participant_type(participant) == "LINE"
                else "",
                "recording_owner_organization_number": participant_org_number(participant),
            }
        )

    return rows


def write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def export_metadata(
    output_dir: Path,
    summaries: list[dict[str, Any]],
    timezone: ZoneInfo,
) -> tuple[Path, Path]:
    call_rows = [call_metadata_from_summary(summary, timezone) for summary in summaries]
    recording_rows: list[dict[str, Any]] = []
    for summary in summaries:
        recording_rows.extend(recording_metadata_from_summary(summary, timezone))

    call_fields = [
        "conversation_space_id",
        "account_key",
        "direction",
        "call_initiator",
        "caller_outcome",
        "call_created_utc",
        "call_answered_utc",
        "call_ended_utc",
        "local_timezone",
        "call_created_local",
        "call_answered_local",
        "call_ended_local",
        "duration_seconds",
        "talk_duration_seconds",
        "caller_name",
        "caller_number",
        "caller_type",
        "receiver_names",
        "receiver_numbers",
        "receiver_types",
        "organization_numbers",
        "line_extensions",
        "recording_count",
        "recording_ids",
    ]
    recording_fields = [
        "recording_id",
        "recording_owner_role",
        "recording_owner_name",
        "recording_owner_number",
        "recording_owner_type",
        "recording_owner_line_extension",
        "recording_owner_organization_number",
        *call_fields,
    ]

    calls_path = output_dir / "call_metadata.csv"
    recordings_path = output_dir / "recording_metadata.csv"
    write_csv(calls_path, call_rows, call_fields)
    write_csv(recordings_path, recording_rows, recording_fields)
    return calls_path, recordings_path


def recordings_from_detail(report: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for participant in report.get("participants") or []:
        participant_type_info = participant.get("type") or {}
        name = participant_type_info.get("name") or participant_type_info.get("number") or participant.get("id")
        number = participant_type_info.get("number") or participant_type_info.get("extensionNumber")
        for recording in participant.get("recordings") or []:
            recording_id = recording.get("id")
            if not recording_id:
                continue
            rows.append(
                {
                    "recording_id": str(recording_id),
                    "conversation_space_id": report.get("conversationSpaceId"),
                    "call_created": report.get("callCreated"),
                    "call_ended": report.get("callEnded"),
                    "recording_started": recording.get("startTimestamp"),
                    "participant_name": name,
                    "participant_number": number,
                    "transcript_enabled": recording.get("transcriptEnabled"),
                    "source": "detail",
                }
            )
    return rows


def conversation_key(summary: dict[str, Any], index: int) -> str:
    conversation_id = summary.get("conversationSpaceId")
    if conversation_id:
        return str(conversation_id)
    return f"index:{index}"


def read_list_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def list_state_matches(
    state: dict[str, Any],
    start: dt.datetime,
    end: dt.datetime,
    summary_only: bool,
) -> bool:
    return (
        state.get("start") == iso_z(start)
        and state.get("end") == iso_z(end)
        and bool(state.get("summary_only")) == summary_only
    )


def write_list_state(
    path: Path,
    start: dt.datetime,
    end: dt.datetime,
    summary_only: bool,
    total_conversations: int,
    processed_conversation_ids: set[str],
    complete: bool = False,
) -> None:
    state = {
        "start": iso_z(start),
        "end": iso_z(end),
        "summary_only": summary_only,
        "total_conversations": total_conversations,
        "processed_count": len(processed_conversation_ids),
        "complete": complete,
        "processed_conversation_ids": sorted(processed_conversation_ids),
    }
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def collect_recordings(
    access_token: str | AuthSession,
    summaries: list[dict[str, Any]],
    summary_only: bool,
    manifest_path: Path | None = None,
    state_path: Path | None = None,
    start: dt.datetime | None = None,
    end: dt.datetime | None = None,
    resume: bool = True,
) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    processed_conversation_ids: set[str] = set()
    existing_manifest_rows: list[dict[str, Any]] = []

    if resume and manifest_path:
        existing_manifest_rows = read_manifest(manifest_path)
        for row in existing_manifest_rows:
            by_id.setdefault(row["recording_id"], row)

    if resume and state_path and start and end:
        state = read_list_state(state_path)
        if list_state_matches(state, start, end, summary_only):
            if not existing_manifest_rows:
                print(
                    "Ignoring saved recording list state because manifest.csv is missing "
                    "or empty; rebuilding the recording list."
                )
            else:
                processed_conversation_ids = set(state.get("processed_conversation_ids") or [])
            if processed_conversation_ids:
                print(
                    f"Resuming recording list build: {len(processed_conversation_ids)}/"
                    f"{state.get('total_conversations', len(summaries))} conversations "
                    "already inspected."
                )

    def checkpoint(complete: bool = False) -> None:
        if manifest_path:
            write_manifest(manifest_path, list(by_id.values()))
        if state_path and start and end:
            write_list_state(
                state_path,
                start,
                end,
                summary_only,
                len(summaries),
                processed_conversation_ids,
                complete,
            )

    for index, summary in enumerate(summaries, start=1):
        current_conversation_key = conversation_key(summary, index)
        if current_conversation_key in processed_conversation_ids:
            continue

        try:
            if summary_only:
                rows = recordings_from_summary(summary)
            else:
                conversation_id = summary.get("conversationSpaceId")
                if not conversation_id:
                    rows = recordings_from_summary(summary)
                else:
                    report = request_json(
                        f"/call-events-report/v1/reports/{conversation_id}",
                        access_token,
                    )
                    rows = recordings_from_detail(report) or recordings_from_summary(summary)
        except (KeyboardInterrupt, Exception):
            checkpoint()
            raise

        for row in rows:
            by_id.setdefault(row["recording_id"], row)

        processed_conversation_ids.add(current_conversation_key)

        if len(processed_conversation_ids) % 25 == 0:
            checkpoint()
            print(
                f"Inspected {len(processed_conversation_ids)}/{len(summaries)} "
                f"conversations; found {len(by_id)} recordings."
            )

    checkpoint(complete=True)
    return list(by_id.values())


def safe_name(value: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("_")
    return name or "unknown"


def filename_timestamp(value: str, timezone: ZoneInfo) -> str:
    try:
        local_time = parse_utc(value).astimezone(timezone)
    except ValueError:
        return safe_name(value.replace(":", "").replace("+", ""))

    milliseconds = local_time.microsecond // 1000
    timezone_name = safe_name(local_time.tzname() or timezone_key(timezone))
    return f"{local_time:%Y-%m-%d_%H%M%S}.{milliseconds:03d}_{timezone_name}"


def filename_for(row: dict[str, Any], extension: str, timezone: ZoneInfo) -> str:
    started = row.get("recording_started") or row.get("call_created") or "unknown-time"
    timestamp = filename_timestamp(str(started), timezone)
    return f"{timestamp}_{safe_name(row['recording_id'])}{extension}"


def is_complete_media_file(path: Path) -> bool:
    return (
        path.is_file()
        and not path.name.endswith(".part")
        and path.suffix.lower() in MEDIA_EXTENSIONS
        and path.stat().st_size > 0
    )


def find_existing_recording_file(
    row: dict[str, Any],
    output_dir: Path,
    timezone: ZoneInfo,
) -> Path | None:
    recording_id = safe_name(row["recording_id"])

    for extension in MEDIA_EXTENSIONS:
        candidate = output_dir / filename_for(row, extension, timezone)
        if is_complete_media_file(candidate):
            return candidate

    matches = sorted(output_dir.glob(f"*_{recording_id}.*"))
    for candidate in matches:
        if is_complete_media_file(candidate):
            return candidate

    return None


def extract_content_token(token_payload: dict[str, Any]) -> str:
    token = token_payload.get("token")
    if isinstance(token, dict):
        token = token.get("token")
    if not token:
        status = token_payload.get("status")
        raise RuntimeError(f"Recording content token was not returned. Recording status: {status}")
    return str(token)


def extension_from_response(response: Any) -> str:
    content_disposition = response.headers.get("Content-Disposition", "")
    match = re.search(r'filename="?([^";]+)"?', content_disposition)
    if match:
        suffix = Path(match.group(1)).suffix
        if suffix:
            return suffix

    content_type = response.headers.get_content_type()
    extension = mimetypes.guess_extension(content_type)
    if extension:
        return ".mp3" if extension == ".mpga" else extension
    return ".bin"


def download_recording(
    access_token: str | AuthSession,
    row: dict[str, Any],
    output_dir: Path,
    timezone: ZoneInfo,
) -> Path | None:
    recording_id = row["recording_id"]
    for attempt in range(1, 4):
        token_payload = request_json(f"/recording/v1/recordings/{recording_id}/content", access_token)
        token = extract_content_token(token_payload)
        recording_id_path = urllib.parse.quote(recording_id, safe="")
        token_path = urllib.parse.quote(token, safe="")
        url = f"{API_BASE}/recording/v1/recordings/{recording_id_path}/content/{token_path}"

        request = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {access_token_value(access_token)}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                extension = extension_from_response(response)
                destination = output_dir / filename_for(row, extension, timezone)
                partial_destination = destination.with_name(f"{destination.name}.part")
                with partial_destination.open("wb") as handle:
                    while True:
                        block = response.read(1024 * 1024)
                        if not block:
                            break
                        handle.write(block)
                partial_destination.replace(destination)
                return destination
        except urllib.error.HTTPError as exc:
            message = exc.read().decode("utf-8", errors="replace")
            if exc.code == 401 and can_refresh_access_token(access_token) and attempt < 3:
                access_token.refresh(f"GoTo returned 401 while downloading recording {recording_id}")
                continue
            print(
                f"Skipping {recording_id}: download failed with {exc.code}: {message}",
                file=sys.stderr,
            )
            return None

    return None


def write_manifest(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=MANIFEST_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def read_manifest(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []

    with path.open("r", newline="", encoding="utf-8") as handle:
        return [dict(row) for row in csv.DictReader(handle) if row.get("recording_id")]


def manifest_matches_range(
    rows: list[dict[str, Any]],
    start: dt.datetime,
    end: dt.datetime,
) -> bool:
    checked = 0
    for row in rows:
        call_created = parse_optional_utc(row.get("call_created"))
        if not call_created:
            continue
        checked += 1
        if call_created < start or call_created >= end:
            return False
    return checked > 0


def should_resume_from_manifest(
    manifest_path: Path,
    rows: list[dict[str, Any]],
    args: argparse.Namespace,
    start: dt.datetime,
    end: dt.datetime,
) -> bool:
    if args.rebuild_list or args.dry_run or args.list_only or args.metadata_only:
        return False
    if not rows:
        return False
    if not manifest_matches_range(rows, start, end):
        print(f"Ignoring existing manifest because its rows do not match {iso_z(start)} to {iso_z(end)}.")
        print("Querying GoTo for a fresh recording list.")
        return False
    print(f"Resuming from existing recording list: {manifest_path}")
    print(f"Loaded {len(rows)} recording rows; skipping GoTo report list collection.")
    return True


def can_download_from_manifest(
    manifest_path: Path,
    rows: list[dict[str, Any]],
    start: dt.datetime,
    end: dt.datetime,
) -> bool:
    if not rows:
        print(f"No recording list found at {manifest_path}. Run with --list-only first.", file=sys.stderr)
        return False
    if not manifest_matches_range(rows, start, end):
        print(
            f"The recording list at {manifest_path} does not match {iso_z(start)} to "
            f"{iso_z(end)}. Run with --list-only --rebuild-list for this date range.",
            file=sys.stderr,
        )
        return False
    return True


def complete_recording_file(
    row: dict[str, Any],
    output_dir: Path,
    timezone: ZoneInfo,
) -> Path | None:
    file_value = row.get("file")
    if file_value:
        candidate = Path(file_value)
        if not candidate.is_absolute():
            candidate = output_dir / candidate
        if is_complete_media_file(candidate):
            return candidate

    return find_existing_recording_file(row, output_dir, timezone)


def manifest_file_value(destination: Path, output_dir: Path) -> str:
    try:
        return str(destination.relative_to(output_dir))
    except ValueError:
        return str(destination)


def download_recordings(
    access_token: str | AuthSession,
    recordings: list[dict[str, Any]],
    output_dir: Path,
    manifest_path: Path,
    timezone: ZoneInfo,
) -> int:
    skipped_completed = 0
    failed = 0

    try:
        for index, row in enumerate(recordings, start=1):
            recording_id = row["recording_id"]
            existing_file = complete_recording_file(row, output_dir, timezone)
            if existing_file:
                row["file"] = manifest_file_value(existing_file, output_dir)
                row["status"] = "already_downloaded"
                skipped_completed += 1
                continue

            try:
                destination = download_recording(access_token, row, output_dir, timezone)
                if destination:
                    row["file"] = manifest_file_value(destination, output_dir)
                    row["status"] = "downloaded"
                    row["error"] = ""
                    print(f"[{index}/{len(recordings)}] Downloaded {recording_id} -> {destination.name}")
                else:
                    failed += 1
                    row["status"] = "skipped"
                write_manifest(manifest_path, recordings)
            except RuntimeError as exc:
                failed += 1
                row["status"] = "skipped"
                row["error"] = str(exc)
                print(f"[{index}/{len(recordings)}] Skipping {recording_id}: {exc}", file=sys.stderr)
                write_manifest(manifest_path, recordings)
    except KeyboardInterrupt:
        write_manifest(manifest_path, recordings)
        print(f"\nStopped by user. Wrote manifest: {manifest_path}", file=sys.stderr)
        return 130

    if skipped_completed:
        print(f"Skipped {skipped_completed} already downloaded recordings.")
    if failed:
        print(f"Skipped {failed} recordings because they could not be downloaded.", file=sys.stderr)

    write_manifest(manifest_path, recordings)
    print(f"Wrote manifest: {manifest_path}")
    return 0 if failed == 0 else 1


def build_auth_session(args: argparse.Namespace) -> tuple[str | AuthSession | None, dict[str, Any] | None, int]:
    access_token: str | AuthSession | None = args.access_token
    token_payload: dict[str, Any] | None = None
    if access_token:
        return access_token, token_payload, 0

    if args.pat and args.client_id and args.client_secret:
        try:
            session = AuthSession(
                pat=args.pat,
                client_id=args.client_id,
                client_secret=args.client_secret,
            )
            token_payload = session.last_payload
            return session, token_payload, 0
        except RuntimeError as exc:
            message = str(exc)
            if "unauthorized_client" in message and "personal_access_token" in message:
                print(
                    "PAT exchange failed: the OAuth client in GOTO_CLIENT_ID is not "
                    "allowed to use the Personal Access Token grant type.\n\n"
                    "Fix it in GoTo Developer > Manage Clients > edit this client > "
                    "Grant types > enable Personal Access Token > Save. Also make sure "
                    "the PAT scopes match the scopes enabled on that OAuth client.",
                    file=sys.stderr,
                )
            else:
                print(message, file=sys.stderr)
            return None, None, 1

    print(
        "Missing credentials. Set GOTO_ACCESS_TOKEN, or set GOTO_PAT plus "
        "GOTO_CLIENT_ID and GOTO_CLIENT_SECRET.",
        file=sys.stderr,
    )
    return None, None, 2


def run_preflight(
    access_token: str | AuthSession,
    token_payload: dict[str, Any] | None,
    args: argparse.Namespace,
    start: dt.datetime,
    end: dt.datetime,
) -> int:
    if token_payload:
        print(f"Principal: {token_payload.get('principal', '<not returned>')}")
        print(f"Granted scopes: {token_payload.get('scope', '<not returned>')}")
    else:
        print(
            "Using provided OAuth access token; granted scopes are not available "
            "from the local exchange response."
        )

    try:
        visible_keys = list_visible_account_keys(access_token)
        print(f"Visible account keys from /users/v1/me: {', '.join(visible_keys) if visible_keys else '<none>'}")
    except RuntimeError as exc:
        print(f"Could not list account keys via /users/v1/me: {exc}")
        visible_keys = []

    account_key = args.account_key or (visible_keys[0] if visible_keys else "")
    if not account_key:
        print("No account key available. Set GOTO_ACCOUNT_KEY or add users.v1.read and rerun.")
        return 1

    try:
        iter_report_summaries(
            access_token,
            account_key,
            start,
            min(end, start + dt.timedelta(minutes=1)),
            1,
        )
        print(f"Call Events Report API is accessible for accountKey {account_key}.")
        return 0
    except RuntimeError as exc:
        print(explain_report_access_error(exc, account_key), file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    try:
        timezone = timezone_from_name(args.timezone)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2

    access_token, token_payload, auth_status = build_auth_session(args)
    if not access_token:
        return auth_status

    try:
        start = parse_utc(args.start)
        end = parse_utc(args.end)
    except ValueError as exc:
        print(f"Invalid --start or --end value: {exc}", file=sys.stderr)
        return 2

    if start >= end:
        print("--start must be earlier than --end.", file=sys.stderr)
        return 2

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = output_dir / "manifest.csv"
    list_state_path = output_dir / "recording_list_state.json"

    if args.download_only and args.rebuild_list:
        print("--download-only cannot be combined with --rebuild-list.", file=sys.stderr)
        return 2
    if args.rebuild_list:
        for path in [manifest_path, list_state_path]:
            if path.exists():
                path.unlink()

    if args.preflight:
        return run_preflight(access_token, token_payload, args, start, end)

    manifest_rows = read_manifest(manifest_path)
    if args.download_only:
        if not can_download_from_manifest(manifest_path, manifest_rows, start, end):
            return 1
        print(f"Downloading from existing recording list: {manifest_path}")
        print(f"Loaded {len(manifest_rows)} recording rows; skipping GoTo report list collection.")
        return download_recordings(access_token, manifest_rows, output_dir, manifest_path, timezone)

    if should_resume_from_manifest(manifest_path, manifest_rows, args, start, end):
        return download_recordings(access_token, manifest_rows, output_dir, manifest_path, timezone)

    account_key = args.account_key or discover_account_key(access_token)
    print(f"Using accountKey {account_key}")
    print(f"Report range {iso_z(start)} to {iso_z(end)}")

    try:
        summaries = iter_report_summaries(access_token, account_key, start, end, args.page_size)
    except RuntimeError as exc:
        print(explain_report_access_error(exc, account_key), file=sys.stderr)
        return 1
    print(f"Found {len(summaries)} completed conversations.")

    if args.metadata_only:
        calls_path, recordings_path = export_metadata(output_dir, summaries, timezone)
        print(f"Wrote call metadata: {calls_path}")
        print(f"Wrote recording metadata: {recordings_path}")
        return 0

    try:
        recordings = collect_recordings(
            access_token,
            summaries,
            args.summary_only,
            manifest_path=manifest_path,
            state_path=list_state_path,
            start=start,
            end=end,
            resume=not args.rebuild_list,
        )
    except KeyboardInterrupt:
        print(
            f"\nStopped by user while building the recording list. Progress was saved "
            f"to {manifest_path} and {list_state_path}.",
            file=sys.stderr,
        )
        return 130
    except RuntimeError as exc:
        print(
            f"Stopped while building the recording list: {exc}\n"
            f"Progress was saved to {manifest_path} and {list_state_path}. "
            "Run the same --list-only command again to continue.",
            file=sys.stderr,
        )
        return 1

    print(f"Found {len(recordings)} unique recording IDs.")
    write_manifest(manifest_path, recordings)
    print(f"Wrote recording list: {manifest_path}")

    if args.list_only:
        return 0

    if args.dry_run:
        for row in recordings:
            print(row["recording_id"])
        return 0

    return download_recordings(access_token, recordings, output_dir, manifest_path, timezone)


if __name__ == "__main__":
    raise SystemExit(main())
