"""
2kk Full Site Crawler
Crawls all books from m.2kk.la, stores in SQLite + text files.
Supports resume, rate limiting, multi-threading.

Usage:
    python crawler.py                  # Start/resume crawling
    python crawler.py --status         # Show progress
    python crawler.py --threads 4      # Use 4 threads (default: 3)
    python crawler.py --start 1000     # Start from book ID 1000
    python crawler.py --delay 0.5      # Delay between requests (default: 0.3s)
"""

VERSION = "1.0.0"

import argparse
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from logging.handlers import RotatingFileHandler

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

# --------------- Paths ---------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "library")
DB_FILE = os.path.join(BASE_DIR, "crawler.db")
LOG_FILE = os.path.join(BASE_DIR, "crawler.log")

SITE_URL = "http://m.2kk.la"
MAX_BOOK_ID = 170000  # will scan up to this


def progress_bar(current, total, prefix="", width=30, extra=""):
    """Print a progress bar that updates in place."""
    if total <= 0:
        return
    pct = current / total
    filled = int(width * pct)
    bar = "#" * filled + "-" * (width - filled)
    line = f"\r{prefix} [{bar}] {current}/{total} ({pct:.1%}) {extra}"
    try:
        sys.stdout.write(line.ljust(100))
        sys.stdout.flush()
    except UnicodeEncodeError:
        sys.stdout.write(f"\r{prefix} {current}/{total} ({pct:.1%})")
        sys.stdout.flush()
    if current >= total:
        sys.stdout.write("\n")

# --------------- Logging ---------------

_fh = RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
_fh.setLevel(logging.DEBUG)
_fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

_ch = logging.StreamHandler(sys.stdout)
_ch.setLevel(logging.INFO)
_ch.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

logging.basicConfig(level=logging.DEBUG, handlers=[_fh, _ch])
log = logging.getLogger("crawler")

# --------------- Database ---------------

_db_lock = threading.Lock()


def init_db():
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS books (
                book_id INTEGER PRIMARY KEY,
                title TEXT,
                author TEXT,
                status TEXT DEFAULT 'pending',
                chapter_count INTEGER DEFAULT 0,
                downloaded_count INTEGER DEFAULT 0,
                updated_at TEXT,
                error TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chapters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id INTEGER,
                chapter_idx INTEGER,
                title TEXT,
                url TEXT,
                status TEXT DEFAULT 'pending',
                UNIQUE(book_id, chapter_idx)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_books_status ON books(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chapters_status ON chapters(status, book_id)")
    log.info("Database initialized: %s", DB_FILE)


def db_exec(sql, params=()):
    with _db_lock:
        with sqlite3.connect(DB_FILE) as conn:
            conn.execute(sql, params)


def db_query(sql, params=()):
    with _db_lock:
        with sqlite3.connect(DB_FILE) as conn:
            return conn.execute(sql, params).fetchall()


def db_query_one(sql, params=()):
    rows = db_query(sql, params)
    return rows[0] if rows else None

# --------------- HTTP ---------------

_local = threading.local()


def get_session() -> cffi_requests.Session:
    if not hasattr(_local, "session"):
        _local.session = cffi_requests.Session(impersonate="chrome")
    return _local.session


_rate_lock = threading.Lock()
_last_request_time = 0.0
_global_delay = 2.0  # will be updated by args


def set_global_delay(d: float):
    global _global_delay
    _global_delay = d


def _rate_limit():
    """Ensure minimum interval between requests across all threads."""
    global _last_request_time
    with _rate_lock:
        now = time.time()
        wait = _global_delay - (now - _last_request_time)
        if wait > 0:
            time.sleep(wait)
        _last_request_time = time.time()


def fetch(url: str, retries: int = 5) -> str:
    global _global_delay
    for attempt in range(retries):
        _rate_limit()
        try:
            resp = get_session().get(url, timeout=20)
            if resp.status_code == 200:
                return resp.text
            if resp.status_code == 404:
                return ""
            if resp.status_code == 429:
                wait = min(60, 10 * (attempt + 1))
                log.warning("Rate limited (429), backing off %ds. Increasing delay.", wait)
                _global_delay = min(10.0, _global_delay * 1.5)
                time.sleep(wait)
                continue
            log.warning("HTTP %d for %s", resp.status_code, url)
        except Exception as e:
            log.warning("Request failed (attempt %d): %s - %s", attempt + 1, url, e)
        time.sleep(3 * (attempt + 1))
    return ""

# --------------- Text Cleaning ---------------

def clean_text(text: str) -> str:
    lines = []
    for raw in text.replace("\r", "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if "最新网址" in line or "2kk.la" in line:
            continue
        if line in ("请收藏本站", "请记住本站域名", "手机版阅读网址"):
            continue
        lines.append(line)
    return "\n".join(lines)


def safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or "book"

# --------------- Crawl Logic ---------------

def scan_book(book_id: int, request_delay: float = 0.3) -> dict | None:
    """Check if a book exists and get its metadata."""
    html = fetch(f"{SITE_URL}/ks{book_id}/")
    if not html or "页面不存在" in html[:500]:
        return None

    soup = BeautifulSoup(html, "lxml")
    title_tag = soup.select_one("span.title, p.title, h1, .bookTitle")
    author_tag = soup.select_one("span.author, p.author, .bookinfo span.author")

    title = title_tag.get_text(strip=True) if title_tag else f"book_{book_id}"
    author = author_tag.get_text(strip=True) if author_tag else "未知作者"
    author = author.replace("作者：", "").strip() or "未知作者"

    return {"book_id": book_id, "title": title, "author": author}


def get_chapters(book_id: int) -> list:
    html = fetch(f"{SITE_URL}/ks{book_id}/all.html")
    if not html:
        return []

    soup = BeautifulSoup(html, "lxml")
    chapters = []
    seen = set()
    pattern = re.compile(rf"/ks{book_id}/\d+\.html$")

    for a in soup.select("#chapterlist a[href], .directoryArea a[href], p a[href]"):
        href = a.get("href", "")
        if not pattern.search(href):
            continue
        url = urllib.parse.urljoin(SITE_URL + "/", href)
        if url in seen:
            continue
        seen.add(url)
        chapters.append({"title": a.get_text(strip=True) or "未命名章节", "url": url})

    return chapters


def get_chapter_text(url: str) -> str:
    """Fetch chapter text, merging sub-pages."""
    parts = []
    page_url = url

    for page_num in range(1, 20):
        html = fetch(page_url)
        if not html:
            break

        soup = BeautifulSoup(html, "lxml")
        node = soup.select_one("#chaptercontent")
        if node:
            for tag in node.select("a, script, .readNav, .page_chapter, .bottem, .bookname, p.to_nextpage"):
                tag.decompose()
            text = node.get_text("\n")
            text = re.sub(r"\(第\d+/\d+页\)", "", text)
            parts.append(clean_text(text))

        # Check for next sub-page
        base = re.sub(r"(_\d+)?\.html$", "", url)
        next_name = os.path.basename(f"{base}_{page_num + 1}.html")
        next_link = soup.find("a", href=re.compile(re.escape(next_name)))
        if not next_link:
            break
        page_url = urllib.parse.urljoin(url, next_link.get("href", ""))

    return "\n".join(parts)

# --------------- Phase 1: Discover Books ---------------

def phase_discover(start_id: int = 1, end_id: int = MAX_BOOK_ID,
                   threads: int = 5):
    """Scan all book IDs and record metadata in DB."""
    log.info("Phase 1: Discovering books from ID %d to %d", start_id, end_id)

    # Find already scanned IDs
    scanned = set(r[0] for r in db_query("SELECT book_id FROM books"))
    to_scan = [i for i in range(start_id, end_id + 1) if i not in scanned]
    log.info("Already scanned: %d, remaining: %d", len(scanned), len(to_scan))

    found = 0
    skipped = 0
    total = len(to_scan)

    def scan_one(bid):
        nonlocal found, skipped
        info = scan_book(bid)
        if info:
            db_exec(
                "INSERT OR IGNORE INTO books (book_id, title, author, status, updated_at) VALUES (?,?,?,?,datetime('now'))",
                (bid, info["title"], info["author"], "discovered"),
            )
            found += 1
            return True
        else:
            skipped += 1
            return False

    with ThreadPoolExecutor(max_workers=threads) as pool:
        futures = {pool.submit(scan_one, bid): bid for bid in to_scan}
        for i, future in enumerate(as_completed(futures), 1):
            bid = futures[future]
            try:
                future.result()
            except Exception as e:
                log.error("Scan book %d failed: %s", bid, e)

            progress_bar(i, total, prefix="发现", extra=f"找到:{found}")

    print()
    log.info("Discovery complete: found=%d, skipped=%d", found, skipped)

# --------------- Phase 2: Download Books ---------------

def download_one_book(book_id: int):
    """Download a single book's chapters to a text file."""
    row = db_query_one("SELECT title, author FROM books WHERE book_id=?", (book_id,))
    if not row:
        return
    title, author = row

    chapters = get_chapters(book_id)
    if not chapters:
        db_exec("UPDATE books SET status='empty', updated_at=datetime('now') WHERE book_id=?", (book_id,))
        log.info("[%d] %s: no chapters", book_id, title)
        return

    # Save chapters to DB
    for idx, ch in enumerate(chapters):
        db_exec(
            "INSERT OR IGNORE INTO chapters (book_id, chapter_idx, title, url, status) VALUES (?,?,?,?,?)",
            (book_id, idx, ch["title"], ch["url"], "pending"),
        )

    db_exec("UPDATE books SET chapter_count=?, updated_at=datetime('now') WHERE book_id=?",
            (len(chapters), book_id))

    # Prepare file
    book_dir = os.path.join(DOWNLOAD_DIR, safe_name(f"{book_id}_{title}"))
    os.makedirs(book_dir, exist_ok=True)
    save_path = os.path.join(book_dir, f"{safe_name(title)}_{safe_name(author)}.txt")

    # Count already downloaded chapters
    pending = db_query(
        "SELECT chapter_idx, title, url FROM chapters WHERE book_id=? AND status='pending' ORDER BY chapter_idx",
        (book_id,),
    )

    if not pending:
        db_exec("UPDATE books SET status='done', downloaded_count=chapter_count, updated_at=datetime('now') WHERE book_id=?",
                (book_id,))
        log.info("[%d] %s: already fully downloaded", book_id, title)
        return

    # Write header if new file
    if not os.path.exists(save_path):
        with open(save_path, "w", encoding="utf-8") as f:
            f.write(f"《{title}》\n")
            f.write(f"作者：{author}\n")
            f.write("=" * 48 + "\n\n")

    downloaded = 0
    for ch_idx, ch_title, ch_url in pending:
        try:
            text = get_chapter_text(ch_url)
            if not text.strip():
                text = "[本章暂无可用内容]"
        except Exception as e:
            log.warning("[%d] Chapter %d failed: %s", book_id, ch_idx, e)
            time.sleep(2)
            try:
                text = get_chapter_text(ch_url)
                if not text.strip():
                    text = "[本章暂无可用内容]"
            except Exception:
                text = "[下载失败]"

        with open(save_path, "a", encoding="utf-8") as f:
            f.write(f"\n{'=' * 48}\n")
            f.write(f"{ch_title}\n")
            f.write(f"{'=' * 48}\n\n")
            f.write(text)
            f.write("\n")

        db_exec("UPDATE chapters SET status='done' WHERE book_id=? AND chapter_idx=?", (book_id, ch_idx))
        db_exec("UPDATE books SET downloaded_count=downloaded_count+1, updated_at=datetime('now') WHERE book_id=?", (book_id,))
        downloaded += 1
        progress_bar(downloaded, len(pending), prefix=f"[{book_id}]", extra=ch_title[:20])

    print()
    db_exec("UPDATE books SET status='done', updated_at=datetime('now') WHERE book_id=?", (book_id,))
    log.info("[%d] %s: completed %d chapters", book_id, title, downloaded)


def phase_download(threads: int = 1):
    """Download all discovered books."""
    books = db_query("SELECT book_id, title FROM books WHERE status='discovered' ORDER BY book_id")
    log.info("Phase 2: Downloading %d books", len(books))

    for i, (book_id, title) in enumerate(books, 1):
        print(f"下载 [{i}/{len(books)}] ID={book_id} {title}")
        try:
            download_one_book(book_id)
        except Exception as e:
            log.error("[%d] %s download failed: %s", book_id, title, e)
            db_exec("UPDATE books SET status='error', error=?, updated_at=datetime('now') WHERE book_id=?",
                    (str(e)[:200], book_id))

# --------------- Interleaved Mode ---------------

def phase_interleaved(start_id: int = 1, end_id: int = MAX_BOOK_ID, batch: int = 50):
    """Discover a batch of books, download them, repeat. Single-threaded to avoid 429."""
    scanned = set(r[0] for r in db_query("SELECT book_id FROM books"))
    cursor = start_id

    # Skip already scanned
    while cursor <= end_id and cursor in scanned:
        cursor += 1

    total_discovered = len(scanned)
    total_downloaded = db_query_one("SELECT COUNT(*) FROM books WHERE status='done'")[0]

    log.info("Interleaved mode: start=%d end=%d batch=%d (already scanned=%d)",
             cursor, end_id, batch, len(scanned))

    while cursor <= end_id:
        # --- Discover batch ---
        batch_end = min(cursor + batch - 1, end_id)
        found_in_batch = 0
        batch_ids = [bid for bid in range(cursor, batch_end + 1) if bid not in scanned]
        for j, bid in enumerate(batch_ids, 1):
            info = scan_book(bid)
            if info:
                db_exec(
                    "INSERT OR IGNORE INTO books (book_id, title, author, status, updated_at) VALUES (?,?,?,?,datetime('now'))",
                    (bid, info["title"], info["author"], "discovered"),
                )
                found_in_batch += 1
                total_discovered += 1
            scanned.add(bid)
            overall_pct = f"{cursor}/{end_id}"
            progress_bar(j, len(batch_ids), prefix=f"发现 {overall_pct}", extra=f"找到:{total_discovered}")

        print()
        log.info("Discovered %d books in ID %d~%d (total: %d)",
                 found_in_batch, cursor, batch_end, total_discovered)
        cursor = batch_end + 1

        # --- Download newly discovered ---
        pending = db_query("SELECT book_id, title FROM books WHERE status='discovered' ORDER BY book_id")
        for i, (book_id, title) in enumerate(pending, 1):
            print(f"下载 [{i}/{len(pending)}] ID={book_id} {title} (已完成:{total_downloaded})")
            try:
                download_one_book(book_id)
                total_downloaded += 1
            except Exception as e:
                log.error("[%d] %s download failed: %s", book_id, title, e)
                db_exec("UPDATE books SET status='error', error=?, updated_at=datetime('now') WHERE book_id=?",
                        (str(e)[:200], book_id))

        # Print progress
        show_status()

    log.info("Interleaved crawl complete!")


# --------------- Status ---------------

def show_status():
    total = db_query_one("SELECT COUNT(*) FROM books")[0]
    discovered = db_query_one("SELECT COUNT(*) FROM books WHERE status='discovered'")[0]
    done = db_query_one("SELECT COUNT(*) FROM books WHERE status='done'")[0]
    empty = db_query_one("SELECT COUNT(*) FROM books WHERE status='empty'")[0]
    error = db_query_one("SELECT COUNT(*) FROM books WHERE status='error'")[0]
    total_chapters = db_query_one("SELECT COALESCE(SUM(chapter_count),0) FROM books")[0]
    dl_chapters = db_query_one("SELECT COALESCE(SUM(downloaded_count),0) FROM books")[0]

    # Current activity
    in_progress = db_query_one(
        "SELECT book_id, title, chapter_count, downloaded_count FROM books WHERE status='discovered' AND chapter_count>0 ORDER BY updated_at DESC LIMIT 1"
    )
    current = ""
    if in_progress:
        bid, btitle, bch, bdl = in_progress
        current = f"\nCurrently downloading: [{bid}] {btitle} ({bdl}/{bch} chapters)"

    lib_size = 0
    if os.path.exists(DOWNLOAD_DIR):
        for root, dirs, files in os.walk(DOWNLOAD_DIR):
            for f in files:
                lib_size += os.path.getsize(os.path.join(root, f))
    lib_mb = lib_size / (1024 * 1024)

    print(f"""
=== Crawler Status ===
Books in DB:        {total}
  - Discovered:     {discovered} (waiting to download)
  - Done:           {done}
  - Empty:          {empty}
  - Error:          {error}
Total chapters:     {total_chapters}
Downloaded chapters:{dl_chapters}
Library size:       {lib_mb:.1f} MB
{current}
""")

# --------------- Main ---------------

def main():
    parser = argparse.ArgumentParser(description=f"2kk Full Site Crawler v{VERSION}")
    parser.add_argument("--status", action="store_true", help="Show crawl progress")
    parser.add_argument("--discover-only", action="store_true", help="Only discover books, don't download")
    parser.add_argument("--download-only", action="store_true", help="Only download discovered books")
    parser.add_argument("--threads", type=int, default=1, help="Number of threads (default: 1)")
    parser.add_argument("--delay", type=float, default=2.0, help="Min delay between requests in seconds (default: 2.0)")
    parser.add_argument("--start", type=int, default=1, help="Start book ID (default: 1)")
    parser.add_argument("--end", type=int, default=MAX_BOOK_ID, help="End book ID")
    parser.add_argument("--batch", type=int, default=50, help="Batch size for interleaved mode (default: 50)")
    args = parser.parse_args()

    init_db()
    set_global_delay(args.delay)

    if args.status:
        show_status()
        return

    if args.download_only:
        phase_download(threads=args.threads)
    elif args.discover_only:
        phase_discover(start_id=args.start, end_id=args.end, threads=args.threads)
    else:
        # Interleaved: discover a batch, download it, repeat
        phase_interleaved(start_id=args.start, end_id=args.end, batch=args.batch)


if __name__ == "__main__":
    main()
