#!/usr/bin/env python3
"""Download PMData's Fitbit files for the real-data tests (tests/test_real_data_pmdata.py).

PMData (Thambawita et al., "PMData: a sports logging dataset", ACM MMSys 2020,
https://doi.org/10.1145/3339825.3394926) holds real Fitbit Versa 2 exports from 16 people. This script fetches
only the Fitbit files the importer reads (steps, resting heart rate, sleep, exercise; per-second heart rate,
~100 MB per person, only with --heart-rate) from the Hugging Face mirror of the dataset.

Licence: the dataset's own license.txt says CC BY-NC 4.0 (some listings say CC BY 4.0). It is real people's
health data. Keep it out of this repository: the script refuses a destination inside a git checkout, and the
tests never copy any of it. Cite the paper if you use it.

Usage:
    python scripts/fetch_pmdata.py                          # all participants, to ~/.cache/quantified-self-mcp/pmdata
    python scripts/fetch_pmdata.py --participants p01 p02 --heart-rate p01 --dest /some/dir
    QS_PMDATA_DIR=~/.cache/quantified-self-mcp/pmdata pytest tests/test_real_data_pmdata.py
"""

from __future__ import annotations

import argparse
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE_URL = "https://huggingface.co/datasets/aai530-group6/pmdata/resolve/main/"
PARTICIPANTS = [f"p{i:02d}" for i in range(1, 17)]
FILES = ("steps.json", "resting_heart_rate.json", "sleep.json", "exercise.json")
DEFAULT_DEST = Path.home() / ".cache" / "quantified-self-mcp" / "pmdata"


def inside_git_checkout(path: Path) -> bool:
    return any((parent / ".git").exists() for parent in (path, *path.parents))


def fetch(relative: str, dest: Path) -> str:
    target = dest / relative
    if target.exists() and target.stat().st_size > 0:
        return "cached"
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(target.suffix + ".part")
    try:
        with urllib.request.urlopen(BASE_URL + relative, timeout=600) as response, partial.open("wb") as out:
            while chunk := response.read(1 << 20):
                out.write(chunk)
    except urllib.error.HTTPError as exc:
        partial.unlink(missing_ok=True)
        if exc.code == 404:
            return "absent"  # not every participant has every file (e.g. no resting heart rate)
        raise
    partial.replace(target)
    return "downloaded"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST, help="Download directory (default: %(default)s).")
    parser.add_argument("--participants", nargs="+", default=PARTICIPANTS, choices=PARTICIPANTS, metavar="pXX")
    parser.add_argument(
        "--heart-rate",
        nargs="*",
        default=[],
        choices=PARTICIPANTS,
        metavar="pXX",
        help="Also fetch heart_rate.json (~100 MB each) for these participants.",
    )
    args = parser.parse_args(argv)
    dest = args.dest.expanduser().resolve()
    if inside_git_checkout(dest):
        print(
            f"Refusing to download into {dest}: it is inside a git checkout. Pick a directory outside it.",
            file=sys.stderr,
        )
        return 2
    print("PMData: real Fitbit data from 16 people; licence CC BY-NC 4.0 per its license.txt. Do not commit it.")
    counts: dict[str, int] = {}
    jobs = ["license.txt"] + [f"{p}/fitbit/{name}" for p in args.participants for name in FILES]
    jobs += [f"{p}/fitbit/heart_rate.json" for p in args.heart_rate]
    for relative in jobs:
        outcome = fetch(relative, dest)
        counts[outcome] = counts.get(outcome, 0) + 1
    print(f"{dest}: " + ", ".join(f"{n} {outcome}" for outcome, n in sorted(counts.items())))
    print(f"Run: QS_PMDATA_DIR={dest} pytest tests/test_real_data_pmdata.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
