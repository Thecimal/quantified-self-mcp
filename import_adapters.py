"""
import_adapters.py
===================
Adapters that turn a health-data export from some external source into
the canonical per-day row shape init_db.py upserts: a "date" key
(YYYY-MM-DD) plus whichever metric columns that source provides, already
parsed to the right Python type and ready for logic.validate_metrics.

init_db.py's own CSV format is read directly in init_db.py (see
_read_csv there) since it long predates this module and its existing
tests parse raw string values from CSV specifically — this module is for
*additional* adapters, registered in ADAPTERS below. Add support for a new
export format by writing one function here with the
`Callable[[Path], AdaptedImport]` signature and adding it to ADAPTERS;
init_db.py's CLI reads this project's own csv format directly (see
_load_csv_rows there); for both that and an adapter's output, init_db.py
flattens the per-day `rows` into individual measurements rows (see
logic.measurement_rows_from_daily) and writes them through
logic.bulk_import_measurements, which also validates each metric against
aggregation_rules — init_db.py's CLI doesn't need to change to add a new
adapter.

Currently supported:

- "apple-health" — a deliberately partial reading of an Apple Health
  "export.xml" (Health app -> profile icon -> Export All Health Data).
  See APPLE_HEALTH_QUANTITY_IDENTIFIERS below for exactly which record
  types are mapped; anything else in the export (blood pressure, ECG,
  mindful minutes, dozens of others) is silently ignored. There's no
  HealthKit identifier for mood, so that column is never populated by
  this adapter — log it separately with log_daily_metric. This adapter emits the canonical ingestion
  contract (ingest.py): each mapped record becomes a validated observation
  (AdaptedImport.canonical_records), and the daily aggregates are computed from the ones the
  contract accepted.
- "health-connect" — reads Health Connect's public record JSON shape
  (a JSON array of records, or {"records": [...]}), each with a
  "recordType" key and that record type's own documented fields, as
  produced by export/interop tools built on the Health Connect API.
  This is NOT the same as Health Connect's own "Backup and restore"
  export, which is an undocumented raw SQLite snapshot and isn't
  parsed here. See adapt_health_connect for exactly which record types
  are mapped. This adapter emits the canonical ingestion contract (ingest.py):
  every record becomes validated observations (AdaptedImport.canonical_records),
  and the daily aggregates are computed from the ones the contract accepted.
- "whoop" — JSON saved from the WHOOP Developer API (v2): sleep, recovery and workout records,
  each validated through the canonical ingestion contract (ingest.py) and kept as its own observation
  with source "WHOOP". This is NOT the CSV that WHOOP's app exports, whose column headers are not
  documented and aren't parsed here. See adapt_whoop for exactly what is read.
- "oura" — JSON saved from the Oura Ring API (v2) or Oura export, routed through ingest.py with source
  "Oura". See adapt_oura for supported shapes.
- "google-fit" — Google Takeout Fit archive (.zip, directory, CSV, or JSON), routed through ingest.py
  with source "Google Fit". See adapt_google_fit for supported record types and deduplication.
- "fitbit" — Fitbit Google Takeout archive (.zip, directory, JSON, or CSV), routed through ingest.py
  with source "Fitbit". See adapt_fitbit for supported files and metrics.
- "garmin" — Garmin Connect GDPR/bulk export (.zip, DI_CONNECT directory, JSON, or Activities.csv),
  routed through ingest.py with source "Garmin" (or activity deviceName). See adapt_garmin.
- "health-auto-export" — Health Auto Export (iOS) JSON payload, routed through ingest.py with per-sample
  device provenance. See adapt_health_auto_export.
- "healthsave" — CSV or JSON file exported by the iOS HealthSave app, routed through ingest.py with
  per-row source provenance. See adapt_healthsave.
- "openhoop" — the day export (openhoop_days.json) of the OpenHoop app or CLI, routed through ingest.py with
  source "OpenHoop". See adapt_openhoop.

Canonical ingestion contract (ingest.py): every adapter in ADAPTERS emits validated observations
(AdaptedImport.canonical_records) via ingest.normalize_batch and aggregates only what the contract
accepted. init_db.py's own CSV reader also validates observations through ingest.normalize_batch.
"""

from __future__ import annotations

import contextlib
import csv
import dataclasses
import io
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any, NamedTuple

from ingest import MAX_TEXT_LENGTH, CanonicalRecord, normalize_batch
from metric_registry import METRIC_KEYS, METRICS, metric_bounds


class RowError(ValueError):
    """A single source record couldn't be parsed; the import continues
    without it. Shared with init_db.py's CSV reader so every adapter's
    row-level failures are caught and reported the same way, and so
    `except RowError` in one place catches failures from any adapter.
    """


class AdaptedImport(NamedTuple):
    rows: list[dict[str, Any]]  # each: {"date": "YYYY-MM-DD", <metric>: <typed value>, ...}
    present_columns: list[str]  # canonical metric column names that appeared anywhere in the source
    skipped: int  # source records this adapter itself couldn't parse (already printed to stderr)
    # Individual, unaggregated observations this adapter could recover
    # provenance for — each: {"timestamp", "metric", "value", "unit",
    # "source"}. Provenance-aware sources (Apple Health, and Health Connect for its summed metrics,
    # via each Record's `sourceName` attribute — e.g. "Ben's Apple
    # Watch") populate this; init_db.py loads it into the measurements
    # table alongside `rows` (see logic.measurement_rows_from_daily's
    # skip_metrics param, which excludes any metric already covered here
    # so the two don't double-count one metric's daily total), so "which
    # device said this" survives the import instead of being lost in the
    # day-level aggregate. Empty for adapters that can't identify a
    # per-record source (or, for the same reason, the CSV path, which
    # init_db.py handles separately from this NamedTuple entirely).
    raw_measurements: list[dict[str, Any]] = []
    # Record/recordType strings this adapter saw but doesn't map to any
    # column (e.g. Apple Health's BloodPressure, ECG, MindfulSession —
    # dozens of types this project doesn't track), each with how many
    # times it appeared. Powers `--report`'s "Unsupported" section; empty
    # for the csv path, which has no such concept.
    unsupported_types: dict[str, int] = {}
    # The observations validated by the canonical ingestion contract (ingest.py): metric, naive local
    # timestamp, canonical value and unit, plus source, timezone and source_record_id where the provider
    # supplies them. The measurements table has no column for source_record_id, timezone or quality, so they
    # are carried here, not stored.
    canonical_records: list[CanonicalRecord] = []


# HealthKit quantity-type identifier -> our column name, for the record
# types adapt_apple_health aggregates. Anything not listed here is ignored.
APPLE_HEALTH_QUANTITY_IDENTIFIERS: dict[str, str] = {
    "HKQuantityTypeIdentifierStepCount": "steps",
    "HKQuantityTypeIdentifierRestingHeartRate": "resting_heart_rate",
    "HKQuantityTypeIdentifierHeartRate": "heart_rate",
    "HKQuantityTypeIdentifierHeartRateVariabilitySDNN": "hrv_ms",
    "HKQuantityTypeIdentifierBodyMass": "weight_kg",
    "HKQuantityTypeIdentifierAppleExerciseTime": "workout_minutes",
    "HKQuantityTypeIdentifierDietaryWater": "water_ml",
}

# HKCategoryTypeIdentifierSleepAnalysis values counted as time actually
# asleep (as opposed to e.g. HKCategoryValueSleepAnalysisInBed, which
# covers time in bed but not necessarily asleep, or ...Awake).
_SLEEP_ASLEEP_VALUES = {
    "HKCategoryValueSleepAnalysisAsleep",
    "HKCategoryValueSleepAnalysisAsleepCore",
    "HKCategoryValueSleepAnalysisAsleepDeep",
    "HKCategoryValueSleepAnalysisAsleepREM",
    "HKCategoryValueSleepAnalysisAsleepUnspecified",
}

# Apple Health's own datetime format, e.g. "2026-01-15 08:30:00 -0500".
_APPLE_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S %z"

_LB_UNITS = {"lb", "lbs", "pound", "pounds"}
_LITER_UNITS = {"l", "liter", "liters", "litre", "litres"}
# Units taken as already canonical. An empty unit is accepted as canonical
# (legacy behaviour); any other unit is rejected rather than silently read as
# kg/ml, which is how stones or fluid ounces would otherwise corrupt a sum.
_KG_UNITS = {"", "kg", "kilogram", "kilograms"}
_ML_UNITS = {"", "ml", "milliliter", "milliliters", "millilitre", "millilitres"}
_LB_TO_KG = 0.45359237

_BOUNDS = metric_bounds()


def _finite_float(raw: Any, what: str) -> float:
    """float(raw), but NaN/inf and non-numbers raise RowError so the record is
    skipped and reported instead of crashing the import (int(round(nan)) and
    int(inf) raise) or reaching an aggregate."""
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RowError(f"{what} has non-numeric value {raw!r}") from exc
    if not math.isfinite(value):
        raise RowError(f"{what} has non-finite value {raw!r}")
    return value


def _weight_to_kg(value: float, unit: str, what: str) -> float:
    if unit in _LB_UNITS:
        return value * _LB_TO_KG
    if unit in _KG_UNITS:
        return value
    raise RowError(f"{what} has unsupported weight unit {unit!r} (expected kg or lb)")


def _check_observation_bounds(metric: str, value: float, what: str) -> None:
    """One observation must already sit inside the metric's daily bounds: a
    single reading beyond them is invalid whatever it is later aggregated into."""
    if metric not in _BOUNDS:
        return
    low, high, label = _BOUNDS[metric]
    if not (low <= value <= high):
        raise RowError(f"{what}: {label} must be between {low} and {high}, got {value}")


def _format_utc_offset(offset: timedelta | None) -> str | None:
    """Format a UTC offset in the form ingest.py accepts ("UTC", "-05:00"), or None when
    absent or outside the contract (not a whole number of minutes, or beyond +/-14:00)."""
    if offset is None:
        return None
    seconds = int(offset.total_seconds())
    if seconds % 60 or abs(seconds) > 14 * 3600:
        return None
    if seconds == 0:
        return "UTC"
    hours, minutes = divmod(abs(seconds) // 60, 60)
    return f"{'+' if seconds > 0 else '-'}{hours:02d}:{minutes:02d}"


def _hrv(algorithm: str, field: str) -> dict[str, str]:
    """The hrv_algorithm/source_field pair for one HRV observation. `algorithm` is what the provider *field*
    itself states ("sdnn", "rmssd"), or "unknown" when the field does not say: never inferred from the
    device, app or importer, since one provider can export more than one HRV statistic."""
    return {"hrv_algorithm": algorithm, "source_field": field}


# Text an export writes to say it does not know the device. Stored as NULL, like an absent field.
_NO_DEVICE_MODEL = frozenset({"", "unknown", "null", "none", "n/a"})


def _device_model(value: Any) -> str | None:
    """A device model exactly as the export states it (trimmed), or None when the field is absent, not text,
    a placeholder, or too long for the contract. An unusable model never rejects the observation."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.lower() in _NO_DEVICE_MODEL or len(value) > MAX_TEXT_LENGTH:
        return None
    return value


def _same_device_model(models: set[str | None]) -> str | None:
    """The model of an aggregate built from several records: theirs when every one states the same model, else
    None. An aggregate spanning two models, or a known and an unknown one, is not attributed to either."""
    return next(iter(models)) if len(models) == 1 else None


# One "key:value" entry of HealthKit's device description, e.g.
# "<<HKDevice: 0x28>, name:Apple Watch, manufacturer:Apple Inc., model:Watch, hardware:Watch6,2, software:10.1>".
# A value may itself hold a comma ("Watch6,2"), so it ends only at the next ", key:" or the closing ">".
_HKDEVICE_ENTRY = re.compile(r"(?:^|, )(model|hardware):(.*?)(?=, [A-Za-z][A-Za-z ]*:|>|$)")
# Values of HealthKit's `model` entry that name a product family, not a model.
_APPLE_DEVICE_FAMILIES = frozenset({"watch", "iphone", "ipad", "ipod touch"})


def _apple_device_model(description: str | None) -> str | None:
    """The device model in a Record's `device` attribute: the hardware identifier ("Watch6,2"), else a `model`
    entry that names more than a product family. The `name` entry is user-chosen and is never read."""
    if not description:
        return None
    entries = {key: value for key, value in _HKDEVICE_ENTRY.findall(description)}
    hardware = _device_model(entries.get("hardware"))
    if hardware is not None:
        return hardware
    model = _device_model(entries.get("model"))
    return None if model is None or model.lower() in _APPLE_DEVICE_FAMILIES else model


def _canonical_to_raw(record: CanonicalRecord) -> dict[str, Any]:
    """Convert an accepted CanonicalRecord into the raw_measurements dict shape. An HRV record also carries its
    hrv_algorithm and source_field, so they reach the measurements table."""
    raw = {
        "timestamp": record.timestamp,
        "metric": record.metric,
        "value": record.value,
        "unit": record.unit,
        "source": record.source,
    }
    if record.hrv_algorithm is not None:
        raw["hrv_algorithm"] = record.hrv_algorithm
        raw["source_field"] = record.source_field
    if record.device_model is not None:
        raw["device_model"] = record.device_model
    return raw


def _validate_record_observations(
    raws: Sequence[dict[str, Any]],
    record_indices: Sequence[int],
    on_reject: Callable[[int, str], None],
) -> tuple[list[tuple[int, CanonicalRecord]], int]:
    """Validate candidate observations via ingest.normalize_batch, rejecting records atomically.

    If any observation belonging to a given record_index is rejected, none of that record's
    observations are kept and on_reject(record_index, reason) is called once for that record.
    """
    if not raws:
        return [], 0
    batch = normalize_batch(raws)
    rejected_pos = dict(batch.rejected)
    bad_records: dict[int, str] = {}
    for pos, reason in batch.rejected:
        rec_idx = record_indices[pos]
        if rec_idx not in bad_records:
            bad_records[rec_idx] = reason
            on_reject(rec_idx, reason)
    accepted: list[tuple[int, CanonicalRecord]] = []
    rec_iter = iter(batch.records)
    for pos in range(len(raws)):
        if pos in rejected_pos:
            continue
        canonical = next(rec_iter)
        if record_indices[pos] not in bad_records:
            accepted.append((pos, canonical))
    return accepted, len(bad_records)


def _parse_apple_datetime(raw: str) -> datetime:
    try:
        return datetime.strptime(raw.strip(), _APPLE_DATETIME_FORMAT)
    except ValueError as exc:
        raise RowError(f"unparseable Apple Health datetime {raw!r}") from exc


# The metadata entry in which a third-party app stores its own id for a sample it wrote to HealthKit. Apple's own
# records (watch steps, heart rate, ...) carry no id in export.xml, so for those nothing is derived or invented.
_APPLE_RECORD_ID_KEY = "HKExternalUUID"

# Observations are validated and folded into the daily aggregates in batches of this many records, so a
# multi-hundred-MB export is not held twice over in memory while it is being parsed.
_APPLE_BATCH_SIZE = 20_000


def _apple_timezone(when: datetime) -> str | None:
    """The original UTC offset an Apple Health timestamp was written in, in the form ingest.py accepts ("UTC",
    "-05:00"), or None when the contract cannot hold it (not a whole number of minutes, or beyond +/-14:00): it
    is left out, never rounded to a different offset."""
    return _format_utc_offset(when.utcoffset())


def _apple_record_identity(
    elem: ET.Element, rtype: str, source_name: str | None
) -> tuple[tuple[str, str | None, str] | None, str | None, tuple[Any, ...]]:
    """(id key, source_record_id, content) of one Record element.

    The id comes only from the record's own HKExternalUUID metadata entry, and only when it is unambiguous (one
    non-blank value): nothing is derived from values or timestamps. The key scopes the id to the record type and
    sourceName, since an app's ids are only meaningful among its own records. `content` is everything the record
    says, so the same record exported twice can be told from one whose content changed under the same id."""
    entries = elem.findall("MetadataEntry")
    values = {(m.get("value") or "").strip() for m in entries if m.get("key") == _APPLE_RECORD_ID_KEY}
    values.discard("")
    content = (
        tuple(sorted(elem.attrib.items())),
        tuple(sorted((m.get("key") or "", m.get("value") or "") for m in entries)),
    )
    if len(values) != 1:
        return None, None, content
    record_id = next(iter(values))
    source = (source_name or "").strip() or None
    source_record_id: str | None = f"{source}/{rtype}:{record_id}" if source else f"{rtype}:{record_id}"
    if source_record_id is not None and len(source_record_id) > MAX_TEXT_LENGTH:
        source_record_id = None
    return (rtype, source, record_id), source_record_id, content


class _AppleObservation(NamedTuple):
    raw: dict[str, Any]  # CanonicalRecord-shaped; nothing reaches an aggregate or the database without ingest's verdict
    what: str  # how a rejection is reported on stderr, e.g. "HKQuantityTypeIdentifierStepCount record"
    day: str  # the local calendar day the observation is attributed to
    when: datetime  # the instant as parsed (a day's weight is its latest reading)
    stored_unit: str | None  # the unit the stored raw row carries (quantity records; unused for sleep)
    seconds: float | None = None  # sleep only: the exact interval length, so a day is still summed in seconds
    id_key: tuple[str, str | None, str] | None = None  # (type, sourceName, HKExternalUUID) when the record has one


def _find_apple_health_zip_member(names: list[str]) -> str | None:
    """Return the export.xml member inside an Apple Health export.zip, if present."""
    candidates = [
        n
        for n in names
        if not n.startswith("__MACOSX/") and (n.lower() == "export.xml" or n.lower().endswith("/export.xml"))
    ]
    for preferred in ("apple_health_export/export.xml", "export.xml"):
        for name in candidates:
            if name.lower() == preferred:
                return name
    return sorted(candidates)[0] if candidates else None


# Zip archives are read by streaming (Apple Health) or by loading a whole member into memory (every other adapter).
# A zip bomb is a few hundred KB that inflates to gigabytes, so a member is refused when it is implausibly large or
# implausibly compressible. ZipExtFile stops reading at the size declared in the archive's directory, so the declared
# size is also the most a read can return. Module constants so tests can lower them.
MAX_ARCHIVE_MEMBER_BYTES = 512 * 1024 * 1024  # most one member read fully into memory (JSON/CSV) may inflate to
MAX_ARCHIVE_RATIO = 300  # inflated:compressed ratio above which a member over MIN_RATIO_CHECK_BYTES is refused
MIN_RATIO_CHECK_BYTES = 64 * 1024 * 1024  # real exports compress ~10:1; below this size the ratio is not checked


def _check_zip_member(info: zipfile.ZipInfo, *, whole_member: bool) -> None:
    """Refuse a zip member that looks like a decompression bomb, before any of it is inflated."""
    label = Path(info.filename).name[:80]
    if whole_member and info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
        sys.exit(
            f"Error: archive member {label!r} would inflate to {info.file_size:,} bytes, over the "
            f"{MAX_ARCHIVE_MEMBER_BYTES:,}-byte limit; refusing to read it."
        )
    if info.file_size > MIN_RATIO_CHECK_BYTES and info.file_size > MAX_ARCHIVE_RATIO * max(info.compress_size, 1):
        sys.exit(
            f"Error: archive member {label!r} inflates {info.file_size // max(info.compress_size, 1):,}x "
            "(a real export compresses about 10x); refusing to read it as a possible decompression bomb."
        )


def _read_zip_member(zf: zipfile.ZipFile, name: str) -> bytes:
    """The decompressed bytes of one archive member, bounded by _check_zip_member and MAX_ARCHIVE_MEMBER_BYTES."""
    info = zf.getinfo(name)
    _check_zip_member(info, whole_member=True)
    with zf.open(info) as fh:
        data = fh.read(MAX_ARCHIVE_MEMBER_BYTES + 1)
    if len(data) > MAX_ARCHIVE_MEMBER_BYTES:
        sys.exit(f"Error: archive member {Path(name).name[:80]!r} is over the {MAX_ARCHIVE_MEMBER_BYTES:,}-byte limit.")
    return data


@contextlib.contextmanager
def _open_apple_health_xml(path: Path) -> Iterator[IO[bytes]]:
    """Open an Apple Health export.xml directly or stream it from export.zip."""
    if path.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(path) as zf:
                member = _find_apple_health_zip_member(zf.namelist())
                if member is None:
                    sys.exit(f"Error: {path} is a zip archive with no export.xml inside.")
                _check_zip_member(zf.getinfo(member), whole_member=False)
                with zf.open(member) as fh:
                    yield fh
        except zipfile.BadZipFile as exc:
            sys.exit(f"Error: couldn't read {path} as Apple Health zip: {exc}")
        return
    with path.open("rb") as fh:
        yield fh


def adapt_apple_health(path: Path) -> AdaptedImport:
    """Stream-parse an Apple Health export.xml (or export.zip containing it —
    potentially hundreds of MB, hence iterparse rather than loading a full
    tree) and aggregate the mapped record types per calendar day:

    - steps, workout_minutes, water_ml: summed per day (workout_minutes
      sums HKQuantityTypeIdentifierAppleExerciseTime rather than Workout
      elements, since the latter's many activity types would each need
      their own separate mapping decision this adapter doesn't make)
    - resting_heart_rate, heart_rate: each averaged per day, rounded to
      the nearest bpm (heart_rate averages every non-resting reading in
      the day, typically many per hour from a watch)
    - hrv_ms: averaged per day (Apple records SDNN in ms already, so no
      unit conversion is needed)
    - weight_kg: the day's latest reading by startDate (converted from lb
      if that record's unit attribute says so)
    - sleep_hours: summed duration (endDate - startDate) of "asleep"
      HKCategoryTypeIdentifierSleepAnalysis intervals, attributed to the
      calendar day the interval started on — a night that crosses
      midnight is counted entirely on the day it started, not split.
      Each source's intervals make that source's own day total (one
      observation per source and day, stamped with the records' own
      sourceName, at the noon day-level placeholder): two sources that
      recorded the same night overlap, so they are never added together

    Every mapped record is first turned into one canonical observation (a mapped quantity record, or one asleep
    sleep interval) and validated by ingest.normalize_batch, the ingestion contract: a metric, a naive local
    timestamp, a finite value inside the metric's bounds, the canonical unit. Weight (lb) and water (L) are converted
    to the canonical unit here, before validation; any other unit that is not the metric's canonical one is rejected,
    not guessed at. An observation the contract rejects is reported on stderr and counted in `skipped`, and it never
    reaches an aggregate; the rest of the import carries on. The aggregates above, the stored raw observations and
    the sleep day totals are made of the accepted observations only, which are also returned as `canonical_records`:
    each with its source (sourceName, None when absent: nothing is invented), the offset the record's own timestamp
    was written in (the contract can only hold whole-minute offsets up to +/-14:00; any other is left out) and, only
    when the record carries an HKExternalUUID metadata entry, a source_record_id built from it (Apple's own records
    have none in export.xml, so they get None).

    Days are the user's local calendar days, taken from the record's own offset as always: the timestamp the
    contract sees is that local wall-clock time, with the offset in `timezone`.

    A record with a source_record_id that appears more than once is counted once if the copies are identical (the
    same record exported twice); if the content differs under one id (a record edited between exports) both are
    kept, with a warning on stderr, since which version is right cannot be told from the file, and their canonical
    records carry no source_record_id, as it no longer names one record. Records without an HKExternalUUID are never
    deduplicated: equal values at equal times are not enough to say two records are one.
    """
    step_sum: dict[str, float] = defaultdict(float)
    exercise_sum: dict[str, float] = defaultdict(float)
    water_sum: dict[str, float] = defaultdict(float)
    resting_hr_readings: dict[str, list[float]] = defaultdict(list)
    heart_rate_readings: dict[str, list[float]] = defaultdict(list)
    hrv_readings: dict[str, list[float]] = defaultdict(list)
    weight_latest: dict[str, tuple[datetime, float]] = {}
    sleep_seconds_by_source: dict[tuple[str, str | None], float] = defaultdict(float)
    sleep_positions: dict[tuple[str, str | None], list[int]] = defaultdict(list)  # (day, source) -> canonical indexes
    canonical_records: list[CanonicalRecord] = []
    sleep_models: dict[tuple[str, str | None], set[str | None]] = defaultdict(set)  # (day, source) -> models
    id_positions: dict[tuple[str, str | None, str], list[int]] = defaultdict(list)
    seen_ids: dict[tuple[str, str | None, str], tuple[Any, ...]] = {}  # id key -> the record's content, as first seen
    conflicting_ids: set[tuple[str, str | None, str]] = set()
    raw_measurements: list[dict[str, Any]] = []
    unsupported_types: defaultdict[str, int] = defaultdict(int)
    pending: list[_AppleObservation] = []
    skipped = 0

    def flush() -> None:
        """Validate the pending observations through the ingestion contract and fold only the accepted ones
        into the aggregates, the stored raw observations and the canonical records."""
        nonlocal skipped
        if not pending:
            return
        batch = normalize_batch(obs.raw for obs in pending)
        rejected = dict(batch.rejected)
        for position, reason in batch.rejected:
            print(f"Skipping a record in {path}: {pending[position].what}: {reason}", file=sys.stderr)
        skipped += len(rejected)
        accepted = [obs for position, obs in enumerate(pending) if position not in rejected]
        for obs, canonical in zip(accepted, batch.records, strict=True):
            index = len(canonical_records)
            canonical_records.append(canonical)
            if obs.id_key is not None:
                id_positions[obs.id_key].append(index)
            day, value, metric = obs.day, canonical.value, canonical.metric
            if metric == "sleep_hours":
                assert obs.seconds is not None
                sleep_seconds_by_source[(day, canonical.source)] += obs.seconds
                sleep_positions[(day, canonical.source)].append(index)
                sleep_models[(day, canonical.source)].add(canonical.device_model)
                continue
            if metric == "steps":
                step_sum[day] += value
            elif metric == "resting_heart_rate":
                resting_hr_readings[day].append(value)
            elif metric == "heart_rate":
                heart_rate_readings[day].append(value)
            elif metric == "hrv_ms":
                hrv_readings[day].append(value)
            elif metric == "weight_kg":
                prior = weight_latest.get(day)
                if prior is None or obs.when > prior[0]:
                    weight_latest[day] = (obs.when, value)
            elif metric == "workout_minutes":
                exercise_sum[day] += value
            elif metric == "water_ml":
                water_sum[day] += value
            # Recorded in the metric's canonical unit (kg / ml), exactly as aggregated above: daily_metrics is
            # projected from these rows, so a raw lb or L value stored under weight_kg / water_ml would be
            # summed or reported as if it were already kg / ml.
            #
            # The timestamp is naive local wall-clock time (the contract's form), deliberately not UTC-shifted:
            # `when` carries Apple's own UTC offset (from the "%z" in _APPLE_DATETIME_FORMAT), but every other
            # timestamp this project writes to `measurements` -- CSV rows and the noon-placeholder rows
            # measurement_rows_from_daily produces -- is naive local time, and db/aggregation.py buckets a day
            # with plain SQLite `date(timestamp)`. SQLite's date() normalizes an offset-aware string to UTC
            # before taking the date part (date('2026-01-15T23:30:00-08:00') == '2026-01-16'), so keeping the
            # offset here would bucket any evening/night record under the *next* UTC day, disagreeing with `day`
            # above and with what the user's device shows. The offset itself survives in `canonical.timezone`.
            stored: dict[str, Any] = {
                "timestamp": canonical.timestamp,
                "metric": metric,
                "value": value,
                "unit": obs.stored_unit,
                "source": canonical.source,
            }
            if canonical.hrv_algorithm is not None:
                stored["hrv_algorithm"] = canonical.hrv_algorithm
                stored["source_field"] = canonical.source_field
            if canonical.device_model is not None:
                stored["device_model"] = canonical.device_model
            raw_measurements.append(stored)
        pending.clear()

    with _open_apple_health_xml(path) as xml_stream:
        for _, elem in ET.iterparse(xml_stream, events=("end",)):
            if elem.tag != "Record":
                continue
            try:
                rtype = elem.get("type")
                if rtype in APPLE_HEALTH_QUANTITY_IDENTIFIERS:
                    start_raw = elem.get("startDate")
                    value_raw = elem.get("value")
                    if start_raw is None or value_raw is None:
                        raise RowError(f"{rtype} record missing startDate or value")
                    when = _parse_apple_datetime(start_raw)
                    day = when.date().isoformat()
                    what = f"{rtype} record"
                    value = _finite_float(value_raw, what)
                    unit = (elem.get("unit") or "").strip().lower()
                    col = APPLE_HEALTH_QUANTITY_IDENTIFIERS[rtype]
                    source_name = elem.get("sourceName")
                    # Convert to the metric's canonical unit here (the adapter's job; the contract rejects a unit
                    # that needs a conversion). Any other unit is handed to the contract as the record states it.
                    stored_unit = elem.get("unit")
                    if col == "weight_kg":
                        if unit in _LB_UNITS:
                            stored_unit = "kg"
                        value = _weight_to_kg(value, unit, what)
                    elif col == "water_ml":
                        if unit in _LITER_UNITS:
                            value *= 1000
                            stored_unit = "ml"
                        elif unit not in _ML_UNITS:
                            raise RowError(f"{what} has unsupported volume unit {unit!r} (expected mL or L)")
                    id_key, source_record_id, content = _apple_record_identity(elem, rtype, source_name)
                    if id_key is not None:
                        if id_key not in seen_ids:
                            seen_ids[id_key] = content
                        elif seen_ids[id_key] == content:
                            continue  # the same record exported twice
                        else:
                            conflicting_ids.add(id_key)
                            print(
                                f"Warning: {path} has {rtype} id {id_key[2]!r} more than once with different "
                                "content; keeping both.",
                                file=sys.stderr,
                            )
                    raw: dict[str, Any] = {
                        "metric": col,
                        "timestamp": when.replace(tzinfo=None).isoformat(),
                        "value": value,
                        "unit": stored_unit,
                        "source": source_name,
                        "source_record_id": source_record_id,
                        "timezone": _apple_timezone(when),
                        "device_model": _apple_device_model(elem.get("device")),
                    }
                    if col == "hrv_ms":
                        # HealthKit names the statistic in the record type itself.
                        raw.update(_hrv("sdnn", rtype))
                    pending.append(
                        _AppleObservation(
                            raw=raw,
                            what=what,
                            day=day,
                            when=when,
                            stored_unit=stored_unit,
                            id_key=id_key,
                        )
                    )
                elif rtype == "HKCategoryTypeIdentifierSleepAnalysis" and elem.get("value") in _SLEEP_ASLEEP_VALUES:
                    start_raw, end_raw = elem.get("startDate"), elem.get("endDate")
                    if start_raw is None or end_raw is None:
                        raise RowError("sleep record missing startDate or endDate")
                    start_dt = _parse_apple_datetime(start_raw)
                    end_dt = _parse_apple_datetime(end_raw)
                    if end_dt < start_dt:
                        raise RowError("sleep record ends before it starts")
                    asleep = (end_dt - start_dt).total_seconds()
                    source_name = elem.get("sourceName")
                    id_key, source_record_id, content = _apple_record_identity(elem, rtype, source_name)
                    if id_key is not None:
                        if id_key not in seen_ids:
                            seen_ids[id_key] = content
                        elif seen_ids[id_key] == content:
                            continue  # the same record exported twice
                        else:
                            conflicting_ids.add(id_key)
                            print(
                                f"Warning: {path} has {rtype} id {id_key[2]!r} more than once with different "
                                "content; keeping both.",
                                file=sys.stderr,
                            )
                    pending.append(
                        _AppleObservation(
                            raw={
                                "metric": "sleep_hours",
                                "timestamp": start_dt.replace(tzinfo=None).isoformat(),
                                "value": asleep / 3600,
                                "unit": "h",
                                "source": source_name,
                                "source_record_id": source_record_id,
                                "timezone": _apple_timezone(start_dt),
                                "device_model": _apple_device_model(elem.get("device")),
                            },
                            what=f"sleep record for {source_name or 'unknown source'} on {start_dt.date().isoformat()}",
                            day=start_dt.date().isoformat(),
                            when=start_dt,
                            stored_unit=None,
                            seconds=asleep,
                            id_key=id_key,
                        )
                    )
                elif rtype and rtype != "HKCategoryTypeIdentifierSleepAnalysis":
                    # A record type (or a Sleep record whose value isn't one
                    # of _SLEEP_ASLEEP_VALUES, e.g. InBed/Awake) this adapter
                    # doesn't map to a column. Counted, not treated as an
                    # error — this is expected for most of what's in a real
                    # export.xml (BloodPressure, ECG, MindfulSession, etc.).
                    unsupported_types[rtype] += 1
            except RowError as exc:
                print(f"Skipping a record in {path}: {exc}", file=sys.stderr)
                skipped += 1
            finally:
                elem.clear()
            if len(pending) >= _APPLE_BATCH_SIZE:
                flush()
        flush()

    valid_sleep_by_day: dict[str, list[float]] = defaultdict(list)
    dropped_sleep: set[int] = set()
    # Sleep is stored like the quantity records: one observation per source, under the sourceName its records
    # carry (a record with none keeps None and is stamped with the importer's name on import, as for any other
    # metric), so the daily projection resolves between sources instead of being handed one added-up total.
    # The day total stays at the noon placeholder, so the day each interval is filed under does not change.
    # A source's day total beyond the metric's bounds (more than 24 h) is skipped as a whole, and the
    # observations it was made of leave the canonical records with it.
    for (day, source_name), seconds in sorted(
        sleep_seconds_by_source.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")
    ):
        hours = round(seconds / 3600, 2)
        what = f"sleep record for {source_name or 'unknown source'} on {day}"
        try:
            _check_observation_bounds("sleep_hours", hours, what)
            raw_measurements.append(
                {
                    "timestamp": f"{day}T12:00:00",
                    "metric": "sleep_hours",
                    "value": hours,
                    "source": source_name,
                }
            )
            model = _same_device_model(sleep_models[(day, source_name)])
            if model is not None:
                raw_measurements[-1]["device_model"] = model
            valid_sleep_by_day[day].append(hours)
        except RowError as exc:
            print(f"Skipping a record in {path}: {exc}", file=sys.stderr)
            skipped += 1
            dropped_sleep.update(sleep_positions[(day, source_name)])

    # An id shared by two versions of a record does not identify either of them.
    for id_key in conflicting_ids:
        for index in id_positions.get(id_key, []):
            canonical_records[index] = dataclasses.replace(canonical_records[index], source_record_id=None)
    kept_records = [record for index, record in enumerate(canonical_records) if index not in dropped_sleep]

    all_days = (
        set(step_sum)
        | set(resting_hr_readings)
        | set(heart_rate_readings)
        | set(hrv_readings)
        | set(weight_latest)
        | set(exercise_sum)
        | set(water_sum)
        | set(valid_sleep_by_day)
    )

    present_columns = [
        col
        for col, has_data in (
            ("steps", bool(step_sum)),
            ("sleep_hours", bool(valid_sleep_by_day)),
            ("resting_heart_rate", bool(resting_hr_readings)),
            ("heart_rate", bool(heart_rate_readings)),
            ("hrv_ms", bool(hrv_readings)),
            ("weight_kg", bool(weight_latest)),
            ("workout_minutes", bool(exercise_sum)),
            ("water_ml", bool(water_sum)),
        )
        if has_data
    ]

    rows: list[dict[str, Any]] = []
    for day in sorted(all_days):
        row: dict[str, Any] = {"date": day}
        if day in step_sum:
            row["steps"] = int(round(step_sum[day]))
        if day in valid_sleep_by_day and len(valid_sleep_by_day[day]) == 1:
            row["sleep_hours"] = valid_sleep_by_day[day][0]
        if day in resting_hr_readings:
            readings = resting_hr_readings[day]
            row["resting_heart_rate"] = int(round(sum(readings) / len(readings)))
        if day in heart_rate_readings:
            readings = heart_rate_readings[day]
            row["heart_rate"] = int(round(sum(readings) / len(readings)))
        if day in hrv_readings:
            row["hrv_ms"] = round(sum(hrv_readings[day]) / len(hrv_readings[day]), 1)
        if day in weight_latest:
            row["weight_kg"] = round(weight_latest[day][1], 2)
        if day in exercise_sum:
            row["workout_minutes"] = int(round(exercise_sum[day]))
        if day in water_sum:
            row["water_ml"] = int(round(water_sum[day]))
        rows.append(row)

    return AdaptedImport(
        rows=rows,
        present_columns=present_columns,
        skipped=skipped,
        raw_measurements=raw_measurements,
        unsupported_types=dict(unsupported_types),
        canonical_records=kept_records,
    )


# Health Connect SleepSessionRecord stage-type strings counted as
# actually asleep (as opposed to AWAKE/OUT_OF_BED/UNKNOWN), per the
# Health Connect API's SleepSessionRecord.Stage.
_HC_ASLEEP_STAGES = {
    "STAGE_TYPE_SLEEPING",
    "STAGE_TYPE_LIGHT",
    "STAGE_TYPE_DEEP",
    "STAGE_TYPE_REM",
}


def _parse_hc_datetime(raw: str) -> datetime:
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, AttributeError) as exc:
        raise RowError(f"unparseable Health Connect timestamp {raw!r}") from exc


# A Health Connect ZoneOffset as an exporter writes it: its ISO form ("+02:00", "-08:00", "+05:30", "Z"),
# optionally with seconds. Health Connect allows offsets up to +/-18:00.
_HC_ZONE_OFFSET = re.compile(r"^(?:(Z)|([+-])(\d{2}):(\d{2})(?::(\d{2}))?)$")


def _hc_zone_offset(raw: Any) -> timezone | None:
    """The UTC offset a Health Connect record carries (startZoneOffset / zoneOffset), or None when it is
    missing, not a string or not a valid offset. None means "unknown": the caller keeps the timestamp's own
    offset, exactly as before."""
    match = _HC_ZONE_OFFSET.match(raw.strip()) if isinstance(raw, str) else None
    if match is None:
        return None
    if match.group(1):
        return timezone.utc
    sign, hours, minutes, seconds = match.group(2), int(match.group(3)), int(match.group(4)), int(match.group(5) or 0)
    total = hours * 3600 + minutes * 60 + seconds
    if minutes > 59 or seconds > 59 or total > 18 * 3600:
        return None
    return timezone(timedelta(seconds=-total if sign == "-" else total))


def _hc_day(when: datetime, offset: timezone | None) -> str:
    """The calendar day (YYYY-MM-DD) of a parsed Health Connect instant, in the record's own local time.

    The record's zone offset, when it has a valid one, is the local clock the user lived by, so an aware
    instant is converted to it once before the date is taken (22:30Z with +02:00 is 00:30 the next day).
    A timestamp with no offset of its own is already a wall-clock time and is not converted. With no usable
    record offset the date is read in the timestamp's own offset (the UTC date for a "Z" string).
    """
    if offset is not None and when.tzinfo is not None:
        when = when.astimezone(offset)
    return when.date().isoformat()


def _hc_data_origin(metadata: Any) -> str | None:
    """The package name of the app that wrote a Health Connect record (metadata.dataOrigin.packageName),
    or None when it is missing or blank."""
    origin = metadata.get("dataOrigin") if isinstance(metadata, dict) else None
    name = origin.get("packageName") if isinstance(origin, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else None


def _hc_device_model(metadata: Any) -> str | None:
    """metadata.device.model of a Health Connect record, or None when the record states none."""
    device = metadata.get("device") if isinstance(metadata, dict) else None
    return _device_model(device.get("model")) if isinstance(device, dict) else None


def _read_health_connect_json(path: Path) -> Any:
    if path.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(path) as zf:
                json_names = [n for n in zf.namelist() if n.lower().endswith(".json") and not n.startswith("__MACOSX/")]
                if not json_names:
                    db_names = [n for n in zf.namelist() if n.lower().endswith(".db")]
                    if db_names:
                        sys.exit(
                            f"Error: {path} appears to be a Health Connect Backup & Restore SQLite archive "
                            f"({db_names[0]}), which is undocumented and not supported. Export Health Connect "
                            "records to JSON instead (see docs/clients/android-health-connect.md)."
                        )
                    sys.exit(f"Error: {path} is a zip archive with no .json files.")
                all_records: list[Any] = []
                for name in sorted(json_names):
                    payload = json.loads(_read_zip_member(zf, name).decode("utf-8"))
                    recs = payload.get("records", payload) if isinstance(payload, dict) else payload
                    if isinstance(recs, list):
                        all_records.extend(recs)
                return all_records
        except zipfile.BadZipFile as exc:
            sys.exit(f"Error: couldn't read {path} as Health Connect zip: {exc}")
    return json.loads(path.read_text(encoding="utf-8"))


def _hc_local_time(when: datetime, offset: timezone | None) -> datetime:
    """The record's local wall-clock time as a naive datetime: the contract's timestamp form (ingest.py).

    The same conversion _hc_day makes, kept: an aware instant is converted once to the record's own zone offset
    when it has a valid one, and a timestamp with no offset is already wall-clock time and is not converted.
    """
    if offset is not None and when.tzinfo is not None:
        when = when.astimezone(offset)
    return when.replace(tzinfo=None)


def _hc_timezone(offset_field: Any, when: datetime) -> str | None:
    """The original UTC offset a record's local time is expressed in, in the form ingest.py accepts ("+02:00",
    "UTC"), or None when the record says none. The record's own zone offset field wins, else the offset written in
    the timestamp string; a timestamp with neither is wall-clock time of unknown zone. An offset the contract cannot
    hold (seconds, or beyond +/-14:00) is left out, never rounded to a different one."""
    offset = _hc_zone_offset(offset_field)
    if offset is None:
        offset = when.tzinfo  # type: ignore[assignment]
    if offset is None:
        return None
    return _format_utc_offset(offset.utcoffset(None))


def _hc_source_record_id(rtype: str, record_id: Any, detail: str | None = None) -> str | None:
    """A stable id for one observation, derived only from Health Connect's own metadata.id (which is unique per
    record type, not across types) plus, for a record that yields several observations, the sample's or stage's own
    time. None when the record has no usable id: nothing is invented from values and timestamps."""
    if not isinstance(record_id, str) or not record_id.strip():
        return None
    value = f"{rtype}:{record_id.strip()}" + (f"@{detail.strip()}" if detail else "")
    return value if len(value) <= MAX_TEXT_LENGTH else None


class _HcObservation(NamedTuple):
    raw: dict[str, Any]  # CanonicalRecord-shaped; nothing reaches an aggregate or the database without ingest's verdict
    record: int  # index of the source record in the export, so a rejected record is counted once
    day: str  # the local calendar day the observation is attributed to
    when: datetime  # the instant as parsed (a day's weight is its latest reading)
    id_key: tuple[str, str] | None  # (recordType, metadata.id) when the record has one
    seconds: float | None = None  # sleep only: the exact duration, so a day is still summed in seconds


_HC_SUPPORTED_TYPES = frozenset(
    {
        "StepsRecord",
        "HeartRateRecord",
        "RestingHeartRateRecord",
        "HeartRateVariabilityRmssdRecord",
        "HeartRateVariabilityRecord",
        "WeightRecord",
        "ExerciseSessionRecord",
        "SleepSessionRecord",
    }
)


def _hc_observations(index: int, rtype: str, record: dict[str, Any], origin: str | None) -> list[_HcObservation]:
    """Map one Health Connect record to its canonical observations (CanonicalRecord-shaped dicts, not yet
    validated). Raises KeyError/TypeError/ValueError/RowError for a record that cannot be read, and then none of
    its observations are returned."""
    metadata = record.get("metadata")
    record_id = metadata.get("id") if isinstance(metadata, dict) else None
    id_key = (rtype, record_id.strip()) if isinstance(record_id, str) and record_id.strip() else None

    def observation(
        metric: str,
        when: datetime,
        offset_field: Any,
        value: Any,
        unit: Any,
        day: str,
        detail: str | None = None,
        seconds: float | None = None,
        hrv: dict[str, str] | None = None,
    ) -> _HcObservation:
        offset = _hc_zone_offset(offset_field)
        raw = {
            "metric": metric,
            "timestamp": _hc_local_time(when, offset).isoformat(),
            "value": value,
            "unit": unit,
            "source": origin,
            "source_record_id": _hc_source_record_id(rtype, record_id, detail),
            "timezone": _hc_timezone(offset_field, when),
            "device_model": _hc_device_model(metadata),
            **(hrv or {}),
        }
        return _HcObservation(raw, index, day, when, id_key, seconds)

    if rtype == "StepsRecord":
        when = _parse_hc_datetime(record["startTime"])
        count = _finite_float(record["count"], "StepsRecord count")
        offset_field = record.get("startZoneOffset")
        day = _hc_day(when, _hc_zone_offset(offset_field))
        return [observation("steps", when, offset_field, count, "count", day)]
    if rtype == "HeartRateRecord":
        offset_field = record.get("startZoneOffset")
        offset = _hc_zone_offset(offset_field)
        found = []
        for sample in record.get("samples", []):
            when = _parse_hc_datetime(sample["time"])
            bpm = _finite_float(sample["beatsPerMinute"], "HeartRateRecord sample")
            found.append(
                observation("heart_rate", when, offset_field, bpm, "bpm", _hc_day(when, offset), str(sample["time"]))
            )
        return found
    if rtype == "RestingHeartRateRecord":
        when = _parse_hc_datetime(record["time"])
        bpm = _finite_float(record["beatsPerMinute"], "RestingHeartRateRecord")
        offset_field = record.get("zoneOffset")
        day = _hc_day(when, _hc_zone_offset(offset_field))
        return [observation("resting_heart_rate", when, offset_field, bpm, "bpm", day)]
    if rtype in ("HeartRateVariabilityRmssdRecord", "HeartRateVariabilityRecord"):
        when = _parse_hc_datetime(record["time"])
        field = "heartRateVariabilityMillis" if "heartRateVariabilityMillis" in record else "heartRateVariabilityRmssd"
        hrv = _finite_float(record.get(field), "HeartRateVariability record")
        # HeartRateVariabilityRmssdRecord is RMSSD by definition, and a heartRateVariabilityRmssd field names it.
        # A generic HeartRateVariabilityRecord read through heartRateVariabilityMillis states no statistic.
        rmssd = rtype == "HeartRateVariabilityRmssdRecord" or field == "heartRateVariabilityRmssd"
        offset_field = record.get("zoneOffset")
        day = _hc_day(when, _hc_zone_offset(offset_field))
        return [
            observation(
                "hrv_ms",
                when,
                offset_field,
                hrv,
                "ms",
                day,
                hrv=_hrv("rmssd" if rmssd else "unknown", f"{rtype}.{field}"),
            )
        ]
    if rtype == "WeightRecord":
        when = _parse_hc_datetime(record["time"])
        weight = record["weight"]
        given = weight.get("unit")
        unit = given.strip().lower() if isinstance(given, str) else ("" if given is None else given)
        value = _finite_float(weight["value"], "WeightRecord")
        if unit in _LB_UNITS:
            value, unit = value * _LB_TO_KG, "kg"
        elif unit in _KG_UNITS:
            unit = "kg"
        # Any other unit goes to the validator as given, with the value unconverted: it rejects the record
        # (a unit that needs a conversion is the adapter's job, and this one has none to apply).
        offset_field = record.get("zoneOffset")
        day = _hc_day(when, _hc_zone_offset(offset_field))
        return [observation("weight_kg", when, offset_field, value, unit, day)]
    if rtype == "ExerciseSessionRecord":
        start = _parse_hc_datetime(record["startTime"])
        end = _parse_hc_datetime(record["endTime"])
        offset_field = record.get("startZoneOffset")
        day = _hc_day(start, _hc_zone_offset(offset_field))
        return [observation("workout_minutes", start, offset_field, (end - start).total_seconds() / 60, "min", day)]
    if rtype == "SleepSessionRecord":
        start = _parse_hc_datetime(record["startTime"])
        offset_field = record.get("startZoneOffset")
        # Every stage is attributed to the day the *session* started, so a night crossing midnight stays on one day.
        day = _hc_day(start, _hc_zone_offset(offset_field))
        found = []
        stages = record.get("stages") or []
        if stages:
            for stage in stages:
                if stage.get("stage") in _HC_ASLEEP_STAGES:
                    s = _parse_hc_datetime(stage["startTime"])
                    e = _parse_hc_datetime(stage["endTime"])
                    seconds = (e - s).total_seconds()
                    found.append(
                        observation(
                            "sleep_hours", s, offset_field, seconds / 3600, "h", day, str(stage["startTime"]), seconds
                        )
                    )
        else:
            end = _parse_hc_datetime(record["endTime"])
            seconds = (end - start).total_seconds()
            found.append(observation("sleep_hours", start, offset_field, seconds / 3600, "h", day, None, seconds))
        return found
    return []


def adapt_health_connect(path: Path) -> AdaptedImport:
    """Parse a Health Connect record-JSON export (see the module
    docstring for exactly which export shape this expects) and aggregate
    per calendar day:

    - steps: summed StepsRecord.count, attributed to startTime's day
    - heart_rate: averaged HeartRateRecord sample beatsPerMinute
    - resting_heart_rate: averaged RestingHeartRateRecord.beatsPerMinute
    - hrv_ms: averaged HeartRateVariabilityRmssdRecord.heartRateVariabilityMillis
    - weight_kg: the day's latest WeightRecord.weight.value (converted
      from pounds if that record's unit says so)
    - workout_minutes: summed ExerciseSessionRecord duration
    - sleep_hours: summed duration of SleepSessionRecord stages in
      _HC_ASLEEP_STAGES, or the whole session if a record has no stages
      (attributed to the day the session/stage started)

    Every record is first mapped to canonical observations (one per steps/exercise/resting-heart-rate/HRV/weight
    record, one per heart-rate sample, one per asleep sleep stage, or one for a sleep session without stages)
    and validated by ingest.normalize_batch, the ingestion contract: a metric, a naive local timestamp, a finite
    value inside the metric's bounds, the canonical unit. An observation the contract rejects is reported on stderr,
    its record counted once in `skipped`, and it never reaches an aggregate; the rest of the import carries on. The
    aggregates below are computed from the accepted observations only, and those observations are returned as
    `canonical_records`, each with its source (metadata.dataOrigin.packageName, None when absent: nothing is
    invented), the original UTC offset where the record states one (the contract can only hold whole-minute offsets
    up to +/-14:00; any other is left out) and a source_record_id built from metadata.id only (None without one).

    Days are the user's local calendar days. Interval records (steps, heart rate, exercise, sleep) are
    placed by their startZoneOffset, instantaneous records (resting heart rate, HRV, weight) by their
    zoneOffset: the record's start/time instant is converted to that offset once, then the date is
    taken. That offset wins over any offset written in the timestamp string. A record with no valid
    offset field (absent, null or malformed) falls back to the timestamp's own offset, as before, and
    a timestamp with no offset at all is taken as local wall-clock time. Heart-rate samples carry no
    offset of their own and use their record's startZoneOffset.

    Any other recordType is silently ignored, same as an unmapped Apple
    Health identifier.

    A record repeated in the file (same recordType and metadata.id, and
    identical content) is counted once, so an export that lists a record
    twice cannot inflate a summed metric. Nothing else is treated as a
    repeat: records without a metadata.id, equal values at different times,
    equal values from different data origins, and one id on two different
    recordTypes are all kept. One id whose content differs (a record edited
    between exports) is also kept, with a warning on stderr, since which
    version is right cannot be told from the file; the canonical records of such an id carry no
    source_record_id, as it no longer names one record.

    steps, workout_minutes and sleep_hours are also stored one day total per data origin
    (metadata.dataOrigin.packageName), as raw_measurements under that package name, instead of one
    total added up across every app that wrote to Health Connect. Two apps reporting the same walk
    are therefore two sources for the day, and the daily view picks one of them rather than adding
    them (see db/aggregation.py). A record with no usable dataOrigin keeps source None and is
    stamped with the importer's name on import; no origin is invented for it.
    """
    try:
        data = _read_health_connect_json(path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        sys.exit(f"Error: couldn't read {path} as Health Connect JSON: {exc}")
    records = data.get("records", data) if isinstance(data, dict) else data
    if not isinstance(records, list):
        sys.exit(f"Error: {path} doesn't look like a Health Connect export (expected a JSON array of records).")

    observations: list[_HcObservation] = []
    unsupported_types: defaultdict[str, int] = defaultdict(int)
    seen_ids: dict[tuple[str, str], str] = {}  # (recordType, metadata.id) -> the record's content, as first seen
    conflicting_ids: set[tuple[str, str]] = set()
    skipped = 0

    for index, record in enumerate(records):
        try:
            if not isinstance(record, dict):
                raise RowError("record is not a JSON object")
            rtype = record.get("recordType")
            metadata = record.get("metadata")
            record_id = metadata.get("id") if isinstance(metadata, dict) else None
            origin = _hc_data_origin(metadata)
            if rtype and isinstance(record_id, str) and record_id.strip():
                key, content = (rtype, record_id.strip()), json.dumps(record, sort_keys=True)
                if key not in seen_ids:
                    seen_ids[key] = content
                elif seen_ids[key] == content:
                    continue  # the same record exported twice
                else:
                    conflicting_ids.add(key)
                    print(
                        f"Warning: {path} has {rtype} id {record_id!r} more than once with different content; "
                        "keeping both.",
                        file=sys.stderr,
                    )
            if rtype in _HC_SUPPORTED_TYPES:
                observations.extend(_hc_observations(index, rtype, record, origin))
            elif rtype:
                # A recordType this adapter doesn't map to a column (e.g.
                # BloodPressureRecord, OxygenSaturationRecord, dozens of
                # others Health Connect exposes). Counted, not an error.
                unsupported_types[rtype] += 1
        except (KeyError, TypeError, ValueError, RowError) as exc:
            print(f"Skipping a record in {path}: {exc}", file=sys.stderr)
            skipped += 1

    # An id shared by two versions of a record does not identify either of them.
    for obs in observations:
        if obs.id_key in conflicting_ids:
            obs.raw["source_record_id"] = None

    # The ingestion contract is the only way in: what it rejects is skipped (one count per source record,
    # whatever the number of its observations) and never aggregated.
    batch = normalize_batch(obs.raw for obs in observations)
    rejected = dict(batch.rejected)
    reported: set[int] = set()
    for position, reason in batch.rejected:
        record_index = observations[position].record
        if record_index not in reported:
            reported.add(record_index)
            print(f"Skipping a record in {path}: {reason}", file=sys.stderr)
    skipped += len(reported)
    accepted = [obs for position, obs in enumerate(observations) if position not in rejected]

    step_sum: dict[str, float] = defaultdict(float)
    heart_rate_readings: dict[str, list[float]] = defaultdict(list)
    resting_hr_readings: dict[str, list[float]] = defaultdict(list)
    hrv_readings: dict[str, list[float]] = defaultdict(list)
    weight_latest: dict[str, tuple[datetime, float]] = {}
    exercise_minutes: dict[str, float] = defaultdict(float)
    sleep_seconds: dict[str, float] = defaultdict(float)
    # The same three summed totals (sleep in seconds), split by the data origin that wrote the records:
    # (metric, day, origin).
    summed_by_origin: dict[tuple[str, str, str | None], float] = defaultdict(float)
    # (day, algorithm, field for an unknown algorithm else "") -> readings, and the fields that stated them
    hrv_by_statistic: dict[tuple[str, str, str], list[float]] = defaultdict(list)
    hrv_fields: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    # The device models behind each stored total, keyed like summed_by_origin and hrv_by_statistic.
    summed_models: dict[tuple[str, str, str | None], set[str | None]] = defaultdict(set)
    hrv_models: dict[tuple[str, str, str], set[str | None]] = defaultdict(set)

    for obs, canonical in zip(accepted, batch.records, strict=True):
        day, value = obs.day, canonical.value
        if canonical.metric == "steps":
            step_sum[day] += value
            summed_by_origin[("steps", day, canonical.source)] += value
            summed_models[("steps", day, canonical.source)].add(canonical.device_model)
        elif canonical.metric == "heart_rate":
            heart_rate_readings[day].append(value)
        elif canonical.metric == "resting_heart_rate":
            resting_hr_readings[day].append(value)
        elif canonical.metric == "hrv_ms":
            hrv_readings[day].append(value)
            algorithm, field = canonical.hrv_algorithm or "unknown", canonical.source_field or ""
            statistic = (day, algorithm, field if algorithm == "unknown" else "")
            hrv_by_statistic[statistic].append(value)
            hrv_fields[statistic].add(field)
            hrv_models[statistic].add(canonical.device_model)
        elif canonical.metric == "weight_kg":
            prior = weight_latest.get(day)
            try:
                if prior is None or obs.when > prior[0]:
                    weight_latest[day] = (obs.when, value)
            except TypeError as exc:  # one reading with a UTC offset and one without cannot be ordered
                print(f"Skipping a record in {path}: {exc}", file=sys.stderr)
                skipped += 1
        elif canonical.metric == "workout_minutes":
            exercise_minutes[day] += value
            summed_by_origin[("workout_minutes", day, canonical.source)] += value
            summed_models[("workout_minutes", day, canonical.source)].add(canonical.device_model)
        elif canonical.metric == "sleep_hours":
            assert obs.seconds is not None
            sleep_seconds[day] += obs.seconds
            summed_by_origin[("sleep_hours", day, canonical.source)] += obs.seconds
            summed_models[("sleep_hours", day, canonical.source)].add(canonical.device_model)

    all_days = (
        set(step_sum)
        | set(heart_rate_readings)
        | set(resting_hr_readings)
        | set(hrv_readings)
        | set(weight_latest)
        | set(exercise_minutes)
        | set(sleep_seconds)
    )

    present_columns = [
        col
        for col, has_data in (
            ("steps", bool(step_sum)),
            ("sleep_hours", bool(sleep_seconds)),
            ("heart_rate", bool(heart_rate_readings)),
            ("resting_heart_rate", bool(resting_hr_readings)),
            ("hrv_ms", bool(hrv_readings)),
            ("weight_kg", bool(weight_latest)),
            ("workout_minutes", bool(exercise_minutes)),
        )
        if has_data
    ]

    rows: list[dict[str, Any]] = []
    for day in sorted(all_days):
        row: dict[str, Any] = {"date": day}
        if day in step_sum:
            row["steps"] = int(round(step_sum[day]))
        if day in sleep_seconds:
            row["sleep_hours"] = round(sleep_seconds[day] / 3600, 2)
        if day in heart_rate_readings:
            readings = heart_rate_readings[day]
            row["heart_rate"] = int(round(sum(readings) / len(readings)))
        if day in resting_hr_readings:
            readings = resting_hr_readings[day]
            row["resting_heart_rate"] = int(round(sum(readings) / len(readings)))
        if day in hrv_readings:
            row["hrv_ms"] = round(sum(hrv_readings[day]) / len(hrv_readings[day]), 1)
        if day in weight_latest:
            row["weight_kg"] = round(weight_latest[day][1], 2)
        if day in exercise_minutes:
            row["workout_minutes"] = int(round(exercise_minutes[day]))
        rows.append(row)

    # One observation per (metric, day, origin) for the summed metrics, at the noon day-level placeholder, so
    # the daily projection resolves between origins instead of being handed one added-up total. Every
    # day of these metrics is covered here, so init_db skips their day rows (skip_metrics) and nothing is
    # counted twice. A single origin's value is rounded exactly as the day row above rounds it. The totals are
    # made only of observations the contract accepted; the measurements table has no column for the canonical
    # source_record_id, timezone or quality, so those stay on `canonical_records`.
    raw_measurements: list[dict[str, Any]] = []
    # HRV is stored the same way its day row was before it carried an algorithm (the day's mean, rounded to
    # 0.1 ms, at the noon placeholder, stamped with the importer's name), but one observation per statistic,
    # so a day holding RMSSD records and records of an unstated statistic is never averaged into one value.
    # Readings of one known algorithm are pooled whichever field stated it (their source_field lists every
    # such field); unknown readings stay apart per field. Every HRV day is covered here, so init_db skips the
    # HRV day rows.
    for (day, algorithm, unknown_field), readings in sorted(hrv_by_statistic.items()):
        fields = ", ".join(sorted(hrv_fields[(day, algorithm, unknown_field)]))
        raw_measurements.append(
            {
                "timestamp": f"{day}T12:00:00",
                "metric": "hrv_ms",
                "value": round(sum(readings) / len(readings), 1),
                "source": None,
                **_hrv(algorithm, fields),
            }
        )
        model = _same_device_model(hrv_models[(day, algorithm, unknown_field)])
        if model is not None:
            raw_measurements[-1]["device_model"] = model
    for (metric, day, origin), total in sorted(
        summed_by_origin.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2] or "")
    ):
        raw_measurements.append(
            {
                "timestamp": f"{day}T12:00:00",
                "metric": metric,
                "value": round(total / 3600, 2) if metric == "sleep_hours" else int(round(total)),
                "source": origin,
            }
        )
        model = _same_device_model(summed_models[(metric, day, origin)])
        if model is not None:
            raw_measurements[-1]["device_model"] = model

    return AdaptedImport(
        rows=rows,
        present_columns=present_columns,
        skipped=skipped,
        raw_measurements=raw_measurements,
        unsupported_types=dict(unsupported_types),
        canonical_records=batch.records,
    )


# WHOOP Developer API (v2) sample shapes this adapter reads. Only the fields named here are used; every
# other field (strain, kilojoule, spo2_percentage, skin_temp_celsius, respiratory_rate, sleep_performance_*,
# heart-rate zones, ...) is ignored.
_WHOOP_SOURCE = "WHOOP"
_WHOOP_ASLEEP_KEYS = (
    "total_light_sleep_time_milli",
    "total_slow_wave_sleep_time_milli",
    "total_rem_sleep_time_milli",
)
_WHOOP_OFFSET = re.compile(r"^[+-](0\d|1[0-4]):[0-5]\d$")
_MS_PER_HOUR = 3_600_000


def _whoop_need(mapping: Any, key: str, what: str) -> Any:
    if not isinstance(mapping, dict) or key not in mapping:
        raise RowError(f"{what} is missing {key!r}")
    return mapping[key]


def _whoop_local(raw: Any, offset: Any, what: str) -> datetime:
    """A WHOOP UTC timestamp ("2022-04-24T02:25:44.774Z") plus the record's timezone_offset ("-05:00", or
    "Z" for UTC), as
    the naive local wall-clock time the user's device showed. Naive because the projection buckets days with
    SQLite date(timestamp), which would shift an evening reading to the next day if an offset were kept."""
    if not isinstance(raw, str):
        raise RowError(f"{what} has no timestamp")
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RowError(f"{what} has unparseable timestamp {raw!r}") from exc
    if when.tzinfo is None:
        raise RowError(f"{what} timestamp {raw!r} does not say it is UTC")
    if offset == "Z":  # documented by WHOOP alongside "+hh:mm" and "-hh:mm"
        offset = "+00:00"
    if not isinstance(offset, str) or not _WHOOP_OFFSET.match(offset):
        raise RowError(f"{what} has timezone_offset {offset!r}, expected a value like '-05:00' or 'Z'")
    shift = timedelta(hours=int(offset[1:3]), minutes=int(offset[4:6]))
    local = when.astimezone(timezone.utc) + (-shift if offset[0] == "-" else shift)
    return local.replace(tzinfo=None)


def _whoop_tz(offset: str) -> str:
    return "UTC" if offset in ("Z", "+00:00", "-00:00") else offset


def _whoop_record_id(kind: str, raw_id: Any, metric: str | None = None) -> str | None:
    if raw_id is None:
        return None
    rid = str(raw_id).strip()
    if not rid:
        return None
    value = f"WHOOP/{kind}/{metric}:{rid}" if metric else f"WHOOP/{kind}:{rid}"
    return value if len(value) <= MAX_TEXT_LENGTH else None


def adapt_whoop(path: Path) -> AdaptedImport:
    """Parse JSON saved from the WHOOP Developer API (v2): a JSON array of records, or one
    {"records": [...]} collection response, holding any mix of the three record kinds below (for example
    the records of /v2/recovery, /v2/activity/sleep and /v2/activity/workout concatenated into one array).
    Each record is recognised by its own shape, routed through the canonical ingestion contract
    (ingest.normalize_batch), and kept as its own observation with source "WHOOP":

    - sleep (has "nap", "start", "end"): sleep_hours = light + slow-wave + REM sleep from score.stage_summary,
      in hours; awake and in-bed time are not counted. Naps are included, like every other adapter. Needs
      score_state "SCORED"; the observation is stamped with the local time of waking, so the night counts
      toward the day it ended on.
    - recovery (has "cycle_id", "sleep_id"): resting_heart_rate (score.resting_heart_rate) and hrv_ms
      (score.hrv_rmssd_milli, an RMSSD, not Apple Health's SDNN). A recovery record carries no local time of
      its own, so it takes the local waking time of the sleep it points to; that sleep must be in the same
      file and accepted by the contract, otherwise the record is skipped. Needs score_state "SCORED". Both
      metrics must pass the contract together or neither is kept.
    - workout (has "sport_id" or "sport_name"): workout_minutes = end minus start, stamped with the local
      start time. Duration does not depend on scoring, so unscored workouts count.

    Local time is the record's UTC time plus its timezone_offset (recovery uses its sleep's). A record whose
    score_state is not "SCORED" is reported as unsupported ("sleep (not scored)", ...), not as an error.
    A record repeated in the file (same id; for recovery, same cycle_id and sleep_id) is imported once.
    Anything else in the file is reported as unsupported. The output does not depend on record order.

    Written against the sample responses in WHOOP's v2 API documentation, and tested only on synthetic
    data built from them; other API versions are not covered.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        sys.exit(f"Error: couldn't read {path} as WHOOP API JSON: {exc}")
    records = data.get("records") if isinstance(data, dict) else data
    if not isinstance(records, list):
        sys.exit(
            f"Error: {path} doesn't look like WHOOP API JSON "
            '(expected a JSON array of records, or {"records": [...]} from one collection response).'
        )

    sleep_wake: dict[Any, tuple[datetime, str]] = {}  # sleep id -> (local waking time, timezone_offset)
    seen: set[tuple[Any, ...]] = set()
    recoveries: list[tuple[int, dict[str, Any]]] = []
    unsupported_types: defaultdict[str, int] = defaultdict(int)
    skipped = 0

    phase1_raws: list[dict[str, Any]] = []
    phase1_rec_indices: list[int] = []
    phase1_sleep_meta: dict[int, tuple[Any, datetime, str]] = {}

    def skip(exc: Exception | str) -> None:
        nonlocal skipped
        print(f"Skipping a record in {path}: {exc}", file=sys.stderr)
        skipped += 1

    for rec_idx, record in enumerate(records):
        try:
            if not isinstance(record, dict):
                raise RowError("record is not a JSON object")
            if "nap" in record and "start" in record:
                what = "WHOOP sleep record"
                key = ("sleep", _whoop_need(record, "id", what))
                if key in seen:
                    continue
                score = record.get("score")
                if record.get("score_state") != "SCORED" or not isinstance(score, dict):
                    unsupported_types["sleep (not scored)"] += 1
                    seen.add(key)
                    continue
                summary = _whoop_need(score, "stage_summary", what)
                parts = [_finite_float(_whoop_need(summary, k, what), f"{what} {k}") for k in _WHOOP_ASLEEP_KEYS]
                if min(parts) < 0:
                    raise RowError(f"{what} has a negative sleep duration")
                asleep_ms = sum(parts)
                offset = record.get("timezone_offset")
                woke = _whoop_local(record.get("end"), offset, what)
                assert isinstance(offset, str)
                pos = len(phase1_raws)
                phase1_raws.append(
                    {
                        "metric": "sleep_hours",
                        "timestamp": woke.isoformat(),
                        "value": asleep_ms / _MS_PER_HOUR,
                        "unit": "h",
                        "source": _WHOOP_SOURCE,
                        "source_record_id": _whoop_record_id("sleep", key[1]),
                        "timezone": _whoop_tz(offset),
                    }
                )
                phase1_rec_indices.append(rec_idx)
                phase1_sleep_meta[pos] = (key[1], woke, offset)
                seen.add(key)
            elif "sport_id" in record or "sport_name" in record:
                what = "WHOOP workout record"
                key = ("workout", _whoop_need(record, "id", what))
                if key in seen:
                    continue
                offset = record.get("timezone_offset")
                start = _whoop_local(record.get("start"), offset, what)
                end = _whoop_local(record.get("end"), offset, what)
                assert isinstance(offset, str)
                phase1_raws.append(
                    {
                        "metric": "workout_minutes",
                        "timestamp": start.isoformat(),
                        "value": (end - start).total_seconds() / 60,
                        "unit": "min",
                        "source": _WHOOP_SOURCE,
                        "source_record_id": _whoop_record_id("workout", key[1]),
                        "timezone": _whoop_tz(offset),
                    }
                )
                phase1_rec_indices.append(rec_idx)
                seen.add(key)
            elif "cycle_id" in record and "sleep_id" in record:
                recoveries.append((rec_idx, record))  # dated from its sleep, which may appear later in the file
            else:
                unsupported_types["unrecognised WHOOP record"] += 1
        except (RowError, TypeError) as exc:  # TypeError: an id or field of an unusable type
            skip(exc)

    accepted_phase1, p1_skipped = _validate_record_observations(
        phase1_raws,
        phase1_rec_indices,
        lambda _idx, reason: print(f"Skipping a record in {path}: {reason}", file=sys.stderr),
    )
    skipped += p1_skipped
    canonical_records: list[CanonicalRecord] = []
    for pos, canonical in accepted_phase1:
        canonical_records.append(canonical)
        if pos in phase1_sleep_meta:
            sleep_id, woke, offset = phase1_sleep_meta[pos]
            sleep_wake[sleep_id] = (woke, offset)

    phase2_raws: list[dict[str, Any]] = []
    phase2_rec_indices: list[int] = []
    for rec_idx, record in recoveries:
        try:
            what = "WHOOP recovery record"
            recovery_key = ("recovery", record["cycle_id"], record["sleep_id"])
            if recovery_key in seen:
                continue
            score = record.get("score")
            if record.get("score_state") != "SCORED" or not isinstance(score, dict):
                unsupported_types["recovery (not scored)"] += 1
                seen.add(recovery_key)
                continue
            sleep_info = sleep_wake.get(record["sleep_id"])
            if sleep_info is None:
                raise RowError(
                    f"{what} points to sleep {record['sleep_id']!r}, which is not a scored sleep in this file"
                )
            recovery_woke, sleep_offset = sleep_info
            rhr = _finite_float(_whoop_need(score, "resting_heart_rate", what), f"{what} resting_heart_rate")
            hrv = _finite_float(_whoop_need(score, "hrv_rmssd_milli", what), f"{what} hrv_rmssd_milli")
            tz = _whoop_tz(sleep_offset)
            rec_key_str = f"{record['cycle_id']}:{record['sleep_id']}"
            phase2_raws.append(
                {
                    "metric": "resting_heart_rate",
                    "timestamp": recovery_woke.isoformat(),
                    "value": rhr,
                    "unit": "bpm",
                    "source": _WHOOP_SOURCE,
                    "source_record_id": _whoop_record_id("recovery", rec_key_str, "resting_heart_rate"),
                    "timezone": tz,
                }
            )
            phase2_rec_indices.append(rec_idx)
            phase2_raws.append(
                {
                    "metric": "hrv_ms",
                    "timestamp": recovery_woke.isoformat(),
                    "value": hrv,
                    "unit": "ms",
                    "source": _WHOOP_SOURCE,
                    "source_record_id": _whoop_record_id("recovery", rec_key_str, "hrv_ms"),
                    "timezone": tz,
                    **_hrv("rmssd", "recovery.score.hrv_rmssd_milli"),
                }
            )
            phase2_rec_indices.append(rec_idx)
            seen.add(recovery_key)
        except (RowError, TypeError) as exc:  # TypeError: an id or field of an unusable type
            skip(exc)

    accepted_phase2, p2_skipped = _validate_record_observations(
        phase2_raws,
        phase2_rec_indices,
        lambda _idx, reason: print(f"Skipping a record in {path}: {reason}", file=sys.stderr),
    )
    skipped += p2_skipped
    canonical_records.extend(canonical for _, canonical in accepted_phase2)
    canonical_records.sort(key=lambda c: (c.timestamp, c.metric, c.value, c.source_record_id or ""))

    raw_measurements = [_canonical_to_raw(c) for c in canonical_records]
    by_day: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for c in canonical_records:
        by_day[c.timestamp[:10]][c.metric].append(c.value)

    rows: list[dict[str, Any]] = []
    for day in sorted(by_day):
        metrics = by_day[day]
        row: dict[str, Any] = {"date": day}
        if "sleep_hours" in metrics:
            row["sleep_hours"] = round(sum(metrics["sleep_hours"]), 2)
        if "resting_heart_rate" in metrics:
            row["resting_heart_rate"] = int(
                round(sum(metrics["resting_heart_rate"]) / len(metrics["resting_heart_rate"]))
            )
        if "hrv_ms" in metrics:
            row["hrv_ms"] = round(sum(metrics["hrv_ms"]) / len(metrics["hrv_ms"]), 1)
        if "workout_minutes" in metrics:
            row["workout_minutes"] = int(round(sum(metrics["workout_minutes"])))
        rows.append(row)

    present = {c.metric for c in canonical_records}
    present_columns: list[str] = [
        c for c in ("sleep_hours", "resting_heart_rate", "hrv_ms", "workout_minutes") if c in present
    ]
    return AdaptedImport(
        rows=rows,
        present_columns=present_columns,
        skipped=skipped,
        raw_measurements=raw_measurements,
        unsupported_types=dict(unsupported_types),
        canonical_records=canonical_records,
    )


_OURA_SOURCE = "Oura"


def _oura_record_id(record: dict[str, Any], metric: str) -> str | None:
    raw_id = record.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        return None
    value = f"Oura/{metric}:{raw_id.strip()}"
    return value if len(value) <= MAX_TEXT_LENGTH else None


def adapt_oura(path: Path) -> AdaptedImport:
    """Parse JSON saved from the Oura Ring API (v2) or an Oura export.
    Supports either:
    - a JSON array of records (e.g. daily_activity, sleep, daily_readiness, workout)
    - a {"data": [...]} collection response from the Oura v2 API
    - a dict with keys mapping to record lists (e.g. {"sleep": [...], "daily_activity": [...]})

    All extracted observations are validated through the canonical ingestion contract
    (ingest.normalize_batch) before daily aggregation, with source "Oura":
    - sleep_hours: from total_sleep_duration (seconds to hours)
    - steps: from daily_activity steps
    - resting_heart_rate: from lowest_heart_rate in sleep or resting_heart_rate in readiness
    - hrv_ms: from average_hrv in sleep records (RMSSD)
    - workout_minutes: from workout records (duration in seconds to minutes)
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        sys.exit(f"Error: couldn't read {path} as Oura JSON: {exc}")

    records: list[dict[str, Any]] = []
    if isinstance(data, list):
        records = [r for r in data if isinstance(r, dict)]
    elif isinstance(data, dict):
        if "data" in data and isinstance(data["data"], list):
            records = [r for r in data["data"] if isinstance(r, dict)]
        elif "records" in data and isinstance(data["records"], list):
            records = [r for r in data["records"] if isinstance(r, dict)]
        else:
            for val in data.values():
                if isinstance(val, list):
                    records.extend(r for r in val if isinstance(r, dict))

    if not records:
        raise RowError("no Oura records found in file")

    pending_raws: list[dict[str, Any]] = []
    pending_indices: list[int] = []
    skipped = 0
    unsupported_types: defaultdict[str, int] = defaultdict(int)

    def queue(
        record: dict[str, Any], ts: str, metric: str, val: float, unit: str, hrv: dict[str, str] | None = None
    ) -> None:
        obs_idx = len(pending_raws)
        pending_raws.append(
            {
                "metric": metric,
                "timestamp": ts,
                "value": val,
                "unit": unit,
                "source": _OURA_SOURCE,
                "source_record_id": _oura_record_id(record, metric),
                **(hrv or {}),
            }
        )
        pending_indices.append(obs_idx)

    for r in records:
        day = r.get("day")
        if not day and "timestamp" in r and isinstance(r["timestamp"], str):
            day = r["timestamp"][:10]
        if not day and "bedtime_end" in r and isinstance(r["bedtime_end"], str):
            day = r["bedtime_end"][:10]
        if not day and "start_datetime" in r and isinstance(r["start_datetime"], str):
            day = r["start_datetime"][:10]

        if not day or not isinstance(day, str):
            unsupported_types["unknown_record"] += 1
            continue

        ts_noon = f"{day}T12:00:00"

        # 1. Sleep: total_sleep_duration
        if "total_sleep_duration" in r and r["total_sleep_duration"] is not None:
            try:
                secs = _finite_float(r["total_sleep_duration"], "sleep duration")
                queue(r, ts_noon, "sleep_hours", round(secs / 3600, 2), "h")
            except RowError as exc:
                print(f"Skipping a record in {path}: {exc}", file=sys.stderr)
                skipped += 1

            if "average_hrv" in r and r["average_hrv"] is not None:
                try:
                    hrv = _finite_float(r["average_hrv"], "average_hrv")
                    # Oura documents its sleep HRV (average_hrv) as RMSSD.
                    queue(r, ts_noon, "hrv_ms", round(hrv, 1), "ms", hrv=_hrv("rmssd", "sleep.average_hrv"))
                except RowError as exc:
                    print(f"Skipping a record in {path}: {exc}", file=sys.stderr)
                    skipped += 1

            if "lowest_heart_rate" in r and r["lowest_heart_rate"] is not None:
                try:
                    rhr = _finite_float(r["lowest_heart_rate"], "lowest_heart_rate")
                    queue(r, ts_noon, "resting_heart_rate", int(round(rhr)), "bpm")
                except RowError as exc:
                    print(f"Skipping a record in {path}: {exc}", file=sys.stderr)
                    skipped += 1

        # 2. Daily Activity: steps
        if "steps" in r and r["steps"] is not None:
            try:
                steps_val = _finite_float(r["steps"], "steps")
                queue(r, ts_noon, "steps", int(round(steps_val)), "count")
            except RowError as exc:
                print(f"Skipping a record in {path}: {exc}", file=sys.stderr)
                skipped += 1

        # 3. Readiness: resting_heart_rate (if not already logged from sleep)
        if "resting_heart_rate" in r and r["resting_heart_rate"] is not None:
            try:
                rhr = _finite_float(r["resting_heart_rate"], "resting_heart_rate")
                queue(r, ts_noon, "resting_heart_rate", int(round(rhr)), "bpm")
            except RowError as exc:
                print(f"Skipping a record in {path}: {exc}", file=sys.stderr)
                skipped += 1

        # 4. Workout
        if "activity" in r or "workout" in str(r.get("type", "")).lower():
            duration_secs = r.get("duration")
            if duration_secs is None and "start_datetime" in r and "end_datetime" in r:
                try:
                    s_dt = datetime.fromisoformat(r["start_datetime"].replace("Z", "+00:00"))
                    e_dt = datetime.fromisoformat(r["end_datetime"].replace("Z", "+00:00"))
                    duration_secs = (e_dt - s_dt).total_seconds()
                except Exception:
                    pass
            if duration_secs is not None:
                try:
                    mins = round(_finite_float(duration_secs, "workout duration") / 60)
                    queue(r, ts_noon, "workout_minutes", mins, "min")
                except RowError as exc:
                    print(f"Skipping a record in {path}: {exc}", file=sys.stderr)
                    skipped += 1

    accepted, batch_skipped = _validate_record_observations(
        pending_raws,
        pending_indices,
        lambda _idx, reason: print(f"Skipping a record in {path}: {reason}", file=sys.stderr),
    )
    skipped += batch_skipped

    canonical_records = [canonical for _, canonical in accepted]
    canonical_records.sort(key=lambda c: (c.timestamp, c.metric, c.value, c.source_record_id or ""))

    raw_measurements = [_canonical_to_raw(c) for c in canonical_records]
    by_day: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for c in canonical_records:
        by_day[c.timestamp[:10]][c.metric].append(c.value)

    rows: list[dict[str, Any]] = []
    for day in sorted(by_day):
        metrics = by_day[day]
        row: dict[str, Any] = {"date": day}
        if "steps" in metrics:
            row["steps"] = int(round(sum(metrics["steps"])))
        if "sleep_hours" in metrics:
            row["sleep_hours"] = round(sum(metrics["sleep_hours"]), 2)
        if "resting_heart_rate" in metrics:
            row["resting_heart_rate"] = int(
                round(sum(metrics["resting_heart_rate"]) / len(metrics["resting_heart_rate"]))
            )
        if "hrv_ms" in metrics:
            row["hrv_ms"] = round(sum(metrics["hrv_ms"]) / len(metrics["hrv_ms"]), 1)
        if "workout_minutes" in metrics:
            row["workout_minutes"] = int(round(sum(metrics["workout_minutes"])))
        rows.append(row)

    present = {c.metric for c in canonical_records}
    present_columns: list[str] = [
        c for c in ("steps", "sleep_hours", "resting_heart_rate", "hrv_ms", "workout_minutes") if c in present
    ]
    return AdaptedImport(
        rows=rows,
        present_columns=present_columns,
        skipped=skipped,
        raw_measurements=raw_measurements,
        unsupported_types=dict(unsupported_types),
        canonical_records=canonical_records,
    )


_GOOGLE_FIT_SOURCE = "Google Fit"
# Google Fit sleep segment integer codes: 2=Sleep, 4=Light, 5=Deep, 6=REM (1=Awake, 3=Out-of-bed).
_GF_ASLEEP_STAGES = {2, 4, 5, 6}
_GF_IGNORED_ACTIVITIES = {"", "still", "in_vehicle", "unknown"}
_GF_SLEEP_ACTIVITIES = {"sleep", "sleep.light", "sleep.deep", "sleep.rem"}
_GF_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)s$")
_GF_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")


def _gf_nanos_to_dt(raw: Any, what: str) -> datetime:
    try:
        ns = int(raw)
    except (TypeError, ValueError) as exc:
        raise RowError(f"{what} has unparseable nanosecond timestamp {raw!r}") from exc
    if ns <= 0:
        raise RowError(f"{what} has non-positive nanosecond timestamp {raw!r}")
    return datetime.fromtimestamp(ns / 1_000_000_000, tz=timezone.utc).astimezone()


def _gf_iso_to_dt(raw: Any, what: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise RowError(f"{what} is missing timestamp")
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise RowError(f"{what} has unparseable timestamp {raw!r}") from exc
    return dt.astimezone() if dt.tzinfo is not None else dt


def _gf_extract_value(point: dict[str, Any]) -> float | None:
    """Extract the first numeric value from a Google Fit Data Point (`value` or `fitValue`)."""
    items = point.get("value")
    if items is None:
        items = point.get("fitValue")
    if not isinstance(items, list) or not items:
        return None
    first = items[0]
    if not isinstance(first, dict):
        return None
    if "value" in first and isinstance(first["value"], dict):
        first = first["value"]
    if "intVal" in first and first["intVal"] is not None:
        return _finite_float(first["intVal"], "Google Fit intVal")
    if "fpVal" in first and first["fpVal"] is not None:
        return _finite_float(first["fpVal"], "Google Fit fpVal")
    return None


def _gf_parse_csv_day(row: dict[str, str], fallback_day: str | None) -> str:
    lowered = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
    for key in ("date", "start time"):
        raw = lowered.get(key)
        if not raw:
            continue
        if len(raw) >= 10 and raw[4:5] == "-" and raw[7:8] == "-":
            try:
                return datetime.strptime(raw[:10], "%Y-%m-%d").date().isoformat()
            except ValueError:
                pass
        for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
            try:
                return datetime.strptime(raw, fmt).date().isoformat()
            except ValueError:
                continue
        if fallback_day and ":" in raw:
            return fallback_day
    if fallback_day:
        return fallback_day
    raise RowError("Google Fit CSV row has no recognizable Date or Start time")


def _iter_export_files(path: Path, label: str) -> tuple[list[tuple[str, str]], list[tuple[str, Any]]]:
    """Return (csv_texts, json_payloads) from a zip archive, directory, or single CSV/JSON file."""
    csv_texts: list[tuple[str, str]] = []
    json_payloads: list[tuple[str, Any]] = []

    if path.is_dir():
        for f in sorted(path.rglob("*")):
            if not f.is_file():
                continue
            suf = f.suffix.lower()
            if suf == ".csv":
                csv_texts.append((f.name, f.read_text(encoding="utf-8-sig")))
            elif suf == ".json":
                try:
                    json_payloads.append((f.name, json.loads(f.read_text(encoding="utf-8"))))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    print(f"Skipping unreadable JSON {f}: {exc}", file=sys.stderr)
        return csv_texts, json_payloads

    if path.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(path) as zf:
                for name in sorted(zf.namelist()):
                    if name.endswith("/") or name.startswith("__MACOSX/"):
                        continue
                    low = name.lower()
                    if low.endswith(".csv"):
                        csv_texts.append((Path(name).name, _read_zip_member(zf, name).decode("utf-8-sig")))
                    elif low.endswith(".json"):
                        try:
                            payload = json.loads(_read_zip_member(zf, name).decode("utf-8"))
                            json_payloads.append((Path(name).name, payload))
                        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                            print(f"Skipping unreadable JSON {name} in {path}: {exc}", file=sys.stderr)
        except zipfile.BadZipFile as exc:
            sys.exit(f"Error: couldn't read {path} as {label} zip: {exc}")
        return csv_texts, json_payloads

    if path.suffix.lower() == ".csv":
        csv_texts.append((path.name, path.read_text(encoding="utf-8-sig")))
        return csv_texts, json_payloads

    if path.suffix.lower() == ".json":
        try:
            json_payloads.append((path.name, json.loads(path.read_text(encoding="utf-8"))))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            sys.exit(f"Error: couldn't read {path} as {label} JSON: {exc}")
        return csv_texts, json_payloads

    sys.exit(f"Error: unsupported {label} file type {path.suffix!r} (expected .zip, .csv, .json, or directory)")


def _gf_iter_sources(path: Path) -> tuple[list[tuple[str, str]], list[tuple[str, Any]]]:
    """Return (csv_texts, json_payloads) from a Google Takeout zip, directory, or single file."""
    return _iter_export_files(path, "Google Fit")


class _GfCandidate(NamedTuple):
    raw: dict[str, Any]
    day: str
    when: datetime | None = None
    seconds: float | None = None


def adapt_google_fit(path: Path) -> AdaptedImport:
    """Parse a Google Fit export from Google Takeout.

    Accepts a Takeout `.zip` archive, an extracted `Takeout/Fit/` directory,
    a `Daily activity metrics.csv` file, an `All Data/*.json` data-points file,
    or an `All Sessions/*.json` session file.

    All observations are validated through the canonical ingestion contract
    (ingest.normalize_batch) before daily aggregation, with source "Google Fit":
    - steps: from `com.google.step_count.delta` or CSV `Step count`
    - heart_rate: from `com.google.heart_rate.bpm` / `com.google.heart_rate.summary`
    - weight_kg: from `com.google.weight` or CSV `Average weight (kg)`
    - sleep_hours: from `com.google.sleep.segment` (asleep stages) or sleep sessions
    - workout_minutes: from `All Sessions` active sessions, `com.google.active_minutes`, or CSV `Move Minutes count`
    - water_ml: from `com.google.hydration` (liters converted to mL)
    """
    csv_texts, json_payloads = _gf_iter_sources(path)
    if not csv_texts and not json_payloads:
        raise RowError(f"no Google Fit CSV or JSON files found in {path}")

    primary_candidates: list[_GfCandidate] = []
    session_sleep_candidates: list[_GfCandidate] = []
    active_minutes_candidates: list[_GfCandidate] = []
    csv_candidates: list[_GfCandidate] = []
    unsupported_types: defaultdict[str, int] = defaultdict(int)
    skipped = 0

    def build_raw(metric: str, ts: str, value: float | int, unit: str, tz: str | None = None) -> dict[str, Any]:
        return {
            "metric": metric,
            "timestamp": ts,
            "value": value,
            "unit": unit,
            "source": _GOOGLE_FIT_SOURCE,
            "timezone": tz,
        }

    for name, payload in json_payloads:
        if not isinstance(payload, dict):
            continue
        # Case 1: All Data/*.json ("Data Points" or "point")
        points = payload.get("Data Points")
        if points is None:
            points = payload.get("point")
        if isinstance(points, list):
            for pt in points:
                if not isinstance(pt, dict):
                    skipped += 1
                    continue
                try:
                    dtype = pt.get("dataTypeName") or payload.get("dataSourceId") or ""
                    if ":" in dtype and not dtype.startswith("com.google."):
                        parts = dtype.split(":")
                        dtype = next((p for p in parts if p.startswith("com.google.")), dtype)
                    start_dt = _gf_nanos_to_dt(pt.get("startTimeNanos"), dtype or name)
                    day = start_dt.date().isoformat()
                    ts = start_dt.replace(tzinfo=None).isoformat()
                    tz = _format_utc_offset(start_dt.utcoffset())
                    val = _gf_extract_value(pt)

                    if dtype == "com.google.step_count.delta":
                        if val is None:
                            raise RowError("step_count.delta missing numeric value")
                        primary_candidates.append(
                            _GfCandidate(build_raw("steps", ts, int(round(val)), "count", tz), day)
                        )
                    elif dtype in ("com.google.heart_rate.bpm", "com.google.heart_rate.summary"):
                        if val is None:
                            raise RowError(f"{dtype} missing numeric value")
                        primary_candidates.append(
                            _GfCandidate(build_raw("heart_rate", ts, int(round(val)), "bpm", tz), day)
                        )
                    elif dtype == "com.google.weight":
                        if val is None:
                            raise RowError("weight missing numeric value")
                        primary_candidates.append(
                            _GfCandidate(build_raw("weight_kg", ts, round(val, 2), "kg", tz), day, when=start_dt)
                        )
                    elif dtype == "com.google.sleep.segment":
                        end_dt = _gf_nanos_to_dt(pt.get("endTimeNanos"), "sleep.segment end")
                        dur_s = (end_dt - start_dt).total_seconds()
                        if dur_s <= 0:
                            raise RowError("sleep.segment end before start")
                        stage = int(val) if val is not None else 2
                        if stage in _GF_ASLEEP_STAGES:
                            primary_candidates.append(
                                _GfCandidate(
                                    build_raw("sleep_hours", ts, round(dur_s / 3600, 2), "h", tz),
                                    day,
                                    seconds=dur_s,
                                )
                            )
                    elif dtype == "com.google.active_minutes":
                        if val is None:
                            raise RowError("active_minutes missing numeric value")
                        active_minutes_candidates.append(
                            _GfCandidate(build_raw("workout_minutes", ts, val, "min", tz), day)
                        )
                    elif dtype == "com.google.hydration":
                        if val is None:
                            raise RowError("hydration missing numeric value")
                        ml = val * 1000.0
                        primary_candidates.append(
                            _GfCandidate(build_raw("water_ml", ts, int(round(ml)), "mL", tz), day)
                        )
                    elif dtype:
                        unsupported_types[dtype] += 1
                except (TypeError, ValueError, RowError) as exc:
                    print(f"Skipping a Google Fit data point in {name}: {exc}", file=sys.stderr)
                    skipped += 1
            continue

        # Case 2: All Sessions/*.json
        if "fitnessActivity" in payload and ("startTime" in payload or "duration" in payload):
            try:
                activity = str(payload.get("fitnessActivity") or "").strip().lower()
                if activity in _GF_IGNORED_ACTIVITIES:
                    continue
                start_dt = _gf_iso_to_dt(payload.get("startTime"), f"{name} startTime")
                if payload.get("endTime"):
                    end_dt = _gf_iso_to_dt(payload["endTime"], f"{name} endTime")
                    dur_s = (end_dt - start_dt).total_seconds()
                elif isinstance(payload.get("duration"), str):
                    m = _GF_DURATION_RE.match(payload["duration"].strip())
                    if not m:
                        raise RowError(f"unparseable session duration {payload['duration']!r}")
                    dur_s = float(m.group(1))
                else:
                    raise RowError("session missing endTime and duration")
                if dur_s <= 0:
                    raise RowError("session duration must be positive")
                day = start_dt.date().isoformat()
                ts = start_dt.replace(tzinfo=None).isoformat()
                tz = _format_utc_offset(start_dt.utcoffset())
                if activity in _GF_SLEEP_ACTIVITIES:
                    session_sleep_candidates.append(
                        _GfCandidate(build_raw("sleep_hours", ts, round(dur_s / 3600, 2), "h", tz), day, seconds=dur_s)
                    )
                else:
                    mins = dur_s / 60
                    primary_candidates.append(
                        _GfCandidate(build_raw("workout_minutes", ts, int(round(mins)), "min", tz), day)
                    )
            except (TypeError, ValueError, RowError) as exc:
                print(f"Skipping a Google Fit session in {name}: {exc}", file=sys.stderr)
                skipped += 1

    # Case 3: Daily activity metrics / Daily aggregations CSV
    for name, text in csv_texts:
        stem = Path(name).stem
        fallback_day = stem if _GF_DATE_PREFIX_RE.match(stem) else None
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            continue
        for raw_row in reader:
            try:
                day = _gf_parse_csv_day(raw_row, fallback_day)
                lowered = {k.strip().lower(): (v or "").strip() for k, v in raw_row.items() if k}
                ts_noon = f"{day}T12:00:00"
                if lowered.get("step count"):
                    steps_val = _finite_float(lowered["step count"], f"{name} Step count")
                    csv_candidates.append(
                        _GfCandidate(build_raw("steps", ts_noon, int(round(steps_val)), "count"), day)
                    )
                weight_raw = (
                    lowered.get("average weight (kg)")
                    or lowered.get("max weight (kg)")
                    or lowered.get("min weight (kg)")
                )
                if weight_raw:
                    w_val = _finite_float(weight_raw, f"{name} Weight")
                    csv_candidates.append(_GfCandidate(build_raw("weight_kg", ts_noon, round(w_val, 2), "kg"), day))
                if lowered.get("move minutes count"):
                    mm_val = _finite_float(lowered["move minutes count"], f"{name} Move Minutes count")
                    csv_candidates.append(
                        _GfCandidate(build_raw("workout_minutes", ts_noon, int(round(mm_val)), "min"), day)
                    )
            except (TypeError, ValueError, RowError) as exc:
                print(f"Skipping a Google Fit CSV row in {name}: {exc}", file=sys.stderr)
                skipped += 1

    def validate_candidates(candidates: list[_GfCandidate]) -> list[tuple[_GfCandidate, CanonicalRecord]]:
        nonlocal skipped
        accepted, bad = _validate_record_observations(
            [c.raw for c in candidates],
            list(range(len(candidates))),
            lambda _idx, reason: print(f"Skipping a Google Fit record in {path}: {reason}", file=sys.stderr),
        )
        skipped += bad
        return [(candidates[pos], canonical) for pos, canonical in accepted]

    accepted_primary = validate_candidates(primary_candidates)
    accepted_session_sleep = validate_candidates(session_sleep_candidates)
    accepted_active_minutes = validate_candidates(active_minutes_candidates)
    accepted_csv = validate_candidates(csv_candidates)

    step_sum: dict[str, float] = defaultdict(float)
    heart_rate_readings: dict[str, list[float]] = defaultdict(list)
    weight_latest: dict[str, tuple[datetime, float]] = {}
    sleep_seconds: dict[str, float] = defaultdict(float)
    workout_minutes: dict[str, float] = defaultdict(float)
    water_ml_sum: dict[str, float] = defaultdict(float)
    raw_measurements: list[dict[str, Any]] = []
    canonical_records: list[CanonicalRecord] = []

    for cand, canonical in accepted_primary:
        day, value, metric = cand.day, canonical.value, canonical.metric
        canonical_records.append(canonical)
        raw_measurements.append(_canonical_to_raw(canonical))
        if metric == "steps":
            step_sum[day] += value
        elif metric == "heart_rate":
            heart_rate_readings[day].append(value)
        elif metric == "weight_kg":
            assert cand.when is not None
            prior = weight_latest.get(day)
            if prior is None or cand.when > prior[0]:
                weight_latest[day] = (cand.when, value)
        elif metric == "sleep_hours":
            assert cand.seconds is not None
            sleep_seconds[day] += cand.seconds
        elif metric == "workout_minutes":
            workout_minutes[day] += value
        elif metric == "water_ml":
            water_ml_sum[day] += value

    # Merge session/CSV fallbacks without double-counting All Data
    session_sleep_fallback: dict[str, float] = defaultdict(float)
    for cand, canonical in accepted_session_sleep:
        if cand.day not in sleep_seconds:
            assert cand.seconds is not None
            session_sleep_fallback[cand.day] += cand.seconds
            canonical_records.append(canonical)
    for day, dur_s in session_sleep_fallback.items():
        sleep_seconds[day] = dur_s
        raw_measurements.append(
            {
                "timestamp": f"{day}T12:00:00",
                "metric": "sleep_hours",
                "value": round(dur_s / 3600, 2),
                "unit": "h",
                "source": _GOOGLE_FIT_SOURCE,
            }
        )

    active_minutes_fallback: dict[str, float] = defaultdict(float)
    for cand, canonical in accepted_active_minutes:
        if cand.day not in workout_minutes:
            active_minutes_fallback[cand.day] += canonical.value
            canonical_records.append(canonical)
    for day, val in active_minutes_fallback.items():
        workout_minutes[day] = val
        raw_measurements.append(
            {
                "timestamp": f"{day}T12:00:00",
                "metric": "workout_minutes",
                "value": int(round(val)),
                "unit": "min",
                "source": _GOOGLE_FIT_SOURCE,
            }
        )

    csv_steps: dict[str, float] = defaultdict(float)
    csv_weight: dict[str, float] = {}
    csv_move_minutes: dict[str, float] = defaultdict(float)
    for cand, canonical in accepted_csv:
        day, value, metric = cand.day, canonical.value, canonical.metric
        if metric == "steps" and day not in step_sum:
            csv_steps[day] += value
            canonical_records.append(canonical)
        elif metric == "weight_kg" and day not in weight_latest:
            csv_weight[day] = value
            canonical_records.append(canonical)
        elif metric == "workout_minutes" and day not in workout_minutes:
            csv_move_minutes[day] += value
            canonical_records.append(canonical)

    for day, val in csv_steps.items():
        step_sum[day] = val
        raw_measurements.append(
            {
                "timestamp": f"{day}T12:00:00",
                "metric": "steps",
                "value": int(round(val)),
                "unit": "count",
                "source": _GOOGLE_FIT_SOURCE,
            }
        )
    for day, val in csv_weight.items():
        weight_latest[day] = (datetime.fromisoformat(f"{day}T12:00:00"), val)
        raw_measurements.append(
            {
                "timestamp": f"{day}T12:00:00",
                "metric": "weight_kg",
                "value": round(val, 2),
                "unit": "kg",
                "source": _GOOGLE_FIT_SOURCE,
            }
        )
    for day, val in csv_move_minutes.items():
        workout_minutes[day] = val
        raw_measurements.append(
            {
                "timestamp": f"{day}T12:00:00",
                "metric": "workout_minutes",
                "value": int(round(val)),
                "unit": "min",
                "source": _GOOGLE_FIT_SOURCE,
            }
        )

    all_days = (
        set(step_sum)
        | set(heart_rate_readings)
        | set(weight_latest)
        | set(sleep_seconds)
        | set(workout_minutes)
        | set(water_ml_sum)
    )
    present_columns = [
        col
        for col, has_data in (
            ("steps", bool(step_sum)),
            ("sleep_hours", bool(sleep_seconds)),
            ("heart_rate", bool(heart_rate_readings)),
            ("weight_kg", bool(weight_latest)),
            ("workout_minutes", bool(workout_minutes)),
            ("water_ml", bool(water_ml_sum)),
        )
        if has_data
    ]

    rows: list[dict[str, Any]] = []
    for day in sorted(all_days):
        row: dict[str, Any] = {"date": day}
        if day in step_sum:
            row["steps"] = int(round(step_sum[day]))
        if day in sleep_seconds:
            row["sleep_hours"] = round(sleep_seconds[day] / 3600, 2)
        if day in heart_rate_readings:
            readings = heart_rate_readings[day]
            row["heart_rate"] = int(round(sum(readings) / len(readings)))
        if day in weight_latest:
            row["weight_kg"] = round(weight_latest[day][1], 2)
        if day in workout_minutes:
            row["workout_minutes"] = int(round(workout_minutes[day]))
        if day in water_ml_sum:
            row["water_ml"] = int(round(water_ml_sum[day]))
        rows.append(row)

    return AdaptedImport(
        rows=rows,
        present_columns=present_columns,
        skipped=skipped,
        raw_measurements=raw_measurements,
        unsupported_types=dict(unsupported_types),
        canonical_records=canonical_records,
    )


_WALL_DATETIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S %z",
    "%Y-%m-%d %H:%M:%S",
    "%m/%d/%y %H:%M:%S",
    "%m/%d/%Y %H:%M:%S",
    "%Y-%m-%d",
    "%m/%d/%y",
    "%m/%d/%Y",
)


def _parse_wall_datetime(raw: Any, what: str) -> tuple[str, str | None]:
    """Parse an ISO 8601 or provider datetime string into (naive_local_iso, utc_offset_or_none)."""
    if not isinstance(raw, str) or not raw.strip():
        raise RowError(f"{what} is missing timestamp")
    text = raw.strip()
    with contextlib.suppress(ValueError):
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            tz = _format_utc_offset(dt.utcoffset())
            return dt.replace(tzinfo=None).isoformat(timespec="seconds"), tz
        return dt.isoformat(timespec="seconds"), None
    for fmt in _WALL_DATETIME_FORMATS:
        with contextlib.suppress(ValueError):
            dt = datetime.strptime(text, fmt)
            tz = _format_utc_offset(dt.utcoffset()) if dt.tzinfo is not None else None
            return dt.replace(tzinfo=None).isoformat(timespec="seconds"), tz
    raise RowError(f"{what} has unparseable timestamp {raw!r}")


def _rollup_canonical_records(
    canonical_records: Sequence[CanonicalRecord],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Aggregate accepted CanonicalRecords into daily rows and ordered present_columns."""
    by_day: dict[str, dict[str, list[tuple[str, int, float]]]] = defaultdict(lambda: defaultdict(list))
    present_set: set[str] = set()
    for idx, rec in enumerate(canonical_records):
        by_day[rec.timestamp[:10]][rec.metric].append((rec.timestamp, idx, rec.value))
        present_set.add(rec.metric)

    rows: list[dict[str, Any]] = []
    for day in sorted(by_day):
        day_metrics = by_day[day]
        row: dict[str, Any] = {"date": day}
        for key in METRIC_KEYS:
            items = day_metrics.get(key)
            if not items:
                continue
            defn = METRICS[key]
            if defn.aggregation == "sum":
                agg = sum(v for _, _, v in items)
            elif defn.aggregation == "mean":
                agg = sum(v for _, _, v in items) / len(items)
            else:
                _, _, agg = max(items, key=lambda item: (item[0], item[1]))
            if defn.value_type == "int":
                row[key] = int(round(agg))
            elif key == "hrv_ms":
                row[key] = round(agg, 1)
            else:
                row[key] = round(agg, 2)
        rows.append(row)

    present_columns = [key for key in METRIC_KEYS if key in present_set]
    return rows, present_columns


def _finalize_canonical_import(
    pending_raws: list[dict[str, Any]],
    pending_indices: list[int],
    skipped: int,
    unsupported_types: dict[str, int],
    label: str,
    path: Path,
) -> AdaptedImport:
    accepted, batch_skipped = _validate_record_observations(
        pending_raws,
        pending_indices,
        lambda _idx, reason: print(f"Skipping a {label} record in {path}: {reason}", file=sys.stderr),
    )
    skipped += batch_skipped
    canonical_records = [canonical for _, canonical in accepted]
    canonical_records.sort(key=lambda c: (c.timestamp, c.metric, c.value, c.source_record_id or ""))
    raw_measurements = [_canonical_to_raw(c) for c in canonical_records]
    rows, present_columns = _rollup_canonical_records(canonical_records)
    return AdaptedImport(
        rows=rows,
        present_columns=present_columns,
        skipped=skipped,
        raw_measurements=raw_measurements,
        unsupported_types=unsupported_types,
        canonical_records=canonical_records,
    )


_FITBIT_SOURCE = "Fitbit"
_FITBIT_LOG_PREFIX = "Fitbit"


def _fitbit_record_id(kind: str, raw_id: Any) -> str | None:
    if raw_id is None:
        return None
    rid = str(raw_id).strip()
    if not rid:
        return None
    value = f"{_FITBIT_LOG_PREFIX}/{kind}:{rid}"
    return value if len(value) <= MAX_TEXT_LENGTH else None


def _fitbit_record_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for key in ("records", "data", "activities", "sleep", "weight"):
            val = payload.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
        if any(k in payload for k in ("dateTime", "dateOfSleep", "activityName", "weight")):
            return [payload]
    return []


def adapt_fitbit(path: Path) -> AdaptedImport:
    """Parse a Fitbit Google Takeout export (.zip, extracted directory, .json, or .csv).

    Supports Fitbit Global Export JSON files (`steps-*.json`, `sleep-*.json`,
    `resting_heart_rate-*.json`, `heart_rate-*.json`, `weight-*.json`, `exercise-*.json`)
    as well as newer Google Health / Fitbit Takeout CSV summaries (`Daily Heart Rate
    Variability Summary*.csv`, `Heart Rate Variability Details*.csv`,
    `daily_resting_heart_rate.csv`).

    All observations are validated through the canonical ingestion contract
    (ingest.normalize_batch) before daily aggregation, with source "Fitbit".

    Real Fitbit exports repeat some sleep logs: the same logId appears in two files, identical except for
    Fitbit's rolling `thirtyDayAvgMinutes` figures. A sleep log whose measured fields (night, start, end,
    minutes asleep) repeat under its logId is counted once, so a night is not doubled. If those fields differ
    under one logId, both are kept, with a warning, since which version is right cannot be told from the file
    (the same policy as Apple Health). Minutes asleep are converted to hours without rounding each log, so a
    night split across several logs adds up exactly.
    """
    csv_texts, json_payloads = _iter_export_files(path, _FITBIT_SOURCE)
    if not csv_texts and not json_payloads:
        raise RowError(f"no Fitbit CSV or JSON files found in {path}")

    pending_raws: list[dict[str, Any]] = []
    pending_indices: list[int] = []
    skipped = 0
    unsupported_types: defaultdict[str, int] = defaultdict(int)
    next_rec_idx = 0
    # logId -> the measured fields of the first copy seen; see the docstring.
    seen_sleep_logs: dict[Any, tuple[Any, ...]] = {}
    conflicting_sleep_ids: set[str] = set()
    repeated_sleep_logs = 0

    def queue_obs(
        rec_idx: int,
        metric: str,
        ts: str,
        value: float | int,
        unit: str,
        tz: str | None = None,
        record_id: str | None = None,
        hrv: dict[str, str] | None = None,
    ) -> None:
        pending_raws.append(
            {
                "metric": metric,
                "timestamp": ts,
                "value": value,
                "unit": unit,
                "source": _FITBIT_SOURCE,
                "source_record_id": record_id,
                "timezone": tz,
                **(hrv or {}),
            }
        )
        pending_indices.append(rec_idx)

    for name, payload in json_payloads:
        low_name = name.lower()
        records = _fitbit_record_list(payload)
        for rec in records:
            rec_idx = next_rec_idx
            next_rec_idx += 1
            try:
                # 1. Sleep (sleep-*.json)
                if "dateOfSleep" in rec and "minutesAsleep" in rec:
                    day = rec.get("dateOfSleep")
                    if not isinstance(day, str) or len(day) != 10:
                        raise RowError(f"{name} sleep record missing valid dateOfSleep")
                    mins_asleep = _finite_float(rec["minutesAsleep"], f"{name} minutesAsleep")
                    if mins_asleep <= 0:
                        continue
                    log_id = rec.get("logId")
                    if log_id is not None:
                        measured = (day, rec.get("startTime"), rec.get("endTime"), mins_asleep)
                        first = seen_sleep_logs.setdefault(log_id, measured)
                        if first is not measured:
                            if first == measured:
                                repeated_sleep_logs += 1
                                continue
                            rid = _fitbit_record_id("sleep", log_id)
                            if rid is not None:
                                conflicting_sleep_ids.add(rid)
                            print(
                                f"Warning: {name} has sleep log {log_id!r} more than once with different "
                                "content; keeping both.",
                                file=sys.stderr,
                            )
                    end_raw = rec.get("endTime")
                    ts, tz = (
                        _parse_wall_datetime(end_raw, f"{name} endTime")
                        if isinstance(end_raw, str) and end_raw.strip()
                        else (f"{day}T12:00:00", None)
                    )
                    if ts[:10] != day:
                        ts = f"{day}T12:00:00"
                    queue_obs(
                        rec_idx,
                        "sleep_hours",
                        ts,
                        mins_asleep / 60.0,
                        "h",
                        tz=tz,
                        record_id=_fitbit_record_id("sleep", log_id),
                    )
                    continue

                # 2. Exercise (exercise-*.json)
                if "activityName" in rec and ("activeDuration" in rec or "duration" in rec):
                    dur_raw = rec.get("activeDuration")
                    if dur_raw is None or dur_raw == 0:
                        dur_raw = rec.get("duration")
                    dur_ms = _finite_float(dur_raw, f"{name} duration")
                    if dur_ms <= 0:
                        continue
                    start_raw = rec.get("startTime") or rec.get("originalStartTime")
                    ts, tz = _parse_wall_datetime(start_raw, f"{name} startTime")
                    queue_obs(
                        rec_idx,
                        "workout_minutes",
                        ts,
                        int(round(dur_ms / 60_000.0)),
                        "min",
                        tz=tz,
                        record_id=_fitbit_record_id("exercise", rec.get("logId")),
                    )
                    continue

                # 3. Weight (weight-*.json)
                if "weight" in rec and ("date" in rec or "dateTime" in rec):
                    date_part = rec.get("dateTime") or rec.get("date")
                    time_part = rec.get("time")
                    ts_input = (
                        f"{date_part} {time_part}"
                        if isinstance(date_part, str) and isinstance(time_part, str) and time_part.strip()
                        else date_part
                    )
                    ts, tz = _parse_wall_datetime(ts_input, f"{name} weight date")
                    raw_weight = _finite_float(rec["weight"], f"{name} weight")
                    unit_raw = str(rec.get("unit") or "kg").strip().lower()
                    weight_kg = _weight_to_kg(raw_weight, unit_raw, f"{name} weight")
                    queue_obs(
                        rec_idx,
                        "weight_kg",
                        ts,
                        round(weight_kg, 2),
                        "kg",
                        tz=tz,
                        record_id=_fitbit_record_id("weight", rec.get("logId")),
                    )
                    continue

                # 4. dateTime + value shapes (steps, resting_heart_rate, heart_rate, hrv)
                if "dateTime" in rec and "value" in rec:
                    ts, tz = _parse_wall_datetime(rec["dateTime"], f"{name} dateTime")
                    val = rec["value"]
                    if isinstance(val, dict):
                        if "bpm" in val:
                            bpm = _finite_float(val["bpm"], f"{name} bpm")
                            queue_obs(rec_idx, "heart_rate", ts, int(round(bpm)), "bpm", tz=tz)
                        elif "rmssd" in val:
                            rmssd = _finite_float(val["rmssd"], f"{name} rmssd")
                            queue_obs(
                                rec_idx, "hrv_ms", ts, round(rmssd, 1), "ms", tz=tz, hrv=_hrv("rmssd", "value.rmssd")
                            )
                        elif "value" in val:
                            rhr = _finite_float(val["value"], f"{name} resting_heart_rate")
                            if val.get("date") is None and rhr == 0:
                                continue
                            queue_obs(rec_idx, "resting_heart_rate", ts, int(round(rhr)), "bpm", tz=tz)
                        else:
                            unsupported_types[name] += 1
                    elif "resting_heart_rate" in low_name:
                        rhr = _finite_float(val, f"{name} resting_heart_rate")
                        if rhr == 0:
                            continue
                        queue_obs(rec_idx, "resting_heart_rate", ts, int(round(rhr)), "bpm", tz=tz)
                    elif "heart_rate" in low_name:
                        bpm = _finite_float(val, f"{name} heart_rate")
                        queue_obs(rec_idx, "heart_rate", ts, int(round(bpm)), "bpm", tz=tz)
                    elif "hrv" in low_name:
                        # A bare number in a file whose name mentions HRV: nothing in the record states which
                        # statistic it is, so it stays unknown rather than being called RMSSD.
                        hrv_value = _finite_float(val, f"{name} hrv")
                        queue_obs(rec_idx, "hrv_ms", ts, round(hrv_value, 1), "ms", tz=tz, hrv=_hrv("unknown", "value"))
                    else:
                        steps = _finite_float(val, f"{name} steps")
                        queue_obs(rec_idx, "steps", ts, int(round(steps)), "count", tz=tz)
                    continue

                unsupported_types[name] += 1
            except (TypeError, ValueError, RowError) as exc:
                print(f"Skipping a Fitbit record in {name}: {exc}", file=sys.stderr)
                skipped += 1

    for name, text in csv_texts:
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            continue
        for raw_row in reader:
            rec_idx = next_rec_idx
            next_rec_idx += 1
            try:
                lowered = {k.strip().lower(): (v or "").strip() for k, v in raw_row.items() if k}
                ts_raw = (
                    lowered.get("timestamp")
                    or lowered.get("datetime")
                    or lowered.get("date")
                    or lowered.get("dateofsleep")
                )
                if not ts_raw:
                    raise RowError(f"{name} CSV row missing timestamp/date")
                ts, tz = _parse_wall_datetime(ts_raw, f"{name} CSV timestamp")
                matched = False

                if lowered.get("rmssd"):
                    rmssd = _finite_float(lowered["rmssd"], f"{name} rmssd")
                    queue_obs(rec_idx, "hrv_ms", ts, round(rmssd, 1), "ms", tz=tz, hrv=_hrv("rmssd", "rmssd"))
                    matched = True

                rhr_raw = lowered.get("restingheartrate") or lowered.get("resting heart rate")
                if not rhr_raw and "resting" in name.lower() and lowered.get("value"):
                    rhr_raw = lowered["value"]
                if not rhr_raw and "resting" in name.lower() and lowered.get("bpm"):
                    rhr_raw = lowered["bpm"]
                if rhr_raw:
                    rhr = _finite_float(rhr_raw, f"{name} resting_heart_rate")
                    if rhr > 0:
                        queue_obs(rec_idx, "resting_heart_rate", ts, int(round(rhr)), "bpm", tz=tz)
                    matched = True

                if lowered.get("steps"):
                    steps = _finite_float(lowered["steps"], f"{name} steps")
                    queue_obs(rec_idx, "steps", ts, int(round(steps)), "count", tz=tz)
                    matched = True

                if lowered.get("minutes asleep"):
                    mins = _finite_float(lowered["minutes asleep"], f"{name} minutes asleep")
                    if mins > 0:
                        queue_obs(rec_idx, "sleep_hours", ts, round(mins / 60.0, 2), "h", tz=tz)
                    matched = True

                if not matched:
                    unsupported_types[name] += 1
            except (TypeError, ValueError, RowError) as exc:
                print(f"Skipping a Fitbit CSV row in {name}: {exc}", file=sys.stderr)
                skipped += 1

    if not pending_raws and skipped == 0:
        raise RowError(f"no recognized Fitbit records found in {path}")

    # An id shared by two versions of a sleep log does not identify either of them.
    for raw in pending_raws:
        if raw["source_record_id"] in conflicting_sleep_ids:
            raw["source_record_id"] = None
    if repeated_sleep_logs:
        print(f"Note: {path} repeats {repeated_sleep_logs} sleep log(s); each was counted once.", file=sys.stderr)

    return _finalize_canonical_import(pending_raws, pending_indices, skipped, dict(unsupported_types), "Fitbit", path)


_GARMIN_SOURCE = "Garmin"


def _garmin_epoch_to_local(
    raw_epoch: Any, offset_seconds: Any, what: str, *, is_millis: bool
) -> tuple[str, str | None]:
    val = _finite_float(raw_epoch, what)
    if val <= 0:
        raise RowError(f"{what} must be positive epoch timestamp, got {raw_epoch!r}")
    secs = val / 1000.0 if is_millis else val
    if offset_seconds is not None:
        offset_s = int(_finite_float(offset_seconds, f"{what} offset"))
        dt = datetime.fromtimestamp(secs + offset_s, tz=timezone.utc).replace(tzinfo=None)
        return dt.isoformat(timespec="seconds"), _format_utc_offset(timedelta(seconds=offset_s))
    dt = datetime.fromtimestamp(secs, tz=timezone.utc).astimezone()
    return dt.replace(tzinfo=None).isoformat(timespec="seconds"), _format_utc_offset(dt.utcoffset())


def _garmin_hms_to_minutes(raw: str, what: str) -> int:
    text = raw.strip()
    parts = text.split(":")
    if len(parts) == 3:
        h, m, s = (_finite_float(p, what) for p in parts)
        return int(round(h * 60.0 + m + s / 60.0))
    if len(parts) == 2:
        m, s = (_finite_float(p, what) for p in parts)
        return int(round(m + s / 60.0))
    raise RowError(f"{what} has unparseable duration {raw!r}")


def _garmin_extract_records(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        out: list[dict[str, Any]] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("summarizedActivitiesExport"), list):
                out.extend(r for r in item["summarizedActivitiesExport"] if isinstance(r, dict))
            else:
                out.append(item)
        return out
    if isinstance(payload, dict):
        for key in ("summarizedActivitiesExport", "records", "data", "userBioMetrics"):
            val = payload.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
        return [payload]
    return []


# Garmin HRV fields, in the order the adapter reads them. Only "rmssd" names its statistic.
_GARMIN_HRV_FIELDS = ("hrvValue", "rmssd", "lastNightAvg")


def adapt_garmin(path: Path) -> AdaptedImport:
    """Parse a Garmin Connect GDPR/bulk export (.zip, DI_CONNECT directory, .json, or .csv).

    Supports:
    - `UDSFile_*.json` daily wellness summaries (`totalSteps`, `restingHeartRate`)
    - `*_sleepData.json` sleep blocks (asleep stages summed into `sleep_hours`)
    - `*summarizedActivities.json` workouts (`workout_minutes`, `heart_rate`, `deviceName` source)
    - `*_wellnessActivities.json` / biometric records (`hrv_ms`, `weight_kg` from grams)
    - Garmin Connect `Activities.csv` (`Time` / `Moving Time` -> `workout_minutes`, `Avg HR` -> `heart_rate`)

    All observations are validated through `ingest.normalize_batch` with source "Garmin"
    (or activity `deviceName` when provided).
    """
    csv_texts, json_payloads = _iter_export_files(path, _GARMIN_SOURCE)
    if not csv_texts and not json_payloads:
        raise RowError(f"no Garmin CSV or JSON files found in {path}")

    pending_raws: list[dict[str, Any]] = []
    pending_indices: list[int] = []
    skipped = 0
    unsupported_types: defaultdict[str, int] = defaultdict(int)
    next_rec_idx = 0

    def queue_obs(
        rec_idx: int,
        metric: str,
        ts: str,
        value: float | int,
        unit: str,
        source: str = _GARMIN_SOURCE,
        tz: str | None = None,
        record_id: str | None = None,
        hrv: dict[str, str] | None = None,
        device_model: str | None = None,
    ) -> None:
        pending_raws.append(
            {
                "metric": metric,
                "timestamp": ts,
                "value": value,
                "unit": unit,
                "source": source,
                "source_record_id": record_id,
                "timezone": tz,
                "device_model": device_model,
                **(hrv or {}),
            }
        )
        pending_indices.append(rec_idx)

    for name, payload in json_payloads:
        for rec in _garmin_extract_records(payload):
            rec_idx = next_rec_idx
            next_rec_idx += 1
            try:
                raw_dto = rec.get("dailySleepDTO")
                inner: dict[str, Any] = raw_dto if isinstance(raw_dto, dict) else rec

                # 1. Sleep records (*_sleepData.json)
                if any(
                    k in inner
                    for k in (
                        "deepSleepSeconds",
                        "deepSleepDurationInSeconds",
                        "lightSleepSeconds",
                        "lightSleepDurationInSeconds",
                        "remSleepSeconds",
                        "remSleepDurationInSeconds",
                        "sleepTimeSeconds",
                    )
                ):
                    if str(inner.get("validation") or "").upper() == "OFF_WRIST":
                        continue
                    day = inner.get("calendarDate")
                    if not isinstance(day, str) or len(day) != 10:
                        raise RowError(f"{name} sleep record missing calendarDate")
                    stage_secs = 0.0
                    has_stages = False
                    for key in (
                        "deepSleepSeconds",
                        "deepSleepDurationInSeconds",
                        "lightSleepSeconds",
                        "lightSleepDurationInSeconds",
                        "remSleepSeconds",
                        "remSleepDurationInSeconds",
                    ):
                        if inner.get(key) is not None:
                            stage_secs += _finite_float(inner[key], f"{name} {key}")
                            has_stages = True
                    if not has_stages and inner.get("sleepTimeSeconds") is not None:
                        stage_secs = _finite_float(inner["sleepTimeSeconds"], f"{name} sleepTimeSeconds")
                    if stage_secs <= 0:
                        continue
                    offset = inner.get("startTimeOffsetInSeconds")
                    tz = (
                        _format_utc_offset(timedelta(seconds=int(offset))) if isinstance(offset, (int, float)) else None
                    )
                    sid = inner.get("id") or day
                    queue_obs(
                        rec_idx,
                        "sleep_hours",
                        f"{day}T12:00:00",
                        round(stage_secs / 3600.0, 2),
                        "h",
                        tz=tz,
                        record_id=f"Garmin/sleep:{sid}"[:MAX_TEXT_LENGTH],
                    )
                    continue

                # 2. Summarized activities (*summarizedActivities.json)
                if any(k in rec for k in ("activityId", "summaryId", "activityType")):
                    src = str(rec.get("deviceName") or "").strip() or _GARMIN_SOURCE
                    model = _device_model(rec.get("deviceName"))
                    offset = rec.get("startTimeOffsetInSeconds")
                    if rec.get("startTimeInSeconds") is not None:
                        ts, tz = _garmin_epoch_to_local(
                            rec["startTimeInSeconds"], offset, f"{name} startTimeInSeconds", is_millis=False
                        )
                    elif rec.get("beginTimestamp") is not None:
                        ts, tz = _garmin_epoch_to_local(
                            rec["beginTimestamp"], offset, f"{name} beginTimestamp", is_millis=True
                        )
                    elif rec.get("startTimeGmt") is not None:
                        if isinstance(rec["startTimeGmt"], (int, float)):
                            ts, tz = _garmin_epoch_to_local(
                                rec["startTimeGmt"], offset, f"{name} startTimeGmt", is_millis=True
                            )
                        else:
                            ts, tz = _parse_wall_datetime(rec["startTimeGmt"], f"{name} startTimeGmt")
                    elif rec.get("startTimeLocal") is not None:
                        ts, tz = _parse_wall_datetime(rec["startTimeLocal"], f"{name} startTimeLocal")
                    else:
                        raise RowError(f"{name} activity missing start timestamp")

                    if rec.get("durationInSeconds") is not None:
                        mins = int(round(_finite_float(rec["durationInSeconds"], f"{name} durationInSeconds") / 60.0))
                    elif rec.get("duration") is not None:
                        mins = int(round(_finite_float(rec["duration"], f"{name} duration") / 60_000.0))
                    else:
                        mins = 0
                    aid = rec.get("activityId") or rec.get("summaryId")
                    if mins > 0:
                        rid = f"Garmin/activity:{aid}"[:MAX_TEXT_LENGTH] if aid is not None else None
                        queue_obs(
                            rec_idx,
                            "workout_minutes",
                            ts,
                            mins,
                            "min",
                            source=src,
                            tz=tz,
                            record_id=rid,
                            device_model=model,
                        )
                    avg_hr = rec.get("averageHeartRateInBeatsPerMinute") or rec.get("averageHR") or rec.get("avgHr")
                    if avg_hr is not None:
                        hr_val = int(round(_finite_float(avg_hr, f"{name} avg_hr")))
                        hr_rid = f"Garmin/activity_hr:{aid}"[:MAX_TEXT_LENGTH] if aid is not None else None
                        queue_obs(
                            rec_idx,
                            "heart_rate",
                            ts,
                            hr_val,
                            "bpm",
                            source=src,
                            tz=tz,
                            record_id=hr_rid,
                            device_model=model,
                        )
                    continue

                # 3. Daily summaries (UDSFile_*.json)
                if "calendarDate" in rec and any(
                    k in rec for k in ("totalSteps", "restingHeartRate", "currentDayRestingHeartRate")
                ):
                    day_raw = rec.get("calendarDate")
                    day = day_raw.get("date") if isinstance(day_raw, dict) else day_raw
                    if not isinstance(day, str) or len(day) != 10:
                        raise RowError(f"{name} UDS summary missing calendarDate")
                    ts = f"{day}T12:00:00"
                    if rec.get("totalSteps") is not None:
                        steps = int(round(_finite_float(rec["totalSteps"], f"{name} totalSteps")))
                        queue_obs(rec_idx, "steps", ts, steps, "count", record_id=f"Garmin/uds_steps:{day}")
                    rhr_raw = rec.get("restingHeartRate")
                    if rhr_raw is None:
                        rhr_raw = rec.get("currentDayRestingHeartRate")
                    if rhr_raw is not None:
                        rhr = int(round(_finite_float(rhr_raw, f"{name} restingHeartRate")))
                        queue_obs(rec_idx, "resting_heart_rate", ts, rhr, "bpm", record_id=f"Garmin/uds_rhr:{day}")
                    continue

                # 4. Biometric / weight / wellness HRV records
                matched = False
                if rec.get("weight") is not None and (
                    rec.get("calendarDate") is not None or rec.get("timestampGMT") is not None
                ):
                    ts_raw = rec.get("calendarDate") if rec.get("calendarDate") is not None else rec.get("timestampGMT")
                    if isinstance(ts_raw, (int, float)):
                        ts, tz = _garmin_epoch_to_local(ts_raw, None, f"{name} weight timestampGMT", is_millis=True)
                    else:
                        ts, tz = _parse_wall_datetime(str(ts_raw), f"{name} weight timestamp")
                    raw_w = _finite_float(rec["weight"], f"{name} weight")
                    # Garmin biometric JSON stores weight in grams (e.g., 72500.0)
                    weight_kg = raw_w / 1000.0 if raw_w > 500 else raw_w
                    pk = rec.get("samplePk")
                    rid = f"Garmin/weight:{pk}"[:MAX_TEXT_LENGTH] if pk is not None else None
                    queue_obs(rec_idx, "weight_kg", ts, round(weight_kg, 2), "kg", tz=tz, record_id=rid)
                    matched = True

                # The first of these fields with a (truthy) value, in the order this adapter has always read them.
                # Only "rmssd" states its statistic; Garmin's "hrvValue" and "lastNightAvg" (HRV status) do not
                # name one in the export, so their values are kept as unknown rather than assumed to be RMSSD.
                hrv_field = next((k for k in _GARMIN_HRV_FIELDS if rec.get(k)), None)
                hrv_raw = rec.get(hrv_field) if hrv_field is not None else None
                if hrv_raw is not None and (rec.get("calendarDate") is not None or rec.get("startTimeGmt") is not None):
                    ts_raw = rec.get("startTimeGmt") if rec.get("startTimeGmt") is not None else rec.get("calendarDate")
                    if isinstance(ts_raw, (int, float)):
                        ts, tz = _garmin_epoch_to_local(ts_raw, None, f"{name} hrv startTimeGmt", is_millis=True)
                    else:
                        ts, tz = _parse_wall_datetime(str(ts_raw), f"{name} hrv timestamp")
                    hrv = _finite_float(hrv_raw, f"{name} hrv")
                    assert hrv_field is not None
                    algorithm = "rmssd" if hrv_field == "rmssd" else "unknown"
                    queue_obs(rec_idx, "hrv_ms", ts, round(hrv, 1), "ms", tz=tz, hrv=_hrv(algorithm, hrv_field))
                    matched = True

                if not matched:
                    unsupported_types[name] += 1
            except (TypeError, ValueError, RowError) as exc:
                print(f"Skipping a Garmin record in {name}: {exc}", file=sys.stderr)
                skipped += 1

    for name, text in csv_texts:
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            continue
        for raw_row in reader:
            rec_idx = next_rec_idx
            next_rec_idx += 1
            try:
                lowered = {k.strip().lower(): (v or "").strip() for k, v in raw_row.items() if k}
                date_raw = lowered.get("date")
                if not date_raw:
                    unsupported_types[name] += 1
                    continue
                ts, tz = _parse_wall_datetime(date_raw, f"{name} CSV Date")
                matched = False
                dur_raw = lowered.get("moving time") or lowered.get("time")
                if dur_raw and dur_raw != "--":
                    mins = _garmin_hms_to_minutes(dur_raw, f"{name} Time")
                    if mins > 0:
                        queue_obs(rec_idx, "workout_minutes", ts, mins, "min", tz=tz)
                    matched = True
                hr_raw = lowered.get("avg hr")
                if hr_raw and hr_raw != "--":
                    hr = int(round(_finite_float(hr_raw, f"{name} Avg HR")))
                    queue_obs(rec_idx, "heart_rate", ts, hr, "bpm", tz=tz)
                    matched = True
                if not matched:
                    unsupported_types[name] += 1
            except (TypeError, ValueError, RowError) as exc:
                print(f"Skipping a Garmin CSV row in {name}: {exc}", file=sys.stderr)
                skipped += 1

    if not pending_raws and skipped == 0:
        raise RowError(f"no recognized Garmin records found in {path}")

    return _finalize_canonical_import(pending_raws, pending_indices, skipped, dict(unsupported_types), "Garmin", path)


_HAE_SOURCE = "Health Auto Export"
_FL_OZ_TO_ML = 29.5735295625
_HAE_METRIC_MAP: dict[str, tuple[str, str]] = {
    "step_count": ("steps", "count"),
    "sleep_analysis": ("sleep_hours", "h"),
    "resting_heart_rate": ("resting_heart_rate", "bpm"),
    "heart_rate": ("heart_rate", "bpm"),
    "heart_rate_variability": ("hrv_ms", "ms"),
    "weight_body_mass": ("weight_kg", "kg"),
    "body_mass": ("weight_kg", "kg"),
    "apple_exercise_time": ("workout_minutes", "min"),
    "dietary_water": ("water_ml", "mL"),
}


def _hae_convert_value(canonical_metric: str, val: float, unit_raw: str, what: str) -> float | int:
    unit = unit_raw.strip().lower()
    if canonical_metric == "weight_kg":
        return round(_weight_to_kg(val, unit, what), 2)
    if canonical_metric == "water_ml":
        if unit in _LITER_UNITS:
            return int(round(val * 1000.0))
        if unit in {"fl_oz_us", "fl oz", "fl_oz", "oz"}:
            return int(round(val * _FL_OZ_TO_ML))
        if unit in _ML_UNITS:
            return int(round(val))
        raise RowError(f"{what} has unsupported water unit {unit_raw!r}")
    if canonical_metric in {"steps", "resting_heart_rate", "heart_rate", "workout_minutes"}:
        return int(round(val))
    if canonical_metric == "hrv_ms":
        return round(val, 1)
    return round(val, 2)


def adapt_health_auto_export(path: Path) -> AdaptedImport:
    """Parse JSON produced by the iOS Health Auto Export app (`--source health-auto-export`).

    Reads `{"data": {"metrics": [...], "workouts": [...]}}` payloads. Maps supported
    HealthKit snake_case metrics (`step_count`, `sleep_analysis`, `resting_heart_rate`,
    `heart_rate`, `heart_rate_variability`, `weight_body_mass`/`body_mass`,
    `apple_exercise_time`, `dietary_water`) and `workouts`, preserves per-sample
    `source` and UTC offset, and deduplicates `apple_exercise_time` against `workouts`
    when both exist for the same day.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        sys.exit(f"Error: couldn't read {path} as Health Auto Export JSON: {exc}")

    if not isinstance(payload, dict):
        raise RowError("Health Auto Export JSON root must be an object")
    raw_data = payload.get("data")
    root: dict[str, Any] = raw_data if isinstance(raw_data, dict) else payload
    metrics_list = root.get("metrics") or []
    workouts_list = root.get("workouts") or []
    if not isinstance(metrics_list, list) or not isinstance(workouts_list, list):
        raise RowError("Health Auto Export JSON must contain 'metrics' and/or 'workouts' arrays")
    if not metrics_list and not workouts_list:
        raise RowError(f"no metrics or workouts found in Health Auto Export file {path}")

    pending_raws: list[dict[str, Any]] = []
    pending_indices: list[int] = []
    exercise_time_candidates: list[dict[str, Any]] = []
    skipped = 0
    unsupported_types: defaultdict[str, int] = defaultdict(int)
    next_rec_idx = 0

    for workout in workouts_list:
        rec_idx = next_rec_idx
        next_rec_idx += 1
        if not isinstance(workout, dict):
            skipped += 1
            continue
        try:
            start_raw = workout.get("start") or workout.get("date")
            ts, tz = _parse_wall_datetime(start_raw, "Health Auto Export workout start")
            dur_s = _finite_float(workout.get("duration"), "Health Auto Export workout duration")
            if dur_s <= 0:
                continue
            src_obj = workout.get("source")
            if isinstance(src_obj, dict):
                src = str(src_obj.get("name") or "").strip() or _HAE_SOURCE
            elif isinstance(src_obj, str):
                src = src_obj.strip() or _HAE_SOURCE
            else:
                src = _HAE_SOURCE
            wid = workout.get("id")
            rid = f"HealthAutoExport/workout:{wid}"[:MAX_TEXT_LENGTH] if isinstance(wid, str) and wid.strip() else None
            pending_raws.append(
                {
                    "metric": "workout_minutes",
                    "timestamp": ts,
                    "value": int(round(dur_s / 60.0)),
                    "unit": "min",
                    "source": src,
                    "source_record_id": rid,
                    "timezone": tz,
                }
            )
            pending_indices.append(rec_idx)
        except (TypeError, ValueError, RowError) as exc:
            print(f"Skipping a Health Auto Export workout in {path}: {exc}", file=sys.stderr)
            skipped += 1

    for block in metrics_list:
        if not isinstance(block, dict):
            skipped += 1
            continue
        m_name = str(block.get("name") or "").strip().lower()
        unit_default = str(block.get("units") or "")
        samples = block.get("data")
        if not isinstance(samples, list):
            continue
        mapped = _HAE_METRIC_MAP.get(m_name)
        if mapped is None:
            if m_name:
                unsupported_types[m_name] += len(samples)
            continue
        canonical_metric, canonical_unit = mapped

        for sample in samples:
            rec_idx = next_rec_idx
            next_rec_idx += 1
            if not isinstance(sample, dict):
                skipped += 1
                continue
            try:
                ts, tz = _parse_wall_datetime(sample.get("date"), f"{m_name} date")
                src = str(sample.get("source") or "").strip() or _HAE_SOURCE
                if canonical_metric == "sleep_hours":
                    raw_val = sample.get("qty")
                    if raw_val is None:
                        raw_val = sample.get("totalSleep")
                    if raw_val is None:
                        raw_val = sample.get("asleep")
                    if raw_val is None and any(k in sample for k in ("core", "deep", "rem")):
                        raw_val = sum(
                            _finite_float(sample.get(k) or 0.0, f"{m_name} {k}") for k in ("core", "deep", "rem")
                        )
                    val = _finite_float(raw_val, f"{m_name} sleep value")
                    if unit_default.strip().lower() in {"min", "minute", "minutes"}:
                        val = val / 60.0
                    elif unit_default.strip().lower() in {"s", "sec", "second", "seconds"}:
                        val = val / 3600.0
                else:
                    val = _finite_float(sample.get("qty"), f"{m_name} qty")

                converted = _hae_convert_value(canonical_metric, val, unit_default, m_name)
                obs = {
                    "metric": canonical_metric,
                    "timestamp": ts,
                    "value": converted,
                    "unit": canonical_unit,
                    "source": src,
                    "timezone": tz,
                }
                if canonical_metric == "hrv_ms":
                    # heart_rate_variability is HealthKit's HRV sample, whose only type is
                    # HKQuantityTypeIdentifierHeartRateVariabilitySDNN.
                    obs.update(_hrv("sdnn", m_name))
                if m_name == "apple_exercise_time":
                    exercise_time_candidates.append(obs)
                else:
                    pending_raws.append(obs)
                    pending_indices.append(rec_idx)
            except (TypeError, ValueError, RowError) as exc:
                print(f"Skipping a Health Auto Export sample ({m_name}) in {path}: {exc}", file=sys.stderr)
                skipped += 1

    accepted_primary, primary_skipped = _validate_record_observations(
        pending_raws,
        pending_indices,
        lambda _idx, reason: print(f"Skipping a {_HAE_SOURCE} record in {path}: {reason}", file=sys.stderr),
    )
    skipped += primary_skipped
    accepted_workout_days = {
        canonical.timestamp[:10] for _, canonical in accepted_primary if canonical.metric == "workout_minutes"
    }

    fallback_raws = [obs for obs in exercise_time_candidates if obs["timestamp"][:10] not in accepted_workout_days]
    accepted_fallback, fallback_skipped = _validate_record_observations(
        fallback_raws,
        list(range(len(fallback_raws))),
        lambda _idx, reason: print(f"Skipping a {_HAE_SOURCE} record in {path}: {reason}", file=sys.stderr),
    )
    skipped += fallback_skipped

    canonical_records = [canonical for _, canonical in accepted_primary] + [
        canonical for _, canonical in accepted_fallback
    ]
    canonical_records.sort(key=lambda c: (c.timestamp, c.metric, c.value, c.source_record_id or ""))
    raw_measurements = [_canonical_to_raw(c) for c in canonical_records]
    rows, present_columns = _rollup_canonical_records(canonical_records)
    return AdaptedImport(
        rows=rows,
        present_columns=present_columns,
        skipped=skipped,
        raw_measurements=raw_measurements,
        unsupported_types=dict(unsupported_types),
        canonical_records=canonical_records,
    )


_HEALTHSAVE_SOURCE = "HealthSave"
_HEALTHSAVE_DAY_TOTAL_SOURCE = "Total (deduplicated)"
_HEALTHSAVE_METRIC_MAP: dict[str, tuple[str, str]] = {
    "step_count": ("steps", "count"),
    "sleep_total": ("sleep_hours", "h"),
    "resting_heart_rate": ("resting_heart_rate", "bpm"),
    "heart_rate": ("heart_rate", "bpm"),
    "heart_rate_variability": ("hrv_ms", "ms"),
    "body_mass": ("weight_kg", "kg"),
    "workout_duration": ("workout_minutes", "min"),
    "apple_exercise_time": ("workout_minutes", "min"),
    "dietary_water": ("water_ml", "mL"),
}
_HEALTHSAVE_DAY_TOTAL_METRICS = frozenset({"step_count", "dietary_water", "apple_exercise_time"})


def _read_healthsave_rows(path: Path) -> list[Any]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        sys.exit(f"Error: couldn't read {path} as a HealthSave export: {exc}")
    if text.lstrip().startswith("["):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            sys.exit(f"Error: couldn't read {path} as HealthSave JSON: {exc}")
        if not isinstance(payload, list):
            raise RowError("HealthSave JSON root must be an array of rows")
        return payload
    reader = csv.DictReader(io.StringIO(text))
    required = {"Date", "Metric", "Value", "Unit", "Source"}
    if not reader.fieldnames or not required.issubset(reader.fieldnames):
        raise RowError(f"{path} is not a HealthSave CSV (expected columns {', '.join(sorted(required))})")
    return [{key.lower(): value for key, value in row.items() if key in required} for row in reader]


def adapt_healthsave(path: Path) -> AdaptedImport:
    """Parse a CSV or JSON file exported by the iOS HealthSave app (`--source healthsave`).

    Both formats hold one row per value: CSV columns `Date,Metric,Value,Unit,Source` (later columns are
    ignored) or a JSON array of `{"date", "metric", "value", "unit", "source"}` objects. `Date` is ISO 8601
    with a UTC offset or `Z`. Maps `step_count`, `sleep_total` (one row per night, already merged across
    stages and sources), `resting_heart_rate`, `heart_rate`, `heart_rate_variability` (SDNN), `body_mass`,
    `workout_duration`, `apple_exercise_time` and `dietary_water`. Day-total metrics are exported as a
    `Total (deduplicated)` row plus one row per source; only the total is kept where one exists, so a day is
    not counted twice. `apple_exercise_time` is used only on days without an accepted workout.
    """
    rows = _read_healthsave_rows(path)
    if not rows:
        raise RowError(f"no rows found in HealthSave file {path}")

    candidates: list[tuple[int, dict[str, Any]]] = []
    skipped = 0
    unsupported_types: defaultdict[str, int] = defaultdict(int)
    for rec_idx, row in enumerate(rows):
        if not isinstance(row, dict):
            skipped += 1
            continue
        name = str(row.get("metric") or "").strip().lower()
        mapped = _HEALTHSAVE_METRIC_MAP.get(name)
        if mapped is None:
            if name:
                unsupported_types[name] += 1
            continue
        canonical_metric, canonical_unit = mapped
        try:
            ts, tz = _parse_wall_datetime(row.get("date"), f"HealthSave {name} date")
            val = _finite_float(row.get("value"), f"HealthSave {name} value")
            src = str(row.get("source") or "").strip() or _HEALTHSAVE_SOURCE
            if name == "workout_duration":
                src = re.sub(r" \([^()]*\)$", "", src) or _HEALTHSAVE_SOURCE
            obs: dict[str, Any] = {
                "metric": canonical_metric,
                "timestamp": ts,
                "value": _hae_convert_value(canonical_metric, val, str(row.get("unit") or ""), name),
                "unit": canonical_unit,
                "source": src,
                "timezone": tz,
                "healthsave_metric": name,
            }
            if canonical_metric == "hrv_ms":
                # HealthSave exports HealthKit's HRV, whose only type is
                # HKQuantityTypeIdentifierHeartRateVariabilitySDNN.
                obs.update(_hrv("sdnn", name))
            candidates.append((rec_idx, obs))
        except (TypeError, ValueError, RowError) as exc:
            print(f"Skipping a HealthSave row ({name}) in {path}: {exc}", file=sys.stderr)
            skipped += 1

    totals = {
        (obs["healthsave_metric"], obs["timestamp"][:10])
        for _, obs in candidates
        if obs["source"] == _HEALTHSAVE_DAY_TOTAL_SOURCE
    }
    pending_raws: list[dict[str, Any]] = []
    pending_indices: list[int] = []
    exercise_time_candidates: list[dict[str, Any]] = []
    for rec_idx, obs in candidates:
        name = obs.pop("healthsave_metric")
        if (
            name in _HEALTHSAVE_DAY_TOTAL_METRICS
            and (name, obs["timestamp"][:10]) in totals
            and obs["source"] != _HEALTHSAVE_DAY_TOTAL_SOURCE
        ):
            continue
        if name == "apple_exercise_time":
            exercise_time_candidates.append(obs)
        else:
            pending_raws.append(obs)
            pending_indices.append(rec_idx)

    if not pending_raws and not exercise_time_candidates and skipped == 0:
        raise RowError(f"no supported metrics found in HealthSave file {path}")

    def report(_idx: int, reason: str) -> None:
        print(f"Skipping a {_HEALTHSAVE_SOURCE} record in {path}: {reason}", file=sys.stderr)

    accepted_primary, primary_skipped = _validate_record_observations(pending_raws, pending_indices, report)
    accepted_workout_days = {c.timestamp[:10] for _, c in accepted_primary if c.metric == "workout_minutes"}
    fallback_raws = [obs for obs in exercise_time_candidates if obs["timestamp"][:10] not in accepted_workout_days]
    accepted_fallback, fallback_skipped = _validate_record_observations(
        fallback_raws, list(range(len(fallback_raws))), report
    )
    skipped += primary_skipped + fallback_skipped

    canonical_records = [c for _, c in accepted_primary] + [c for _, c in accepted_fallback]
    canonical_records.sort(key=lambda c: (c.timestamp, c.metric, c.value, c.source or ""))
    rows_out, present_columns = _rollup_canonical_records(canonical_records)
    return AdaptedImport(
        rows=rows_out,
        present_columns=present_columns,
        skipped=skipped,
        raw_measurements=[_canonical_to_raw(c) for c in canonical_records],
        unsupported_types=dict(unsupported_types),
        canonical_records=canonical_records,
    )


_OPENHOOP_SOURCE = "OpenHoop"
# OpenHoop metric key -> (canonical metric, the unit the file must declare for it). Every other metric the file
# defines (readiness, load, blood oxygen, ...) has no canonical equivalent and is reported as unsupported.
_OPENHOOP_METRIC_MAP: dict[str, tuple[str, str]] = {
    "steps": ("steps", "steps"),
    "time_asleep": ("sleep_hours", "minutes"),
    "resting_heart_rate": ("resting_heart_rate", "bpm"),
    "hrv": ("hrv_ms", "ms"),
}


def _openhoop_day(entry: Any) -> str:
    day = entry.get("day") if isinstance(entry, dict) else None
    if not isinstance(day, str) or not _GF_DATE_PREFIX_RE.match(day):
        raise RowError(f"OpenHoop day has no YYYY-MM-DD date: {day!r}")
    return day


def _openhoop_observation(day: str, key: str, raw: Any) -> dict[str, Any]:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise RowError(f"OpenHoop {key} on {day} has non-numeric value {raw!r}")
    canonical_metric, _ = _OPENHOOP_METRIC_MAP[key]
    value = _finite_float(raw, f"OpenHoop {key} on {day}")
    if canonical_metric == "sleep_hours":
        value = round(value / 60, 2)
    obs: dict[str, Any] = {
        "metric": canonical_metric,
        "timestamp": f"{day}T12:00:00",
        "value": value if METRICS[canonical_metric].value_type == "float" else int(round(value)),
        "unit": METRICS[canonical_metric].unit,
        "source": _OPENHOOP_SOURCE,
        "source_type": "wearable",
        "source_record_id": f"OpenHoop/{key}:{day}",
    }
    if canonical_metric == "hrv_ms":
        # OpenHoop defines its hrv metric as RMSSD during sleep.
        obs.update(_hrv("rmssd", key))
    return obs


def adapt_openhoop(path: Path) -> AdaptedImport:
    """Parse the day export of OpenHoop, an open source app for WHOOP 5.0 and MG bands (`--source openhoop`).

    Reads `openhoop_days.json`: `{"metrics": {key: {"name", "unit", ...}}, "days": [{"day", key: value or null,
    "reasons", "flags"}]}`. Maps `steps`, `time_asleep` (minutes to hours; the main night, naps not counted),
    `resting_heart_rate` and `hrv` (RMSSD). `day` is already the user's local day, and for sleep the day the night
    ended on; the file has no time of day, so each value is stored at noon.

    - null means "not measured" (the export says why in `reasons`): it is left out, never read as zero.
    - A mapped metric whose declared unit is not the expected one is refused for the whole file, not converted.
    - Every other metric the file defines is counted in `unsupported_types`, once per day that has a value.
    - A day listed twice is kept once, so its steps and sleep are not added together.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        sys.exit(f"Error: couldn't read {path} as an OpenHoop day export: {exc}")

    definitions = payload.get("metrics") if isinstance(payload, dict) else None
    days = payload.get("days") if isinstance(payload, dict) else None
    if not isinstance(definitions, dict) or not isinstance(days, list):
        raise RowError(f"{path} is not an OpenHoop day export (expected 'metrics' and 'days')")
    if not days:
        raise RowError(f"no days found in OpenHoop file {path}")
    for key, (_, expected_unit) in _OPENHOOP_METRIC_MAP.items():
        definition = definitions.get(key)
        unit = definition.get("unit") if isinstance(definition, dict) else None
        if unit != expected_unit:
            raise RowError(f"OpenHoop {key} must be in {expected_unit}, but {path} declares {unit!r}")

    pending_raws: list[dict[str, Any]] = []
    pending_indices: list[int] = []
    skipped = 0
    unsupported_types: defaultdict[str, int] = defaultdict(int)
    seen_days: set[str] = set()
    for entry in days:
        try:
            day = _openhoop_day(entry)
            if day in seen_days:
                raise RowError(f"OpenHoop day {day} is listed more than once")
        except RowError as exc:
            print(f"Skipping an OpenHoop day in {path}: {exc}", file=sys.stderr)
            skipped += 1
            continue
        seen_days.add(day)
        for key in definitions:
            raw = entry.get(key)
            if raw is None:
                continue
            if key not in _OPENHOOP_METRIC_MAP:
                unsupported_types[key] += 1
                continue
            try:
                obs = _openhoop_observation(day, key, raw)
            except RowError as exc:
                print(f"Skipping an OpenHoop value in {path}: {exc}", file=sys.stderr)
                skipped += 1
                continue
            pending_indices.append(len(pending_raws))
            pending_raws.append(obs)

    return _finalize_canonical_import(
        pending_raws, pending_indices, skipped, dict(unsupported_types), _OPENHOOP_SOURCE, path
    )


def detect_adapter(path: Path) -> str:
    """Best-effort guess at which adapter a source file needs, by file
    extension (or zip contents for an Apple Health export.zip). Only used for
    --source auto (the CLI default) — an explicit --source always wins over
    this. JSON sources require an explicit --source (e.g. --source whoop or
    --source oura).
    """
    suffix = path.suffix.lower()
    if suffix == ".xml":
        return "apple-health"
    if suffix == ".zip":
        try:
            with zipfile.ZipFile(path) as zf:
                if _find_apple_health_zip_member(zf.namelist()) is not None:
                    return "apple-health"
        except (OSError, zipfile.BadZipFile):
            pass
    return "csv"


ADAPTERS: dict[str, Callable[[Path], AdaptedImport]] = {
    "apple-health": adapt_apple_health,
    "health-connect": adapt_health_connect,
    "google-fit": adapt_google_fit,
    "whoop": adapt_whoop,
    "oura": adapt_oura,
    "fitbit": adapt_fitbit,
    "garmin": adapt_garmin,
    "health-auto-export": adapt_health_auto_export,
    "healthsave": adapt_healthsave,
    "openhoop": adapt_openhoop,
}
