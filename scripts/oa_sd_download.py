#!/usr/bin/env python3
"""Download ScienceDirect (Elsevier) PDFs via OpenAthens/direct access (T5).

Uses a browser-native download trigger because fetch() from the PDF viewer /
article page fails due to CORS / extension restrictions in some environments.
Prefer the sd_download path inside vpn_download.py (chunked base64) first; use
this script when in-page fetch is blocked.

Usage:
    python3 oa_sd_download.py --queue sd_queue.csv --session oa-sd \
        --delay-min 180 --delay-max 300 --max-consec-fail 5

Queue CSV only needs a `doi` column (10.1016/... DOIs). Resume is file-based:
DOIs whose PDF already sits in --pdf-dir are skipped.
"""
import argparse
import csv
import json
import random
import re
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import vpn_download
vpn_download.DIRECT = True
from vpn_download import bridge, eval_js, safe, TARGET_DIR, STATE_LOG, MANIFEST, wait_landing

DOWNLOAD_DIR = Path.home() / "Downloads"


def log_state(rec):
    STATE_LOG.parent.mkdir(exist_ok=True)
    with STATE_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def append_manifest(doi, size):
    MANIFEST.parent.mkdir(exist_ok=True)
    exists = MANIFEST.exists()
    with MANIFEST.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(["doi", "file", "url", "status", "bytes"])
        w.writerow([doi, f"pdfs/{safe(doi)}.pdf", f"https://doi.org/{doi}", "ok", size])


def wait_for_download(fname, pii=None, timeout=300):
    """Wait for Downloads/{fname} or PII-based filename to appear. Returns final path or None."""
    start = time.time()
    target = DOWNLOAD_DIR / fname
    crd = DOWNLOAD_DIR / f"{fname}.crdownload"
    pii_pdf = DOWNLOAD_DIR / f"1-s2.0-{pii}-main.pdf" if pii else None
    pii_crd = DOWNLOAD_DIR / f"1-s2.0-{pii}-main.pdf.crdownload" if pii else None
    while time.time() - start < timeout:
        if target.exists():
            return target
        if pii_pdf and pii_pdf.exists():
            return pii_pdf
        if crd.exists() or (pii_crd and pii_crd.exists()):
            time.sleep(3)
            continue
        # neither exists yet; download may not have started
        time.sleep(2)
    return None


def sd_download(doi, session, first=False):
    """Download one ScienceDirect DOI. Returns (status, detail)."""
    if (TARGET_DIR / f"{safe(doi)}.pdf").exists():
        return "skip", "already in pdfs/"

    article_url = f"https://doi.org/{doi}"
    nav_args = {"url": article_url, "newTab": True, "group_title": "文献下载"} if first else {"url": article_url}
    bridge("navigate", nav_args, session, timeout=60)
    d = wait_landing(session)
    print(f"  landed: {d.get('u','?')[:100]}")

    if "/science/article/abs/pii/" in d.get("u", ""):
        full = d["u"].replace("/science/article/abs/pii/", "/science/article/pii/")
        print(f"  abs->full: {full[:100]}")
        bridge("navigate", {"url": full}, session, timeout=60)
        d = wait_landing(session)
        print(f"  landed2: {d.get('u','?')[:100]}")

    # find pdfft link
    code = """(()=>{
        var seg=location.href.split('/pii/')[1]||'';
        var pii=seg.split('?')[0].split('/')[0];
        var a=[...document.querySelectorAll('a')].find(a=>(a.href||'').indexOf('pdfft')>=0 && a.href.indexOf(pii)>=0);
        return a?a.href:'';
    })()"""
    link = eval_js(code, session)
    if not link:
        return "skip", "no access (abs page)"
    print(f"  pdfft: {link[:110]}")

    bridge("navigate", {"url": link}, session, timeout=60)
    print("  waiting for signed PDF URL...")
    signed_url = None
    for i in range(45):
        time.sleep(2)
        u = eval_js("location.href", session, timeout=15)
        ct = eval_js("document.contentType", session, timeout=15)
        if u and "pdf.sciencedirectassets.com" in u and ct == "application/pdf":
            signed_url = u
            print(f"  signed URL loaded: {u[:100]}")
            break
    if not signed_url:
        return "fail", "pdfft challenge did not complete"

    # extract PII for fallback filename matching
    pii = None
    m = re.search(r"/pii/([^/?]+)", d.get("u", ""))
    if m:
        pii = m.group(1)

    # trigger browser download with a unique filename
    fname = f"{safe(doi)}.pdf"
    dl_code = f"""(()=>{{
        var a=document.createElement('a');
        a.href=location.href;
        a.download='{fname}';
        document.body.appendChild(a);
        a.click();
        return 'download triggered';
    }})()"""
    r = eval_js(dl_code, session, timeout=15)
    print(f"  download trigger: {r}")

    final = wait_for_download(fname, pii=pii, timeout=300)
    if not final or not final.exists():
        return "fail", "browser download did not complete"

    # move to pdfs/
    TARGET_DIR.mkdir(exist_ok=True)
    dest = TARGET_DIR / fname
    import shutil
    shutil.move(str(final), str(dest))
    size = dest.stat().st_size
    if size < 8000 or dest.open("rb").read(5) != b"%PDF-":
        dest.unlink(missing_ok=True)
        return "fail", "bad file after download"
    return "ok", f"{size} bytes"


def run_batch(queue, session, delay_min, delay_max, max_consec_fail):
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
                status, detail = sd_download(doi, session, first=first)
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
            else:
                fail += 1
                consec_fail += 1
                if consec_fail >= max_consec_fail:
                    print(f"{max_consec_fail} consecutive failures - stopping.", flush=True)
                    log_state({"ts": int(time.time()), "status": "STOPPED_CONSEC_FAIL"})
                    return False
            if i < len(dois):
                # Skips are instant (PDF already on disk) — short pause only.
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
    global TARGET_DIR, MANIFEST, STATE_LOG
    ap = argparse.ArgumentParser()
    ap.add_argument("--queue", required=True)
    ap.add_argument("--session", default="oa-sd")
    ap.add_argument("--pdf-dir", help="PDF output dir (default: pdfs/)")
    ap.add_argument("--manifest", help="manifest CSV (default: data/downloaded_manifest.csv)")
    ap.add_argument("--state-log", help="JSONL state log (default: data/vpn_batch_state.jsonl)")
    ap.add_argument("--delay-min", type=float, default=180)
    ap.add_argument("--delay-max", type=float, default=300)
    ap.add_argument("--max-consec-fail", type=int, default=5)
    a = ap.parse_args()
    # Rebind both the vpn_download module attrs and this module's imported names.
    if a.pdf_dir:
        vpn_download.TARGET_DIR = TARGET_DIR = Path(a.pdf_dir)
    if a.manifest:
        vpn_download.MANIFEST = MANIFEST = Path(a.manifest)
    if a.state_log:
        vpn_download.STATE_LOG = STATE_LOG = Path(a.state_log)
    ok = run_batch(a.queue, a.session, a.delay_min, a.delay_max, a.max_consec_fail)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
