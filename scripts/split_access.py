#!/usr/bin/env python3
"""
split_access.py — Build openaccess.csv / paywalled.csv from records.json.

Usage:
    python3 split_access.py --records OUT/records.json --out-dir OUT
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any, Dict, List


def split(records: List[Dict[str, Any]]):
    oa, pw = [], []
    for r in records:
        row = {
            "doi": r.get("doi"),
            "title": r.get("title"),
            "year": r.get("year"),
            "journal": r.get("journal"),
            "first_author": (r.get("authors") or ["unknown"])[0] if isinstance(r.get("authors"), list) else "",
            "is_oa": r.get("is_oa"),
            "oa_status": r.get("oa_status"),
            "pdf_url": r.get("oa_pdf_url") or r.get("pdf_url") or "",
            "landing_url": r.get("oa_landing_url")
            or r.get("landing_url")
            or (f"https://doi.org/{r['doi']}" if r.get("doi") else ""),
            "citation_count": r.get("citation_count"),
        }
        if r.get("is_oa") or row["pdf_url"]:
            oa.append(row)
        else:
            pw.append(row)
    return oa, pw


def write_csv(path: Path, rows: List[Dict[str, Any]], fields: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--records", required=True, help="Path to records.json")
    ap.add_argument("--out-dir", default=None, help="Default: same dir as records")
    args = ap.parse_args()

    rec_path = Path(args.records)
    out_dir = Path(args.out_dir) if args.out_dir else rec_path.parent
    records = json.loads(rec_path.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        raise SystemExit("records.json must be a JSON array")

    oa, pw = split(records)
    fields = [
        "doi", "title", "year", "journal", "first_author",
        "is_oa", "oa_status", "pdf_url", "landing_url", "citation_count",
    ]
    write_csv(out_dir / "openaccess.csv", oa, fields)
    write_csv(out_dir / "paywalled.csv", pw, fields)
    print(f"OA: {len(oa)} | paywalled: {len(pw)} | wrote under {out_dir}")


if __name__ == "__main__":
    main()
