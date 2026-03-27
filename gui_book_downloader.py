VERSION = "1.0.5"

import json
import logging
import os
import re
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
from tkinter import filedialog, messagebox, ttk

from bs4 import BeautifulSoup

try:
    import cloudscraper  # type: ignore
except Exception:
    cloudscraper = None

# Playwright packaged with PyInstaller looks for browsers in the wrong place.
# Point it to the system-installed browsers.
if getattr(sys, "frozen", False) and "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
    _pw_default = os.path.join(os.environ.get("LOCALAPPDATA", ""), "ms-playwright")
    if os.path.isdir(_pw_default):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = _pw_default

try:
    from playwright.sync_api import sync_playwright  # type: ignore
except Exception:
    sync_playwright = None


def app_base_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.getcwd()


LOG_FILE = os.path.join(app_base_dir(), "app.log")
from logging.handlers import RotatingFileHandler
_log_file_handler = RotatingFileHandler(LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8")
_log_file_handler.setLevel(logging.DEBUG)
_log_file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
_log_console_handler = logging.StreamHandler(sys.stdout)
_log_console_handler.setLevel(logging.INFO)
_log_console_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logging.basicConfig(
    level=logging.DEBUG,
    handlers=[_log_file_handler, _log_console_handler],
)
log = logging.getLogger("book_downloader")

# Redirect stderr to log file so Playwright errors are captured
class _StderrToLog:
    def __init__(self, handler):
        self._handler = handler  # reuse the FileHandler's stream
        self._orig = sys.stderr
    def write(self, msg):
        if msg and msg.strip():
            try:
                self._handler.stream.write(msg)
                self._handler.stream.flush()
            except Exception:
                pass
        if self._orig:
            try:
                self._orig.write(msg)
            except Exception:
                pass
    def flush(self):
        try:
            self._handler.stream.flush()
        except Exception:
            pass
        if self._orig:
            try:
                self._orig.flush()
            except Exception:
                pass

try:
    sys.stderr = _StderrToLog(_log_file_handler)
except Exception:
    pass

DEFAULT_GUTENDEX_API = "https://gutendex.com/books"
DEFAULT_BQG_API = "https://m.bqg329.cc"
DEFAULT_2KK_URL = "http://m.2kk.la"
DOWNLOAD_DIR = os.path.join(app_base_dir(), "downloads")
SOURCE_FILE = os.path.join(app_base_dir(), "sources.json")

DEFAULT_SOURCES = {
    "公共领域(官方)": {"type": "gutendex", "api": DEFAULT_GUTENDEX_API},
    "Snapd镜像源": {"type": "bqg_api", "api": DEFAULT_BQG_API},
    "2kk源(网页直连)": {"type": "2kk_html", "api": DEFAULT_2KK_URL},
}


def safe_name(name: str) -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|]+", "_", name).strip()
    return cleaned or "book"


def http_get_json(url: str, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def normalize_source_config(name: str, cfg) -> dict:
    if isinstance(cfg, str):
        api = cfg.strip().rstrip("/")
        if not api:
            api = DEFAULT_GUTENDEX_API
        if "2kk.la" in api:
            return {"name": name, "type": "2kk_html", "api": DEFAULT_2KK_URL}
        if "snapd.net" in api or "bqg" in api:
            return {"name": name, "type": "bqg_api", "api": api}
        if not api.endswith("/books"):
            api += "/books"
        return {"name": name, "type": "gutendex", "api": api}

    if not isinstance(cfg, dict):
        return {"name": name, "type": "gutendex", "api": DEFAULT_GUTENDEX_API}

    source_type = str(cfg.get("type", "gutendex")).strip().lower()
    api = str(cfg.get("api", "")).strip().rstrip("/")

    if source_type in ("2kk_html", "2kk_html_pc"):
        if not api:
            api = DEFAULT_2KK_URL
        if "//" not in api:
            api = "http://" + api
        result = {"name": name, "type": source_type, "api": api}
        if source_type == "2kk_html_pc":
            result["user"] = str(cfg.get("user", "")).strip()
            result["password"] = str(cfg.get("password", "")).strip()
        return result

    if source_type == "bqg_api":
        if not api:
            api = DEFAULT_BQG_API
        return {"name": name, "type": "bqg_api", "api": api}

    if not api:
        api = DEFAULT_GUTENDEX_API
    if not api.endswith("/books"):
        api += "/books"
    return {"name": name, "type": "gutendex", "api": api}


def ensure_source_file() -> None:
    if os.path.exists(SOURCE_FILE):
        return
    with open(SOURCE_FILE, "w", encoding="utf-8") as f:
        json.dump(DEFAULT_SOURCES, f, ensure_ascii=False, indent=2)


def load_sources() -> dict:
    ensure_source_file()
    try:
        with open(SOURCE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = DEFAULT_SOURCES

    if not isinstance(data, dict) or not data:
        data = DEFAULT_SOURCES

    normalized = {}
    for k, v in data.items():
        normalized[str(k)] = normalize_source_config(str(k), v)
    return normalized


def gutendex_search(api_url: str, keyword: str) -> list:
    query = urllib.parse.urlencode({"search": keyword})
    data = http_get_json(
        f"{api_url}?{query}",
        headers={
            "User-Agent": "BookSearchDownloaderGUI/1.0",
            "Accept": "application/json",
        },
    )
    results = []
    for item in data.get("results", [])[:20]:
        title = item.get("title", "未知书名")
        authors = item.get("authors", [])
        author_names = ", ".join(a.get("name", "未知作者") for a in authors) or "未知作者"
        results.append({"title": title, "author": author_names, "raw": item})
    return results


def gutendex_pick_link(formats: dict) -> tuple[str, str] | tuple[None, None]:
    preferred = [
        ("epub", "application/epub+zip"),
        ("txt", "text/plain; charset=utf-8"),
        ("txt", "text/plain"),
        ("html", "text/html; charset=utf-8"),
        ("html", "text/html"),
    ]
    for ext, mime in preferred:
        link = formats.get(mime)
        if link:
            return ext, link
    return None, None


def stream_download(url: str, save_path: str, progress_cb) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "BookSearchDownloaderGUI/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp, open(save_path, "wb") as f:
        total = resp.getheader("Content-Length")
        total_size = int(total) if total and total.isdigit() else None
        downloaded = 0
        chunk_size = 64 * 1024
        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            f.write(chunk)
            downloaded += len(chunk)
            progress_cb(downloaded, total_size)


def bqg_normalize_api_url(api_url: str) -> str:
    url = api_url.strip().rstrip("/")
    if not url:
        return DEFAULT_BQG_API
    if "//" not in url:
        url = "https://" + url
    if "snapd.net" in url or "2kk.la" in url:
        return DEFAULT_BQG_API
    return url


def bqg_headers(api_root: str) -> dict:
    return {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json, text/plain, */*",
        "Referer": api_root + "/",
    }


def bqg_search(api_root: str, keyword: str) -> list:
    api_root = bqg_normalize_api_url(api_root)
    q = urllib.parse.quote(keyword)
    data = http_get_json(f"{api_root}/api/search?q={q}", headers=bqg_headers(api_root))
    rows = data.get("data", []) if isinstance(data, dict) else []
    results = []
    for item in rows[:20]:
        title = item.get("title", "未知书名")
        author = item.get("author", "未知作者")
        results.append({"title": title, "author": author, "raw": item})
    return results


def bqg_download_txt(api_root: str, book_id: str, title: str, author: str, progress_cb) -> str:
    api_root = bqg_normalize_api_url(api_root)
    headers = bqg_headers(api_root)

    chapter_list = http_get_json(f"{api_root}/api/booklist?id={book_id}", headers=headers).get("list", [])
    if not chapter_list:
        raise RuntimeError("未获取到章节列表")

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    save_path = os.path.join(DOWNLOAD_DIR, f"{safe_name(title)}_{safe_name(author)}.txt")

    total = len(chapter_list)
    with open(save_path, "w", encoding="utf-8") as f:
        f.write(f"《{title}》\n")
        f.write(f"作者：{author}\n")
        f.write("=" * 48 + "\n\n")

        for i, chapter_title in enumerate(chapter_list, start=1):
            data = http_get_json(
                f"{api_root}/api/chapter?id={book_id}&chapterid={i}",
                headers={**headers, "Referer": f"{api_root}/#/read/{book_id}/{i}"},
            )
            text = str(data.get("txt", "")).strip()
            if not text:
                text = "[本章暂无内容]"
            text = clean_bqg_text(text)

            f.write(f"\n{'=' * 48}\n")
            f.write(f"{chapter_title}\n")
            f.write(f"{'=' * 48}\n\n")
            f.write(text)
            f.write("\n")

            progress_cb(i, total)

    return save_path


_cloudflare_scraper = None
_manual_cookies = {}
COOKIE_CACHE_FILE = os.path.join(app_base_dir(), "2kk_cookies.json")

# --------------- Global Playwright persistent context for 2kk PC ---------------
# Playwright sync API is thread-bound. All operations run on a single dedicated thread.
import queue as _queue

_pw_task_queue: _queue.Queue = _queue.Queue()
_pw_thread: threading.Thread | None = None
_pw_thread_lock = threading.Lock()


def _pw_worker():
    """Dedicated thread that owns the Playwright context and processes tasks."""
    pw_instance = None
    pw_context = None

    def _kill_context():
        nonlocal pw_instance, pw_context
        pw_context = None
        _pw_reuse_page[0] = None
        if pw_instance:
            try:
                pw_instance.stop()
            except Exception:
                pass
            pw_instance = None

    def ensure_context():
        nonlocal pw_instance, pw_context
        if pw_context is not None:
            try:
                pw_context.pages
                return pw_context
            except Exception:
                _kill_context()

        if sync_playwright is None:
            raise RuntimeError("未安装 playwright")

        log.info("Creating new Playwright persistent context")
        _profile_dir = os.path.join(app_base_dir(), "chrome_profile")
        pw_instance = sync_playwright().start()
        pw_context = pw_instance.chromium.launch_persistent_context(
            user_data_dir=_profile_dir,
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
                "--window-position=-32000,-32000",
            ],
            ignore_default_args=["--enable-automation"],
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            viewport={"width": 1280, "height": 800},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )
        # Minimize browser window immediately
        try:
            if pw_context.pages:
                pw_context.pages[0].evaluate("window.moveTo(-32000,-32000)")
        except Exception:
            pass
        return pw_context

    while True:
        task = _pw_task_queue.get()
        if task is None:
            break
        fn, result_event, result_holder = task
        try:
            result_holder["value"] = fn(ensure_context)
        except Exception as e:
            err_str = str(e).lower()
            if "closed" in err_str or "crashed" in err_str:
                log.warning("Browser closed/crashed, auto-retrying...")
                _kill_context()
                # Auto-retry once with fresh context
                try:
                    result_holder["value"] = fn(ensure_context)
                    result_holder.pop("error", None)
                except Exception as e2:
                    result_holder["error"] = e2
            else:
                result_holder["error"] = e
        finally:
            result_event.set()

    # Cleanup
    if pw_context:
        try:
            pw_context.close()
        except Exception:
            pass
    if pw_instance:
        try:
            pw_instance.stop()
        except Exception:
            pass


def _run_on_pw_thread(fn):
    """Submit a function to the Playwright thread and wait for result.
    fn receives one argument: ensure_context (callable that returns the context).
    """
    global _pw_thread
    with _pw_thread_lock:
        if _pw_thread is None or not _pw_thread.is_alive():
            _pw_thread = threading.Thread(target=_pw_worker, daemon=True)
            _pw_thread.start()

    result_event = threading.Event()
    result_holder = {}
    _pw_task_queue.put((fn, result_event, result_holder))
    result_event.wait()
    if "error" in result_holder:
        raise result_holder["error"]
    return result_holder["value"]


_pw_reuse_page = [None]  # mutable container for the reusable page


def http_get_html_pw_persistent(url: str, referer: str | None = None,
                                 timeout_ms: int = 20000, stop_cb=None) -> str:
    """Fetch HTML using the global persistent Playwright context (bypasses Cloudflare).
    Reuses a single browser tab to avoid opening many tabs.
    """
    log.debug("pw_persistent GET %s", url)

    def task(ensure_context):
        ctx = ensure_context()
        page = _pw_reuse_page[0]
        # Reuse existing page or create one
        try:
            if page is not None:
                page.url  # check alive
        except Exception:
            page = None
        if page is None:
            page = ctx.new_page()
            _pw_reuse_page[0] = page

        def _safe_content():
            """Get page content, retrying if page is navigating."""
            for _ in range(5):
                try:
                    return page.content()
                except Exception as exc:
                    if "navigating" in str(exc).lower():
                        page.wait_for_timeout(1000)
                        try:
                            page.wait_for_load_state("domcontentloaded", timeout=10000)
                        except Exception:
                            pass
                        continue
                    raise
            return page.content()

        try:
            if referer:
                page.set_extra_http_headers({"Referer": referer})
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)

            # Check for Cloudflare challenge, auto-wait and retry
            for _attempt in range(3):
                html = _safe_content()
                if not is_2kk_challenge_html(html):
                    log.debug("pw_persistent OK %s (%d chars)", url, len(html))
                    return html

                log.info("pw_persistent CF challenge on %s, waiting for pass...", url)
                deadline = time.time() + 60
                while time.time() < deadline:
                    if stop_cb and stop_cb():
                        raise RuntimeError("已停止")
                    page.wait_for_timeout(1500)
                    html = _safe_content()
                    if not is_2kk_challenge_html(html):
                        log.debug("pw_persistent CF passed for %s", url)
                        # CF passed but we may be on the wrong page, reload target
                        if url not in page.url:
                            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                        html = _safe_content()
                        if not is_2kk_challenge_html(html):
                            return html
                        break  # go to next attempt

                # Still challenged after timeout, try reload
                log.warning("pw_persistent CF retry %d for %s", _attempt + 1, url)
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)

            html = _safe_content()
            log.warning("pw_persistent CF all retries exhausted for %s", url)
            return html
        except Exception as e:
            log.error("pw_persistent FAIL %s: %s", url, e)
            _pw_reuse_page[0] = None  # discard broken page
            raise

    return _run_on_pw_thread(task)


def login_2kk_pw_persistent(user: str, password: str, stop_cb=None, timeout_seconds: int = 120) -> int:
    """Login to 2kk using the global persistent context."""
    log.info("Auto-login to 2kk as user=%s", user)

    def task(ensure_context):
        ctx = ensure_context()
        page = ctx.new_page()
        try:
            page.goto("http://www.2kk.la/login.php", wait_until="domcontentloaded", timeout=30000)

            deadline = time.time() + timeout_seconds
            while time.time() < deadline:
                if stop_cb and stop_cb():
                    raise RuntimeError("已停止")
                html = page.content()
                if not is_2kk_challenge_html(html):
                    break
                page.wait_for_timeout(1000)

            try:
                page.wait_for_selector("input[name='username'], input[name='loginuser']", timeout=10000)
                user_input = page.query_selector("input[name='username']") or page.query_selector("input[name='loginuser']")
                pwd_input = page.query_selector("input[name='password']") or page.query_selector("input[name='loginpwd']")
                if user_input and pwd_input:
                    user_input.fill(user)
                    pwd_input.fill(password)
                    submit = page.query_selector("input[type='submit'], button[type='submit']")
                    if submit:
                        submit.click()
                    else:
                        pwd_input.press("Enter")
                    page.wait_for_timeout(3000)
            except Exception:
                pass

            login_deadline = time.time() + 30
            while time.time() < login_deadline:
                if stop_cb and stop_cb():
                    break
                cookies = ctx.cookies()
                cookie_names = [c["name"] for c in cookies]
                if "username" in cookie_names or "t" in cookie_names:
                    break
                page.wait_for_timeout(1000)

            return ctx.cookies()
        finally:
            try:
                page.close()
            except Exception:
                pass

    cookies = _run_on_pw_thread(task)
    loaded = _merge_cookie_items(cookies)
    if _cloudflare_scraper is not None:
        _apply_manual_cookies_to_scraper(_cloudflare_scraper)
    save_cookie_cache()
    return loaded


def _apply_manual_cookies_to_scraper(scraper) -> None:
    for domain, values in _manual_cookies.items():
        for name, value in values.items():
            try:
                scraper.cookies.set(name, value, domain=domain, path="/")
            except Exception:
                pass


def _merge_cookie_items(cookie_items: list) -> int:
    loaded = 0
    for item in cookie_items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        value = str(item.get("value", "")).strip()
        domain = str(item.get("domain", "")).strip().lstrip(".")
        if not (name and value and domain):
            continue
        _manual_cookies.setdefault(domain, {})[name] = value
        loaded += 1
    return loaded


def save_cookie_cache() -> None:
    rows = []
    for domain, values in _manual_cookies.items():
        for name, value in values.items():
            rows.append({"name": name, "value": value, "domain": domain, "path": "/"})
    with open(COOKIE_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump({"cookies": rows}, f, ensure_ascii=False, indent=2)


def load_cookie_cache() -> int:
    if not os.path.exists(COOKIE_CACHE_FILE):
        return 0
    with open(COOKIE_CACHE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    cookies = data.get("cookies") if isinstance(data, dict) else data
    if not isinstance(cookies, list):
        return 0
    loaded = _merge_cookie_items(cookies)
    if _cloudflare_scraper is not None:
        _apply_manual_cookies_to_scraper(_cloudflare_scraper)
    return loaded


def is_2kk_challenge_html(html: str) -> bool:
    lowered = html.lower()
    return "just a moment" in lowered or "cf-challenge" in lowered or "challenge-platform" in lowered


def load_cookie_file(cookie_path: str) -> int:
    with open(cookie_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    cookies = data.get("cookies") if isinstance(data, dict) else data
    if not isinstance(cookies, list):
        raise RuntimeError("Cookie 文件格式错误，应为 JSON 数组或包含 cookies 字段")

    loaded = _merge_cookie_items(cookies)

    if _cloudflare_scraper is not None:
        _apply_manual_cookies_to_scraper(_cloudflare_scraper)
    save_cookie_cache()
    return loaded


def get_cloudflare_scraper():
    global _cloudflare_scraper
    if cloudscraper is None:
        raise RuntimeError("缺少 cloudscraper 依赖，无法访问该源")
    if _cloudflare_scraper is None:
        _cloudflare_scraper = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "mobile": True}
        )
        _apply_manual_cookies_to_scraper(_cloudflare_scraper)
    return _cloudflare_scraper


def verify_2kk_session_via_browser(stop_cb=None, timeout_seconds: int = 90) -> int:
    if sync_playwright is None:
        raise RuntimeError("未安装 playwright")

    _profile_dir = os.path.join(app_base_dir(), "chrome_profile")
    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            user_data_dir=_profile_dir,
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ],
            ignore_default_args=["--enable-automation"],
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            viewport={"width": 1280, "height": 800},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )
        page = context.new_page()
        page.goto(DEFAULT_2KK_URL + "/", wait_until="domcontentloaded", timeout=20000)
        page.goto(DEFAULT_2KK_URL + "/search.php?searchkey=%E5%86%9B%E4%BB%A4", wait_until="domcontentloaded", timeout=20000)

        deadline = time.time() + timeout_seconds
        passed = False
        while time.time() < deadline:
            if stop_cb and stop_cb():
                context.close()
                raise RuntimeError("已停止")
            html = page.content()
            if not is_2kk_challenge_html(html):
                passed = True
                break
            page.wait_for_timeout(800)

        cookies = context.cookies()
        context.close()

    loaded = _merge_cookie_items(cookies)
    if _cloudflare_scraper is not None:
        _apply_manual_cookies_to_scraper(_cloudflare_scraper)
    save_cookie_cache()
    if not passed:
        raise RuntimeError("浏览器验证超时，未通过 2kk 防护")
    return loaded


def login_2kk_via_browser(user: str, password: str, stop_cb=None, timeout_seconds: int = 120) -> int:
    """用 Playwright 自动登录 2kk PC版，获取登录 cookies。"""
    if sync_playwright is None:
        raise RuntimeError("未安装 playwright")

    _profile_dir = os.path.join(app_base_dir(), "chrome_profile")
    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            user_data_dir=_profile_dir,
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ],
            ignore_default_args=["--enable-automation"],
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            viewport={"width": 1280, "height": 800},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )
        page = context.new_page()
        page.goto("http://www.2kk.la/login.php", wait_until="domcontentloaded", timeout=30000)

        # 等待 Cloudflare 验证通过
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            if stop_cb and stop_cb():
                context.close()
                raise RuntimeError("已停止")
            html = page.content()
            if not is_2kk_challenge_html(html):
                break
            page.wait_for_timeout(1000)
        else:
            context.close()
            raise RuntimeError("Cloudflare 验证超时")

        # 填写登录表单
        try:
            page.wait_for_selector("input[name='username'], input[name='loginuser']", timeout=10000)
            user_input = page.query_selector("input[name='username']") or page.query_selector("input[name='loginuser']")
            pwd_input = page.query_selector("input[name='password']") or page.query_selector("input[name='loginpwd']")
            if user_input and pwd_input:
                user_input.fill(user)
                pwd_input.fill(password)
                submit = page.query_selector("input[type='submit'], button[type='submit']")
                if submit:
                    submit.click()
                else:
                    pwd_input.press("Enter")
                page.wait_for_timeout(3000)
        except Exception:
            pass

        # 等待登录完成（检测到 cookie 中有 username 或 t 字段）
        login_deadline = time.time() + 30
        while time.time() < login_deadline:
            if stop_cb and stop_cb():
                break
            cookies = context.cookies()
            cookie_names = [c["name"] for c in cookies]
            if "username" in cookie_names or "t" in cookie_names:
                break
            page.wait_for_timeout(1000)

        cookies = context.cookies()
        context.close()

    loaded = _merge_cookie_items(cookies)
    if _cloudflare_scraper is not None:
        _apply_manual_cookies_to_scraper(_cloudflare_scraper)
    save_cookie_cache()
    return loaded


def http_get_html_playwright(url: str, referer: str | None = None, timeout_ms: int = 15000) -> str:
    if sync_playwright is None:
        raise RuntimeError("未安装 playwright")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(user_agent="Mozilla/5.0")
        page = context.new_page()
        headers = {"Referer": referer} if referer else None
        if headers:
            page.set_extra_http_headers(headers)
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)

        html = page.content()
        lowered = html.lower()
        if "challenge-platform" in lowered or "just a moment" in lowered:
            page.wait_for_timeout(2500)
            html = page.content()

        browser.close()
        return html


def http_get_html_2kk(url: str, referer: str | None = None, timeout: int = 15, stop_cb=None) -> str:
    try:
        return http_get_html_cloudflare(url, referer=referer, timeout=timeout)
    except Exception as first_error:
        # Auto-run browser verification once, then retry the same request with refreshed cookies.
        verify_2kk_session_via_browser(stop_cb=stop_cb, timeout_seconds=90)
        try:
            return http_get_html_cloudflare(url, referer=referer, timeout=timeout)
        except Exception:
            raise first_error


def http_get_html_cloudflare(url: str, referer: str | None = None, timeout: int = 15) -> str:
    scraper = get_cloudflare_scraper()
    headers = {"User-Agent": "Mozilla/5.0"}
    if referer:
        headers["Referer"] = referer
    resp = scraper.get(url, headers=headers, timeout=timeout)

    body = resp.text or ""
    if resp.status_code >= 400:
        if is_2kk_challenge_html(body):
            raise RuntimeError("2kk 源触发了防护校验")
        raise RuntimeError(f"2kk 请求失败: HTTP {resp.status_code}")

    if not resp.encoding:
        resp.encoding = "utf-8"
    html = resp.text
    if is_2kk_challenge_html(html):
        raise RuntimeError("2kk 源触发了防护校验，请稍后重试")

    return html


def normalize_2kk_url(url: str) -> str:
    val = (url or "").strip().rstrip("/")
    if not val:
        return DEFAULT_2KK_URL
    if "//" not in val:
        val = "http://" + val
    if "2kk.la" in val and "m.2kk.la" not in val:
        return DEFAULT_2KK_URL
    return val


def search_2kk(base_url: str, keyword: str, stop_cb=None) -> list:
    base_url = normalize_2kk_url(base_url)
    roots = [base_url]
    if "m.2kk.la" in base_url:
        roots.append("http://www.2kk.la")
    elif "www.2kk.la" in base_url:
        roots.append("http://m.2kk.la")

    html = None
    q = urllib.parse.quote(keyword)
    for root in roots:
        if stop_cb and stop_cb():
            raise RuntimeError("已停止")
        try:
            page = http_get_html_2kk(
                f"{root}/search.php?searchkey={q}",
                referer=root + "/",
                timeout=12,
                stop_cb=stop_cb,
            )
            if "/ks" in page and not is_2kk_challenge_html(page):
                html = page
                break
        except Exception:
            pass

    if html is None:
        # Fallback: 2kk is frequently Cloudflare-blocked. Use mirror API for search continuity.
        fallback = bqg_search(DEFAULT_BQG_API, keyword)
        for item in fallback:
            raw = item.get("raw", {})
            raw["engine"] = "bqg_api"
            raw["fallback_reason"] = "2kk_challenge"
            raw["actual_source"] = DEFAULT_BQG_API
            item["raw"] = raw
        return fallback

    soup = BeautifulSoup(html, "lxml")

    results = []
    seen = set()
    for a in soup.select("div.hot_sale a[href]"):
        href = str(a.get("href", ""))
        m = re.search(r"/ks(\d+)/", href)
        if not m:
            continue
        book_id = m.group(1)
        if book_id in seen:
            continue
        seen.add(book_id)

        title_node = a.select_one("p.title")
        author_node = a.select_one("p.author")
        title = title_node.get_text(strip=True) if title_node else "未知书名"
        author = author_node.get_text(strip=True) if author_node else "未知作者"
        author = author.replace("作者：", "").strip() or "未知作者"

        results.append(
            {
                "title": title,
                "author": author,
                "raw": {
                    "id": book_id,
                    "book_url": urllib.parse.urljoin(base_url + "/", href),
                    "base_url": base_url,
                    "engine": "2kk_html",
                },
            }
        )
        if len(results) >= 20:
            break

    return results


def _search_2kk_pc_via_form(base_url: str, keyword: str, stop_cb=None) -> str:
    """Submit search form on 2kk PC and return result HTML."""
    log.info("PC search via form: keyword=%s base=%s", keyword, base_url)

    def task(ensure_context):
        ctx = ensure_context()
        page = ctx.new_page()
        try:
            page.goto(base_url + "/", wait_until="domcontentloaded", timeout=20000)

            deadline = time.time() + 30
            while time.time() < deadline:
                if stop_cb and stop_cb():
                    raise RuntimeError("已停止")
                html = page.content()
                if not is_2kk_challenge_html(html):
                    break
                page.wait_for_timeout(1000)

            search_input = page.query_selector("input[name='searchkey']")
            if search_input:
                search_input.click()
                search_input.fill("")
                search_input.type(keyword, delay=50)
                page.wait_for_timeout(300)
                submit_btn = page.query_selector("input.searchBtn, input[type='submit']")
                if submit_btn:
                    submit_btn.click()
                else:
                    search_input.press("Enter")
                page.wait_for_load_state("domcontentloaded", timeout=15000)
                page.wait_for_timeout(1000)

            deadline = time.time() + 30
            while time.time() < deadline:
                if stop_cb and stop_cb():
                    raise RuntimeError("已停止")
                html = page.content()
                if not is_2kk_challenge_html(html):
                    break
                page.wait_for_timeout(1000)

            return page.content()
        finally:
            try:
                page.close()
            except Exception:
                pass

    return _run_on_pw_thread(task)


def search_2kk_pc(base_url: str, keyword: str, user: str, password: str, stop_cb=None) -> list:
    """Search 2kk using persistent Playwright browser (PC version, auto-login)."""
    base_url = (base_url or "http://www.2kk.la").strip().rstrip("/")
    log.info("search_2kk_pc: keyword=%s base=%s user=%s", keyword, base_url, user)

    html = _search_2kk_pc_via_form(base_url, keyword, stop_cb=stop_cb)
    log.debug("search_2kk_pc: first attempt html=%d chars, challenge=%s, has_ks=%s",
              len(html), is_2kk_challenge_html(html), "/ks" in html)

    if is_2kk_challenge_html(html) or "/ks" not in html:
        if user and password:
            log.info("search_2kk_pc: first attempt blocked, trying auto-login")
            login_2kk_pw_persistent(user, password, stop_cb=stop_cb)
            html = _search_2kk_pc_via_form(base_url, keyword, stop_cb=stop_cb)
            log.debug("search_2kk_pc: after login html=%d chars, challenge=%s", len(html), is_2kk_challenge_html(html))

    if is_2kk_challenge_html(html) or "/ks" not in html:
        log.warning("search_2kk_pc: falling back to bqg mirror")
        fallback = bqg_search(DEFAULT_BQG_API, keyword)
        for item in fallback:
            raw = item.get("raw", {})
            raw["engine"] = "bqg_api"
            raw["fallback_reason"] = "2kk_challenge"
            raw["actual_source"] = DEFAULT_BQG_API
            item["raw"] = raw
        return fallback

    soup = BeautifulSoup(html, "lxml")
    results = []
    seen = set()
    for item in soup.select("#hotcontent .item"):
        dt = item.select_one("dl dt")
        if not dt:
            continue
        a = dt.select_one("a[href]")
        if not a:
            continue
        href = str(a.get("href", ""))
        m = re.search(r"/ks(\d+)/", href)
        if not m:
            continue
        book_id = m.group(1)
        if book_id in seen:
            continue
        seen.add(book_id)
        title = a.get_text(strip=True) or "未知书名"
        span = dt.select_one("span")
        author = span.get_text(strip=True) if span else "未知作者"
        results.append({
            "title": title,
            "author": author or "未知作者",
            "raw": {
                "id": book_id,
                "book_url": urllib.parse.urljoin(base_url + "/", href),
                "base_url": base_url,
                "engine": "2kk_html",
            },
        })
        if len(results) >= 20:
            break
    return results


def _extract_pc_chapters(soup, base_url: str, book_id: str, book_url: str) -> list:
    """Extract chapters from the 正文卷 section of a 2kk PC book page."""
    pattern = re.compile(rf"/ks{book_id}/\d+\.html$")
    list_div = soup.select_one("#list")

    # Try to find 正文卷 section
    if list_div:
        for dt in list_div.find_all("dt"):
            if "正文" in dt.get_text():
                chapters = []
                seen = set()
                for sibling in dt.find_next_siblings():
                    if sibling.name == "dt":
                        break
                    if sibling.name == "dd":
                        a = sibling.find("a", href=pattern)
                        if a:
                            href = a.get("href", "")
                            title = a.get_text(strip=True)
                            full_url = urllib.parse.urljoin(base_url + "/", href)
                            if title and full_url not in seen:
                                seen.add(full_url)
                                chapters.append({"title": title, "chapter_url": full_url, "referer": book_url})
                if chapters:
                    return chapters

    # Fallback: collect all links, deduplicate, use chronological order
    chapters = []
    seen = set()
    for a in soup.find_all("a", href=pattern):
        href = str(a.get("href", ""))
        title = a.get_text(strip=True)
        if not title:
            continue
        full_url = urllib.parse.urljoin(base_url + "/", href)
        if full_url in seen:
            continue
        seen.add(full_url)
        chapters.append({"title": title, "chapter_url": full_url, "referer": book_url})
    # Fallback may be reverse order, try to detect and fix
    if len(chapters) > 1:
        first_num = re.search(r"第(\d+)章", chapters[0].get("title", ""))
        last_num = re.search(r"第(\d+)章", chapters[-1].get("title", ""))
        if first_num and last_num and int(first_num.group(1)) > int(last_num.group(1)):
            chapters.reverse()
    return chapters


def get_2kk_chapters_pc(base_url: str, book_id: str, stop_cb=None) -> list:
    """Get chapters using persistent Playwright browser."""
    log.info("get_2kk_chapters_pc: book_id=%s", book_id)
    base_url = (base_url or "http://www.2kk.la").strip().rstrip("/")
    book_url = f"{base_url}/ks{book_id}/"
    html = http_get_html_pw_persistent(book_url, referer=base_url + "/", stop_cb=stop_cb)
    log.info("get_2kk_chapters_pc: html=%d chars", len(html))
    soup = BeautifulSoup(html, "lxml")
    return _extract_pc_chapters(soup, base_url, book_id, book_url)


def get_2kk_chapter_text_pc(chapter_url: str, referer: str, stop_cb=None) -> str:
    """Get chapter text using persistent Playwright browser."""
    html = http_get_html_pw_persistent(chapter_url, referer=referer, stop_cb=stop_cb)
    soup = BeautifulSoup(html, "lxml")
    content_div = soup.select_one("#chaptercontent, div#BookText, div#content")
    if content_div:
        # Remove navigation/UI elements inside content
        for tag in content_div.select("a, script, .readNav, .page_chapter, .bottem, .bookname"):
            tag.decompose()
        text = content_div.get_text("\n")
    else:
        text = soup.get_text("\n")
    return clean_2kk_text(text)


def clean_2kk_text(text: str) -> str:
    lines = []
    for raw in text.replace("\r", "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if "最新网址" in line or "m.2kk.la" in line:
            continue
        if re.match(r"^[（(]\s*第\d+/\d+页\s*[)）]$", line):
            continue
        lines.append(line)
    return "\n".join(lines) if lines else "[本章暂无可用内容]"


def download_2kk_txt(base_url: str, book_id: str, title: str, author: str, progress_cb, stop_cb=None) -> str:
    base_url = normalize_2kk_url(base_url)
    all_url = f"{base_url}/ks{book_id}/all.html"
    if stop_cb and stop_cb():
        raise RuntimeError("已停止")
    html = http_get_html_2kk(all_url, referer=base_url + "/", stop_cb=stop_cb)
    soup = BeautifulSoup(html, "lxml")

    chapter_entries = []
    seen = set()
    for a in soup.select("#chapterlist a[href], .directoryArea a[href], p a[href]"):
        href = str(a.get("href", ""))
        if not re.search(rf"/ks{book_id}/\d+\.html$", href):
            continue
        url = urllib.parse.urljoin(base_url + "/", href)
        if url in seen:
            continue
        seen.add(url)
        chapter_entries.append((a.get_text(strip=True) or "未命名章节", url))

    if not chapter_entries:
        raise RuntimeError("2kk目录解析失败，未获取到章节")

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    save_path = os.path.join(DOWNLOAD_DIR, f"{safe_name(title)}_{safe_name(author)}.txt")

    skip = _count_downloaded_chapters(save_path)
    total = len(chapter_entries)
    if skip >= total:
        progress_cb(total, total, "下载已完成")
        return save_path

    mode = "a" if skip > 0 else "w"
    with open(save_path, mode, encoding="utf-8") as f:
        if skip == 0:
            f.write(f"《{title}》\n")
            f.write(f"作者：{author}\n")
            f.write("=" * 48 + "\n\n")

        for i, (chapter_title, chapter_url) in enumerate(chapter_entries, start=1):
            if i <= skip:
                continue
            if stop_cb and stop_cb():
                raise RuntimeError("已停止")
            ch_html = http_get_html_2kk(chapter_url, referer=all_url, stop_cb=stop_cb)
            ch_soup = BeautifulSoup(ch_html, "lxml")
            node = ch_soup.select_one("#chaptercontent")
            text = node.get_text("\n", strip=True) if node else ""
            text = clean_2kk_text(text)

            f.write(f"\n{'=' * 48}\n")
            f.write(f"{chapter_title}\n")
            f.write(f"{'=' * 48}\n\n")
            f.write(text)
            f.write("\n")
            f.flush()
            progress_cb(i, total, chapter_title)

    return save_path


def _count_downloaded_chapters(save_path: str) -> int:
    """Count how many chapters are already downloaded in an existing file."""
    if not os.path.exists(save_path):
        return 0
    count = 0
    with open(save_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if line.strip() == "=" * 48:
                count += 1
    return count // 2  # each chapter has 2 separator lines


def download_2kk_txt_pc(base_url: str, book_id: str, title: str, author: str, progress_cb, stop_cb=None) -> str:
    """Download full book using persistent Playwright browser. Supports resume."""
    base_url = (base_url or "http://www.2kk.la").strip().rstrip("/")
    book_url = f"{base_url}/ks{book_id}/"
    if stop_cb and stop_cb():
        raise RuntimeError("已停止")
    html = http_get_html_pw_persistent(book_url, referer=base_url + "/", stop_cb=stop_cb)
    soup = BeautifulSoup(html, "lxml")

    ch_list = _extract_pc_chapters(soup, base_url, book_id, book_url)
    chapter_entries = [(ch["title"], ch["chapter_url"]) for ch in ch_list]

    if not chapter_entries:
        raise RuntimeError("2kk目录解析失败，未获取到章节")

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    save_path = os.path.join(DOWNLOAD_DIR, f"{safe_name(title)}_{safe_name(author)}.txt")

    # Resume: check how many chapters already downloaded
    skip = _count_downloaded_chapters(save_path)
    total = len(chapter_entries)
    if skip >= total:
        log.info("download_2kk_txt_pc: all %d chapters already downloaded", total)
        progress_cb(total, total, "下载已完成")
        return save_path

    if skip > 0:
        log.info("download_2kk_txt_pc: resuming from chapter %d/%d", skip + 1, total)
        mode = "a"
    else:
        mode = "w"

    with open(save_path, mode, encoding="utf-8") as f:
        if skip == 0:
            f.write(f"《{title}》\n")
            f.write(f"作者：{author}\n")
            f.write("=" * 48 + "\n\n")

        for i, (chapter_title, chapter_url) in enumerate(chapter_entries, start=1):
            if i <= skip:
                continue
            if stop_cb and stop_cb():
                raise RuntimeError("已停止")
            ch_html = http_get_html_pw_persistent(chapter_url, referer=book_url, stop_cb=stop_cb)
            ch_soup = BeautifulSoup(ch_html, "lxml")
            node = ch_soup.select_one("#chaptercontent, div#BookText, div#content")
            if node:
                for tag in node.select("a, script, .readNav, .page_chapter, .bottem, .bookname"):
                    tag.decompose()
                text = node.get_text("\n", strip=True)
            else:
                text = ""
            text = clean_2kk_text(text)

            f.write(f"\n{'=' * 48}\n")
            f.write(f"{chapter_title}\n")
            f.write(f"{'=' * 48}\n\n")
            f.write(text)
            f.write("\n")
            f.flush()
            progress_cb(i, total, chapter_title)

    return save_path


def get_bqg_chapters(api_root: str, book_id: str) -> list:
    api_root = bqg_normalize_api_url(api_root)
    headers = bqg_headers(api_root)
    chapter_list = http_get_json(f"{api_root}/api/booklist?id={book_id}", headers=headers).get("list", [])
    return [
        {
            "title": str(title) if title else f"第{i}章",
            "chapter_id": i,
        }
        for i, title in enumerate(chapter_list, start=1)
    ]


def get_bqg_chapter_text(api_root: str, book_id: str, chapter_id: int) -> str:
    api_root = bqg_normalize_api_url(api_root)
    headers = {**bqg_headers(api_root), "Referer": f"{api_root}/#/read/{book_id}/{chapter_id}"}
    data = http_get_json(f"{api_root}/api/chapter?id={book_id}&chapterid={chapter_id}", headers=headers)
    text = str(data.get("txt", "")).strip()
    return clean_bqg_text(text) if text else "[本章暂无内容]"


def get_2kk_chapters(base_url: str, book_id: str, stop_cb=None) -> list:
    base_url = normalize_2kk_url(base_url)
    all_url = f"{base_url}/ks{book_id}/all.html"
    if stop_cb and stop_cb():
        raise RuntimeError("已停止")
    html = http_get_html_2kk(all_url, referer=base_url + "/", stop_cb=stop_cb)
    soup = BeautifulSoup(html, "lxml")

    chapters = []
    seen = set()
    for a in soup.select("#chapterlist a[href], .directoryArea a[href], p a[href]"):
        href = str(a.get("href", ""))
        if not re.search(rf"/ks{book_id}/\d+\.html$", href):
            continue
        url = urllib.parse.urljoin(base_url + "/", href)
        if url in seen:
            continue
        seen.add(url)
        chapters.append(
            {
                "title": a.get_text(strip=True) or "未命名章节",
                "chapter_url": url,
                "referer": all_url,
            }
        )
    return chapters


def get_2kk_chapter_text(chapter_url: str, referer: str, stop_cb=None) -> str:
    if stop_cb and stop_cb():
        raise RuntimeError("已停止")
    html = http_get_html_2kk(chapter_url, referer=referer, stop_cb=stop_cb)
    soup = BeautifulSoup(html, "lxml")
    node = soup.select_one("#chaptercontent")
    text = node.get_text("\n", strip=True) if node else ""
    return clean_2kk_text(text)


def clean_bqg_text(text: str) -> str:
    frequent_tag_pattern = re.compile(r"(?i)[a-z0-9]{3,24}(?:[^\u4e00-\u9fffA-Za-z0-9\n]{0,3}[a-z0-9]{0,12})")
    domain_inline = re.compile(
        r"(?i)(?:https?://)?(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/[\w\-./?%&=]*)?"
    )
    obfuscated_domain = re.compile(
        r"(?i)[a-z0-9]{3,24}(?:[^\u4e00-\u9fffA-Za-z0-9\n]{0,8})(?:c{2,3}|com|net|org|vip|top|xyz|info|icu|cn)"
    )
    compact_obfuscated = re.compile(
        r"(?i)[a-z0-9]{3,28}(?:c{2,3}|com|net|org|vip|top|xyz|info|icu|cn)"
    )
    spaced_tld = re.compile(
        r"(?i)[a-z0-9]{3,24}(?:[\s·•.。,:：;；'\"`~!@#$%^&*()_+\-=\[\]{}|\\/<>?♜♀☆★]{0,3})(?:c[\W_]{0,2}c|c[\W_]{0,2}o[\W_]{0,2}m|n[\W_]{0,2}e[\W_]{0,2}t|o[\W_]{0,2}r[\W_]{0,2}g)\b"
    )
    spaced_letters_domain = re.compile(
        r"(?i)(?<![a-z0-9])(?:[a-z0-9][\s·•.。,:：;；'\"`~!@#$%^&*()_+\-=\[\]{}|\\/<>?]{0,2}){4,28}(?:c[\s\W_]{0,2}c|c[\s\W_]{0,2}o[\s\W_]{0,2}m|n[\s\W_]{0,2}e[\s\W_]{0,2}t|o[\s\W_]{0,2}r[\s\W_]{0,2}g)\b"
    )
    ad_keywords = (
        "最新网址",
        "域名",
        "本站",
        "本章未完",
        "请收藏",
        "收藏本站",
        "手机用户",
        "请下载",
        "广告",
    )

    # Auto-learn short repeated junk tags (e.g. sqxs8ヽ) within one chapter.
    frequent_junk = {}
    for token in frequent_tag_pattern.findall(text):
        compact = token.strip()
        if len(compact) < 4 or len(compact) > 28:
            continue
        if not re.search(r"[a-z]", compact, flags=re.IGNORECASE):
            continue
        if not (re.search(r"\d", compact) or re.search(r"[^a-z0-9]", compact, flags=re.IGNORECASE)):
            continue
        frequent_junk[compact] = frequent_junk.get(compact, 0) + 1
    frequent_junk = {k for k, v in frequent_junk.items() if v >= 3}

    cleaned_lines = []
    for raw in text.replace("\r", "").split("\n"):
        line = raw.strip()
        if not line:
            continue

        for junk in frequent_junk:
            line = line.replace(junk, "")

        # Skip obvious ad/navigation lines.
        if any(k in line for k in ad_keywords):
            continue

        # Drop lines that are mostly domain/url noise.
        domain_hits = domain_inline.findall(line)
        if domain_hits or obfuscated_domain.search(line) or compact_obfuscated.search(line) or spaced_tld.search(line) or spaced_letters_domain.search(line):
            compact = re.sub(r"\s+", "", line)
            only_noise = domain_inline.sub("", compact)
            only_noise = obfuscated_domain.sub("", only_noise)
            only_noise = compact_obfuscated.sub("", only_noise)
            only_noise = spaced_tld.sub("", only_noise)
            only_noise = spaced_letters_domain.sub("", only_noise)
            only_noise = re.sub(r"[\W_]+", "", only_noise)
            if len(only_noise) <= 3:
                continue

            # Remove inline domain fragments but keep sentence body.
            line = domain_inline.sub("", line)
            line = obfuscated_domain.sub("", line)
            line = compact_obfuscated.sub("", line)
            line = spaced_tld.sub("", line)
            line = spaced_letters_domain.sub("", line)
            line = re.sub(r"[【\[]\s*[】\]]", "", line)
            line = re.sub(r"([，。！？；：,.!?;:])\1+", r"\1", line)
            line = re.sub(r"\s{2,}", " ", line).strip()
            if not line:
                continue

        cleaned_lines.append(line)

    if not cleaned_lines:
        return "[本章暂无可用内容]"
    return "\n".join(cleaned_lines)


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("电子书搜索下载器")
        self.root.geometry("900x600")
        self.root.minsize(780, 520)

        self.sources = load_sources()
        try:
            load_cookie_cache()
        except Exception:
            pass
        self.books = []
        self.current_book = None
        self.current_source_info = None
        self.chapter_items = []
        self._op_seq = 0
        self._active_op_id = None
        self._cancelled_ops = set()
        self._build_ui()

    def _start_operation(self, status_text: str) -> int:
        self._op_seq += 1
        op_id = self._op_seq
        self._active_op_id = op_id
        self.set_busy(True)
        self.progress["value"] = 0
        self.status_var.set(status_text)
        return op_id

    def _is_op_active(self, op_id: int) -> bool:
        return self._active_op_id == op_id and op_id not in self._cancelled_ops

    def _finish_operation(self, op_id: int, status_text: str | None = None) -> None:
        if not self._is_op_active(op_id):
            return
        if status_text:
            self.status_var.set(status_text)
        self._active_op_id = None
        self.set_busy(False)

    def cancel_current_operation(self) -> None:
        if self._active_op_id is None:
            return
        self._cancelled_ops.add(self._active_op_id)
        self._active_op_id = None
        self.set_busy(False)
        self.status_var.set("已停止当前操作")

    def show_search_page(self) -> None:
        self.chapter_page.pack_forget()
        self.reader_page.pack_forget()
        self.search_page.pack(fill=tk.BOTH, expand=True)

    def show_chapter_page(self) -> None:
        self.search_page.pack_forget()
        self.reader_page.pack_forget()
        self.chapter_page.pack(fill=tk.BOTH, expand=True)

    def show_reader_page(self) -> None:
        self.search_page.pack_forget()
        self.chapter_page.pack_forget()
        self.reader_page.pack(fill=tk.BOTH, expand=True)

    def _build_ui(self) -> None:
        main = ttk.Frame(self.root, padding=12)
        main.pack(fill=tk.BOTH, expand=True)

        ttk.Label(main, text="电子书搜索下载", font=("Microsoft YaHei UI", 16, "bold")).pack(anchor="w", pady=(0, 10))

        top = ttk.Frame(main)
        top.pack(fill=tk.X)

        ttk.Label(top, text="下载源:", font=("Microsoft YaHei UI", 10)).pack(side=tk.LEFT)
        source_names = list(self.sources.keys())
        self.source_var = tk.StringVar(value=source_names[0] if source_names else "")
        self.source_box = ttk.Combobox(
            top,
            textvariable=self.source_var,
            values=source_names,
            state="readonly",
            width=24,
        )
        self.source_box.pack(side=tk.LEFT, padx=(6, 8))

        self.reload_btn = ttk.Button(top, text="重载源", command=self.reload_sources)
        self.reload_btn.pack(side=tk.LEFT)
        self.edit_btn = ttk.Button(top, text="编辑源文件", command=self.open_source_file)
        self.edit_btn.pack(side=tk.LEFT, padx=(8, 6))
        self.cookie_btn = ttk.Button(top, text="导入Cookie", command=self.import_cookie_file)
        self.cookie_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.verify_btn = ttk.Button(top, text="2kk浏览器验证", command=self.verify_2kk_with_playwright)
        self.verify_btn.pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(top, text="关键词:", font=("Microsoft YaHei UI", 10)).pack(side=tk.LEFT)
        self.keyword_var = tk.StringVar()
        entry = ttk.Entry(top, textvariable=self.keyword_var, width=34)
        entry.pack(side=tk.LEFT, padx=8)
        entry.bind("<Return>", lambda _e: self.on_search())

        self.search_btn = ttk.Button(top, text="搜索", command=self.on_search)
        self.search_btn.pack(side=tk.LEFT)
        self.stop_btn = ttk.Button(top, text="停止", command=self.cancel_current_operation, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=(8, 0))
        self.download_btn = ttk.Button(top, text="下载选中", command=self.on_download, state=tk.DISABLED)
        self.download_btn.pack(side=tk.LEFT, padx=(8, 0))
        self.open_btn = ttk.Button(top, text="打开下载目录", command=self.open_download_dir)
        self.open_btn.pack(side=tk.LEFT, padx=(8, 0))

        hint = ttk.Label(
            main,
            text="提示: 公共领域源下载原始文件；网页/API小说源按章节合并导出 TXT。",
            foreground="#555",
        )
        hint.pack(anchor="w", pady=(8, 8))

        self.content_frame = ttk.Frame(main)
        self.content_frame.pack(fill=tk.BOTH, expand=True)

        self.search_page = ttk.Frame(self.content_frame)
        self.chapter_page = ttk.Frame(self.content_frame)
        self.reader_page = ttk.Frame(self.content_frame)

        list_frame = ttk.Frame(self.search_page)
        list_frame.pack(fill=tk.BOTH, expand=True)
        self.listbox = tk.Listbox(list_frame, height=16, activestyle="none", font=("Microsoft YaHei UI", 10))
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.listbox.bind("<<ListboxSelect>>", self.on_select)
        self.listbox.bind("<Double-Button-1>", self.on_open_chapters)
        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.listbox.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.listbox.config(yscrollcommand=scrollbar.set)

        chapter_top = ttk.Frame(self.chapter_page)
        chapter_top.pack(fill=tk.X, pady=(0, 6))
        self.chapter_back_btn = ttk.Button(chapter_top, text="返回搜索", command=self.show_search_page)
        self.chapter_back_btn.pack(side=tk.LEFT)
        self.chapter_title_var = tk.StringVar(value="章节列表")
        ttk.Label(chapter_top, textvariable=self.chapter_title_var).pack(side=tk.LEFT, padx=(10, 0))

        chapter_list_frame = ttk.Frame(self.chapter_page)
        chapter_list_frame.pack(fill=tk.BOTH, expand=True)
        self.chapter_listbox = tk.Listbox(
            chapter_list_frame,
            height=16,
            activestyle="none",
            font=("Microsoft YaHei UI", 10),
        )
        self.chapter_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.chapter_listbox.bind("<Double-Button-1>", self.on_open_chapter_content)
        chapter_scroll = ttk.Scrollbar(chapter_list_frame, orient=tk.VERTICAL, command=self.chapter_listbox.yview)
        chapter_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.chapter_listbox.config(yscrollcommand=chapter_scroll.set)

        reader_top = ttk.Frame(self.reader_page)
        reader_top.pack(fill=tk.X, pady=(0, 6))
        self.reader_back_btn = ttk.Button(reader_top, text="返回章节", command=self.show_chapter_page)
        self.reader_back_btn.pack(side=tk.LEFT)
        self.reader_title_var = tk.StringVar(value="章节内容")
        ttk.Label(reader_top, textvariable=self.reader_title_var).pack(side=tk.LEFT, padx=(10, 0))

        reader_text_frame = ttk.Frame(self.reader_page)
        reader_text_frame.pack(fill=tk.BOTH, expand=True)
        self.reader_text = tk.Text(
            reader_text_frame,
            wrap=tk.WORD,
            font=("Microsoft YaHei UI", 11),
            state=tk.DISABLED,
        )
        self.reader_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        reader_scroll = ttk.Scrollbar(reader_text_frame, orient=tk.VERTICAL, command=self.reader_text.yview)
        reader_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.reader_text.config(yscrollcommand=reader_scroll.set)

        self.show_search_page()

        self.progress = ttk.Progressbar(main, orient=tk.HORIZONTAL, mode="determinate", maximum=100)
        self.progress.pack(fill=tk.X, pady=(10, 2))
        self.status_var = tk.StringVar(value="准备就绪")
        ttk.Label(main, textvariable=self.status_var, foreground="#333").pack(anchor="w")

    def current_source(self) -> dict:
        name = self.source_var.get()
        return self.sources.get(name, {"name": "默认", "type": "gutendex", "api": DEFAULT_GUTENDEX_API})

    def set_busy(self, busy: bool) -> None:
        state = tk.DISABLED if busy else tk.NORMAL
        self.search_btn.configure(state=state)
        self.open_btn.configure(state=state)
        self.reload_btn.configure(state=state)
        self.edit_btn.configure(state=state)
        self.cookie_btn.configure(state=state)
        self.verify_btn.configure(state=state)
        self.chapter_back_btn.configure(state=state)
        self.reader_back_btn.configure(state=state)
        self.stop_btn.configure(state=tk.NORMAL if busy else tk.DISABLED)
        self.source_box.configure(state="disabled" if busy else "readonly")
        self.download_btn.configure(state=tk.DISABLED if busy else (tk.NORMAL if self._has_selection() else tk.DISABLED))

    def _has_selection(self) -> bool:
        return bool(self.listbox.curselection())

    def on_select(self, _event=None) -> None:
        self.download_btn.configure(state=tk.NORMAL if self._has_selection() else tk.DISABLED)

    def reload_sources(self) -> None:
        self.sources = load_sources()
        names = list(self.sources.keys())
        self.source_box["values"] = names
        if not names:
            self.source_var.set("")
            return
        if self.source_var.get() not in self.sources:
            self.source_var.set(names[0])
        self.status_var.set(f"已重载源，共 {len(names)} 个")

    @staticmethod
    def open_source_file() -> None:
        ensure_source_file()
        os.startfile(SOURCE_FILE)

    def import_cookie_file(self) -> None:
        path = filedialog.askopenfilename(
            title="选择 Cookie JSON 文件",
            filetypes=[("JSON", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            count = load_cookie_file(path)
            self.status_var.set(f"已导入 Cookie: {count} 条")
            messagebox.showinfo("完成", f"Cookie 导入成功：{count} 条")
        except Exception as e:
            messagebox.showerror("错误", f"导入 Cookie 失败: {e}")

    def verify_2kk_with_playwright(self) -> None:
        if sync_playwright is None:
            messagebox.showwarning("提示", "未安装 playwright，无法执行浏览器验证")
            return

        op_id = self._start_operation("正在打开 2kk 浏览器验证窗口...")

        def worker():
            try:
                loaded = verify_2kk_session_via_browser(
                    stop_cb=lambda: not self._is_op_active(op_id),
                    timeout_seconds=90,
                )
                if self._is_op_active(op_id):
                    self.root.after(0, lambda: self._finish_operation(op_id, f"2kk 验证成功，已保存Cookie {loaded} 条"))
            except Exception as e:
                err_msg = f"2kk 浏览器验证失败: {e}"
                self.root.after(0, lambda _m=err_msg: self._show_error(op_id, _m))

        threading.Thread(target=worker, daemon=True).start()

    def on_search(self) -> None:
        keyword = self.keyword_var.get().strip()
        if not keyword:
            messagebox.showwarning("提示", "请输入书名关键词")
            return

        src = self.current_source()
        log.info("on_search: keyword=%s source=%s type=%s", keyword, src.get("name"), src.get("type"))
        op_id = self._start_operation(f"正在搜索...（{src['name']}）")
        self.books = []
        self.listbox.delete(0, tk.END)
        self.show_search_page()

        def worker():
            try:
                if src["type"] == "bqg_api":
                    books = bqg_search(src["api"], keyword)
                elif src["type"] == "2kk_html_pc":
                    stop = lambda: not self._is_op_active(op_id)
                    log.info("Dispatching to search_2kk_pc, api=%s user=%s", src.get("api"), src.get("user"))
                    books = search_2kk_pc(src["api"], keyword, src.get("user", ""), src.get("password", ""), stop_cb=stop)
                elif src["type"] == "2kk_html":
                    stop = lambda: not self._is_op_active(op_id)
                    books = search_2kk(src["api"], keyword, stop_cb=stop)
                else:
                    books = gutendex_search(src["api"], keyword)

                for item in books:
                    raw = item.get("raw", {})
                    if src["type"] in ("2kk_html", "2kk_html_pc") and raw.get("fallback_reason") == "2kk_challenge":
                        item["source_label"] = f"{raw.get('actual_source', DEFAULT_BQG_API)} (2kk回退)"
                    else:
                        item["source_label"] = src.get("name", "未知源")

                log.info("on_search: got %d results", len(books))
                self.root.after(0, lambda: self._search_done(op_id, books))
            except Exception as e:
                log.error("on_search failed: %s", e, exc_info=True)
                err_msg = f"搜索失败: {e}"
                self.root.after(0, lambda _m=err_msg: self._show_error(op_id, _m))

        threading.Thread(target=worker, daemon=True).start()

    def _search_done(self, op_id: int, books: list) -> None:
        if not self._is_op_active(op_id):
            return
        self.books = books
        if not books:
            self._finish_operation(op_id, "没有搜索到结果")
            return

        for i, item in enumerate(books, start=1):
            source_label = item.get("source_label", "未知源")
            self.listbox.insert(tk.END, f"{i:>2}. {item['title']} | {item['author']} | 源: {source_label}")

        self.progress["value"] = 100
        used_fallback = any(item.get("raw", {}).get("fallback_reason") == "2kk_challenge" for item in books)
        if used_fallback:
            self._finish_operation(op_id, f"2kk受限，已切镜像搜索，共 {len(books)} 本")
        else:
            self._finish_operation(op_id, f"搜索完成，共 {len(books)} 本")

    def on_open_chapters(self, _event=None) -> None:
        sel = self.listbox.curselection()
        if not sel:
            return

        src = self.current_source()
        if src.get("type") == "gutendex":
            messagebox.showinfo("提示", "该源是文件下载源，不提供章节预览。")
            return

        item = self.books[sel[0]]
        book_id = str(item.get("raw", {}).get("id", "")).strip()
        if not book_id:
            messagebox.showerror("错误", "无法读取书籍ID")
            return

        op_id = self._start_operation(f"正在加载章节: {item['title']}")

        def worker():
            try:
                if src["type"] == "bqg_api":
                    chapters = get_bqg_chapters(src["api"], book_id)
                    effective_src = src
                elif src["type"] in ("2kk_html", "2kk_html_pc"):
                    if item.get("raw", {}).get("engine") == "bqg_api":
                        effective_src = {"type": "bqg_api", "api": DEFAULT_BQG_API, "name": src.get("name", "2kk")}
                        chapters = get_bqg_chapters(DEFAULT_BQG_API, book_id)
                    elif src["type"] == "2kk_html_pc":
                        effective_src = src
                        stop = lambda: not self._is_op_active(op_id)
                        chapters = get_2kk_chapters_pc(src["api"], book_id, stop_cb=stop)
                    else:
                        effective_src = src
                        stop = lambda: not self._is_op_active(op_id)
                        chapters = get_2kk_chapters(src["api"], book_id, stop_cb=stop)
                else:
                    chapters = []
                    effective_src = src
                self.root.after(0, lambda _s=effective_src, _c=chapters: self._chapters_loaded(op_id, _s, item, _c))
            except Exception as e:
                log.error("on_open_chapters failed: %s", e, exc_info=True)
                err_msg = f"加载章节失败: {e}"
                self.root.after(0, lambda _m=err_msg: self._show_error(op_id, _m))

        threading.Thread(target=worker, daemon=True).start()

    def _chapters_loaded(self, op_id: int, src: dict, item: dict, chapters: list) -> None:
        if not self._is_op_active(op_id):
            return
        self.current_source_info = src
        self.current_book = item
        self.chapter_items = chapters
        self.chapter_listbox.delete(0, tk.END)
        for i, ch in enumerate(chapters, start=1):
            self.chapter_listbox.insert(tk.END, f"{i:>3}. {ch['title']}")

        self.chapter_title_var.set(f"{item['title']} - 章节列表")
        self.progress["value"] = 100 if chapters else 0
        self._finish_operation(op_id, f"章节加载完成，共 {len(chapters)} 章")
        self.show_chapter_page()

    def on_open_chapter_content(self, _event=None) -> None:
        sel = self.chapter_listbox.curselection()
        if not sel:
            return
        if not self.current_source_info or not self.current_book:
            return

        ch = self.chapter_items[sel[0]]
        src = self.current_source_info
        item = self.current_book
        book_id = str(item.get("raw", {}).get("id", "")).strip()

        op_id = self._start_operation(f"正在加载内容: {ch['title']}")

        def worker():
            try:
                if src["type"] == "bqg_api":
                    chapter_id = int(ch["chapter_id"])
                    text = get_bqg_chapter_text(src["api"], book_id, chapter_id)
                elif src["type"] == "2kk_html_pc":
                    text = get_2kk_chapter_text_pc(ch["chapter_url"], ch["referer"], stop_cb=lambda: not self._is_op_active(op_id))
                elif src["type"] == "2kk_html":
                    text = get_2kk_chapter_text(ch["chapter_url"], ch["referer"], stop_cb=lambda: not self._is_op_active(op_id))
                else:
                    text = "[当前源不支持章节阅读]"
                self.root.after(0, lambda: self._chapter_content_loaded(op_id, ch["title"], text))
            except Exception as e:
                log.error("on_open_chapter_content failed: %s", e, exc_info=True)
                err_msg = f"加载章节内容失败: {e}"
                self.root.after(0, lambda _m=err_msg: self._show_error(op_id, _m))

        threading.Thread(target=worker, daemon=True).start()

    def _chapter_content_loaded(self, op_id: int, chapter_title: str, text: str) -> None:
        if not self._is_op_active(op_id):
            return
        self.reader_title_var.set(chapter_title)
        self.reader_text.configure(state=tk.NORMAL)
        self.reader_text.delete("1.0", tk.END)
        self.reader_text.insert("1.0", text)
        self.reader_text.configure(state=tk.DISABLED)
        self.reader_text.see("1.0")
        self.progress["value"] = 100
        self._finish_operation(op_id, "章节内容加载完成")
        self.show_reader_page()

    def on_download(self) -> None:
        sel = self.listbox.curselection()
        if not sel:
            messagebox.showwarning("提示", "请先选择一本书")
            return

        item = self.books[sel[0]]
        src = self.current_source()

        op_id = self._start_operation(f"正在下载: {item['title']}")

        def worker():
            try:
                os.makedirs(DOWNLOAD_DIR, exist_ok=True)
                if src["type"] == "bqg_api":
                    book_id = str(item["raw"].get("id", "")).strip()
                    if not book_id:
                        raise RuntimeError("缺少书籍ID")

                    def chapter_progress(cur, total, ch_title=""):
                        if not self._is_op_active(op_id):
                            raise RuntimeError("已停止")
                        percent = max(0.0, min(100.0, cur * 100.0 / total))
                        status = f"下载中 {cur}/{total}" + (f": {ch_title}" if ch_title else "")
                        self.root.after(0, lambda _p=percent, _s=status: (
                            self.progress.configure(value=_p),
                            self.status_var.set(_s),
                        ))

                    save_path = bqg_download_txt(
                        src["api"],
                        book_id,
                        item["title"],
                        item["author"],
                        chapter_progress,
                    )
                elif src["type"] in ("2kk_html", "2kk_html_pc"):
                    book_id = str(item["raw"].get("id", "")).strip()
                    if not book_id:
                        raise RuntimeError("缺少书籍ID")

                    def chapter_progress(cur, total, ch_title=""):
                        if not self._is_op_active(op_id):
                            raise RuntimeError("已停止")
                        percent = max(0.0, min(100.0, cur * 100.0 / total))
                        status = f"下载中 {cur}/{total}: {ch_title}" if ch_title else f"下载中 {cur}/{total}"
                        self.root.after(0, lambda _p=percent, _s=status: (
                            self.progress.configure(value=_p),
                            self.status_var.set(_s),
                        ))

                    if item.get("raw", {}).get("engine") == "bqg_api":
                        save_path = bqg_download_txt(
                            DEFAULT_BQG_API,
                            book_id,
                            item["title"],
                            item["author"],
                            chapter_progress,
                        )
                    elif src["type"] == "2kk_html_pc":
                        save_path = download_2kk_txt_pc(
                            src["api"],
                            book_id,
                            item["title"],
                            item["author"],
                            chapter_progress,
                            stop_cb=lambda: not self._is_op_active(op_id),
                        )
                    else:
                        save_path = download_2kk_txt(
                            src["api"],
                            book_id,
                            item["title"],
                            item["author"],
                            chapter_progress,
                            stop_cb=lambda: not self._is_op_active(op_id),
                        )
                else:
                    ext, link = gutendex_pick_link(item["raw"].get("formats", {}))
                    if not link:
                        raise RuntimeError("没有可下载的常见格式（epub/txt/html）")
                    save_path = os.path.join(DOWNLOAD_DIR, f"{safe_name(item['title'])}.{ext}")

                    def file_progress(downloaded, total_size):
                        if not self._is_op_active(op_id):
                            raise RuntimeError("已停止")
                        if total_size:
                            percent = max(0.0, min(100.0, downloaded * 100.0 / total_size))
                            self.root.after(0, lambda: self.progress.configure(value=percent))

                    stream_download(link, save_path, file_progress)

                self.root.after(0, lambda: self._download_done(op_id, save_path))
            except Exception as e:
                log.error("on_download failed: %s", e, exc_info=True)
                err_msg = f"下载失败: {e}"
                self.root.after(0, lambda _m=err_msg: self._show_error(op_id, _m))

        threading.Thread(target=worker, daemon=True).start()

    def _download_done(self, op_id: int, save_path: str) -> None:
        if not self._is_op_active(op_id):
            return
        self.progress["value"] = 100
        self._finish_operation(op_id, f"下载完成: {save_path}")
        messagebox.showinfo("完成", f"下载成功:\n{save_path}")

    def _show_error(self, op_id: int, text: str) -> None:
        if not self._is_op_active(op_id):
            return
        self._finish_operation(op_id, text)
        messagebox.showerror("错误", text)

    @staticmethod
    def open_download_dir() -> None:
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        os.startfile(DOWNLOAD_DIR)


def main() -> None:
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
