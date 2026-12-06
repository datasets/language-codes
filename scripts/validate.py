#!/usr/bin/env python3
"""Fail closed: check the data files before the workflow commits them.

Checks every resource in datapackage.json:
  - the file exists, has no BOM and no HTML / error-page text
  - it parses as CSV and its header equals the schema's field names
  - every row has the right number of fields
  - the row count is at least MIN_ROWS and at least FLOOR of the row
    count in the baseline git ref (default HEAD, the last committed data)
  - key values are unique and no more than MAX_REMOVED of the baseline's
    keys have disappeared
  - per-field patterns and required (non-empty) fields

Exits non-zero on any failure, so the workflow step goes red and nothing
is committed.

usage: python3 scripts/validate.py [--root DIR] [--baseline-ref REF]
"""
import argparse
import csv
import io
import json
import re
import subprocess
import sys
from pathlib import Path

FLOOR = 0.9  # new row count must be >= 90% of the baseline's
MAX_REMOVED = 0.05  # at most 5% of the baseline's keys may disappear

# Absolute minimums, in case the baseline itself is bad.
MIN_ROWS = {
    "language-codes": 150,
    "language-codes-3b2": 150,
    "language-codes-full": 400,
    "ietf-language-tags": 500,
}

# Text that means a server error page was saved as data.
BAD_CONTENT = re.compile(
    r"error code|<html|<!doctype|<body|cloudflare|access denied|too many requests|rate limit",
    re.IGNORECASE,
)

# Value must match when non-empty.
PATTERNS = {
    "alpha2": r"[a-z]{2}",
    "alpha3-b": r"[a-z]{3}(-[a-z]{3})?",  # qaa-qtz is a range row
    "alpha3-t": r"[a-z]{3}",
    "revGenDate": r"(\d{4}-\d{2}-\d{2})?",
    "defs": r"\d+",
    "dftLang": r"[01]",
}

# Fields that must be non-empty, per resource.
REQUIRED = {
    "language-codes": ["alpha2", "English"],
    "language-codes-3b2": ["alpha3-b", "alpha2", "English"],
    "language-codes-full": ["alpha3-b", "English"],
    "ietf-language-tags": ["lang", "langType", "file"],
}

# Key field per resource: unique, and compared with the baseline.
KEYS = {
    "language-codes": "alpha2",
    "language-codes-3b2": "alpha3-b",
    "language-codes-full": "alpha3-b",
    "ietf-language-tags": "lang",
}


def baseline_text(ref, path):
    try:
        return subprocess.run(
            ["git", "show", f"{ref}:{path}"],
            capture_output=True, text=True, check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def data_rows(text):
    rows = list(csv.reader(io.StringIO(text)))
    return [r for r in rows[1:] if r]


def check_resource(res, root, ref):
    name, path = res["name"], res["path"]
    fields = [f["name"] for f in res["schema"]["fields"]]
    errors = []
    file = root / path
    if not file.is_file():
        return [f"{path}: missing"]
    text = file.read_text(encoding="utf-8")

    if text.startswith("﻿") or "﻿" in text:
        errors.append(f"{path}: contains a byte order mark")
    m = BAD_CONTENT.search(text)
    if m:
        errors.append(f"{path}: looks like an error page (found {m.group(0)!r})")

    rows = list(csv.reader(io.StringIO(text)))
    if not rows or rows[0] != fields:
        errors.append(f"{path}: header {rows[0] if rows else None} != schema {fields}")
        return errors
    body = [r for r in rows[1:] if r]

    for i, row in enumerate(body, start=2):
        if len(row) != len(fields):
            errors.append(f"{path}:{i}: {len(row)} fields, expected {len(fields)}")
            continue
        rec = dict(zip(fields, row))
        for f in REQUIRED.get(name, []):
            if not rec[f].strip():
                errors.append(f"{path}:{i}: empty {f}")
        for f, pat in PATTERNS.items():
            if f in rec and rec[f] and not re.fullmatch(pat, rec[f]):
                errors.append(f"{path}:{i}: {f}={rec[f]!r} does not match {pat}")
        if len(errors) > 20:
            errors.append(f"{path}: too many errors, stopping")
            return errors

    key = KEYS.get(name)
    keys = [dict(zip(fields, r)).get(key) for r in body] if key else []
    dups = sorted({k for k in keys if keys.count(k) > 1})
    if dups:
        errors.append(f"{path}: duplicate {key}: {dups[:10]}")

    # A CLDR file that failed to parse would give a row unlike its filename.
    if name == "ietf-language-tags":
        for r in body:
            rec = dict(zip(fields, r))
            if rec["file"] != rec["lang"].replace("-", "_") + ".xml":
                errors.append(f"{path}: lang {rec['lang']!r} does not match file {rec['file']!r}")

    n = len(body)
    minimum = MIN_ROWS.get(name, 1)
    if n < minimum:
        errors.append(f"{path}: {n} rows, minimum is {minimum}")
    base = baseline_text(ref, path) if ref else None
    if base is not None:
        b = len(data_rows(base))
        if n < FLOOR * b:
            errors.append(f"{path}: {n} rows, below {FLOOR:.0%} of {b} in {ref}")
        if key:
            bh = next(csv.reader(io.StringIO(base)), [])
            if key in bh:
                old = {r[bh.index(key)] for r in data_rows(base) if len(r) == len(bh)}
                removed = sorted(old - set(keys))
                if removed:
                    print(f"     {path}: {len(removed)} {key} removed since {ref}: {removed[:10]}")
                if old and len(removed) > MAX_REMOVED * len(old):
                    errors.append(f"{path}: {len(removed)} of {len(old)} {key} values removed since {ref}")
    else:
        b = "n/a"

    # A failed defaultContent fetch would set every dftLang to 0.
    if name == "ietf-language-tags" and not any(r[fields.index("dftLang")] == "1" for r in body):
        errors.append(f"{path}: no row has dftLang=1 (defaultContent fetch failed?)")

    print(f"{'FAIL' if errors else 'ok  '} {path}: {n} rows (baseline {b})")
    return errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".", help="directory holding datapackage.json and data/")
    ap.add_argument("--baseline-ref", default="HEAD", help="git ref to compare row counts against ('' to skip)")
    args = ap.parse_args()
    root = Path(args.root)
    pkg = json.loads((root / "datapackage.json").read_text(encoding="utf-8"))

    errors = []
    for res in pkg["resources"]:
        errors += check_resource(res, root, args.baseline_ref)
    if errors:
        print("\nValidation FAILED, not committing:", file=sys.stderr)
        for e in errors:
            print(f"  {e}", file=sys.stderr)
        return 1
    print("Validation passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
