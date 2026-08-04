# Literature-search reference

Distilled from a production corpus project (multi-API harvest of ~20k records →
1.9k verified corpus → ~77% PDF coverage via OA + institutional tiers). Read
SKILL.md first. Scripts referenced as `S/...` =
`~/.agents/skills/literature-search/scripts/...`.

## 1. Pipeline stages in detail

### Stage 1 — Harvest

| Source | Strength | Caveat |
|--------|----------|--------|
| OpenAlex | OA status, topics, clean metadata | Free ≈100 req/day (~$0.10), resets midnight UTC; cursor resume needed |
| Crossref | Authoritative DOI / date / journal | Weak OA info; indexes journal covers & SI with their own DOIs |
| Semantic Scholar | Citations, some PDF URLs | Rate limits; uneven DOI coverage |
| Europe PMC | Full-text flags, biomed | Different schema; map carefully |

- **Multi-query harvest.** One query never makes a corpus. Use keyword sets
  (materials × methods × applications); the reference project used 37–38
  queries. Save every page incrementally (jsonl), merge by normalized DOI.
- **OpenAlex resume pattern** (for comprehensive harvests beyond
  `literature_search.py`'s single-page mode): per-query cursor + state file
  (`{query_index, cursor, requests_today, day_utc}`); on 429/budget stop
  cleanly and resume after UTC midnight. Keep the request counter date-aware —
  a cumulative counter wrongly blocks the next day's resume.
- Raw artifact: `pool_meta.jsonl`, one JSON object per work, DOI-keyed.

### Stage 2 — Filter / verify

1. Normalize DOI (lowercase, strip `https://doi.org/` prefix).
2. Heuristic pass on title+abstract+journal: include/exclude keyword regexes →
   CORE / RELATED / EXCLUDE. Cheap, runs on everything.
3. LLM verdict fan-out on survivors only: chunk ~200 papers, parallel
   subagents, structured verdicts (`include?, tags, confidence`). Watch for an
   agent silently substituting a keyword classifier for actual judgment.
4. Document-type screen: meeting abstracts, reviews (if unwanted), SI DOIs
   (`10.1021/...s001`), journal-cover DOIs. ECS Meeting Abstracts from 2015 on
   have citation pages only — no PDF exists to download.

### Stage 3 — Classify access

`is_oa` from one API is incomplete, and **OA flag ≠ downloadable PDF**.
Resolve in order: OpenAlex `open_access` + `best_oa_location.pdf_url` →
Unpaywall `api.unpaywall.org/v2/{doi}?email=...` → Semantic Scholar
`openAccessPdf.url` hint. Keep resolution (`oa_index.jsonl`, paced, resumable)
separate from downloading. Many "OA" rows have landing pages only → T2
candidates. Production split at corpus scale: ~338 OA-with-URL vs ~1,400
paywalled out of ~1,750.

### Stage 4 — Stepped download

Resume semantics for ALL tiers: `pdfs/{safe(doi)}.pdf` exists → skip (no
checkpoint files needed). Queue regeneration (total minus downloaded) is how
you show remaining counts. Append-only audit: `data/downloaded_manifest.csv`
(`doi,file,url,status,bytes`) + `data/vpn_batch_state.jsonl`
(`{ts, i, doi, status, detail}`, terminal markers `DONE` /
`STOPPED_LOGOUT` / `STOPPED_CONSEC_FAIL`).

#### T1 — Direct HTTP (`literature_search.py`)

Browser-like UA, `Accept: application/pdf`, write only if body starts with
`%PDF`. Reasons: `ok | paywall | bot-protection | no-pdf | http-N | error`.
Expect ~20–40% of OA-with-URL rows to fail (bot walls, landing-only).

#### T2 — Easy-domain browser recovery (`vpn_download.py --direct`)

Worth attempting without any institutional login: arXiv, Europe PMC/PMC,
HAL, MDPI, Hindawi, IUCr, SciELO, preprints.org, university repos, some OA
IOP/RSC/T&F/AIP. The browser supplies real cookies/UA; `fetch_pdf_b64`
(Sec. 3) bypasses the download manager. Shorter delays (60–120 s) are fine
here. Skip Cloudflare-heavy hosts (Wiley, ACS, ScienceDirect) — they need T3/T4.

Queue: use the whole `openaccess.csv` (file-exists skips make it idempotent),
or build `oa_retry.csv` from rows whose DOI has no `pdfs/{safe(doi)}.pdf` yet.

#### T3 — Institutional WebVPN (`vpn_download.py`)

Ruijie wrdvpn scheme: `{VPN_BASE}/{scheme}/{encode_host(netloc)}{path}` where
the host token = hex("wrdvpnisthebest!") + AES-128-CFB(hostname), key=iv=
`b"wrdvpnisthebest!"`. `S/webvpn_url.py` implements it dependency-free
(CLI: `encode|decode|build`); any Ruijie institution works by changing
`--vpn-base` / `WEBVPN_BASE` (default `https://n.ustb.edu.cn`).

Flow per DOI: proxied `doi.org/{doi}` → `wait_landing` (URL stable 2 polls,
`readyState=complete`, security-interstitial reset) → logout check →
`meta[citation_pdf_url]` + PDF-looking anchors → candidate loop with
SI/leaflet/cover exclusion → `fetch_pdf_b64`.

Requires: user logged into the WebVPN portal in the WebBridge browser.
Sessions expire overnight → the script detects the login page and stops
(`STOPPED_LOGOUT`); user re-logs, rerun the same queue.

Probe before batching: `python3 S/vpn_download.py {doi} --probe` navigates and
prints the landing URL, `citation_pdf_url`, and candidate links without
downloading — use it on one DOI per publisher first.

#### T4 — Publisher patterns

Built into `vpn_download.py` (generic candidate loop + Wiley/RSC branches).
For dedicated per-publisher extractors (ACS/Wiley/Springer/RSC/Nature,
receiver-server architecture), use the **`paper-downloader` skill**
(`~/.agents/skills/paper-downloader`; archived copy at
`session-history/scripts/paper-downloader/` in the BCO survey project).

| DOI prefix | Publisher | PDF route | Quirks |
|------------|-----------|-----------|--------|
| 10.1021 | ACS | `/doi/pdf/{doi}?download=true` | Cloudflare JS challenge; SI DOIs end `.s001` — exclude |
| 10.1002, 10.1111 | Wiley | `/doi/pdfdirect/{doi}?download=true` | `/doi/pdf/` returns HTML — the pdfdirect rewrite is mandatory; consent wall (Osano) |
| 10.1007 | Springer | `/content/pdf/{doi}.pdf` | 204 when not subscribed |
| 10.1038 | Nature | `/articles/{AID}.pdf` | |
| 10.1080 | T&F | `/doi/pdf/{doi}?download=true` | |
| 10.1039 | RSC | `/en/content/articlepdf/{year}/{code}/{suffix}` | Article pages sit behind Cloudflare that kills the extension; user passes once manually (`cf_clearance`), then articlepdf goes straight to the viewer. `code` = chars 3–4 of DOI suffix (`d3ta07486b`→`ta`); year from Crossref |
| 10.1016 | Elsevier SD | see T5 | WAF 403 on WebVPN egress — do NOT run SD through the VPN |
| 10.1149 | ECS (IOP) | site PDF button | 2015+ Meeting Abstracts have no PDFs; IOP `/pdf` returns HTML without entitlement; IP rate-limits ~17/h → `ERR_CONNECTION_RESET` |
| 10.3390 | MDPI | article-page `<a download>` | In-page fetch CORS-blocked; Content-Disposition makes browser download work |
| 10.1134 | Pleiades | — | 204 when not subscribed; deprioritize |

#### T5 — Elsevier ScienceDirect

Run via OpenAthens/direct institutional access, never through the WebVPN.
Log into OpenAthens (institution SSO) in the WebBridge browser first, then:

```bash
python3 S/vpn_download.py --direct --queue queue_sd.csv \
  --session sd-oa --delay-min 180 --delay-max 300 --max-consec-fail 5
# fallback when in-page fetch is blocked:
python3 S/oa_sd_download.py --queue queue_sd.csv --delay-min 180 --delay-max 300
```

Under `--direct`, `vpn_download.py` detects `sciencedirect.com` automatically
and uses the `sd_download` branch. Start at 180–300 s/item; if challenges
appear, slow to 300–600 s and expect multi-day runs with re-auths.

- `pdfft` links are guarded by a JS challenge (CRAFT): navigate the tab to the
  article's **own-PII** pdfft link → challenge auto-passes → tab lands on a
  signed `pdf.sciencedirectassets.com` URL → `fetch_pdf_b64` from the viewer
  page.
- **Own PII only.** Grabbing recommended-articles' pdfft links once tripped SD
  adaptive mitigation into abs-only pages for ~15 h. The code scopes by PII —
  keep it that way.
- Signed URLs 403 from plain Python (bound to browser session). If in-page
  fetch is also blocked (CORS/extension), fall back to `S/oa_sd_download.py`:
  inject `<a href=signed_url download>` click → watch `~/Downloads` for the
  **exact filename** (or `1-s2.0-{pii}-main.pdf`), ignoring unrelated
  `.crdownload` files → move into `pdfs/`, validate size + `%PDF-`.
- abs→full rewrite: `/science/article/abs/pii/` → `/science/article/pii/`.

#### T6 — Sci-Hub mirror fallback (`scihub_download.py`, `scihub_download_browser.py`)

**Unauthorized mirror.** Use only where you have explicit legal permission and
at your own risk. Prefer T1–T5; T6 is best for older paywalled papers the
archive project found: ~80% success on pre-2021 paywalled samples, ~29% on
post-2021 OA-recovery rows, and very low on 2023+ papers.

Two implementations ship in the skill:

- **`scihub_download.py`** — `requests` + `BeautifulSoup` + optional
  `cloudscraper`. Parses `<iframe/embed src>` / `onclick` / `.pdf` links,
  validates `%PDF` magic, mirror rotation, resume (`--resume` skips
  `downloaded`/`not_found`), rate controls (`--delay`, `--max-per-hour`,
  `--pause-every`). Requires `pip install requests beautifulsoup4 lxml`
  (`cloudscraper` optional).

  ```bash
  python3 S/scihub_download.py --csv paywalled.csv --pdf-dir pdfs \
      --log data/scihub_downloads.csv --delay 5 --max-per-hour 120 \
      --pause-every 50 --pause-seconds 300 --resume
  ```

- **`scihub_download_browser.py`** — Kimi WebBridge browser route for when
  `requests` hits DDoS-Guard / ALTCHA. Clicks the `.answer` button, waits for
  the browser proof-of-work, extracts the `.pdf` link, fetches as Blob, then
  triggers a browser download from `~/Downloads` into `pdfs/`. Closes the tab
  per DOI to avoid the tab-leak crash seen in production.

  ```bash
  python3 S/scihub_download_browser.py --csv paywalled.csv --session scihub-dl \
      --delay 5 --max-time 1800
  ```

Both use the same `safe(doi)` filename convention as the rest of the skill so
file-exists resume works across tiers. Default mirrors are built in; override
with `--scihub-url` or `SCIHUB_URL` env.

T6-specific pitfalls:

- Domains rotate and get blocked; mirror rotation is essential.
- `requests` alone often gets DDoS-Guard/ALTCHA; switch to the browser script.
- Sci-Hub does not cover recent papers (2023+); do not burn rate budget on them.
- Do **not** use Sci-Hub on the same browser session / IP as your institutional
  access — publishers and campuses monitor egress patterns.

## 2. Rate-limit policy (institutional batches)

Documented campus acceptable-use thresholds: ~20 papers/h ("3 min/article
normal reading speed"), ≤30 per database per session, 100/h hard red line;
universities publish violator names and freeze accounts 3–6 months — **the
account holder is personally liable**. Hence:

- 150–270 s randomized delay (≈13–16 papers/h; T5/ScienceDirect: 180–300 s),
  single reused tab.
- Round-robin publishers in the queue; ≤30 consecutive per publisher.
- Stop on VPN logout / publisher mitigation; cool down ≥24 h if flagged.
- Circuit breaker: `--max-consec-fail` defaults to 8; use 3–5 for fragile
  routes (ScienceDirect, first run on a new publisher).
- Time-box long rounds; ≤4 parallel browser sessions (6 crashed the browser);
  watch browser memory (Edge ballooned to 8+ GB from tab leaks — always
  `close_tab` per DOI / `close_session` at end; the scripts do this).
- Elsevier: avoid on WebVPN entirely (WAF flags VPN egress); use OpenAthens
  direct with extra care. OpenAthens = the user logs in via institution SSO in
  the WebBridge browser beforehand; `--direct` then rides that session.

## 3. WebBridge (Kimi) minimal API + pitfalls

Daemon: `http://127.0.0.1:10086/command` (env `WEBBRIDGE_URL`), POST
`{"action","args","session"}`. Actions: `navigate` (`url`, `newTab`,
`group_title`), `evaluate` (`code` → `res["data"]["value"]`), `click`,
`close_tab`, `close_session`. **Requires the `kimi-webbridge` skill** for
setup; the extension lives in exactly one browser — all logins (WebVPN,
OpenAthens, publisher) must be in that browser.

`fetch_pdf_b64` (the core trick): in-page `fetch(url,{credentials:'include'})`
→ blob on `window.__pdfBlob` → base64 in 400 KB chunks via
`FileReader.readAsDataURL` per slice → Python reassembles; verifies
content-type, byte count, `%PDF-` header; deletes partials. Reuses a stale
`__pdfBlob` from a timed-out evaluate before re-fetching (publishers throttle
repeats); init evaluate timeout 150 s for multi-MB files. This bypasses the
browser download manager, which (Edge) silently blocks repeated automatic
downloads from one origin.

Pitfalls learned the hard way:

- JS escaping through Python→JSON→daemon mangles regex backslashes — use
  `indexOf`-based string ops in injected JS.
- Never `window.location = ...` inside `evaluate` (race/timeout) — use the
  bridge `navigate` action.
- CDP browser-level commands are blocked (`Page.setDownloadBehavior`,
  `Browser.*`); PDF viewer pages are unscriptable on some sites (fetch from
  viewer times out on IOP; works on SD assets / Silverchair).
- Daemon 502s on heavy pages — usually self-recovers; per-DOI try/except keeps
  the batch going.
- stdout buffering hides progress in tee'd logs — print with `flush=True`.
- Cloudflare/CRAFT challenges cannot be solved by automation; they only pass
  when the browser genuinely has access (user solves once, IP/cookies good).

## 4. Queues: build & split

```bash
# paywalled.csv has a `doi` column — subsets are valid queues as-is
grep '^10\.1021/' paywalled.csv | grep -v '\.s001'        > queue_acs.csv
grep -E '^10\.(1002|1111)/' paywalled.csv                  > queue_wiley.csv
grep '^10\.1007/' paywalled.csv                            > queue_springer.csv
grep '^10\.1039/' paywalled.csv                            > queue_rsc.csv
grep '^10\.1016/' paywalled.csv                            > queue_sd.csv   # T5, NOT via VPN
grep -Ev '^10\.(1021|1002|1111|1007|1039|1016|1149|1134|3390)/' paywalled.csv > queue_misc.csv
```

ECS needs CSV-aware filtering (2015+ Meeting Abstracts have no PDFs;
columns: doi,title,year,journal,...):

```bash
python3 -c "
import csv
FIELDS = ['doi','title','year','journal','first_author','is_oa',
          'oa_status','pdf_url','landing_url','citation_count']
rows = [r for r in csv.DictReader(open('paywalled.csv'))
        if r['doi'].startswith('10.1149/')
        and not ('Meeting Abstracts' in (r.get('journal') or '')
                 and int(r.get('year') or 0) >= 2015)]
w = csv.DictWriter(open('queue_ecs.csv', 'w'), fieldnames=FIELDS,
                   extrasaction='ignore')
w.writeheader(); w.writerows(rows)"
```

Exclude up front: `.s001` SI DOIs, journal-cover DOIs, 2015+ ECS Meeting
Abstracts, unsubscribed publishers (e.g. Pleiades 10.1134), and MDPI (OA —
handle in T2).

Round-robin publishers in ≤30-item slices: `head -30 queue_x.csv > slice.csv`
per publisher per round (single reused tab; publisher rotates each round).
`queue_misc.csv` (Nature, T&F, smaller publishers) goes through the generic T3
flow. Regenerate a queue minus completed DOIs to see true remaining counts.

## 5. Conventions & failure taxonomy

```
safe_doi = re.sub(r'[^A-Za-z0-9._-]', '_', doi)[:120]     # filenames, joins
pdfs/{safe_doi}.pdf
downloaded_manifest.csv: doi,file,url,status,bytes
vpn_batch_state.jsonl:   {ts, i, doi, status, detail}
```

| Status | Meaning | Next step |
|--------|---------|-----------|
| `ok` | Valid PDF saved | — |
| `skip` | Already on disk / no access (abs page) | — |
| `not-marked-oa` | No OA flag, no pdf_url | T3 if institutional |
| `paywall` | 401/403/login page | T3–T5 |
| `bot-protection` | Cloudflare/challenge HTML | T2/T3 browser |
| `no-pdf` | OA flag but no location | Preprint search / T2 |
| `all candidates failed` | Links found, all fetch failed (often HTML challenge with 200) | T3/T4 route |
| `no pdfft link on page` | SD paywall/abs-only | Check access; retry after cool-down |
| `pdfft challenge did not complete` | SD CRAFT stuck | Cool down ≥24 h; manual pass |
| `pdf viewer did not open` | RSC Cloudflare | User passes once, retry |
| `logout` | VPN session died | Re-auth, rerun queue |
| `http-N` / `exception: ...` | Network/daemon | Retry later; self-recovers |
| false positive (leaflet/cover/SI) | File deleted | Exclusion regex + title spot-check |
| `not_found` | Sci-Hub has no copy | Try another source; record paywalled DOI |
| `blocked_by_cloudflare` / `altcha_timeout` | requests route blocked | Switch to `scihub_download_browser.py` |
| `download_error` / `blob_download_failed` | Link found but fetch/save failed | Retry later; mirror may be throttled |
| `no_pdf_link` | Sci-Hub page parsed but no link | not_found equivalent |

## 6. Verification discipline

- Every tier validates `%PDF-` magic + byte count before accepting.
- Acceptance spot-check on samples: first-page title vs expected paper
  (pypdf):

```python
from pypdf import PdfReader
r = PdfReader("pdfs/10.1002_adfm.202311426.pdf")
print((r.metadata or {}).get("/Title"), "|", r.pages[0].extract_text()[:200])
```

  This caught: HTML error pages saved as .pdf, journal leaflets, a cover PDF
  under an article-like DOI, and content/filename mismatches.
- Regenerate reports/stats from the data files at report time — hand-carried
  numbers go stale (the reference project shipped reports with outdated
  pipeline diagrams and copied-forward stat cards).

## 7. Production evidence (protonic-ceramic EIS corpus, 2026-07)

| Step | Result |
|------|--------|
| Harvest (37 queries, Crossref+EuropePMC, then OpenAlex) | 20,212 unique pool |
| Heuristic filter | CORE 2,896 / RELATED 1,631 / EXCLUDE 15,685 |
| LLM verification fan-out | corpus 1,742 (later 1,896 with local-library merge) |
| OA classify | 338 OA-with-URL vs 1,404 paywalled |
| T1 direct | ~38 ok of 240 attempts (bot walls dominate) |
| T2 browser (MDPI) | 53/60 (88%) |
| T3 WebVPN batch | 71/126 (56%) + retry 17/23 (74%) |
| T4 RSC articlepdf | 17/19 (89%), stragglers finished later |
| T5 ScienceDirect | pdfft flow proven; long queue ran over days with re-auths |
| T6 Sci-Hub (archive) | OA-recovery ~29% (24/84); pre-2021 paywalled ~80%; post-2021 drops sharply |
| Final coverage | ~1,425 PDFs / 1,856 corpus ≈ 77% (rest = no-access paywall) |

Key ceiling: pre-2020 papers ~71–96% obtainable, 2023+ only ~9–26% without
current institutional subscriptions — set user expectations accordingly.

## 8. What not to do

- T1–T5 are the preferred legal routes. **T6 (Sci-Hub / LibGen / similar) is
  an unauthorized mirror** — use it only where you have explicit legal
  permission and at your own risk. The skill includes it as a fallback, not a
  recommendation.
- Don't hammer publishers or Sci-Hub mirrors: no tight loops, no parallel tabs
  without delay.
- Don't treat HTML challenge pages as PDFs (validate magic bytes).
- Don't fetch pdfft links that aren't the article's own PII.
- Don't run ScienceDirect through a WebVPN (WAF flags the egress IP).
- Don't re-classify a user-curated paper set; trust curation boundaries.
- Don't commit `pdfs/` or large binary dumps.
- Historical Sci-Hub scripts under `session-history/scripts/` (or the live
  `survey-parpers/scripts/`) are the source material for the T6 scripts in this
  skill.
