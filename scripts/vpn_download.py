#!/usr/bin/env python3
"""Download paywalled PDFs via Kimi WebBridge — through a Ruijie WebVPN
(campus proxy) or --direct with publisher-site institutional logins
(OpenAthens/CARSI) already present in the browser.

Single DOI:
    python3 vpn_download.py DOI [--probe] [--direct]
Batch queue (rate-limited, one reused tab, logout detection):
    python3 vpn_download.py --queue paywalled.csv --session vpn-batch \
        --delay-min 150 --delay-max 270

Queue CSV only needs a `doi` column — paywalled.csv from the classify
stage (literature_search.py / resolve_oa.py) works directly. Resume is
file-based: DOIs whose PDF already sits in --pdf-dir are skipped.

Requires the Kimi WebBridge daemon (see the kimi-webbridge skill) and a
browser already logged into the WebVPN / publisher sites.
"""
import argparse
import csv
import json
import os
import random
import re
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from webvpn_url import encode_host

BRIDGE = os.environ.get("WEBBRIDGE_URL", "http://127.0.0.1:10086/command")
VPN_BASE = os.environ.get("WEBVPN_BASE", "https://n.ustb.edu.cn")
TARGET_DIR = Path("pdfs")
MANIFEST = Path("data/downloaded_manifest.csv")
STATE_LOG = Path("data/vpn_batch_state.jsonl")


DIRECT = False  # --direct: bypass WebVPN, use publisher site logins (e.g. IOP CARSI)


def bridge(action, args, session, timeout=30, retries=2):
    payload = json.dumps({"action": action, "args": args, "session": session}).encode("utf-8")
    last = None
    for _ in range(retries + 1):
        try:
            req = urllib.request.Request(BRIDGE, data=payload, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e
            time.sleep(3)
    raise last


def safe(doi):
    return re.sub(r"[^A-Za-z0-9._-]", "_", doi)[:120]


def proxied(url):
    from urllib.parse import urlparse
    t = urlparse(url)
    path = t.path or "/"
    if t.query:
        path += "?" + t.query
    return f"{VPN_BASE}/{t.scheme}/{encode_host(t.netloc)}{path}"


def eval_js(code, session, timeout=60):
    res = bridge("evaluate", {"code": code}, session, timeout=timeout)
    if not res.get("ok"):
        return None
    return res.get("data", {}).get("value")


def wait_landing(session, max_wait=40):
    """Wait until URL stabilizes and any security interstitial clears."""
    last = None
    stable = 0
    d = {}
    for _ in range(max_wait):
        time.sleep(1)
        try:
            v = eval_js("JSON.stringify({u:location.href,t:document.title,ready:document.readyState,"
                        "chk:(document.body?document.body.innerText:'').substring(0,200)})", session)
        except Exception:
            continue
        if not v:
            continue
        d = json.loads(v)
        if "安全验证" in d.get("chk", "") or "请稍候" in d.get("t", "") or "Just a moment" in d.get("t", ""):
            last = None
            stable = 0
            continue
        if d["u"] == last and d["ready"] == "complete":
            stable += 1
            if stable >= 2:
                return d
        else:
            stable = 0
            last = d["u"]
    return d


PDF_LINK_JS = """(()=>{
    var out = {meta:null, links:[], host:location.host, url:location.href, title:document.title};
    var m = document.querySelector('meta[name="citation_pdf_url"]');
    if (m) out.meta = m.content;
    var sels = ['a[href*="pdfft"]','a[href*="articlepdf"]','a[href*="/doi/pdf"]','a[href*="/doi/epdf"]','a.pdf-download-btn','a[href*=".pdf"]'];
    var seen = {};
    sels.forEach(s=>{
        document.querySelectorAll(s).forEach(a=>{
            if(!seen[a.href]){seen[a.href]=1;out.links.push({href:a.href,text:(a.innerText||'').trim().substring(0,40)});}
        });
    });
    out.bodyHint = document.body ? document.body.innerText.substring(0,300) : '';
    return JSON.stringify(out);
})()"""

LOGIN_CHECK_JS = """JSON.stringify({
    u: location.href, t: document.title,
    pw: !!document.querySelector('input[type=password]'),
    hasPdf: !!document.querySelector('meta[name="citation_pdf_url"]')
})"""


def is_login_page(session):
    """Detect VPN/CAS logout: password field and no article content."""
    try:
        v = eval_js(LOGIN_CHECK_JS, session, timeout=20)
    except Exception:
        return False
    if not v:
        return False
    d = json.loads(v)
    url_l = d["u"].lower()
    if d["pw"] and not d["hasPdf"]:
        return True
    if "登录" in d["t"] or "login" in url_l or "auth" in url_l.split("/")[3:]:
        return True
    return False


def ensure_proxied(url):
    if not url:
        return None
    if DIRECT:
        return url if url.startswith("http") else None
    if url.startswith(VPN_BASE):
        return url
    if url.startswith("http"):
        return proxied(url)
    return None


EXCLUDE_PAT = re.compile(
    r"leaflet|suppl|supp|/si/|si_|esm|mediaobjects|cover|masthead|sample|/toc|"
    r"erratum|corrigendum|advert|flyer|leaf|brochure|issue_info|frontmatter", re.I)


def candidate_urls(info, doi):
    """Ordered candidate PDF URLs (proxied). Meta citation_pdf_url first;
    links matching the article's DOI tail next; generic links last.
    Anything looking like a leaflet/SI/cover is excluded entirely."""
    cands = []
    meta = ensure_proxied(info.get("meta"))
    if meta:
        cands.append(meta)
        if "onlinelibrary.wiley.com" in meta or "/doi/pdf/" in meta:
            cands.insert(0, meta.replace("/doi/pdf/", "/doi/pdfdirect/") + "?download=true")
    tail = re.sub(r"[^a-z0-9]", "", doi.split("/")[-1].lower())
    matched, generic = [], []
    for l in info.get("links", []):
        href = l.get("href", "")
        if EXCLUDE_PAT.search(href):
            continue
        u = ensure_proxied(href)
        if not u or u in cands:
            continue
        norm = re.sub(r"[^a-z0-9]", "", href.lower())
        (matched if tail and tail in norm else generic).append(u)
    return cands + matched + generic


def fetch_pdf_b64(pdf_url, doi, session, chunk=400 * 1024):
    """Fetch PDF in-page and transfer to Python as base64 chunks.

    Avoids the browser download manager entirely (Edge blocks repeated
    automatic downloads from the same origin).
    Returns (ok, size_or_detail).
    """
    init = """(async()=>{
        try{
            var r=await fetch('%s',{credentials:'include'});
            if(!r.ok)return JSON.stringify({ok:false,status:r.status});
            var ct=r.headers.get('content-type')||'';
            var b=await r.blob();
            if(ct.indexOf('pdf')<0)return JSON.stringify({ok:false,status:r.status,ct:ct,size:b.size});
            window.__pdfBlob=b;
            return JSON.stringify({ok:true,size:b.size,ct:ct});
        }catch(e){return JSON.stringify({error:e.toString()});}
    })()""" % pdf_url.replace("'", "%27")
    d = None
    for attempt in range(3):
        try:
            # A previous attempt whose evaluate timed out may still have
            # completed in-page; reuse that blob instead of re-fetching
            # (repeated fetches get throttled by the publisher).
            pv = eval_js("window.__pdfBlob ? JSON.stringify({ok:true,size:window.__pdfBlob.size,reused:true}) : ''",
                         session, timeout=15)
            if pv:
                d = json.loads(pv)
                break
            v = eval_js(init, session, timeout=150)
            d = json.loads(v) if v else None
            if d is not None:
                break
        except Exception as e:
            print(f"  fetch init attempt {attempt+1} failed: {str(e)[:60]}")
            time.sleep(5)
    if d is None:
        return False, "init evaluate failed x3"
    if not d.get("ok"):
        return False, str(d)
    size = d["size"]
    n = max(1, -(-size // chunk))
    out = TARGET_DIR / f"{safe(doi)}.pdf"
    TARGET_DIR.mkdir(exist_ok=True)
    with out.open("wb") as f:
        for i in range(n):
            code = """(async()=>{
                var b=window.__pdfBlob; if(!b) return JSON.stringify({error:'blob gone'});
                var CH=%d, i=%d;
                var s=b.slice(i*CH,(i+1)*CH);
                var durl=await new Promise(res=>{var fr=new FileReader();fr.onload=()=>res(fr.result);fr.readAsDataURL(s);});
                return JSON.stringify({data:durl.split(',')[1]});
            })()""" % (chunk, i)
            cv = eval_js(code, session, timeout=60)
            cd = json.loads(cv) if cv else {}
            if "data" not in cd:
                out.unlink(missing_ok=True)
                eval_js("window.__pdfBlob=null; 'cleared'", session, timeout=10)
                return False, f"chunk {i} lost: {cd}"
            import base64
            f.write(base64.b64decode(cd["data"]))
    eval_js("window.__pdfBlob=null; 'cleared'", session, timeout=10)
    if out.stat().st_size != size:
        sz = out.stat().st_size
        out.unlink(missing_ok=True)
        return False, f"size mismatch {sz}!={size}"
    if out.open("rb").read(5) != b"%PDF-":
        out.unlink(missing_ok=True)
        return False, "bad header"
    return True, f"{size} bytes"


def rsc_download(doi, session, first=False):
    """RSC: article pages are behind a Cloudflare interstitial that kills the
    extension, but the /en/content/articlepdf/<year>/<jl>/<suffix> URL goes
    straight to the PDF viewer (needs cf_clearance, i.e. user solved it once).
    Year comes from CrossRef; journal code is chars 2-3 of the DOI suffix."""
    suffix = doi.split("/")[-1]
    code = suffix[2:4] if re.match(r"^[a-z]\d[a-z]{2}", suffix) else ""
    if not code:
        return "fail", "cannot derive RSC journal code"
    year = ""
    try:
        import urllib.parse
        url = "https://api.crossref.org/works/" + urllib.parse.quote(doi)
        req = urllib.request.Request(url, headers={"User-Agent": "corpus-dl/1.0 (mailto:dl@example.com)"})
        with urllib.request.urlopen(req, timeout=15) as r:
            m = json.loads(r.read().decode("utf-8"))["message"]
            year = str((m.get("issued", {}).get("date-parts") or [[""]])[0][0])
    except Exception:
        pass
    if not year:
        return "fail", "crossref year lookup failed"
    pdf_url = f"https://pubs.rsc.org/en/content/articlepdf/{year}/{code}/{suffix}"
    print(f"  rsc pdf: {pdf_url}")
    nav_args = {"url": pdf_url, "newTab": True, "group_title": "文献下载"} if first else {"url": pdf_url}
    bridge("navigate", nav_args, session, timeout=60)
    for _ in range(20):
        time.sleep(3)
        try:
            ct = eval_js("document.contentType", session, timeout=15)
        except Exception:
            continue
        if ct == "application/pdf":
            full = eval_js("location.href", session, timeout=15)
            ok, detail = fetch_pdf_b64(full, doi, session)
            return ("ok", detail) if ok else ("fail", detail)
    return "fail", "pdf viewer did not open (challenge?)"


def sd_download(doi, session):
    """ScienceDirect: pdfft is guarded by a JS challenge (CRAFT). Navigate the
    tab to the article's own pdfft link; the challenge completes and the tab
    lands on a signed pdf.sciencedirectassets.com URL, which we then fetch."""
    code = """(()=>{
        var seg=location.href.split('/pii/')[1]||'';
        var pii=seg.split('?')[0].split('/')[0];
        var a=[...document.querySelectorAll('a')].find(a=>(a.href||'').indexOf('pdfft')>=0 && a.href.indexOf(pii)>=0);
        return a?a.href:'';
    })()"""
    link = eval_js(code, session)
    if not link:
        return "fail", "no pdfft link on page"
    print(f"  pdfft: {link[:110]}")
    bridge("navigate", {"url": link}, session, timeout=60)
    for _ in range(20):
        time.sleep(2)
        try:
            u = eval_js("location.href", session, timeout=15)
        except Exception:
            continue
        if u and "pdf.sciencedirectassets.com" in u:
            for attempt in range(2):
                try:
                    ok, detail = fetch_pdf_b64(u, doi, session)
                    return ("ok", detail) if ok else ("fail", detail)
                except Exception as e:
                    print(f"  b64 attempt {attempt+1} exception: {str(e)[:80]}")
                    time.sleep(8)
            return "fail", "fetch_pdf_b64 exceptions"
    return "fail", "pdfft challenge did not complete"


def process_doi(doi, session, probe_only=False, first=False):
    """Returns (status, detail): ok | fail | logout | skip."""
    if (TARGET_DIR / f"{safe(doi)}.pdf").exists():
        return "skip", "already in pdfs/"
    if DIRECT and doi.lower().startswith("10.1039/"):
        return rsc_download(doi, session, first)
    start_url = f"https://doi.org/{doi}" if DIRECT else proxied(f"https://doi.org/{doi}")
    nav_args = {"url": start_url, "group_title": "VPN 文献下载"} if first else {"url": start_url}
    nav_args["newTab"] = bool(first)
    bridge("navigate", nav_args, session, timeout=60)
    d = wait_landing(session)
    print(f"  landed: {d.get('u','?')[:100]}")
    print(f"  title: {d.get('t','?')[:80]}")

    if DIRECT and "/science/article/abs/pii/" in d.get("u", ""):
        full = d["u"].replace("/science/article/abs/pii/", "/science/article/pii/")
        print(f"  abs page -> full text: {full[:100]}")
        bridge("navigate", {"url": full}, session, timeout=60)
        d = wait_landing(session)
        print(f"  landed: {d.get('u','?')[:100]}")
        print(f"  title: {d.get('t','?')[:80]}")

    if not DIRECT and is_login_page(session):
        return "logout", "VPN login page detected"

    v = eval_js(PDF_LINK_JS, session)
    if not v:
        return "fail", "cannot evaluate page"
    info = json.loads(v)
    print(f"  meta: {info.get('meta')}")
    for l in info["links"][:3]:
        print(f"  link: {l['href'][:100]}  [{l['text'][:25]}]")
    if probe_only:
        hint = info.get("bodyHint", "").replace("\n", " ")[:150]
        print(f"  body: {hint}")
        return "ok", "probe"

    if "sciencedirect.com" in info.get("host", ""):
        return sd_download(doi, session)

    cands = candidate_urls(info, doi)
    if not cands:
        return "fail", "no pdf url"
    for pdf_url in cands:
        print(f"  try: {pdf_url[:110]}")
        ok, detail = fetch_pdf_b64(pdf_url, doi, session)
        print(f"  fetch: {ok} {detail}")
        if ok:
            return "ok", detail
    return "fail", "all candidates failed"


def append_manifest(doi, size):
    MANIFEST.parent.mkdir(exist_ok=True)
    exists = MANIFEST.exists()
    with MANIFEST.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(["doi", "file", "url", "status", "bytes"])
        w.writerow([doi, f"pdfs/{safe(doi)}.pdf", f"https://doi.org/{doi}", "ok", size])


def log_state(rec):
    STATE_LOG.parent.mkdir(exist_ok=True)
    with STATE_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def run_batch(queue, session, delay_min, delay_max, max_consec_fail=8):
    dois = []
    with open(queue, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            dois.append(row["doi"])
    print(f"queue: {len(dois)} DOIs, delay {delay_min}-{delay_max}s")
    ok = fail = skip = 0
    consec_fail = 0
    first = True
    try:
        for i, doi in enumerate(dois, 1):
            print(f"\n[{i}/{len(dois)}] {doi}  (ok={ok} fail={fail} skip={skip})", flush=True)
            try:
                status, detail = process_doi(doi, session, first=first)
            except Exception as e:
                status, detail = "fail", f"exception: {str(e)[:120]}"
            first = False
            print(f"  => {status}: {detail}", flush=True)
            log_state({"ts": int(time.time()), "i": i, "doi": doi, "status": status, "detail": detail})
            if status == "ok":
                ok += 1
                consec_fail = 0
                m = re.search(r"(\d+) bytes", detail)
                append_manifest(doi, int(m.group(1)) if m else 0)
            elif status == "skip":
                skip += 1
            elif status == "logout":
                print("VPN SESSION LOST - stopping. Please re-login and restart.", flush=True)
                log_state({"ts": int(time.time()), "status": "STOPPED_LOGOUT"})
                return False
            else:
                fail += 1
                consec_fail += 1
                if not DIRECT and is_login_page(session):
                    print("VPN SESSION LOST (after failure) - stopping.", flush=True)
                    log_state({"ts": int(time.time()), "status": "STOPPED_LOGOUT"})
                    return False
                if consec_fail >= max_consec_fail:
                    print(f"{max_consec_fail} consecutive failures - stopping.", flush=True)
                    log_state({"ts": int(time.time()), "status": "STOPPED_CONSEC_FAIL"})
                    return False
            if i < len(dois):
                # Skips are instant (PDF already on disk) — don't burn the
                # full politeness delay on them.
                time.sleep(3 if status == "skip" else random.uniform(delay_min, delay_max))
    finally:
        try:
            bridge("close_session", {}, session, timeout=15)
        except Exception:
            pass
    print(f"\nDONE: ok={ok} fail={fail} skip={skip} / {len(dois)}", flush=True)
    log_state({"ts": int(time.time()), "status": "DONE", "ok": ok, "fail": fail, "skip": skip})
    return True


def main():
    global DIRECT, VPN_BASE, TARGET_DIR, MANIFEST, STATE_LOG
    ap = argparse.ArgumentParser()
    ap.add_argument("doi", nargs="?")
    ap.add_argument("--queue")
    ap.add_argument("--session", default="vpn-dl")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--direct", action="store_true",
                    help="bypass WebVPN; use publisher-site institutional login (e.g. IOP)")
    ap.add_argument("--vpn-base",
                    help=f"Ruijie WebVPN base URL (default: env WEBVPN_BASE or {VPN_BASE})")
    ap.add_argument("--pdf-dir", help="PDF output dir (default: pdfs/)")
    ap.add_argument("--manifest", help="manifest CSV (default: data/downloaded_manifest.csv)")
    ap.add_argument("--state-log", help="JSONL state log (default: data/vpn_batch_state.jsonl)")
    ap.add_argument("--delay-min", type=float, default=150)
    ap.add_argument("--delay-max", type=float, default=270)
    ap.add_argument("--max-consec-fail", type=int, default=8)
    a = ap.parse_args()
    DIRECT = a.direct
    if a.vpn_base:
        VPN_BASE = a.vpn_base.rstrip("/")
    if a.pdf_dir:
        TARGET_DIR = Path(a.pdf_dir)
    if a.manifest:
        MANIFEST = Path(a.manifest)
    if a.state_log:
        STATE_LOG = Path(a.state_log)

    if a.queue:
        ok = run_batch(a.queue, a.session, a.delay_min, a.delay_max, a.max_consec_fail)
        sys.exit(0 if ok else 1)

    if not a.doi:
        ap.error("need DOI or --queue")
    try:
        status, detail = process_doi(a.doi, a.session, a.probe, first=True)
        print(f"=> {status}: {detail}")
    finally:
        try:
            bridge("close_tab", {}, a.session, timeout=10)
        except Exception:
            pass
    sys.exit(0 if status in ("ok", "skip") else 1)


if __name__ == "__main__":
    main()
