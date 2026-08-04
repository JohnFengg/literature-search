#!/usr/bin/env python3
"""Sci-Hub batch PDF downloader (requests-based, T6 of the literature-search
pipeline). Mirrors are rotated; successful / not_found DOIs are skipped on
resume. This is an unauthorized mirror route — use only where you have legal
permission and at your own risk.

Requires: requests, beautifulsoup4, lxml. Optional: cloudscraper.
  pip install requests beautifulsoup4 lxml
  pip install cloudscraper   # if --cloudscraper

Usage:
    python3 scihub_download.py
    python3 scihub_download.py --pdf-dir pdfs --log data/scihub_downloads.csv
    python3 scihub_download.py --csv paywalled.csv --limit 50 --delay 5 \
        --max-per-hour 120 --pause-every 50 --pause-seconds 300
    python3 scihub_download.py --scihub-url https://sci-hub.se --dry-run
    python3 scihub_download.py --resume --max-per-hour 150
"""

"""
通过 Sci-Hub 批量补全缺失 PDF 的下载脚本。

功能：
1. 读取 CSV 中的 DOI。
2. 检查 pdfs/ 目录下是否已存在对应 PDF。
3. 对缺失的 DOI 访问 Sci-Hub，解析页面中的 PDF 链接并下载。
4. 在日志 CSV 中留下痕迹：哪些已存在、哪些新下载、哪些未找到、哪些出错。
5. 每次运行额外生成摘要 JSON，列出本次下载成功与未找到的 DOI。
"""

import argparse
import csv
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup


DEFAULT_SCIHUB_MIRRORS = [
    "https://sci-hub.st",
    "https://sci-hub.ru",
    "https://sci-hub.se",
    "https://sci-hub.red",
    "https://sci-hub.box",
]
DEFAULT_CSVS = ["openaccess.csv", "paywalled.csv"]
DEFAULT_PDF_DIR = "pdfs"
DEFAULT_LOG = "data/scihub_downloads.csv"
DEFAULT_DELAY = 5.0
DEFAULT_TIMEOUT = 30


def parse_scihub_mirrors(arg_urls=None):
    """解析 Sci-Hub 镜像列表：参数 > 环境变量 SCIHUB_URL > 内置默认。"""
    if arg_urls:
        return list(arg_urls)
    env = os.environ.get("SCIHUB_URL", "")
    if env:
        return [u.strip() for u in env.split(",") if u.strip()]
    return DEFAULT_SCIHUB_MIRRORS


def safe_doi_filename(doi: str) -> str:
    """文件名与 literature-search skill 的 pdfs/{safe(doi)}.pdf 约定一致。"""
    return re.sub(r"[^A-Za-z0-9._-]", "_", doi.strip())[:120] + ".pdf"


def read_doi_records(csv_paths):
    """读取所有 CSV，返回 doi -> metadata 的映射。"""
    records = {}
    for path in csv_paths:
        p = Path(path)
        if not p.exists():
            print(f"[警告] CSV 文件不存在，跳过：{path}")
            continue
        with open(p, newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                doi = (row.get("doi") or "").strip()
                if not doi:
                    continue
                if doi not in records:
                    records[doi] = {
                        "doi": doi,
                        "title": (row.get("title") or "").strip(),
                        "sources": [],
                    }
                records[doi]["sources"].append(p.name)
    return records


def write_log_row(log_path: Path, row: dict):
    """向 CSV 日志追加一行。"""
    fieldnames = [
        "timestamp",
        "doi",
        "title",
        "source_csv",
        "status",
        "path",
        "message",
    ]
    exists = log_path.exists() and log_path.stat().st_size > 0
    with open(log_path, "a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        if not exists:
            writer.writeheader()
        writer.writerow(row)


def load_completed_dois(log_path: Path) -> set[str]:
    """
    读取历史日志，返回已经尘埃落定、无需重试的 DOI 集合。
    状态为 downloaded / not_found 的 DOI 会被跳过；
    网络错误、被拦截等状态允许重试。
    """
    if not log_path.exists():
        return set()
    final_status = {}
    with open(log_path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            doi = (row.get("doi") or "").strip()
            status = (row.get("status") or "").strip()
            if doi and status:
                final_status[doi] = status
    return {
        doi
        for doi, status in final_status.items()
        if status in {"downloaded", "not_found"}
    }


def create_session(scihub_url: str, prefer_cloudscraper: bool = False):
    """
    创建 HTTP session。
    如果用户要求且已安装 cloudscraper，则用它绕过 Cloudflare；
    否则使用 requests.Session 并携带较完整的浏览器头。
    """
    if prefer_cloudscraper:
        try:
            import cloudscraper

            print("[信息] 启用 cloudscraper 绕过 Cloudflare 保护")
            return cloudscraper.create_scraper()
        except ImportError:
            print(
                "[警告] cloudscraper 未安装，回退到普通 requests。"
                "如继续被 403 拦截，可尝试：pip install cloudscraper"
            )

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,image/apng,*/*;q=0.8"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "Referer": scihub_url,
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
            "Cache-Control": "max-age=0",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
            "sec-ch-ua": (
                '"Not_A Brand";v="8", "Chromium";v="120", '
                '"Google Chrome";v="120"'
            ),
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
        }
    )
    return session


def looks_like_cloudflare(text: str) -> bool:
    """简单判断页面是否被 Cloudflare 拦截。"""
    markers = ["Cloudflare", "cloudflare", "Just a moment", "cf-browser-verification"]
    return any(m in text for m in markers)


def looks_like_not_found(soup: BeautifulSoup) -> bool:
    """判断 Sci-Hub 页面是否显示未找到。"""
    text = soup.get_text(separator=" ", strip=True)
    patterns = [
        r"article\s+not\s+found",
        r"doi\s+not\s+found",
        r"not\s+found",
        r"не\s+найден",  # 俄语常见
    ]
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)


def extract_pdf_url(html: str, scihub_url: str) -> str | None:
    """从 Sci-Hub 返回的 HTML 中解析 PDF 真实链接。"""
    soup = BeautifulSoup(html, "lxml")

    # 常见情况：<iframe src="..."> 或 <embed src="...">
    for tag in soup.find_all(["iframe", "embed"]):
        src = tag.get("src")
        if src and str(src).strip() not in ("", "#"):
            return urljoin(scihub_url, str(src).strip())

    # 备选：<button onclick="location.href='...'"> 或 <a href="...">
    for tag in soup.find_all(["button", "a"]):
        onclick = tag.get("onclick") or ""
        m = re.search(r"location\.href\s*=\s*['\"](.*?)['\"]", str(onclick))
        if m:
            href = m.group(1).strip()
            if href and href not in ("#", ""):
                return urljoin(scihub_url, href)

        href = tag.get("href")
        if href:
            href = str(href).strip()
            if ".pdf" in href or "download" in href:
                return urljoin(scihub_url, href)

    return None


def download_pdf(session: requests.Session, pdf_url: str, pdf_path: Path, timeout: int) -> tuple[bool, str]:
    """下载并保存 PDF，返回 (是否成功, 消息)。"""
    try:
        r = session.get(pdf_url, timeout=timeout, stream=True)
    except Exception as e:
        return False, f"pdf_network_error:{e}"

    if r.status_code != 200:
        return False, f"pdf_http_{r.status_code}"

    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = pdf_path.with_suffix(".pdf.tmp")

    valid_pdf = False
    try:
        with open(tmp_path, "wb") as fh:
            first_chunk = True
            for chunk in r.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                if first_chunk:
                    if chunk.startswith(b"%PDF"):
                        valid_pdf = True
                    first_chunk = False
                fh.write(chunk)
        if not valid_pdf:
            tmp_path.unlink(missing_ok=True)
            return False, "invalid_pdf"
        tmp_path.replace(pdf_path)
        return True, "ok"
    except Exception as e:
        tmp_path.unlink(missing_ok=True)
        return False, f"save_error:{e}"


def query_scihub(
    doi: str,
    session: requests.Session,
    scihub_url: str,
    timeout: int,
) -> tuple[str | None, str]:
    """
    访问单个 Sci-Hub 镜像并尝试解析 PDF 链接。
    返回 (pdf_url, 状态消息)。pdf_url 为 None 表示未找到或失败。
    """
    url = f"{scihub_url.rstrip('/')}/{doi}"
    try:
        r = session.get(url, timeout=timeout)
    except Exception as e:
        return None, f"network_error:{e}"

    if r.status_code != 200:
        return None, f"http_{r.status_code}"

    if looks_like_cloudflare(r.text):
        return None, "blocked_by_cloudflare"

    soup = BeautifulSoup(r.text, "lxml")
    if looks_like_not_found(soup):
        return None, "not_found"

    pdf_url = extract_pdf_url(r.text, scihub_url)
    if not pdf_url:
        return None, "no_pdf_link"

    return pdf_url, "ok"


def query_scihub_with_mirrors(
    doi: str,
    session: requests.Session,
    scihub_urls: list[str],
    timeout: int,
) -> tuple[str | None, str, str | None]:
    """
    按顺序尝试多个 Sci-Hub 镜像，直到成功或全部失败。
    返回 (pdf_url, 状态消息, 实际使用的镜像URL)。
    """
    last_status = "no_mirror"
    for url in scihub_urls:
        pdf_url, status = query_scihub(doi, session, url, timeout)
        if pdf_url is not None:
            return pdf_url, status, url
        # 某个镜像明确返回“未找到”时，其他镜像大概率也一样，直接停止
        if status == "not_found":
            return None, status, url
        last_status = status
    return None, last_status, None


def main():
    parser = argparse.ArgumentParser(
        description="通过 Sci-Hub 补全缺失的 PDF 并记录下载痕迹。"
    )
    parser.add_argument(
        "--csv",
        action="append",
        default=None,
        help="输入 CSV 文件路径（可多次指定，默认 openaccess.csv 与 paywalled.csv）",
    )
    parser.add_argument("--pdf-dir", default=DEFAULT_PDF_DIR, help="PDF 保存目录")
    parser.add_argument("--log", default=DEFAULT_LOG, help="下载痕迹 CSV 日志路径")
    parser.add_argument(
        "--scihub-url",
        action="append",
        default=None,
        help="Sci-Hub 镜像 URL，可多次指定；默认使用内置镜像列表轮换",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help="两次网络请求之间的间隔秒数（默认 5.0）",
    )
    parser.add_argument(
        "--timeout", type=int, default=DEFAULT_TIMEOUT, help="请求超时秒数"
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="最多尝试下载多少个缺失 PDF，0 表示不限制",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅检查已存在/缺失情况，不访问 Sci-Hub 也不下载",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="跳过日志中已标记为 downloaded / not_found 的 DOI，用于断点续传",
    )
    parser.add_argument(
        "--cloudscraper",
        action="store_true",
        help="如果已安装 cloudscraper，则使用它绕过 Cloudflare（pip install cloudscraper）",
    )
    parser.add_argument(
        "--jitter",
        type=float,
        default=1.0,
        help="在 delay 基础上额外随机等待 0~jitter 秒（默认 1.0）",
    )
    parser.add_argument(
        "--max-per-hour",
        type=float,
        default=0,
        help="每小时最多尝试多少个请求（0 表示不限制，建议 100~200）",
    )
    parser.add_argument(
        "--pause-every",
        type=int,
        default=0,
        help="每成功/尝试 N 个请求后主动暂停一次（0 表示不暂停）",
    )
    parser.add_argument(
        "--pause-seconds",
        type=float,
        default=60.0,
        help="配合 --pause-every，每次暂停的秒数（默认 60）",
    )
    args = parser.parse_args()

    csv_paths = args.csv if args.csv else DEFAULT_CSVS
    pdf_dir = Path(args.pdf_dir)
    pdf_dir.mkdir(parents=True, exist_ok=True)
    log_path = Path(args.log)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    scihub_urls = parse_scihub_mirrors(args.scihub_url)
    print(f"[信息] Sci-Hub 镜像：{', '.join(scihub_urls)}")
    print(f"[信息] 读取 CSV：{', '.join(csv_paths)}")
    records = read_doi_records(csv_paths)
    print(f"[信息] 共读取 {len(records)} 个唯一 DOI")

    # 统计当前状态
    already_present = []
    missing = []
    for doi, meta in records.items():
        pdf_name = safe_doi_filename(doi)
        pdf_path = pdf_dir / pdf_name
        if pdf_path.exists() and pdf_path.stat().st_size > 0:
            already_present.append((doi, meta, pdf_path))
        else:
            missing.append((doi, meta, pdf_path))

    print(f"[信息] 已存在 PDF：{len(already_present)}，缺失：{len(missing)}")

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if args.dry_run:
        dryrun_ts = timestamp.replace(":", "")
        dryrun_log = log_path.parent / f"scihub_downloads_dryrun_{dryrun_ts}.csv"
        print(f"[干运行] 不访问 Sci-Hub。结果保存到：{dryrun_log}")
        for doi, meta, pdf_path in already_present:
            write_log_row(
                dryrun_log,
                {
                    "timestamp": timestamp,
                    "doi": doi,
                    "title": meta["title"],
                    "source_csv": ";".join(sorted(set(meta["sources"]))),
                    "status": "already_present",
                    "path": str(pdf_path),
                    "message": "",
                },
            )
        for doi, meta, _ in missing:
            write_log_row(
                dryrun_log,
                {
                    "timestamp": timestamp,
                    "doi": doi,
                    "title": meta["title"],
                    "source_csv": ";".join(sorted(set(meta["sources"]))),
                    "status": "missing_dry_run",
                    "path": "",
                    "message": "dry_run: not queried",
                },
            )
        summary = {
            "timestamp": timestamp,
            "scihub_urls": scihub_urls,
            "dry_run": True,
            "already_present": [
                {"doi": d, "title": m["title"]} for d, m, _ in already_present
            ],
            "missing": [{"doi": d, "title": m["title"]} for d, m, _ in missing],
        }
        summary_path = log_path.parent / f"scihub_summary_dryrun_{dryrun_ts}.json"
        with open(summary_path, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, ensure_ascii=False, indent=2)
        print(f"[干运行] 摘要已保存：{summary_path}")
        return

    # 记录已存在的 DOI
    for doi, meta, pdf_path in already_present:
        write_log_row(
            log_path,
            {
                "timestamp": timestamp,
                "doi": doi,
                "title": meta["title"],
                "source_csv": ";".join(sorted(set(meta["sources"]))),
                "status": "already_present",
                "path": str(pdf_path),
                "message": "",
            },
        )

    session = create_session(scihub_urls[0], args.cloudscraper)

    completed = load_completed_dois(log_path) if args.resume else set()
    if completed:
        print(f"[信息] 断点续传：跳过 {len(completed)} 个已尘埃落定 DOI")

    downloaded = []
    not_found = []
    errors = []
    attempted = 0
    start_time = time.perf_counter()

    for doi, meta, pdf_path in missing:
        if args.limit and attempted >= args.limit:
            print(f"[信息] 已达到 --limit {args.limit}，停止下载。")
            break

        if args.resume and doi in completed:
            continue

        attempted += 1

        print(f"[{attempted}/{len(missing)}] 查询 {doi} ...", end=" ", flush=True)
        pdf_url, status, used_url = query_scihub_with_mirrors(
            doi, session, scihub_urls, args.timeout
        )

        if pdf_url is None:
            status_key = status
            if status == "not_found":
                not_found.append({"doi": doi, "title": meta["title"]})
                print("未找到")
            else:
                errors.append({"doi": doi, "title": meta["title"], "reason": status})
                print(f"失败：{status}")
            write_log_row(
                log_path,
                {
                    "timestamp": timestamp,
                    "doi": doi,
                    "title": meta["title"],
                    "source_csv": ";".join(sorted(set(meta["sources"]))),
                    "status": status_key,
                    "path": "",
                    "message": f"mirror={used_url}; {status}" if used_url else status,
                },
            )
        else:
            ok, msg = download_pdf(session, pdf_url, pdf_path, args.timeout)
            if ok:
                downloaded.append({"doi": doi, "title": meta["title"], "path": str(pdf_path)})
                print(f"已下载 -> {pdf_path.name}")
                write_log_row(
                    log_path,
                    {
                        "timestamp": timestamp,
                        "doi": doi,
                        "title": meta["title"],
                        "source_csv": ";".join(sorted(set(meta["sources"]))),
                        "status": "downloaded",
                        "path": str(pdf_path),
                        "message": f"mirror={used_url}; pdf_url={pdf_url}",
                    },
                )
            else:
                errors.append({"doi": doi, "title": meta["title"], "reason": msg})
                print(f"解析到链接但下载失败：{msg}")
                write_log_row(
                    log_path,
                    {
                        "timestamp": timestamp,
                        "doi": doi,
                        "title": meta["title"],
                        "source_csv": ";".join(sorted(set(meta["sources"]))),
                        "status": "download_error",
                        "path": "",
                        "message": f"mirror={used_url}; pdf_url={pdf_url}; {msg}",
                    },
                )

        # 速率控制：固定延迟 + 抖动
        sleep_time = args.delay
        if args.jitter > 0:
            sleep_time += random.uniform(0, args.jitter)

        # 每小时上限控制
        if args.max_per_hour > 0:
            target_interval = 3600.0 / args.max_per_hour
            elapsed = time.perf_counter() - start_time
            target_elapsed = attempted * target_interval
            remaining = target_elapsed - elapsed
            if remaining > 0:
                sleep_time = max(sleep_time, remaining)

        if sleep_time > 0:
            time.sleep(sleep_time)

        # 批量暂停
        if args.pause_every > 0 and attempted % args.pause_every == 0:
            print(
                f"[信息] 已完成 {attempted} 个请求，主动暂停 {args.pause_seconds} 秒以降低风控风险"
            )
            time.sleep(args.pause_seconds)

    summary = {
        "timestamp": timestamp,
        "scihub_urls": scihub_urls,
        "dry_run": False,
        "already_present_count": len(already_present),
        "downloaded": downloaded,
        "not_found": not_found,
        "errors": errors,
    }
    summary_path = log_path.parent / f"scihub_summary_{timestamp.replace(':', '')}.json"
    with open(summary_path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)

    print("\n========== 完成摘要 ==========")
    print(f"已存在：{len(already_present)}")
    print(f"本次新下载：{len(downloaded)}")
    print(f"未找到：{len(not_found)}")
    print(f"出错/被拦截：{len(errors)}")
    print(f"详细日志：{log_path}")
    print(f"本次摘要：{summary_path}")


if __name__ == "__main__":
    main()
