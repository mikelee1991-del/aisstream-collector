#!/usr/bin/env python3
"""Collect live SoCal AIS for FishScraper vessels of interest.

aisstream has no historical backfill — it only streams live messages.
The websocket subscription is the SoCal bbox plus FiltersShipMMSI built
from deploy/accepted_names.json and the MMSI maps in scripts/config.py.
aisstream has no ship-name subscribe filter (MMSI list, max 200). Rows are
recorded only when the MMSI is on that allowlist or the normalized AIS name
is in accepted_names. Anything else is dropped and is not written.

Setup:
  1. Create a free API key at https://aisstream.io/ (GitHub login)
  2. export AISSTREAM_API_KEY=...
  3. python3 scripts/collect_aisstream.py --hours 5.75

Primary host is a single GitHub Actions session at a time
(.github/workflows/aisstream-collect.yml). Overlapping sockets get HTTP 429
from the free tier, so the workflow cancels the previous run on handoff.

Output is one parquet per UTC day per run under --out-dir
(ais_YYYY-MM-DD_<run-id>.parquet). The workflow uses
data/processed/ais_live/ and uploads live-<run-id>-ais_YYYY-MM-DD.parquet.
Rows are flushed every few minutes and on SIGTERM/SIGINT, not only after
a 200-message batch, so a cancelled handoff still has a shard on disk.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import time
import traceback
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from config import (  # noqa: E402
    AIS_BBOX,
    DATA_PROCESSED,
    DATA_RAW,
    MMSI_ALLOWLIST,
    MMSI_BLOCKLIST,
    MMSI_TO_REPORT_BOAT,
)

NAME_NORMALIZE_RE = re.compile(r"[^A-Z0-9]+")
# aisstream FiltersShipMMSI: up to 200 nine-character MMSI strings.
AISSTREAM_MAX_MMSI_FILTERS = 200
POSITION_MESSAGE_TYPES = [
    "PositionReport",
    "StandardClassBPositionReport",
    "ExtendedClassBPositionReport",
    "ShipStaticData",
]


def normalize_name(name: str) -> str:
    return NAME_NORMALIZE_RE.sub("", (name or "").upper())


def format_subscription_mmsi(mmsi: int) -> str | None:
    """Return a nine-character MMSI, or None if aisstream would reject it."""
    if isinstance(mmsi, bool) or not isinstance(mmsi, int):
        return None
    if mmsi < 100_000_000 or mmsi > 999_999_999:
        return None
    return str(mmsi)


def _coerce_mmsi(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


@dataclass(frozen=True)
class FleetFilter:
    """Vessels of interest from accepted names plus MMSI maps.

    Subscription is MMSI-only. Recording also keeps an accepted-name match
    so a message that arrives for a listed boat is not dropped.
    """

    accepted_names: dict[str, str]
    mmsi_to_report_boat: dict[int, str]
    mmsi_allowlist: set[int]

    def subscribe_mmsis(self) -> list[str]:
        raw = (set(self.mmsi_allowlist) | set(self.mmsi_to_report_boat)) - set(MMSI_BLOCKLIST)
        formatted: list[str] = []
        skipped: list[int] = []
        for mmsi in sorted(raw):
            text = format_subscription_mmsi(mmsi)
            if text is None:
                skipped.append(mmsi)
                continue
            formatted.append(text)
        if skipped:
            print(
                f"[warn] skipping {len(skipped)} MMSI(s) that are not 9 digits",
                flush=True,
            )
        if len(formatted) > AISSTREAM_MAX_MMSI_FILTERS:
            print(
                f"[warn] MMSI allowlist has {len(formatted)}; aisstream allows "
                f"{AISSTREAM_MAX_MMSI_FILTERS}. Subscribing to the first "
                f"{AISSTREAM_MAX_MMSI_FILTERS} sorted MMSIs.",
                flush=True,
            )
            formatted = formatted[:AISSTREAM_MAX_MMSI_FILTERS]
        return formatted

    def match(self, mmsi: int, norm: str) -> tuple[bool, str | None]:
        """Return (keep, report boat name). Name may be None for MMSI-only hits."""
        if mmsi in MMSI_BLOCKLIST:
            return False, None
        report = self.mmsi_to_report_boat.get(mmsi) or (
            self.accepted_names.get(norm) if norm else None
        )
        if report is None and mmsi not in self.mmsi_allowlist and norm not in self.accepted_names:
            return False, None
        return True, report or None

def _ws_connect():
    try:
        from websockets.sync.client import connect as ws_connect
    except ImportError as e:  # pragma: no cover
        raise SystemExit("Install dependency: pip install websockets") from e
    return ws_connect

WS_URL = "wss://stream.aisstream.io/v0/stream"
OUT_DIR = DATA_PROCESSED / "ais_daily"
DEFAULT_ACCEPTED = ROOT / "deploy" / "accepted_names.json"

# Free-tier aisstream rejects concurrent sockets with HTTP 429. Back off hard
# so overlapping/zombie sessions can clear instead of reconnect-storming.
RECONNECT_BASE_SEC = 5.0
RECONNECT_MAX_SEC = 60.0
RATE_LIMIT_BASE_SEC = 30.0
RATE_LIMIT_MAX_SEC = 900.0
# Bail early when the stream never delivers so a dead key does not burn the
# rest of the collect window.
EMPTY_ABORT_AFTER_SEC = 20 * 60

_stop = False
_signal_flush_error: BaseException | None = None
# Buffers for the in-flight session. The signal handler flushes these because
# a cancelled Actions job only lives about a second after SIGTERM (run
# 43321010401: always() upload started in 4ms and then orphan-killed python).
_session: dict = {}


def exception_location(exc: BaseException) -> str:
    """Return file:line for the innermost frame, with no exception text."""
    extracted = traceback.extract_tb(exc.__traceback__)
    if not extracted:
        return "unknown:0"
    frame = extracted[-1]
    return f"{Path(frame.filename).name}:{frame.lineno}"


def report_uncaught(exc: BaseException) -> None:
    """Public-log-safe failure line: class name and file:line only."""
    print(
        f"uncaught {type(exc).__name__} at {exception_location(exc)}",
        file=sys.stderr,
        flush=True,
    )


def install_safe_errors() -> None:
    """Keep tracebacks, exception messages, and row values out of public logs."""

    def _hook(exc_type, exc, tb) -> None:  # noqa: ANN001
        if exc_type is SystemExit or issubclass(exc_type, SystemExit):
            sys.__excepthook__(exc_type, exc, tb)
            return
        if exc is None:
            exc = exc_type()
        if getattr(exc, "__traceback__", None) is None and tb is not None:
            exc = exc.with_traceback(tb)
        report_uncaught(exc)
        sys.exit(1)

    sys.excepthook = _hook

_SHARD_NAME_RE = re.compile(
    r"^ais_(?P<day>\d{4}-\d{2}-\d{2})(?:_(?P<token>.+))?\.parquet$"
)


def sanitize_shard_id(shard_id: str | None) -> str:
    token = re.sub(r"[^A-Za-z0-9._-]", "_", str(shard_id or "").strip())
    return token or "local"


def default_shard_id() -> str:
    """One id per Actions run so two handoff runs never share a shard file."""
    run = os.environ.get("GITHUB_RUN_ID", "").strip()
    if run:
        attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "").strip()
        if attempt and attempt not in {"0", "1"}:
            return sanitize_shard_id(f"{run}-a{attempt}")
        return sanitize_shard_id(run)
    return sanitize_shard_id(f"local-{os.getpid()}")


def local_shard_path(out_dir: Path, day: str, shard_id: str) -> Path:
    return out_dir / f"ais_{day}_{sanitize_shard_id(shard_id)}.parquet"


def release_asset_name(local_name: str, run_id: str | None = None) -> str:
    """Map a local shard to live-<id>-ais_YYYY-MM-DD.parquet.

    FishScraper ingest keeps a day only when the asset name ends with
    ais_YYYY-MM-DD.parquet. The id is the shard token (the Actions run id),
    so two runs cannot clobber one release asset. Re-uploading the same
    run replaces that one asset with the rows accumulated so far.
    """
    match = _SHARD_NAME_RE.match(Path(local_name).name)
    if not match:
        raise ValueError(f"unrecognized shard name: {local_name}")
    token = match.group("token") or run_id or "local"
    return f"live-{sanitize_shard_id(token)}-ais_{match.group('day')}.parquet"


def due_for_flush(
    *,
    pending: int,
    kept: int,
    elapsed_since_flush: float,
    flush_every: int,
    flush_seconds: float,
    count_just_hit: bool,
) -> bool:
    """Flush partial rows before a 200-message batch or a clean exit.

    A cancelled run lost every position under the old 200-row rule
    (run 43321010401 kept 62). Time and a small count both count, and the
    first kept row is written immediately so a short-lived run still has a file.
    """
    if pending <= 0:
        return False
    if count_just_hit and kept == 1:
        return True
    if flush_seconds > 0 and elapsed_since_flush >= flush_seconds:
        return True
    if flush_every > 0 and count_just_hit and kept > 0 and kept % flush_every == 0:
        return True
    return False


def _handle_stop(signum, frame):  # noqa: ARG001
    global _stop, _signal_flush_error
    _stop = True
    print(f"received signal {signum}; flushing and exiting…", flush=True)
    try:
        _flush_session(force=True)
    except Exception as exc:
        _signal_flush_error = exc
        report_uncaught(exc)


def _flush_session(force: bool = False) -> int:
    buffers = _session.get("buffers")
    out_dir = _session.get("out_dir")
    shard_id = _session.get("shard_id")
    if buffers is None or out_dir is None or not shard_id:
        return 0
    if _session.get("in_flush"):
        return 0
    pending = sum(len(rows) for rows in buffers.values())
    if pending <= 0 or not force:
        return 0
    _session["in_flush"] = True
    try:
        written = flush_day_buffers(buffers, out_dir, shard_id)
    finally:
        _session["in_flush"] = False
        _session["last_flush"] = time.time()
    return written


def is_rate_limit_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "429" in text or "rate limit" in text or "too many" in text


def safe_error_summary(exc: BaseException | str | None) -> str:
    """Public log line for a provider or websocket failure.

    Exception text and provider payloads can contain request URLs, API
    keys, MMSIs, or coordinates. Logs keep the error class, plus a rate
    limit flag when that is what the retry loop needs.
    """
    if exc is None:
        return "error"
    if isinstance(exc, BaseException):
        label = type(exc).__name__
        rate_limited = is_rate_limit_error(exc)
    else:
        label = "provider_error"
        rate_limited = is_rate_limit_error(Exception(str(exc)))
    if rate_limited:
        return f"{label} (rate limit)"
    return label


def reconnect_delay(attempt: int, rate_limited: bool) -> float:
    """Exponential backoff; rate-limits start higher and cap at 15 minutes."""
    attempt = max(0, int(attempt))
    if rate_limited:
        return min(RATE_LIMIT_MAX_SEC, RATE_LIMIT_BASE_SEC * (2 ** min(attempt, 5)))
    return min(RECONNECT_MAX_SEC, RECONNECT_BASE_SEC * (2 ** min(attempt, 4)))


def classify_collect_status(messages: int, rate_limited: bool, note: str | None = None) -> tuple[str, str | None]:
    """Map session stats to a status string for aisstream_status.json."""
    if messages > 0:
        return "ok", note
    if rate_limited:
        return "rate_limited", note or (
            "aisstream returned HTTP 429 / no messages — usually overlapping "
            "collector sockets or a free-tier connection limit."
        )
    return "empty", note or (
        "No websocket messages received. Check API key, aisstream.io status, "
        "and that only one collector session is connected."
    )


def bbox_for_aisstream() -> list[list[list[float]]]:
    # aisstream bbox corners: [[lat, lon], [lat, lon]]
    return [[
        [AIS_BBOX["min_lat"], AIS_BBOX["min_lon"]],
        [AIS_BBOX["max_lat"], AIS_BBOX["max_lon"]],
    ]]


def _accepted_names_from_payload(payload: object) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise SystemExit("accepted names JSON must be an object")
    if "accepted_names" in payload:
        raw = payload.get("accepted_names") or {}
    else:
        raw = {
            key: value
            for key, value in payload.items()
            if isinstance(value, str) and key != "description"
        }
    if not isinstance(raw, dict):
        raise SystemExit("accepted_names must be an object")
    return {str(key): str(value) for key, value in raw.items()}


def _mmsi_maps_from_payload(payload: dict) -> tuple[set[int], dict[int, str]]:
    allow: set[int] = set()
    names: dict[int, str] = {}
    raw_allow = payload.get("mmsi_allowlist") or []
    if isinstance(raw_allow, list):
        for item in raw_allow:
            mmsi = _coerce_mmsi(item)
            if mmsi is not None:
                allow.add(mmsi)
    raw_names = payload.get("mmsi_to_report_boat") or {}
    if isinstance(raw_names, dict):
        for key, boat in raw_names.items():
            mmsi = _coerce_mmsi(key)
            if mmsi is None:
                continue
            names[mmsi] = str(boat)
            allow.add(mmsi)
    return allow, names


def load_fleet_filter(path: Path | None, trips_path: Path) -> FleetFilter:
    """Union config.py MMSI maps with deploy/accepted_names.json.

    JSON boat names overlay config.py when both name the same MMSI. MMSIs are
    unioned so a boat listed in only one file is still subscribed.
    """
    mmsi_allow = set(MMSI_ALLOWLIST)
    mmsi_names = dict(MMSI_TO_REPORT_BOAT)
    accepted: dict[str, str] = {}
    source = "scripts/config.py"
    if path is not None:
        if not path.exists():
            raise SystemExit(f"accepted names file not found: {path}")
        payload = json.loads(path.read_text())
        accepted = _accepted_names_from_payload(payload)
        if isinstance(payload, dict):
            extra_allow, extra_names = _mmsi_maps_from_payload(payload)
            mmsi_allow |= extra_allow
            mmsi_names.update(extra_names)
            mmsi_allow |= set(extra_names)
        source = f"{path} + scripts/config.py"
    else:
        try:
            from extract_ais import build_accepted_names  # noqa: WPS433
        except ImportError as exc:
            raise SystemExit(
                "Pass --accepted-names deploy/accepted_names.json "
                "(name-only fallback needs FishScraper extract_ais)."
            ) from exc
        accepted = build_accepted_names(trips_path)
        source = f"{trips_path} + scripts/config.py"
    mmsi_allow -= set(MMSI_BLOCKLIST)
    for blocked in MMSI_BLOCKLIST:
        mmsi_names.pop(blocked, None)
    fleet = FleetFilter(
        accepted_names=accepted,
        mmsi_to_report_boat=mmsi_names,
        mmsi_allowlist=mmsi_allow,
    )
    print(
        f"fleet filter from {source}: {len(accepted)} accepted names, "
        f"{len(fleet.subscribe_mmsis())} subscribe MMSIs",
        flush=True,
    )
    return fleet


def build_subscription(api_key: str, fleet: FleetFilter) -> dict:
    """SoCal bbox + MMSI allowlist. Never a bbox-only firehose subscription."""
    mmsis = fleet.subscribe_mmsis()
    if not mmsis:
        raise SystemExit(
            "Refusing to subscribe without FiltersShipMMSI. "
            "An empty MMSI list would stream every vessel in the SoCal bbox. "
            "Add MMSIs to deploy/accepted_names.json (mmsi_allowlist / "
            "mmsi_to_report_boat) and/or scripts/config.py."
        )
    return {
        "APIKey": api_key,
        "BoundingBoxes": bbox_for_aisstream(),
        "FiltersShipMMSI": mmsis,
        "FilterMessageTypes": list(POSITION_MESSAGE_TYPES),
    }


def parse_message(msg: dict, fleet: FleetFilter) -> dict | None:
    meta = msg.get("MetaData") or {}
    mmsi = meta.get("MMSI") or meta.get("Mmsi")
    if mmsi is None:
        return None
    try:
        mmsi = int(mmsi)
    except (TypeError, ValueError):
        return None

    body = msg.get("Message") or {}
    pos = (
        body.get("PositionReport")
        or body.get("StandardClassBPositionReport")
        or body.get("ExtendedClassBPositionReport")
        or {}
    )
    static = body.get("ShipStaticData") or {}

    lat = meta.get("latitude", meta.get("Latitude"))
    lon = meta.get("longitude", meta.get("Longitude"))
    if lat is None:
        lat = pos.get("Latitude", pos.get("latitude"))
    if lon is None:
        lon = pos.get("Longitude", pos.get("longitude"))
    if lat is None or lon is None:
        return None
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return None
    if not (AIS_BBOX["min_lat"] <= lat_f <= AIS_BBOX["max_lat"]):
        return None
    if not (AIS_BBOX["min_lon"] <= lon_f <= AIS_BBOX["max_lon"]):
        return None

    name = (
        meta.get("ShipName")
        or meta.get("shipName")
        or static.get("Name")
        or static.get("ShipName")
        or ""
    )
    name = str(name).strip()
    norm = normalize_name(name) if name else ""
    keep, report = fleet.match(mmsi, norm)
    if not keep:
        return None

    sog = pos.get("Sog", pos.get("SOG", meta.get("Sog")))
    cog = pos.get("Cog", pos.get("COG", meta.get("Cog")))
    heading = pos.get("TrueHeading", pos.get("Heading", meta.get("heading")))
    ts = meta.get("time_utc") or meta.get("time")
    try:
        ts_clean = str(ts).replace(" +0000 UTC", "").replace(" UTC", "").strip()
        dt = pd.to_datetime(ts_clean, utc=True)
    except Exception:
        dt = pd.Timestamp.now(tz="UTC")

    dim = static.get("Dimension") or {}
    return {
        "mmsi": mmsi,
        "base_date_time": dt.to_pydatetime(),
        "longitude": lon_f,
        "latitude": lat_f,
        "sog": float(sog) if sog is not None else None,
        "cog": float(cog) if cog is not None else None,
        "heading": float(heading) if heading is not None else None,
        "vessel_name": name or None,
        "call_sign": static.get("CallSign") or meta.get("callSign"),
        "vessel_type": static.get("Type") or meta.get("Type"),
        "status": pos.get("NavigationalStatus"),
        "length": dim.get("A"),
        "width": dim.get("B"),
        "draft": static.get("MaximumStaticDraught"),
        "transceiver": None,
        "vessel_name_norm": norm or None,
        "report_boat_name": report,
        "date": pd.Timestamp(dt).tz_convert("UTC").strftime("%Y-%m-%d"),
        "ais_source": "aisstream",
    }


def flush_day_buffers(buffers: dict[str, list[dict]], out_dir: Path, shard_id: str) -> int:
    """Append buffered rows onto this run's shard and clear the buffer.

    The file is replaced atomically so an uploader copying it mid-flush
    reads either the previous complete shard or the new one. The name
    includes shard_id, so a second run cannot overwrite this file.
    """
    written = 0
    out_dir.mkdir(parents=True, exist_ok=True)
    token = sanitize_shard_id(shard_id)
    for day, rows in list(buffers.items()):
        if not rows:
            continue
        path = local_shard_path(out_dir, day, token)
        new_df = pd.DataFrame(rows)
        if path.exists():
            old = pd.read_parquet(path)
            merged = pd.concat([old, new_df], ignore_index=True)
        else:
            merged = new_df
        merged["base_date_time"] = pd.to_datetime(merged["base_date_time"], utc=True)
        merged = merged.drop_duplicates(
            subset=["mmsi", "base_date_time", "latitude", "longitude"],
            keep="last",
        ).sort_values(["mmsi", "base_date_time"])
        tmp = path.with_name(f".{path.name}.partial")
        merged.to_parquet(tmp, index=False)
        os.replace(tmp, path)
        written += len(rows)
        buffers[day] = []
        print(f"flushed {len(rows)} rows -> {path} (total {len(merged)})", flush=True)
    return written


def file_is_complete_parquet(path: str | Path) -> bool:
    """True when the file has a parquet header and footer.

    A copy that was truncated mid-upload fails this check and must not be
    published. FishScraper ingest can then read every live-*.parquet asset.
    """
    file = Path(path)
    try:
        size = file.stat().st_size
    except OSError:
        return False
    if size < 8:
        return False
    with file.open("rb") as fh:
        head = fh.read(4)
        if head != b"PAR1":
            return False
        fh.seek(size - 4)
        tail = fh.read(4)
    return tail == b"PAR1"


def write_status(path: Path, **fields) -> dict:
    """Write docs/data/aisstream_status.json (no secrets, positions, or keys).

    The file is replaced atomically so a concurrent uploader copies either
    the previous complete JSON or the new one. The workflow uploads this
    file to the private live release; it is not committed.
    """
    host = os.environ.get("AISSTREAM_HOST")
    if not host:
        host = "github-actions" if os.environ.get("GITHUB_ACTIONS") else "local"
    payload = {
        "title": "aisstream.io live collector",
        "host": host,
        "status": fields.pop("status", "ok"),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "github_run_id": os.environ.get("GITHUB_RUN_ID") or None,
        "github_run_url": None,
    }
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    if repo and run_id:
        payload["github_run_url"] = f"{server}/{repo}/actions/runs/{run_id}"
    payload.update(fields)
    for banned in (
        "latitude",
        "longitude",
        "lat",
        "lon",
        "mmsi",
        "positions",
        "rows",
        "api_key",
        "APIKey",
        "token",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "AISSTREAM_API_KEY",
    ):
        payload.pop(banned, None)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n")
    os.replace(tmp, path)
    print(f"wrote status {path} status={payload['status']}", flush=True)
    return payload


def collect(
    api_key: str,
    hours: float,
    flush_every: int,
    fleet: FleetFilter,
    out_dir: Path,
    empty_abort_after_sec: float = EMPTY_ABORT_AFTER_SEC,
    flush_seconds: float = 120.0,
    shard_id: str | None = None,
    status_out: Path | None = None,
) -> dict:
    global _stop
    sub = build_subscription(api_key, fleet)
    n_mmsi = len(sub["FiltersShipMMSI"])
    buffers: dict[str, list[dict]] = defaultdict(list)
    shard = shard_id or default_shard_id()
    forever = hours <= 0
    started = time.time()
    deadline = None if forever else (started + hours * 3600)
    total = 0
    kept = 0
    reconnect_attempt = 0
    rate_limited_hits = 0
    saw_rate_limit = False
    last_heartbeat = time.time()
    abort_reason: str | None = None
    _session.clear()
    _session.update(
        buffers=buffers,
        out_dir=out_dir,
        shard_id=shard,
        in_flush=False,
        last_flush=started,
    )
    _stop = False
    global _signal_flush_error
    _signal_flush_error = None

    persist_error: list[BaseException] = []

    def persist(count_just_hit: bool = False, force: bool = False) -> None:
        pending = sum(len(rows) for rows in buffers.values())
        elapsed = time.time() - float(_session.get("last_flush") or started)
        if not force and not due_for_flush(
            pending=pending,
            kept=kept,
            elapsed_since_flush=elapsed,
            flush_every=flush_every,
            flush_seconds=flush_seconds,
            count_just_hit=count_just_hit,
        ):
            return
        try:
            written = _flush_session(force=True)
            if written and status_out is not None:
                partial_status, partial_note = classify_collect_status(total, saw_rate_limit, abort_reason)
                write_status(
                    status_out,
                    status=partial_status,
                    partial=True,
                    hours=hours,
                    messages=total,
                    kept=kept,
                    shard_id=shard,
                    out_dir=str(out_dir),
                    note=partial_note or "partial flush; run still in progress",
                    vessels_of_interest_only=True,
                    subscribe_filter="FiltersShipMMSI",
                    subscribe_mmsi_count=n_mmsi,
                    accepted_name_count=len(fleet.accepted_names),
                )
        except Exception as exc:
            persist_error.append(exc)
            raise

    print(
        "Connecting aisstream vessels-of-interest only "
        f"FiltersShipMMSI={n_mmsi} "
        f"{'forever' if forever else f'for {hours}h'}…",
        flush=True,
    )
    print(
        f"subscribe_mmsis={n_mmsi} shard={shard} "
        f"flush_every={flush_every} flush_seconds={flush_seconds}",
        flush=True,
    )

    # Short recv timeout so a time-based flush is not stuck behind a 30s read,
    # and so SIGTERM (which flushes in the handler, then lets recv retry) drops
    # the socket within a few seconds for the next run's handoff.
    recv_timeout = 5.0

    while not _stop and (forever or time.time() < deadline):
        if (
            total == 0
            and empty_abort_after_sec > 0
            and (time.time() - started) >= empty_abort_after_sec
        ):
            abort_reason = (
                f"No messages after {int(empty_abort_after_sec)}s "
                f"(rate_limited_hits={rate_limited_hits}); aborting empty session early"
            )
            print(f"[error] {abort_reason}", flush=True)
            break
        try:
            with _ws_connect()(WS_URL, open_timeout=30, close_timeout=5) as ws:
                ws.send(json.dumps(sub))
                print("subscribed", flush=True)
                while not _stop and (forever or time.time() < deadline):
                    try:
                        raw = ws.recv(timeout=recv_timeout)
                    except TimeoutError:
                        persist()
                        if time.time() - last_heartbeat >= 300:
                            print(
                                f"heartbeat messages={total} kept={kept} "
                                f"(waiting on stream)",
                                flush=True,
                            )
                            last_heartbeat = time.time()
                        if (
                            total == 0
                            and empty_abort_after_sec > 0
                            and (time.time() - started) >= empty_abort_after_sec
                        ):
                            abort_reason = (
                                f"Subscribed but received 0 messages after "
                                f"{int(empty_abort_after_sec)}s; aborting empty session early"
                            )
                            print(f"[error] {abort_reason}", flush=True)
                            break
                        continue
                    except InterruptedError:
                        persist(force=True)
                        if _stop:
                            break
                        continue
                    total += 1
                    reconnect_attempt = 0
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if msg.get("error") or msg.get("Error"):
                        err = msg.get("error") or msg.get("Error")
                        print(
                            f"aisstream error: {safe_error_summary(str(err))}",
                            flush=True,
                        )
                        if is_rate_limit_error(Exception(str(err))):
                            saw_rate_limit = True
                            rate_limited_hits += 1
                        time.sleep(reconnect_delay(reconnect_attempt, saw_rate_limit))
                        reconnect_attempt += 1
                        break
                    row = parse_message(msg, fleet)
                    if not row:
                        continue
                    buffers[row["date"]].append(row)
                    kept += 1
                    persist(count_just_hit=True)
                    count_boundary = flush_every > 0 and kept % flush_every == 0
                    if count_boundary or time.time() - last_heartbeat >= 300:
                        print(f"progress messages={total} kept={kept}", flush=True)
                        last_heartbeat = time.time()
                else:
                    # inner while exhausted without break
                    pass
                if abort_reason:
                    break
        except Exception as exc:
            if persist_error and persist_error[-1] is exc:
                raise
            rate_limited = is_rate_limit_error(exc)
            if rate_limited:
                saw_rate_limit = True
                rate_limited_hits += 1
            delay = reconnect_delay(reconnect_attempt, rate_limited)
            print(
                f"[warn] websocket error: {safe_error_summary(exc)}; "
                f"reconnecting in {delay:.0f}s"
                f"{' (rate limit)' if rate_limited else ''}",
                flush=True,
            )
            persist(force=True)
            reconnect_attempt += 1
            # Sleep in chunks so SIGTERM can land quickly during long 429 backoff.
            slept = 0.0
            while slept < delay and not _stop:
                chunk = min(5.0, delay - slept)
                time.sleep(chunk)
                slept += chunk

    persist(force=True)
    _session.clear()
    if _signal_flush_error is not None:
        raise _signal_flush_error
    print(
        f"done messages={total} kept={kept} subscribe_mmsis={n_mmsi} shard={shard}",
        flush=True,
    )
    days = []
    if out_dir.is_dir():
        for p in sorted(out_dir.glob("ais_*.parquet")):
            days.append(p.name)
    quiet_note = None
    if kept == 0 and total > 0 and abort_reason is None:
        quiet_note = (
            f"Subscribed to {n_mmsi} MMSIs but kept 0 positions "
            "(no fleet positions in this window)."
        )
    status, note = classify_collect_status(total, saw_rate_limit, abort_reason or quiet_note)
    return {
        "messages": total,
        "kept": kept,
        "days": days,
        "out_dir": str(out_dir),
        "status": status,
        "note": note,
        "rate_limited_hits": rate_limited_hits,
        "elapsed_sec": round(time.time() - started, 1),
        "subscribe_mmsi_count": n_mmsi,
        "accepted_name_count": len(fleet.accepted_names),
        "shard_id": shard,
    }


def diagnose(
    api_key: str,
    seconds_per_probe: float = 90.0,
) -> dict:
    """Looser probes: world + SoCal, with/without message-type filters, no MMSI filter.

    Used to separate "the MMSI subscribe list is quiet" from "aisstream is silent".
    Not used by the scheduled collector — that path always sends FiltersShipMMSI.
    """
    probes = [
        {
            "name": "world_unfiltered",
            "BoundingBoxes": [[[-90.0, -180.0], [90.0, 180.0]]],
            "FilterMessageTypes": None,
        },
        {
            "name": "world_position_only",
            "BoundingBoxes": [[[-90.0, -180.0], [90.0, 180.0]]],
            "FilterMessageTypes": ["PositionReport"],
        },
        {
            "name": "socal_unfiltered",
            "BoundingBoxes": bbox_for_aisstream(),
            "FilterMessageTypes": None,
        },
        {
            "name": "socal_filtered_types",
            "BoundingBoxes": bbox_for_aisstream(),
            "FilterMessageTypes": list(POSITION_MESSAGE_TYPES),
        },
    ]
    results = []
    any_rate_limit = False
    for probe in probes:
        if _stop:
            break
        sub: dict = {
            "APIKey": api_key,
            "BoundingBoxes": probe["BoundingBoxes"],
        }
        if probe["FilterMessageTypes"]:
            sub["FilterMessageTypes"] = probe["FilterMessageTypes"]
        started = time.time()
        deadline = started + seconds_per_probe
        total = 0
        by_type: dict[str, int] = defaultdict(int)
        rate_limited = False
        error_text = None
        print(
            f"diagnose probe={probe['name']} for {seconds_per_probe:.0f}s "
            f"filters={probe['FilterMessageTypes'] or 'ALL'}",
            flush=True,
        )
        try:
            with _ws_connect()(WS_URL, open_timeout=30, close_timeout=5) as ws:
                ws.send(json.dumps(sub))
                print(f"  subscribed {probe['name']}", flush=True)
                while not _stop and time.time() < deadline:
                    try:
                        raw = ws.recv(timeout=min(30.0, max(1.0, deadline - time.time())))
                    except TimeoutError:
                        continue
                    total += 1
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        by_type["<non_json>"] += 1
                        continue
                    if msg.get("error") or msg.get("Error"):
                        err = str(msg.get("error") or msg.get("Error"))
                        error_text = safe_error_summary(err)
                        if is_rate_limit_error(Exception(err)):
                            rate_limited = True
                            any_rate_limit = True
                        print(
                            f"  aisstream error: {safe_error_summary(err)}",
                            flush=True,
                        )
                        break
                    mtype = (
                        msg.get("MessageType")
                        or next(iter((msg.get("Message") or {}).keys()), None)
                        or "<unknown>"
                    )
                    by_type[str(mtype)] += 1
                    if total in (1, 10, 50, 100) or total % 200 == 0:
                        print(f"  progress {probe['name']} messages={total}", flush=True)
        except Exception as exc:
            error_text = safe_error_summary(exc)
            if is_rate_limit_error(exc):
                rate_limited = True
                any_rate_limit = True
            print(f"  [warn] {probe['name']}: {safe_error_summary(exc)}", flush=True)
        elapsed = round(time.time() - started, 1)
        row = {
            "name": probe["name"],
            "messages": total,
            "elapsed_sec": elapsed,
            "by_type": dict(sorted(by_type.items(), key=lambda kv: (-kv[1], kv[0]))),
            "rate_limited": rate_limited,
            "error": error_text,
        }
        results.append(row)
        print(
            f"  done {probe['name']} messages={total} elapsed={elapsed}s "
            f"types={row['by_type']}",
            flush=True,
        )

    total_messages = sum(r["messages"] for r in results)
    if total_messages > 0:
        status = "ok"
        note = "Looser probes received traffic — fleet/MMSI filters or bbox were the bottleneck."
    elif any_rate_limit:
        status = "rate_limited"
        note = "Diagnose hit HTTP 429 / rate limit with zero messages."
    else:
        status = "empty"
        note = (
            "Subscribed successfully but received 0 frames even with world bbox / no "
            "message-type filter. Likely aisstream service-side outage "
            "(see https://github.com/aisstream/aisstream/issues/15)."
        )
    return {
        "status": status,
        "note": note,
        "messages": total_messages,
        "kept": 0,
        "probes": results,
        "seconds_per_probe": seconds_per_probe,
        "rate_limited_hits": sum(1 for r in results if r["rate_limited"]),
        "elapsed_sec": round(sum(r["elapsed_sec"] for r in results), 1),
        "days": [],
        "out_dir": None,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--api-key", default=os.environ.get("AISSTREAM_API_KEY", ""))
    ap.add_argument(
        "--hours",
        type=float,
        default=0.0,
        help="How long to collect (0 = forever / daemon mode until signal)",
    )
    ap.add_argument(
        "--flush-every",
        type=int,
        default=20,
        help="Also flush after this many kept rows (0 disables the count trigger)",
    )
    ap.add_argument(
        "--flush-seconds",
        type=float,
        default=120.0,
        help="Flush pending rows at least this often, so a cancel still has a shard (0 disables)",
    )
    ap.add_argument(
        "--shard-id",
        default=None,
        help="Unique shard token (default: GITHUB_RUN_ID, else local-<pid>)",
    )
    ap.add_argument("--trips", type=Path, default=DATA_RAW / "fish_reports" / "by_year")
    ap.add_argument(
        "--accepted-names",
        type=Path,
        default=DEFAULT_ACCEPTED if DEFAULT_ACCEPTED.exists() else None,
        help=(
            "JSON with accepted_names, mmsi_allowlist, and mmsi_to_report_boat "
            "(default: deploy/accepted_names.json). Unioned with scripts/config.py."
        ),
    )
    ap.add_argument("--out-dir", type=Path, default=Path(os.environ.get("AISSTREAM_OUT_DIR", str(OUT_DIR))))
    ap.add_argument(
        "--status-out",
        type=Path,
        default=None,
        help="Write aisstream_status.json here (no secrets)",
    )
    ap.add_argument(
        "--status-only",
        action="store_true",
        help="Write --status-out and exit (used when the API key is missing)",
    )
    ap.add_argument(
        "--status",
        default="awaiting_api_key",
        help="Status string for --status-only",
    )
    ap.add_argument(
        "--fail-if-empty",
        action="store_true",
        help="Exit non-zero when the session received 0 websocket messages",
    )
    ap.add_argument(
        "--empty-abort-after",
        type=float,
        default=None,
        help=(
            "Abort after this many seconds with 0 messages (0 disables). "
            "Default: 1200s for timed sessions, disabled for --hours 0."
        ),
    )
    ap.add_argument(
        "--diagnose",
        action="store_true",
        help="Run short looser probes (world bbox, no fleet filter) instead of collecting",
    )
    ap.add_argument(
        "--diagnose-seconds",
        type=float,
        default=90.0,
        help="Seconds per diagnose probe (default 90)",
    )
    args = ap.parse_args()

    if args.status_only:
        if not args.status_out:
            raise SystemExit("--status-only requires --status-out")
        write_status(
            args.status_out,
            status=args.status,
            note=(
                "Add repo secret AISSTREAM_API_KEY "
                "(https://aisstream.io/ → sign in → API Keys), then re-run "
                "the aisstream-collect workflow."
            ),
        )
        return

    if not args.api_key:
        raise SystemExit(
            "Set AISSTREAM_API_KEY or pass --api-key.\n"
            "Free key: https://aisstream.io/ (sign in → API Keys)"
        )

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    if args.diagnose:
        stats = diagnose(args.api_key, seconds_per_probe=args.diagnose_seconds)
        if args.status_out:
            write_status(
                args.status_out,
                status=stats["status"],
                mode="diagnose",
                messages=stats["messages"],
                kept=stats["kept"],
                probes=stats["probes"],
                seconds_per_probe=stats["seconds_per_probe"],
                rate_limited_hits=stats["rate_limited_hits"],
                elapsed_sec=stats["elapsed_sec"],
                note=stats.get("note"),
            )
        if args.fail_if_empty and stats["messages"] <= 0:
            raise SystemExit(
                f"aisstream diagnose empty (status={stats['status']}). "
                f"{stats.get('note') or ''}".strip()
            )
        return

    fleet = load_fleet_filter(args.accepted_names, args.trips)
    if args.empty_abort_after is None:
        empty_abort = EMPTY_ABORT_AFTER_SEC if args.hours > 0 else 0.0
    else:
        empty_abort = float(args.empty_abort_after)
    stats = collect(
        args.api_key,
        args.hours,
        args.flush_every,
        fleet,
        args.out_dir,
        empty_abort_after_sec=empty_abort,
        flush_seconds=args.flush_seconds,
        shard_id=args.shard_id,
        status_out=args.status_out,
    )
    if args.status_out:
        write_status(
            args.status_out,
            status=stats["status"],
            hours=args.hours,
            messages=stats["messages"],
            kept=stats["kept"],
            days=stats["days"],
            out_dir=stats["out_dir"],
            rate_limited_hits=stats["rate_limited_hits"],
            elapsed_sec=stats["elapsed_sec"],
            note=stats.get("note"),
            vessels_of_interest_only=True,
            subscribe_filter="FiltersShipMMSI",
            subscribe_mmsi_count=stats["subscribe_mmsi_count"],
            accepted_name_count=stats["accepted_name_count"],
            shard_id=stats.get("shard_id"),
            partial=False,
        )
    if args.fail_if_empty and stats["messages"] <= 0:
        raise SystemExit(
            f"aisstream session empty (status={stats['status']}, "
            f"rate_limited_hits={stats['rate_limited_hits']}). "
            f"{stats.get('note') or ''}".strip()
        )


if __name__ == "__main__":
    install_safe_errors()
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        report_uncaught(exc)
        raise SystemExit(1) from None
