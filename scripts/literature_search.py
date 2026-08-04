#!/usr/bin/env python3
"""
literature_search.py — Stage 1+3+T1 of the literature-search skill.

Search open scholarly APIs, merge by DOI, resolve OA (OpenAlex + Unpaywall),
split openaccess/paywalled CSVs, attempt direct OA PDF downloads, write report.

Usage:
    python3 literature_search.py \\
        --query "proton conducting electrolyte" \\
        --years 2015-2025 \\
        --limit 50 \\
        --mailto you@example.com \\
        --out-dir ./literature \\
        --pdf-dir ./pdfs

    # Multi-query from a text file (one query per line)
    python3 literature_search.py --queries-file queries.txt --mailto you@example.com ...

    # Search only (no downloads)
    python3 literature_search.py --query "..." --no-download ...
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 "
    "literature-search/2.0"
)
REQUEST_DELAY = 1.0
OPENALEX_PER_PAGE_MAX = 200


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _request(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 25,
    retries: int = 2,
) -> bytes:
    h = {"User-Agent": USER_AGENT}
    if headers:
        h.update(headers)
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429 and attempt < retries:
                time.sleep(2 ** (attempt + 1))
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise last_err  # type: ignore[misc]


def _safe_slug(text: str, max_len: int = 60) -> str:
    s = re.sub(r"[^\w\s-]", "", (text or "").lower())
    s = re.sub(r"[-\s]+", "_", s).strip("_")
    return s[:max_len] or "paper"


def safe_doi_filename(doi: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", doi.strip())[:120] + ".pdf"


def normalize_doi(doi: Optional[str]) -> Optional[str]:
    if not doi:
        return None
    doi = doi.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if doi.lower().startswith(prefix):
            doi = doi[len(prefix) :]
            break
    doi = doi.strip().rstrip(".")
    return doi or None


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# API clients
# ---------------------------------------------------------------------------

def query_openalex(
    query: str,
    limit: int = 25,
    years: Optional[str] = None,
    mailto: str = "literature-search@example.com",
) -> List[Dict[str, Any]]:
    params: Dict[str, Any] = {
        "search": query,
        "per-page": min(limit, OPENALEX_PER_PAGE_MAX),
        "mailto": mailto,
    }
    if years:
        params["filter"] = f"publication_year:{years}"
    url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
    try:
        data = json.loads(_request(url))
    except Exception as e:
        print(f"[OpenAlex] error: {e}", file=sys.stderr)
        return []
    records = []
    for r in data.get("results", []):
        doi = normalize_doi(r.get("doi"))
        if not doi:
            continue
        oa = r.get("open_access") or {}
        best = r.get("best_oa_location") or {}
        primary = r.get("primary_location") or {}
        src = (primary.get("source") or {}) if isinstance(primary, dict) else {}
        records.append({
            "doi": doi,
            "title": r.get("display_name") or "",
            "year": r.get("publication_year"),
            "authors": [
                (a.get("author") or {}).get("display_name", "")
                for a in r.get("authorships", [])
            ],
            "journal": src.get("display_name") or "",
            "is_oa": bool(oa.get("is_oa")),
            "oa_status": oa.get("oa_status"),
            "oa_pdf_url": oa.get("oa_url") or best.get("pdf_url") or oa.get("pdf_url"),
            "oa_landing_url": best.get("landing_page_url")
            or primary.get("landing_page_url")
            or f"https://doi.org/{doi}",
            "citation_count": r.get("cited_by_count"),
            "source": "openalex",
        })
    return records


def query_semantic_scholar(
    query: str,
    limit: int = 25,
    years: Optional[str] = None,
) -> List[Dict[str, Any]]:
    fields = "title,authors,year,openAccessPdf,externalIds,publicationVenue,citationCount"
    params: Dict[str, Any] = {
        "query": query,
        "fields": fields,
        "limit": min(limit, 100),
    }
    if years and "-" in years:
        start, end = years.split("-", 1)
        params["year"] = f"{start}-{end}"
    url = "https://api.semanticscholar.org/graph/v1/paper/search?" + urllib.parse.urlencode(params)
    try:
        data = json.loads(_request(url))
    except Exception as e:
        print(f"[Semantic Scholar] error: {e}", file=sys.stderr)
        return []
    records = []
    for r in data.get("data", []) or []:
        doi = normalize_doi((r.get("externalIds") or {}).get("DOI"))
        if not doi:
            continue
        oa = r.get("openAccessPdf") or {}
        venue = r.get("publicationVenue") or {}
        records.append({
            "doi": doi,
            "title": r.get("title") or "",
            "year": r.get("year"),
            "authors": [a.get("name", "") for a in r.get("authors") or []],
            "journal": venue.get("name") or "",
            "is_oa": bool(oa.get("url")),
            "oa_status": "green" if oa.get("url") else None,
            "oa_pdf_url": oa.get("url"),
            "oa_landing_url": f"https://doi.org/{doi}",
            "citation_count": r.get("citationCount"),
            "source": "semanticscholar",
        })
    return records


def query_crossref(
    query: str,
    limit: int = 25,
    years: Optional[str] = None,
    mailto: str = "literature-search@example.com",
) -> List[Dict[str, Any]]:
    params: Dict[str, Any] = {
        "query": query,
        "rows": min(limit, 100),
        "select": "DOI,title,author,published-print,published-online,container-title,type,is-referenced-by-count",
        "mailto": mailto,
    }
    if years and "-" in years:
        start, end = years.split("-", 1)
        params["filter"] = f"from-pub-date:{start}-01-01,until-pub-date:{end}-12-31"
    url = "https://api.crossref.org/works?" + urllib.parse.urlencode(params)
    try:
        data = json.loads(_request(url))
    except Exception as e:
        print(f"[Crossref] error: {e}", file=sys.stderr)
        return []
    records = []
    for item in data.get("message", {}).get("items", []):
        doi = normalize_doi(item.get("DOI"))
        if not doi:
            continue
        year = None
        for key in ("published-print", "published-online"):
            parts = (item.get(key) or {}).get("date-parts") or []
            if parts and parts[0] and parts[0][0]:
                year = parts[0][0]
                break
        authors = []
        for a in item.get("author") or []:
            name = a.get("family", "")
            if a.get("given"):
                name = f"{a['given']} {name}".strip()
            if name:
                authors.append(name)
        records.append({
            "doi": doi,
            "title": (item.get("title") or [""])[0],
            "year": year,
            "authors": authors,
            "journal": (item.get("container-title") or [""])[0],
            "is_oa": None,
            "oa_status": None,
            "oa_pdf_url": None,
            "oa_landing_url": f"https://doi.org/{doi}",
            "citation_count": item.get("is-referenced-by-count"),
            "source": "crossref",
        })
    return records


def query_europe_pmc(
    query: str,
    limit: int = 25,
    years: Optional[str] = None,
) -> List[Dict[str, Any]]:
    q = query
    if years and "-" in years:
        start, end = years.split("-", 1)
        q = f"({query}) AND (FIRST_PDATE:[{start}-01-01 TO {end}-12-31])"
    params = {
        "query": q,
        "format": "json",
        "pageSize": min(limit, 100),
        "resultType": "core",
    }
    url = "https://www.ebi.ac.uk/europepmc/webservices/rest/search?" + urllib.parse.urlencode(params)
    try:
        data = json.loads(_request(url))
    except Exception as e:
        print(f"[Europe PMC] error: {e}", file=sys.stderr)
        return []
    records = []
    for r in (data.get("resultList") or {}).get("result") or []:
        doi = normalize_doi(r.get("doi"))
        if not doi:
            continue
        is_oa = str(r.get("isOpenAccess", "")).upper() == "Y"
        pdf = None
        # Europe PMC full-text PDF when available
        if r.get("pmcid"):
            pdf = f"https://europepmc.org/articles/{r['pmcid']}?pdf=render"
        records.append({
            "doi": doi,
            "title": r.get("title") or "",
            "year": int(r["pubYear"]) if str(r.get("pubYear", "")).isdigit() else None,
            "authors": [x.strip() for x in (r.get("authorString") or "").split(",") if x.strip()],
            "journal": r.get("journalTitle") or "",
            "is_oa": is_oa,
            "oa_status": "oa" if is_oa else None,
            "oa_pdf_url": pdf if is_oa else None,
            "oa_landing_url": f"https://doi.org/{doi}",
            "citation_count": r.get("citedByCount"),
            "source": "europepmc",
        })
    return records


def unpaywall_lookup(doi: str, email: str) -> Dict[str, Any]:
    url = f"https://api.unpaywall.org/v2/{urllib.parse.quote(doi)}?email={urllib.parse.quote(email)}"
    try:
        data = json.loads(_request(url, timeout=20))
    except Exception as e:
        return {"error": str(e)}
    best = data.get("best_oa_location") or {}
    return {
        "is_oa": bool(data.get("is_oa")),
        "oa_status": data.get("oa_status"),
        "oa_pdf_url": best.get("url_for_pdf") or best.get("url"),
        "oa_landing_url": best.get("url") or data.get("doi_url") or f"https://doi.org/{doi}",
        "genre": data.get("genre"),
        "journal_is_oa": data.get("journal_is_oa"),
    }


# ---------------------------------------------------------------------------
# Merge + OA enrich
# ---------------------------------------------------------------------------

def merge_records(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_doi: Dict[str, Dict[str, Any]] = {}
    for rec in records:
        doi = rec["doi"]
        existing = by_doi.get(doi)
        if not existing:
            r = dict(rec)
            r["sources"] = [rec.get("source")]
            by_doi[doi] = r
            continue
        for key in ("title", "year", "journal"):
            if not existing.get(key) and rec.get(key):
                existing[key] = rec[key]
        if (not existing.get("authors")) and rec.get("authors"):
            existing["authors"] = rec["authors"]
        if rec.get("is_oa") is True:
            existing["is_oa"] = True
        elif rec.get("is_oa") is False and existing.get("is_oa") is None:
            existing["is_oa"] = False
        if rec.get("oa_status") and not existing.get("oa_status"):
            existing["oa_status"] = rec["oa_status"]
        if rec.get("oa_pdf_url") and not existing.get("oa_pdf_url"):
            existing["oa_pdf_url"] = rec["oa_pdf_url"]
        if rec.get("oa_landing_url") and not existing.get("oa_landing_url"):
            existing["oa_landing_url"] = rec["oa_landing_url"]
        if rec.get("citation_count") and not existing.get("citation_count"):
            existing["citation_count"] = rec["citation_count"]
        existing.setdefault("sources", []).append(rec.get("source"))
    return list(by_doi.values())


def enrich_unpaywall(
    records: List[Dict[str, Any]],
    email: str,
    max_lookups: int = 200,
) -> None:
    """Fill missing OA fields via Unpaywall (rate-friendly)."""
    n = 0
    for rec in records:
        if n >= max_lookups:
            break
        # Skip if we already have a PDF URL
        if rec.get("oa_pdf_url") and rec.get("is_oa"):
            continue
        # Prefer resolving when OA unknown or missing pdf
        n += 1
        print(f"  Unpaywall {rec['doi']} ...", flush=True)
        info = unpaywall_lookup(rec["doi"], email)
        time.sleep(REQUEST_DELAY)
        if info.get("error"):
            rec.setdefault("unpaywall_error", info["error"])
            continue
        if info.get("is_oa") is not None:
            rec["is_oa"] = info["is_oa"] or bool(rec.get("is_oa"))
        if info.get("oa_status"):
            rec["oa_status"] = info["oa_status"]
        if info.get("oa_pdf_url") and not rec.get("oa_pdf_url"):
            # Prefer real PDF URLs over landing pages when possible
            url = info["oa_pdf_url"]
            rec["oa_pdf_url"] = url
        if info.get("oa_landing_url") and not rec.get("oa_landing_url"):
            rec["oa_landing_url"] = info["oa_landing_url"]
        rec["unpaywall"] = True


# ---------------------------------------------------------------------------
# Download T1
# ---------------------------------------------------------------------------

def attempt_pdf_download(rec: Dict[str, Any], pdf_dir: Path) -> Dict[str, Any]:
    doi = rec["doi"]
    out_path = pdf_dir / safe_doi_filename(doi)
    if out_path.exists() and out_path.stat().st_size > 1000:
        if out_path.read_bytes()[:4] == b"%PDF":
            return {"downloaded": True, "path": str(out_path), "reason": "skip-exists", "tier": "T1"}

    status: Dict[str, Any] = {
        "downloaded": False,
        "path": None,
        "reason": None,
        "tier": "T1",
    }
    urls_to_try = []
    if rec.get("oa_pdf_url"):
        urls_to_try.append(rec["oa_pdf_url"])

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/pdf,*/*;q=0.8",
    }

    for url in urls_to_try:
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = resp.read()
                content_type = (resp.headers.get("Content-Type") or "").lower()

            if data[:4] == b"%PDF":
                out_path.write_bytes(data)
                return {
                    "downloaded": True,
                    "path": str(out_path),
                    "reason": None,
                    "tier": "T1",
                    "bytes": len(data),
                    "url": url,
                }

            if "html" in content_type or data.lstrip()[:1] == b"<":
                if b"captcha" in data.lower() or b"cloudflare" in data.lower() or b"just a moment" in data.lower():
                    status["reason"] = "bot-protection"
                else:
                    status["reason"] = "no-pdf"
                continue

            status["reason"] = "no-pdf"
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 407):
                status["reason"] = "paywall"
            elif e.code == 429:
                status["reason"] = "rate-limited"
            else:
                status["reason"] = f"http-{e.code}"
        except Exception as e:
            status["reason"] = f"error: {e}"
        time.sleep(REQUEST_DELAY)

    if not status["reason"]:
        status["reason"] = "no-pdf" if not urls_to_try else "no-pdf"
    if not urls_to_try:
        status["reason"] = "not-marked-oa" if not rec.get("is_oa") else "no-pdf"
    return status


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------

def write_csv(path: Path, rows: List[Dict[str, Any]], fieldnames: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def split_access_rows(records: List[Dict[str, Any]]):
    oa, pw = [], []
    for r in records:
        row = {
            "doi": r.get("doi"),
            "title": r.get("title"),
            "year": r.get("year"),
            "journal": r.get("journal"),
            "first_author": (r.get("authors") or ["unknown"])[0],
            "is_oa": r.get("is_oa"),
            "oa_status": r.get("oa_status"),
            "pdf_url": r.get("oa_pdf_url") or "",
            "landing_url": r.get("oa_landing_url") or f"https://doi.org/{r.get('doi')}",
            "citation_count": r.get("citation_count"),
        }
        has_pdf = bool(r.get("oa_pdf_url"))
        if r.get("is_oa") or has_pdf:
            oa.append(row)
        else:
            pw.append(row)
    return oa, pw


def append_log(path: Path, rec: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def build_report(
    records: List[Dict[str, Any]],
    queries: List[str],
    years: Optional[str],
    out_dir: Path,
) -> None:
    downloaded = [r for r in records if (r.get("download_status") or {}).get("downloaded")]
    blocked = [
        r
        for r in records
        if not (r.get("download_status") or {}).get("downloaded")
        and (r.get("download_status") or {}).get("reason")
        not in (None, "skip-exists")
    ]
    oa_n = sum(1 for r in records if r.get("is_oa") or r.get("oa_pdf_url"))
    lines = [
        f"# Target literature",
        "",
        f"> Generated by literature-search skill v2.",
        f"> Queries: {', '.join(f'`{q}`' for q in queries)}",
        f"> Year filter: {years or 'none'}",
        f"> Unique records: **{len(records)}** | OA-ish: **{oa_n}** | "
        f"Downloaded (T1): **{len(downloaded)}** | Not downloaded: **{len(blocked)}**",
        "",
        "## Access split",
        "",
        "- `openaccess.csv` — papers with OA flag and/or PDF URL",
        "- `paywalled.csv` — remaining DOIs + landing pages",
        "- Next tiers (T2–T5): see skill REFERENCE.md (browser / VPN / publisher)",
        "",
        "## Metadata table",
        "",
        "| # | First author | Year | Title | DOI | Journal | OA | Download |",
        "|---|--------------|------|-------|-----|---------|----|----------|",
    ]
    for i, r in enumerate(records, 1):
        authors = r.get("authors") or []
        first = (authors[0].split()[-1] if authors else "unknown")[:20]
        title = (r.get("title") or "untitled").replace("|", "\\|")[:80]
        doi = r.get("doi", "")
        journal = (r.get("journal") or "").replace("|", "\\|")[:30]
        year = r.get("year") or "n/a"
        if r.get("is_oa") or r.get("oa_pdf_url"):
            oa = r.get("oa_status") or "OA"
        elif r.get("is_oa") is False:
            oa = "paywalled"
        else:
            oa = "unknown"
        ds = r.get("download_status") or {}
        if ds.get("downloaded"):
            dl = f"T1: `{ds.get('path')}`"
        else:
            dl = ds.get("reason") or "pending"
        lines.append(
            f"| {i} | {first} | {year} | {title} | [{doi}](https://doi.org/{doi}) | {journal} | {oa} | {dl} |"
        )

    lines.extend([
        "",
        "## Download summary",
        "",
        f"- Downloaded: {len(downloaded)}",
        f"- Failed / blocked / skipped: {len(blocked)}",
        "",
        "### Failure reasons",
        "",
    ])
    reasons: Dict[str, int] = {}
    for r in blocked:
        reason = (r.get("download_status") or {}).get("reason") or "unknown"
        reasons[reason] = reasons.get(reason, 0) + 1
    for k, v in sorted(reasons.items(), key=lambda x: -x[1]):
        lines.append(f"- `{k}`: {v}")

    lines.extend([
        "",
        "## Notes",
        "",
        "- T1 only downloads when a direct PDF URL is available.",
        "- Paywalled / bot-blocked items need T2–T5 (WebBridge, institutional VPN).",
        "- Do not use unauthorized download sites from this skill.",
        "",
    ])
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "target_literature.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"Report: {path}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    p = argparse.ArgumentParser(description="Literature search + OA classify + T1 download")
    p.add_argument("--query", action="append", dest="queries", help="Search query (repeatable)")
    p.add_argument("--queries-file", help="File with one query per line")
    p.add_argument("--years", help="Year range YYYY-YYYY")
    p.add_argument("--limit", type=int, default=25, help="Max results per API per query")
    p.add_argument("--mailto", default="literature-search@example.com", help="Contact email for polite APIs")
    p.add_argument("--out-dir", default="./literature")
    p.add_argument("--pdf-dir", default="./pdfs")
    p.add_argument("--no-download", action="store_true")
    p.add_argument("--no-unpaywall", action="store_true", help="Skip Unpaywall enrichment")
    p.add_argument("--unpaywall-max", type=int, default=200)
    p.add_argument(
        "--sources",
        default="openalex,semanticscholar,crossref,europepmc",
        help="Comma list: openalex,semanticscholar,crossref,europepmc",
    )
    args = p.parse_args()

    queries: List[str] = list(args.queries or [])
    if args.queries_file:
        for line in Path(args.queries_file).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                queries.append(line)
    if not queries:
        p.error("Provide --query and/or --queries-file")

    out_dir = Path(args.out_dir)
    pdf_dir = Path(args.pdf_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    pdf_dir.mkdir(parents=True, exist_ok=True)

    sources = {s.strip().lower() for s in args.sources.split(",") if s.strip()}

    manifest = {
        "queries": queries,
        "years": args.years,
        "limit": args.limit,
        "sources": sorted(sources),
        "mailto": args.mailto,
        "created": now_iso(),
    }
    (out_dir / "query_manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )

    all_raw: List[Dict[str, Any]] = []
    for q in queries:
        print(f"\n=== Query: {q} ===")
        if "openalex" in sources:
            recs = query_openalex(q, args.limit, args.years, args.mailto)
            print(f"  OpenAlex: {len(recs)}")
            all_raw.extend(recs)
            time.sleep(REQUEST_DELAY)
        if "semanticscholar" in sources:
            recs = query_semantic_scholar(q, args.limit, args.years)
            print(f"  Semantic Scholar: {len(recs)}")
            all_raw.extend(recs)
            time.sleep(REQUEST_DELAY)
        if "crossref" in sources:
            recs = query_crossref(q, args.limit, args.years, args.mailto)
            print(f"  Crossref: {len(recs)}")
            all_raw.extend(recs)
            time.sleep(REQUEST_DELAY)
        if "europepmc" in sources:
            recs = query_europe_pmc(q, args.limit, args.years)
            print(f"  Europe PMC: {len(recs)}")
            all_raw.extend(recs)
            time.sleep(REQUEST_DELAY)

    # Persist raw pool
    pool_path = out_dir / "pool_meta.jsonl"
    with pool_path.open("w", encoding="utf-8") as f:
        for r in all_raw:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    merged = merge_records(all_raw)
    print(f"\nUnique DOIs: {len(merged)}")

    if not args.no_unpaywall:
        print("Enriching with Unpaywall...")
        enrich_unpaywall(merged, args.mailto, max_lookups=args.unpaywall_max)

    # Sort by citations desc then year desc
    def sort_key(r: Dict[str, Any]):
        return (
            -(r.get("citation_count") or 0),
            -(r.get("year") or 0),
            r.get("doi") or "",
        )

    merged.sort(key=sort_key)

    log_path = out_dir / "download_log.jsonl"
    # fresh log for this run marker
    append_log(log_path, {"event": "run_start", "ts": now_iso(), "n": len(merged)})

    if not args.no_download:
        for rec in merged:
            if rec.get("oa_pdf_url") or rec.get("is_oa"):
                if rec.get("oa_pdf_url"):
                    print(f"  T1 download {rec['doi']} ...", flush=True)
                    rec["download_status"] = attempt_pdf_download(rec, pdf_dir)
                else:
                    rec["download_status"] = {
                        "downloaded": False,
                        "reason": "no-pdf",
                        "tier": "T1",
                    }
            else:
                rec["download_status"] = {
                    "downloaded": False,
                    "reason": "not-marked-oa",
                    "tier": "T1",
                }
            ds = rec["download_status"]
            append_log(
                log_path,
                {
                    "doi": rec["doi"],
                    "tier": "T1",
                    "status": "ok" if ds.get("downloaded") else "fail",
                    "detail": ds.get("reason") or "ok",
                    "path": ds.get("path"),
                    "ts": now_iso(),
                },
            )
            time.sleep(REQUEST_DELAY)
    else:
        for rec in merged:
            rec["download_status"] = {"downloaded": False, "reason": "pending", "tier": "T1"}

    # records.json (strip huge fields if any)
    clean = []
    for r in merged:
        clean.append({k: v for k, v in r.items() if k != "raw"})
    (out_dir / "records.json").write_text(
        json.dumps(clean, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    oa_rows, pw_rows = split_access_rows(merged)
    fields = [
        "doi", "title", "year", "journal", "first_author",
        "is_oa", "oa_status", "pdf_url", "landing_url", "citation_count",
    ]
    write_csv(out_dir / "openaccess.csv", oa_rows, fields)
    write_csv(out_dir / "paywalled.csv", pw_rows, fields)

    # manifest of successful downloads
    man_rows = []
    for r in merged:
        ds = r.get("download_status") or {}
        if ds.get("downloaded") and ds.get("path"):
            man_rows.append({
                "doi": r["doi"],
                "file": ds["path"],
                "url": ds.get("url") or r.get("oa_pdf_url") or "",
                "status": "ok",
                "bytes": ds.get("bytes") or "",
            })
    write_csv(
        out_dir / "downloaded_manifest.csv",
        man_rows,
        ["doi", "file", "url", "status", "bytes"],
    )

    build_report(merged, queries, args.years, out_dir)
    print(f"\nOA rows: {len(oa_rows)} | paywalled: {len(pw_rows)} | T1 downloaded: {len(man_rows)}")
    print(f"Out: {out_dir}")


if __name__ == "__main__":
    main()
