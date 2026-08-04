---
name: literature-search
description: >-
  Use when searching academic literature on a topic, building a corpus or
  reading list, classifying papers as open-access vs paywalled, resolving
  Unpaywall status for DOI lists, batch-downloading OA PDFs, or downloading
  paywalled papers through institutional access (campus WebVPN, OpenAthens /
  CARSI) with a real browser. Triggers: OpenAlex, Crossref, Semantic Scholar,
  Europe PMC, Unpaywall, literature survey, OA PDF, ScienceDirect, Ruijie WebVPN.
---

# Literature search

Production-proven pipeline for turning a research topic into a verified corpus
plus locally held PDFs, using legal access routes only.

```
harvest → filter → classify access → stepped download (T1→T6) → report
```

**Legal routes preferred; Sci-Hub is an unauthorized fallback.** T1–T5 use
OpenAlex/Unpaywall and institutional access. **T6 (Sci-Hub / LibGen / similar)
is not a legal route** — use it only where you have explicit legal permission
and at your own risk. Paywalled DOIs are recorded with landing URLs; without
access they stay on the list.

## When to use

- Search / harvest literature on a topic (multi-source, multi-query)
- Build a verified corpus or reading list with an OA audit
- Download OA PDFs in bulk; queue the rest for institutional access
- Batch-download paywalled papers via campus WebVPN or OpenAthens/CARSI
  browser sessions (Kimi WebBridge)

## Ask first (one at a time)

1. **Topic / keywords** — research question + 3–5 query sets with synonyms.
2. **Scope** — years, top-N vs comprehensive, full papers only (drop meeting
   abstracts / SI), language.
3. **Access mode** — OA-only, or also institutional (WebVPN / OpenAthens)?
   Which browser holds the logins? (The WebBridge extension lives in ONE browser —
   logins must be there.)
4. **Output paths** — default `STATES/literature-search/<slug>/` + `pdfs/`.

## Stage → script map

All scripts ship in this skill (`scripts/`). Most are stdlib-only and
resumable; `scihub_download.py` requires `requests` + `beautifulsoup4`.
Below, `S=~/.agents/skills/literature-search/scripts`.

| Stage | Script | Does |
|-------|--------|------|
| 1+3+T1 | `literature_search.py` | Multi-source search, DOI merge, Unpaywall enrich, OA split, direct PDF, report |
| 3 | `resolve_oa.py` | OA resolution for an existing DOI list |
| 3 | `split_access.py` | records.json → `openaccess.csv` / `paywalled.csv` |
| T2/T3/T4 | `vpn_download.py` | WebBridge batch downloader: WebVPN-proxied or `--direct`; publisher branches built in |
| T3 helper | `webvpn_url.py` | Ruijie wrdvpn URL codec (`encode_host`, `build_url`) |
| T5 | `oa_sd_download.py` | ScienceDirect via browser-native download when in-page fetch is blocked |
| T6 | `scihub_download.py`, `scihub_download_browser.py` | Sci-Hub mirror fallback via requests or WebBridge browser (unauthorized; use at own risk) |

Quick start (search + classify + T1 download):

```bash
python3 $S/literature_search.py \
  --query "proton conducting BaZrO3 electrolyte" --years 2015-2025 \
  --limit 50 --mailto you@example.com \
  --out-dir STATES/literature-search/topic --pdf-dir pdfs
```

Outputs under `--out-dir`: `query_manifest.json`, `pool_meta.jsonl`,
`records.json`, `openaccess.csv`, `paywalled.csv`, `downloaded_manifest.csv`,
`download_log.jsonl`, `target_literature.md`.

## Stepped download

Run tiers in order; each consumes the previous tier's leftovers. Queue CSVs
need only a `doi` column — `paywalled.csv` / `openaccess.csv` work directly.
**T2+ require the `kimi-webbridge` skill** (daemon at `127.0.0.1:10086`) and a
browser already holding the needed logins.

| Tier | Use when | Command |
|------|----------|---------|
| **T1** | OA with direct `pdf_url` | `literature_search.py` (above) |
| **T2** | OA but bot-blocked; easy domains (arXiv, MDPI, PMC, HAL, IUCr…) | `python3 $S/vpn_download.py --direct --queue oa_retry.csv --delay-min 60 --delay-max 120` |
| **T3** | Paywalled + campus Ruijie WebVPN | `python3 $S/vpn_download.py --queue paywalled.csv --session vpn-batch --delay-min 150 --delay-max 270` |
| **T4** | Publisher URL patterns (Wiley pdfdirect, RSC articlepdf, Springer /content/pdf…) | built into `vpn_download.py`; for dedicated extractors use the **`paper-downloader` skill** |
| **T5** | Elsevier ScienceDirect | `python3 $S/vpn_download.py --direct --queue queue_sd.csv --session sd-oa --delay-min 180 --delay-max 300 --max-consec-fail 5` (pdfft → signed URL); if in-page fetch blocked: `python3 $S/oa_sd_download.py --queue queue_sd.csv --delay-min 180 --delay-max 300` |
| **T6** | Sci-Hub mirror fallback (unauthorized) | `python3 $S/scihub_download.py --csv paywalled.csv --delay 5 --max-per-hour 120 --pause-every 50` or, if DDoS-Guard/ALTCHA blocks requests: `python3 $S/scihub_download_browser.py --csv paywalled.csv --delay 5 --max-time 1800` |

Split queues by publisher and round-robin; exclude SI / cover / abstract-only
DOIs up front:

```bash
grep '^10\.1021/' paywalled.csv > queue_acs.csv      # ACS — prefix map in REFERENCE
grep -v '\.s001' queue_acs.csv > t && mv t queue_acs.csv   # drop SI attachment DOIs
```

## Filter guidance (stage 2)

- Dedupe by **normalized DOI** only.
- Two layers: cheap regex/keyword heuristic first (CORE / RELATED / EXCLUDE),
  then LLM verdict fan-out on survivors only (parallel subagents, ~200 papers
  per chunk).
- Tags are not filters: mark attributes (method, material family) as tags;
  hard-filter only scope breakers (wrong topic, wrong document type).
- Drop meeting abstracts, SI DOIs (`.s001`), and journal-cover DOIs when full
  papers are required — they have no PDFs and poison download queues.

## Hard rules

- **DOI is the primary key** for every join and filename: `pdfs/{safe(doi)}.pdf`.
- Validate every download: size + `%PDF-` magic bytes; spot-check first-page
  title against the expected paper (catches leaflets, covers, HTML pages).
- **Rate-limit institutional batches**: 150–270 s/item ≈ 13–16 papers/h
  (T5/ScienceDirect: 180–300 s; campus acceptable-use red lines are ~20–100/h;
  the account holder is liable). Round-robin publishers, ≤30 per publisher per
  session.
- Resume = file-based idempotence: existing `pdfs/{safe(doi)}.pdf` → skip.
  Rerun the same queue after re-auth, or regenerate it minus completed DOIs.
- Built-in stop conditions: VPN-logout detection and N-consecutive-failure
  circuit breaker. Do not disable them on institutional batches.
- OpenAlex free budget ≈ 100 req/day, resets midnight UTC; always pass
  `--mailto`; comprehensive harvests need cursor state + daily resume.
- PDFs are local blobs — gitignore `pdfs/**`, never commit.
- Failures are data: log `paywall | bot-protection | no-pdf | http-N | logout | error`.
- **T6 (Sci-Hub) is an unauthorized mirror.** Prefer T1–T5; use T6 only where
  you have legal permission. Start conservative (`--delay 5 --max-per-hour 120
  --pause-every 50`) and expect lower coverage on post-2021 papers.

## Reference

Publisher URL patterns and quirks, WebBridge API + pitfalls, rate-limit policy
with rationale, queue recipes, failure taxonomy, and production evidence:
[REFERENCE.md](REFERENCE.md).

## Example triggers

- *"Search the literature for Ni alloying in SOFC anodes."*
- *"Harvest papers on protonic ceramic electrolytes, classify OA, download what we can."*
- *"Resolve Unpaywall status for this DOI list and build paywalled.csv."*
- *"Continue the institutional WebVPN batch for the remaining Elsevier/ACS papers."*
