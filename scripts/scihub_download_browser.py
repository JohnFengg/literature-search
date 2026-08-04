#!/usr/bin/env python3
"""Download PDFs from Sci-Hub via Kimi WebBridge browser (T6 of the
literature-search pipeline). Bypasses DDoS-Guard/ALTCHA by using a real
browser, fetch() + Blob URL + download attribute. This is an unauthorized
mirror route — use only where you have legal permission and at your own risk.

Requires the `kimi-webbridge` skill (daemon running at WEBBRIDGE_URL).

Usage:
    python3 scihub_download_browser.py --csv paywalled.csv
    python3 scihub_download_browser.py --csv paywalled.csv --session scihub-dl \
        --start 0 --end 100 --delay 5 --max-time 1800
"""
import argparse
import csv
import json
import os
import re
import time
import urllib.request
from pathlib import Path

BRIDGE = os.environ.get("WEBBRIDGE_URL", "http://127.0.0.1:10086/command")
DOWNLOAD_DIR = Path.home() / "Downloads"
TARGET_DIR = Path("pdfs")
SCIHUB_MIRRORS = ["https://sci-hub.red", "https://sci-hub.ru", "https://sci-hub.box"]


def bridge(action, args, session, timeout=30):
    payload = json.dumps({"action": action, "args": args, "session": session}).encode("utf-8")
    req = urllib.request.Request(BRIDGE, data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def safe(doi):
    return re.sub(r"[^A-Za-z0-9._-]", "_", doi)[:120]


def already_done(doi, pdf_dir: Path):
    return (pdf_dir / f"{safe(doi)}.pdf").exists()


def latest_download_pdf(before_mtime):
    pdfs = sorted(DOWNLOAD_DIR.glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in pdfs:
        if p.stat().st_mtime > before_mtime:
            return p
    return None


def solve_altcha(session):
    """Click the ALTCHA 'not a robot' button if present."""
    code = """(()=>{
        var btn=document.querySelector('.answer');
        if(btn){btn.click();return 'clicked';}
        return 'not_found';
    })()"""
    res = bridge("evaluate", {"code": code}, session, timeout=30)
    return res.get("ok") and res.get("data", {}).get("value") == "clicked"


def wait_for_altcha(session, max_wait=30):
    """Wait for ALTCHA verification to complete."""
    for _ in range(max_wait):
        time.sleep(1)
        code = """(()=>{
            return JSON.stringify({
                title: document.title,
                hasCaptcha: document.body.innerText.includes('机器人') || document.body.innerText.includes('robot'),
                hasPdf: !!document.querySelector('a[href*=".pdf"]')
            });
        })()"""
        res = bridge("evaluate", {"code": code}, session, timeout=30)
        if res.get("ok"):
            data = json.loads(res.get("data", {}).get("value", "{}"))
            if not data.get("hasCaptcha"):
                return True
    return False


def extract_pdf_url(session):
    """Extract PDF URL from the Sci-Hub page."""
    code = """(()=>{
        var links=[];
        document.querySelectorAll('a[href*=".pdf"]').forEach(a=>{links.push({href:a.href,text:a.innerText.trim().substring(0,50)});});
        return JSON.stringify(links);
    })()"""
    res = bridge("evaluate", {"code": code}, session, timeout=30)
    if res.get("ok"):
        links = json.loads(res.get("data", {}).get("value", "[]"))
        if links:
            return links[0]["href"]
    return None


def download_via_blob(pdf_url, doi, session, pdf_dir: Path):
    """Download PDF using fetch() + Blob URL + download attribute."""
    code = """(async()=>{
        try{
            var r=await fetch('%s',{credentials:'include'});
            if(!r.ok)return JSON.stringify({ok:false,status:r.status});
            var b=await r.blob();
            var url=URL.createObjectURL(b);
            var a=document.createElement('a');
            a.href=url;
            a.download='%s.pdf';
            document.body.appendChild(a);
            a.click();
            return JSON.stringify({ok:true,size:b.size});
        }catch(e){return JSON.stringify({error:e.toString()});}
    })()""" % (pdf_url.replace("'", "%27"), safe(doi).replace("'", "%27"))
    res = bridge("evaluate", {"code": code}, session, timeout=90)
    if res.get("ok"):
        data = json.loads(res.get("data", {}).get("value", "{}"))
        return data.get("ok", False)
    return False


def process_doi(doi, mirror, session, pdf_dir: Path):
    """Process a single DOI: navigate, solve captcha, extract PDF, download."""
    url = f"{mirror}/{doi}"
    print(f"  navigating to {url}")
    nav = bridge("navigate", {"url": url, "newTab": True}, session, timeout=60)
    if not nav.get("ok"):
        print(f"  navigate failed: {nav}")
        return False

    try:
        time.sleep(3)

        # Check for ALTCHA
        code = """(()=>{
            return JSON.stringify({
                hasCaptcha: document.body.innerText.includes('机器人') || document.body.innerText.includes('robot'),
                title: document.title
            });
        })()"""
        res = bridge("evaluate", {"code": code}, session, timeout=30)
        has_captcha = False
        if res.get("ok"):
            data = json.loads(res.get("data", {}).get("value", "{}"))
            has_captcha = data.get("hasCaptcha", False)

        if has_captcha:
            print("  ALTCHA detected, solving...")
            if not solve_altcha(session):
                print("  failed to click ALTCHA button")
                return False
            if not wait_for_altcha(session):
                print("  ALTCHA verification timeout")
                return False
            print("  ALTCHA solved")

        # Extract PDF URL
        pdf_url = extract_pdf_url(session)
        if not pdf_url:
            print("  no PDF link found")
            return False
        print(f"  PDF URL: {pdf_url[:80]}...")

        # Download via blob
        before_mtime = time.time()
        if not download_via_blob(pdf_url, doi, session, pdf_dir):
            print("  blob download failed")
            return False

        # Wait for download to complete
        for _ in range(20):
            time.sleep(1)
            p = latest_download_pdf(before_mtime)
            if p and p.stat().st_size > 10000:
                target = pdf_dir / f"{safe(doi)}.pdf"
                p.rename(target)
                print(f"  OK -> {target} ({target.stat().st_size} bytes)")
                return True
        print("  download timeout")
        return False
    finally:
        # Always close the current tab to prevent memory accumulation
        try:
            bridge("close_tab", {}, session, timeout=10)
        except Exception:
            pass


def main():
    parser = argparse.ArgumentParser(description="Download PDFs from Sci-Hub via browser")
    parser.add_argument("--csv", default="paywalled.csv", help="Input CSV with doi column")
    parser.add_argument("--pdf-dir", default="pdfs", help="PDF output directory")
    parser.add_argument("--session", default="scihub-download", help="WebBridge session name")
    parser.add_argument("--start", type=int, default=0, help="Start index (inclusive)")
    parser.add_argument("--end", type=int, default=0, help="End index (exclusive, 0 = all)")
    parser.add_argument("--limit", type=int, default=0, help="Max number of DOIs to try (0 = all)")
    parser.add_argument("--delay", type=float, default=5.0, help="Seconds between requests")
    parser.add_argument("--max-time", type=int, default=0, help="Max seconds to run (0 = no limit)")
    args = parser.parse_args()

    pdf_dir = Path(args.pdf_dir)
    pdf_dir.mkdir(exist_ok=True)

    # Load DOIs
    rows = []
    with open(args.csv, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if r.get("doi") and not already_done(r["doi"], pdf_dir):
                rows.append(r)

    # Apply start/end
    if args.end > 0:
        rows = rows[args.start:args.end]
    elif args.start > 0:
        rows = rows[args.start:]

    print(f"Papers to attempt: {len(rows)}")
    if args.limit:
        rows = rows[:args.limit]
        print(f"Limited to: {len(rows)}")

    ok = fail = 0
    t0 = time.time()
    for i, r in enumerate(rows, 1):
        if args.max_time > 0 and time.time() - t0 > args.max_time:
            print(f"\nTime limit reached ({args.max_time}s), stopping.")
            break
        doi = r["doi"]
        print(f"[{i}/{len(rows)}] {doi} ...", flush=True)

        success = False
        for mirror in SCIHUB_MIRRORS:
            try:
                if process_doi(doi, mirror, args.session, pdf_dir):
                    success = True
                    break
            except Exception as e:
                print(f"  mirror {mirror} error: {e}")
                continue

        if success:
            ok += 1
        else:
            fail += 1
            print(f"  FAILED")

        time.sleep(args.delay)

    print(f"\nDone: OK={ok} FAIL={fail}")
    # Clean up any remaining tabs in this session
    try:
        bridge("close_session", {}, args.session, timeout=10)
    except Exception:
        pass


if __name__ == "__main__":
    main()
