#!/usr/bin/env python3
"""
resolve_oa.py — Resolve open-access status for an existing DOI list.

Reads a CSV (column `doi` or `DOI`) or a newline-separated DOI file,
queries Unpaywall (and optionally OpenAlex), writes openaccess.csv + paywalled.csv.

Usage:
    python3 resolve_oa.py --input dois.csv --mailto you@example.com --out-dir ./literature
    python3 resolve_oa.py --input dois.txt --mailto you@example.com --out-dir ./literature --openalex
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

USER_AGENT = "literature-search/2.0 (resolve_oa; mailto via flag)"
DELAY = 1.0


def request(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def normalize_doi(doi: str) -> Optional[str]:
    doi = (doi or "").strip()
    for p in ("https://doi.org/", "http://doi.org/", "doi:"):
        if doi.lower().startswith(p):
            doi = doi[len(p) :]
    doi = doi.strip().rstrip(".")
    return doi or None


def load_dois(path: Path) -> List[str]:
    text = path.read_text(encoding="utf-8-sig")
    dois = []
    if path.suffix.lower() == ".csv":
        import io
        reader = csv.DictReader(io.StringIO(text))
        if reader.fieldnames:
            # find doi column
            col = None
            for c in reader.fieldnames:
                if c and c.strip().lower() == "doi":
                    col = c
                    break
            if col is None:
                # first column
                col = reader.fieldnames[0]
            for row in reader:
                d = normalize_doi(row.get(col, ""))
                if d:
                    dois.append(d)
        return list(dict.fromkeys(dois))
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        d = normalize_doi(line.split(",")[0])
        if d:
            dois.append(d)
    return list(dict.fromkeys(dois))


def unpaywall(doi: str, email: str) -> Dict[str, Any]:
    url = f"https://api.unpaywall.org/v2/{urllib.parse.quote(doi)}?email={urllib.parse.quote(email)}"
    try:
        data = json.loads(request(url))
    except Exception as e:
        return {"doi": doi, "error": str(e)}
    best = data.get("best_oa_location") or {}
    return {
        "doi": doi,
        "title": data.get("title") or "",
        "year": (data.get("year") or ""),
        "journal": (data.get("journal_name") or ""),
        "is_oa": bool(data.get("is_oa")),
        "oa_status": data.get("oa_status") or "",
        "pdf_url": best.get("url_for_pdf") or "",
        "landing_url": best.get("url") or data.get("doi_url") or f"https://doi.org/{doi}",
        "genre": data.get("genre") or "",
        "error": "",
    }


def openalex_work(doi: str, mailto: str) -> Dict[str, Any]:
    url = (
        "https://api.openalex.org/works/"
        + urllib.parse.quote(f"https://doi.org/{doi}")
        + "?"
        + urllib.parse.urlencode({"mailto": mailto})
    )
    try:
        data = json.loads(request(url))
    except Exception as e:
        return {"error": str(e)}
    oa = data.get("open_access") or {}
    best = data.get("best_oa_location") or {}
    return {
        "title": data.get("display_name") or "",
        "year": data.get("publication_year") or "",
        "journal": ((data.get("primary_location") or {}).get("source") or {}).get("display_name") or "",
        "is_oa": bool(oa.get("is_oa")),
        "oa_status": oa.get("oa_status") or "",
        "pdf_url": best.get("pdf_url") or oa.get("oa_url") or "",
        "landing_url": best.get("landing_page_url") or f"https://doi.org/{doi}",
    }


def write_csv(path: Path, rows: List[Dict[str, Any]], fields: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def main() -> None:
    ap = argparse.ArgumentParser(description="Resolve OA status for DOI list")
    ap.add_argument("--input", required=True, help="CSV with doi column, or .txt DOI list")
    ap.add_argument("--mailto", required=True, help="Email for Unpaywall / OpenAlex")
    ap.add_argument("--out-dir", default="./literature")
    ap.add_argument("--openalex", action="store_true", help="Also query OpenAlex per DOI")
    ap.add_argument("--limit", type=int, default=0, help="Max DOIs (0 = all)")
    args = ap.parse_args()

    dois = load_dois(Path(args.input))
    if args.limit:
        dois = dois[: args.limit]
    print(f"DOIs to resolve: {len(dois)}")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = []
    for i, doi in enumerate(dois, 1):
        print(f"[{i}/{len(dois)}] {doi}", flush=True)
        rec = unpaywall(doi, args.mailto)
        time.sleep(DELAY)
        if args.openalex and not rec.get("error"):
            oa = openalex_work(doi, args.mailto)
            time.sleep(DELAY)
            if not oa.get("error"):
                if oa.get("pdf_url") and not rec.get("pdf_url"):
                    rec["pdf_url"] = oa["pdf_url"]
                if oa.get("is_oa"):
                    rec["is_oa"] = True
                if not rec.get("title") and oa.get("title"):
                    rec["title"] = oa["title"]
                if not rec.get("journal") and oa.get("journal"):
                    rec["journal"] = oa["journal"]
                if not rec.get("year") and oa.get("year"):
                    rec["year"] = oa["year"]
                if oa.get("oa_status") and not rec.get("oa_status"):
                    rec["oa_status"] = oa["oa_status"]
        rows.append(rec)

    fields = [
        "doi", "title", "year", "journal", "is_oa", "oa_status",
        "pdf_url", "landing_url", "genre", "error",
    ]
    write_csv(out_dir / "oa_resolved.csv", rows, fields)

    oa_rows = [r for r in rows if r.get("is_oa") or r.get("pdf_url")]
    pw_rows = [r for r in rows if not (r.get("is_oa") or r.get("pdf_url"))]
    # normalize columns for skill contract
    def slim(r):
        return {
            "doi": r.get("doi"),
            "title": r.get("title"),
            "year": r.get("year"),
            "journal": r.get("journal"),
            "first_author": "",
            "is_oa": r.get("is_oa"),
            "oa_status": r.get("oa_status"),
            "pdf_url": r.get("pdf_url") or "",
            "landing_url": r.get("landing_url") or f"https://doi.org/{r.get('doi')}",
            "citation_count": "",
        }

    slim_fields = [
        "doi", "title", "year", "journal", "first_author",
        "is_oa", "oa_status", "pdf_url", "landing_url", "citation_count",
    ]
    write_csv(out_dir / "openaccess.csv", [slim(r) for r in oa_rows], slim_fields)
    write_csv(out_dir / "paywalled.csv", [slim(r) for r in pw_rows], slim_fields)

    (out_dir / "oa_resolved.json").write_text(
        json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"OA: {len(oa_rows)} | paywalled: {len(pw_rows)} | out: {out_dir}")


if __name__ == "__main__":
    main()
