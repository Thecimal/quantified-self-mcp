#!/usr/bin/env python3
"""Sanitize a health export before sharing a sample in a public issue.

Best effort, standard library only. It:
  * shifts every YYYY-MM-DD date by the same whole number of weeks
    (time of day, UTC offset and weekday are preserved)
  * drops device strings, metadata entries and obvious personal fields
  * replaces source names (e.g. "Jane's iPhone") with "Source 1", "Source 2"
  * pseudonymizes record ids consistently so deduplication still behaves
  * keeps only chosen metric types and a date range (Apple Health XML)

It is NOT a guarantee of anonymity. Read the output before you post it.

Examples:
  sanitize_export.py export.xml -o sample.xml \\
      --types HeartRateVariability --start 2026-01-01 --end 2026-01-07
  sanitize_export.py whoop.json -o sample.json
  sanitize_export.py data.csv -o sample.csv --drop-columns email name
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import re
import secrets
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

DATE_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
ISO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ID_KEY_RE = re.compile(r"(^|_)id$", re.IGNORECASE)
PERSONAL_KEYS = {
    "email",
    "first_name",
    "last_name",
    "username",
    "user_name",
    "birthday",
    "birth_date",
    "date_of_birth",
    "phone",
    "phone_number",
}
APPLE_TOP_LEVEL = ("Record", "Workout")


def shift_dates(text: str, days: int) -> str:
    """Shift every YYYY-MM-DD in text; leave time and offset untouched."""

    def repl(match: re.Match[str]) -> str:
        try:
            shifted = date(*(int(g) for g in match.groups())) + timedelta(days=days)
        except (ValueError, OverflowError):
            return match.group(0)
        return shifted.isoformat()

    return DATE_RE.sub(repl, text)


def pick_shift(requested: int | None) -> int:
    if requested is not None:
        return requested
    # Negative so shifted data stays in the past; multiple of 7 keeps weekdays.
    return -7 * random.SystemRandom().randint(52, 156)


# ------------------------------------------------------------- Apple Health
def _label(elem: ET.Element) -> str:
    parts = (elem.tag, elem.get("type"), elem.get("workoutActivityType"))
    return " ".join(p for p in parts if p)


def _wanted(elem: ET.Element, types: list[str], start: str, end: str) -> bool:
    if types:
        label = _label(elem).lower()
        if not any(t.lower() in label for t in types):
            return False
    day = (elem.get("startDate") or "")[:10]
    if start and day < start:
        return False
    return not (end and day > end)


def _scrub_apple(elem, days, alias, keep_metadata) -> None:
    for node in list(elem.iter()):
        if not keep_metadata:
            for child in list(node):
                if child.tag == "MetadataEntry":
                    node.remove(child)
        for key in list(node.attrib):
            value = node.attrib[key]
            if key == "device":
                del node.attrib[key]
            elif key == "sourceName":
                node.attrib[key] = alias(value)
            else:
                node.attrib[key] = shift_dates(value, days)


def sanitize_apple(src: Path, dst: Path, args, days: int) -> Counter:
    sources: dict[str, str] = {}

    def alias(name: str) -> str:
        if args.keep_sources:
            return name
        return sources.setdefault(name, f"Source {len(sources) + 1}")

    kept: Counter = Counter()
    depth = 0
    root = None
    with dst.open("w", encoding="utf-8") as out:
        out.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        out.write('<HealthData locale="en_US">\n')
        for event, elem in ET.iterparse(src, events=("start", "end")):
            if event == "start":
                depth += 1
                if root is None:
                    root = elem
                continue
            if (
                depth == 2
                and elem.tag in APPLE_TOP_LEVEL
                and _wanted(elem, args.types, args.start, args.end)
            ):
                _scrub_apple(elem, days, alias, args.keep_metadata)
                elem.tail = None
                out.write(ET.tostring(elem, encoding="unicode") + "\n")
                kept[elem.get("type") or elem.get("workoutActivityType") or elem.tag] += 1
            depth -= 1
            if depth == 1 and root is not None:
                root.clear()  # free memory: exports can be gigabytes
        out.write("</HealthData>\n")
    return kept


# --------------------------------------------------------------------- JSON
def _pseudo_id(value, salt: str):
    digest = hashlib.sha256(f"{salt}:{value}".encode()).hexdigest()
    if isinstance(value, int):
        return int(digest[:12], 16) % 1_000_000_000
    return digest[: max(8, min(len(str(value)), 32))]


def _scrub_json(node, days: int, drop: set[str], salt: str):
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key.lower() in drop:
                continue
            is_scalar_id = isinstance(value, (str, int)) and not isinstance(value, bool)
            if ID_KEY_RE.search(key) and is_scalar_id:
                out[key] = _pseudo_id(value, salt)
            else:
                out[key] = _scrub_json(value, days, drop, salt)
        return out
    if isinstance(node, list):
        return [_scrub_json(item, days, drop, salt) for item in node]
    if isinstance(node, str):
        return shift_dates(node, days)
    return node


def sanitize_json(src: Path, dst: Path, args, days: int) -> Counter:
    data = json.loads(src.read_text(encoding="utf-8"))
    drop = PERSONAL_KEYS | {k.lower() for k in args.drop_keys}
    clean = _scrub_json(data, days, drop, secrets.token_hex(8))
    dst.write_text(json.dumps(clean, indent=2, ensure_ascii=False), encoding="utf-8")
    return Counter({"top-level items": len(data) if hasattr(data, "__len__") else 1})


# ---------------------------------------------------------------------- CSV
def sanitize_csv(src: Path, dst: Path, args, days: int) -> Counter:
    drop = {c.lower() for c in args.drop_columns} | PERSONAL_KEYS
    rows = 0
    with (
        src.open(newline="", encoding="utf-8-sig") as fin,
        dst.open("w", newline="", encoding="utf-8") as fout,
    ):
        reader = csv.DictReader(fin)
        fields = [f for f in (reader.fieldnames or []) if f.lower() not in drop]
        writer = csv.DictWriter(fout, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in reader:
            writer.writerow({f: shift_dates(row.get(f) or "", days) for f in fields})
            rows += 1
    return Counter({"rows": rows})


HANDLERS = {".xml": sanitize_apple, ".json": sanitize_json, ".csv": sanitize_csv}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("input", type=Path)
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("--types", nargs="*", default=[], metavar="TEXT",
                        help="Apple: keep records whose type contains any TEXT")
    parser.add_argument("--start", default="", help="Apple: first day kept (YYYY-MM-DD)")
    parser.add_argument("--end", default="", help="Apple: last day kept (YYYY-MM-DD)")
    parser.add_argument("--shift-days", type=int, help="override the random shift")
    parser.add_argument("--keep-sources", action="store_true",
                        help="Apple: keep real source names (may contain your name)")
    parser.add_argument("--keep-metadata", action="store_true",
                        help="Apple: keep MetadataEntry (e.g. time zone); review it")
    parser.add_argument("--drop-keys", nargs="*", default=[], help="JSON keys to drop")
    parser.add_argument("--drop-columns", nargs="*", default=[], help="CSV columns to drop")
    args = parser.parse_args(argv)

    for label, value in (("--start", args.start), ("--end", args.end)):
        if value and not ISO_DAY_RE.match(value):
            parser.error(f"{label} must look like YYYY-MM-DD")
    handler = HANDLERS.get(args.input.suffix.lower())
    if handler is None:
        parser.error("input must be .xml (Apple Health), .json or .csv")
    if args.input.resolve() == args.output.resolve():
        parser.error("output must be a different file than input")

    days = pick_shift(args.shift_days)
    if days % 7:
        print("warning: shift is not a multiple of 7; weekdays will change",
              file=sys.stderr)
    kept = handler(args.input, args.output, args, days)

    print(f"Wrote {args.output}", file=sys.stderr)
    for name, count in kept.most_common():
        print(f"  {count:>8}  {name}", file=sys.stderr)
    print(f"Dates shifted by {days} days. Keep that number private.", file=sys.stderr)
    print("Read the output before posting: this is best effort, not anonymity.",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
