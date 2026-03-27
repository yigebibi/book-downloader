"""
Book Downloader v2 — 2kk Source
Pure HTTP via curl_cffi, no browser dependency.
Uses mobile endpoint (m.2kk.la) which has no Cloudflare protection.
"""

VERSION = "2.0.0"

import json
import logging
import os
import re
import sys
import threading
import time
import urllib.parse
from logging.handlers import RotatingFileHandler

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

# --------------- Paths ---------------

def app_base_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

BASE_DIR = app_base_dir()
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
LOG_FILE = os.path.join(BASE_DIR, "app.log")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")

# --------------- Logging ---------------

_file_handler = RotatingFileHandler(LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
_file_handler.setLevel(logging.DEBUG)
_file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))

_console_handler = logging.StreamHandler(sys.stdout)
_console_handler.setLevel(logging.INFO)
_console_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

logging.basicConfig(level=logging.DEBUG, handlers=[_file_handler, _console_handler])
log = logging.getLogger("bookdl")

# --------------- Config ---------------

DEFAULT_CONFIG = {
    "base_url": "http://m.2kk.la",
}


def load_config() -> dict:
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return {**DEFAULT_CONFIG, **json.load(f)}
        except Exception as e:
            log.warning("Failed to load config: %s", e)
    return dict(DEFAULT_CONFIG)


def save_config(cfg: dict):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

# --------------- HTTP Client ---------------

_session = None


def _get_session() -> cffi_requests.Session:
    global _session
    if _session is None:
        _session = cffi_requests.Session(impersonate="chrome")
    return _session


def fetch_html(url: str, timeout: int = 15) -> str:
    log.debug("GET %s", url)
    resp = _get_session().get(url, timeout=timeout)
    resp.raise_for_status()
    return resp.text

# --------------- Text Cleaning ---------------

def safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or "book"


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

# --------------- 2kk Logic ---------------

def search(base_url: str, keyword: str) -> list:
    log.info("Search: %s", keyword)
    q = urllib.parse.quote(keyword)
    html = fetch_html(f"{base_url}/search.php?searchkey={q}")
    soup = BeautifulSoup(html, "lxml")

    results = []
    seen = set()
    for a in soup.select("div.hot_sale a[href]"):
        href = a.get("href", "")
        m = re.search(r"/ks(\d+)/", href)
        if not m:
            continue
        book_id = m.group(1)
        if book_id in seen:
            continue
        seen.add(book_id)

        title_node = a.select_one("p.title")
        author_node = a.select_one("p.author")
        desc_node = a.select_one("p.desc, p.intro")

        title = title_node.get_text(strip=True) if title_node else "未知书名"
        author = author_node.get_text(strip=True) if author_node else "未知作者"
        author = author.replace("作者：", "").strip() or "未知作者"
        desc = desc_node.get_text(strip=True)[:80] if desc_node else ""

        results.append({
            "title": title,
            "author": author,
            "desc": desc,
            "book_id": book_id,
            "url": urllib.parse.urljoin(base_url + "/", href),
        })
        if len(results) >= 30:
            break

    log.info("Search got %d results for '%s'", len(results), keyword)
    return results


def get_chapters(base_url: str, book_id: str) -> list:
    log.info("Get chapters: book_id=%s", book_id)
    html = fetch_html(f"{base_url}/ks{book_id}/all.html")
    soup = BeautifulSoup(html, "lxml")

    chapters = []
    seen = set()
    pattern = re.compile(rf"/ks{book_id}/\d+\.html$")
    for a in soup.select("#chapterlist a[href], .directoryArea a[href], p a[href]"):
        href = a.get("href", "")
        if not pattern.search(href):
            continue
        url = urllib.parse.urljoin(base_url + "/", href)
        if url in seen:
            continue
        seen.add(url)
        chapters.append({"title": a.get_text(strip=True) or "未命名章节", "url": url})

    log.info("Got %d chapters", len(chapters))
    return chapters


def get_chapter_text(url: str) -> str:
    """Fetch chapter text, merging all sub-pages."""
    parts = []
    page_url = url

    for page_num in range(1, 20):  # max 20 sub-pages
        html = fetch_html(page_url)
        soup = BeautifulSoup(html, "lxml")
        node = soup.select_one("#chaptercontent")
        if node:
            for tag in node.select("a, script, .readNav, .page_chapter, .bottem, .bookname, p.to_nextpage"):
                tag.decompose()
            text = node.get_text("\n")
            # Remove pagination markers like "(第1/3页)"
            text = re.sub(r"\(第\d+/\d+页\)", "", text)
            parts.append(clean_text(text))

        # Check for next sub-page
        base = re.sub(r"(_\d+)?\.html$", "", url)
        next_page = f"{base}_{page_num + 1}.html"
        next_link = soup.find("a", href=re.compile(re.escape(os.path.basename(next_page))))
        if not next_link:
            break
        page_url = urllib.parse.urljoin(url, next_link.get("href", ""))

    return "\n".join(parts)


def count_downloaded(path: str) -> int:
    if not os.path.exists(path):
        return 0
    count = 0
    sep = "=" * 48
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if line.strip() == sep:
                count += 1
    return count // 2


def download_book(base_url: str, book_id: str, title: str, author: str,
                  progress_cb=None, stop_cb=None) -> str:
    chapters = get_chapters(base_url, book_id)
    if not chapters:
        raise RuntimeError("未获取到章节")

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    save_path = os.path.join(DOWNLOAD_DIR, f"{safe_name(title)}_{safe_name(author)}.txt")

    skip = count_downloaded(save_path)
    total = len(chapters)

    if skip >= total:
        log.info("All %d chapters already downloaded", total)
        if progress_cb:
            progress_cb(total, total, "下载已完成")
        return save_path

    if skip > 0:
        log.info("Resuming from chapter %d/%d", skip + 1, total)

    mode = "a" if skip > 0 else "w"
    with open(save_path, mode, encoding="utf-8") as f:
        if skip == 0:
            f.write(f"《{title}》\n")
            f.write(f"作者：{author}\n")
            f.write("=" * 48 + "\n\n")

        for i, ch in enumerate(chapters, start=1):
            if i <= skip:
                continue
            if stop_cb and stop_cb():
                raise RuntimeError("已停止")

            try:
                text = get_chapter_text(ch["url"])
            except Exception as e:
                log.warning("Chapter %d failed: %s, retrying...", i, e)
                time.sleep(2)
                try:
                    text = get_chapter_text(ch["url"])
                except Exception:
                    text = "[下载失败]"

            if not text.strip():
                text = "[本章暂无可用内容]"

            f.write(f"\n{'=' * 48}\n")
            f.write(f"{ch['title']}\n")
            f.write(f"{'=' * 48}\n\n")
            f.write(text)
            f.write("\n")
            f.flush()

            if progress_cb:
                progress_cb(i, total, ch["title"])

    log.info("Download complete: %s", save_path)
    return save_path


# --------------- GUI ---------------

import tkinter as tk
import ttkbootstrap as ttk
from ttkbootstrap.constants import *
from tkinter import messagebox


class App:
    def __init__(self):
        self.root = ttk.Window(
            title=f"Book Downloader v{VERSION}",
            themename="cosmo",
            size=(900, 650),
            resizable=(True, True),
        )
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self.config = load_config()
        self.books = []
        self.chapters = []
        self.current_book = None
        self._op_id = 0
        self._active_op = None

        self._build_ui()
        log.info("App started, version %s", VERSION)

    def _build_ui(self):
        # Top bar
        top = ttk.Frame(self.root, padding=10)
        top.pack(fill=X)

        ttk.Label(top, text="搜索:", font=("Microsoft YaHei UI", 10)).pack(side=LEFT)
        self.keyword_var = tk.StringVar()
        entry = ttk.Entry(top, textvariable=self.keyword_var, width=30, font=("Microsoft YaHei UI", 10))
        entry.pack(side=LEFT, padx=(5, 10))
        entry.bind("<Return>", lambda _: self._on_search())

        self.search_btn = ttk.Button(top, text="搜索", bootstyle=PRIMARY, command=self._on_search)
        self.search_btn.pack(side=LEFT, padx=2)

        self.stop_btn = ttk.Button(top, text="停止", bootstyle=DANGER, command=self._on_stop, state=DISABLED)
        self.stop_btn.pack(side=LEFT, padx=2)

        ttk.Label(top, text=f"v{VERSION}", bootstyle=SECONDARY).pack(side=RIGHT)

        # Notebook
        self.notebook = ttk.Notebook(self.root, bootstyle=INFO)
        self.notebook.pack(fill=BOTH, expand=True, padx=10, pady=(0, 5))

        # Tab 1: Search results
        search_frame = ttk.Frame(self.notebook, padding=5)
        self.notebook.add(search_frame, text="  搜索结果  ")

        cols = ("title", "author", "desc")
        self.result_tree = ttk.Treeview(search_frame, columns=cols, show="headings", height=15)
        self.result_tree.heading("title", text="书名")
        self.result_tree.heading("author", text="作者")
        self.result_tree.heading("desc", text="简介")
        self.result_tree.column("title", width=200, minwidth=100)
        self.result_tree.column("author", width=100, minwidth=60)
        self.result_tree.column("desc", width=400, minwidth=100)
        self.result_tree.pack(fill=BOTH, expand=True, side=LEFT)
        self.result_tree.bind("<Double-1>", self._on_book_select)

        sb = ttk.Scrollbar(search_frame, orient=VERTICAL, command=self.result_tree.yview)
        sb.pack(side=RIGHT, fill=Y)
        self.result_tree.configure(yscrollcommand=sb.set)

        # Tab 2: Chapters
        chapter_frame = ttk.Frame(self.notebook, padding=5)
        self.notebook.add(chapter_frame, text="  章节列表  ")

        ch_top = ttk.Frame(chapter_frame)
        ch_top.pack(fill=X, pady=(0, 5))
        self.chapter_title_var = tk.StringVar(value="请先选择一本书")
        ttk.Label(ch_top, textvariable=self.chapter_title_var,
                  font=("Microsoft YaHei UI", 11, "bold")).pack(side=LEFT)
        self.download_btn = ttk.Button(ch_top, text="下载全书", bootstyle=SUCCESS, command=self._on_download)
        self.download_btn.pack(side=RIGHT, padx=5)

        ch_body = ttk.Frame(chapter_frame)
        ch_body.pack(fill=BOTH, expand=True)
        self.chapter_listbox = tk.Listbox(ch_body, font=("Microsoft YaHei UI", 10), activestyle="none")
        self.chapter_listbox.pack(fill=BOTH, expand=True, side=LEFT)
        self.chapter_listbox.bind("<Double-1>", self._on_chapter_select)
        ch_sb = ttk.Scrollbar(ch_body, orient=VERTICAL, command=self.chapter_listbox.yview)
        ch_sb.pack(side=RIGHT, fill=Y)
        self.chapter_listbox.configure(yscrollcommand=ch_sb.set)

        # Tab 3: Reader
        reader_frame = ttk.Frame(self.notebook, padding=5)
        self.notebook.add(reader_frame, text="  章节预览  ")

        self.reader_title_var = tk.StringVar(value="")
        ttk.Label(reader_frame, textvariable=self.reader_title_var,
                  font=("Microsoft YaHei UI", 12, "bold")).pack(anchor=W, pady=(0, 5))

        reader_body = ttk.Frame(reader_frame)
        reader_body.pack(fill=BOTH, expand=True)
        self.reader_text = tk.Text(
            reader_body, wrap=tk.WORD, font=("Microsoft YaHei UI", 11),
            state=tk.DISABLED, bg="#fafafa", relief=tk.FLAT, padx=15, pady=10,
        )
        self.reader_text.pack(fill=BOTH, expand=True, side=LEFT)
        r_sb = ttk.Scrollbar(reader_body, orient=VERTICAL, command=self.reader_text.yview)
        r_sb.pack(side=RIGHT, fill=Y)
        self.reader_text.configure(yscrollcommand=r_sb.set)

        # Bottom
        bottom = ttk.Frame(self.root, padding=(10, 5))
        bottom.pack(fill=X)
        self.progress = ttk.Progressbar(bottom, bootstyle=SUCCESS, mode="determinate", maximum=100)
        self.progress.pack(fill=X, pady=(0, 3))
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(bottom, textvariable=self.status_var, font=("Microsoft YaHei UI", 9)).pack(anchor=W)

    # --------------- Op Management ---------------

    def _start_op(self, msg: str) -> int:
        self._op_id += 1
        self._active_op = self._op_id
        self.status_var.set(msg)
        self.progress["value"] = 0
        self.search_btn.configure(state=DISABLED)
        self.stop_btn.configure(state=NORMAL)
        return self._op_id

    def _finish_op(self, op_id: int, msg: str):
        if self._active_op != op_id:
            return
        self._active_op = None
        self.status_var.set(msg)
        self.progress["value"] = 100
        self.search_btn.configure(state=NORMAL)
        self.stop_btn.configure(state=DISABLED)

    def _fail_op(self, op_id: int, msg: str):
        if self._active_op != op_id:
            return
        self._active_op = None
        self.status_var.set(msg)
        self.search_btn.configure(state=NORMAL)
        self.stop_btn.configure(state=DISABLED)
        messagebox.showerror("错误", msg)

    def _is_active(self, op_id: int) -> bool:
        return self._active_op == op_id

    def _on_stop(self):
        self._active_op = None
        self.status_var.set("已停止")
        self.search_btn.configure(state=NORMAL)
        self.stop_btn.configure(state=DISABLED)

    def _on_close(self):
        self._active_op = None
        self.root.destroy()

    # --------------- Search ---------------

    def _on_search(self):
        keyword = self.keyword_var.get().strip()
        if not keyword:
            messagebox.showwarning("提示", "请输入搜索关键词")
            return
        op_id = self._start_op(f"正在搜索: {keyword}")
        self.notebook.select(0)

        def worker():
            try:
                books = search(self.config["base_url"], keyword)
                self.root.after(0, lambda: self._search_done(op_id, books))
            except Exception as e:
                log.error("Search failed: %s", e, exc_info=True)
                msg = f"搜索失败: {e}"
                self.root.after(0, lambda _m=msg: self._fail_op(op_id, _m))

        threading.Thread(target=worker, daemon=True).start()

    def _search_done(self, op_id: int, books: list):
        if not self._is_active(op_id):
            return
        self.books = books
        self.result_tree.delete(*self.result_tree.get_children())
        for b in books:
            self.result_tree.insert("", END, values=(b["title"], b["author"], b["desc"]))
        self._finish_op(op_id, f"搜索完成，共 {len(books)} 本")

    # --------------- Chapters ---------------

    def _on_book_select(self, _event=None):
        sel = self.result_tree.selection()
        if not sel:
            return
        idx = self.result_tree.index(sel[0])
        book = self.books[idx]
        self.current_book = book
        self.notebook.select(1)
        op_id = self._start_op(f"正在加载章节: {book['title']}")

        def worker():
            try:
                chs = get_chapters(self.config["base_url"], book["book_id"])
                self.root.after(0, lambda _c=chs: self._chapters_done(op_id, book, _c))
            except Exception as e:
                log.error("Get chapters failed: %s", e, exc_info=True)
                msg = f"加载章节失败: {e}"
                self.root.after(0, lambda _m=msg: self._fail_op(op_id, _m))

        threading.Thread(target=worker, daemon=True).start()

    def _chapters_done(self, op_id: int, book: dict, chapters: list):
        if not self._is_active(op_id):
            return
        self.chapters = chapters
        self.chapter_title_var.set(f"{book['title']} — {book['author']} ({len(chapters)} 章)")
        self.chapter_listbox.delete(0, tk.END)
        for i, ch in enumerate(chapters, 1):
            self.chapter_listbox.insert(tk.END, f"{i:>4}. {ch['title']}")
        self._finish_op(op_id, f"章节加载完成，共 {len(chapters)} 章")

    # --------------- Preview ---------------

    def _on_chapter_select(self, _event=None):
        sel = self.chapter_listbox.curselection()
        if not sel:
            return
        ch = self.chapters[sel[0]]
        self.notebook.select(2)
        self.reader_title_var.set(ch["title"])
        op_id = self._start_op(f"加载: {ch['title']}")

        def worker():
            try:
                text = get_chapter_text(ch["url"])
                self.root.after(0, lambda _t=text: self._chapter_text_done(op_id, ch["title"], _t))
            except Exception as e:
                log.error("Get chapter text failed: %s", e, exc_info=True)
                msg = f"加载失败: {e}"
                self.root.after(0, lambda _m=msg: self._fail_op(op_id, _m))

        threading.Thread(target=worker, daemon=True).start()

    def _chapter_text_done(self, op_id: int, title: str, text: str):
        if not self._is_active(op_id):
            return
        self.reader_title_var.set(title)
        self.reader_text.configure(state=tk.NORMAL)
        self.reader_text.delete("1.0", tk.END)
        self.reader_text.insert("1.0", text)
        self.reader_text.configure(state=tk.DISABLED)
        self.reader_text.see("1.0")
        self._finish_op(op_id, "加载完成")

    # --------------- Download ---------------

    def _on_download(self):
        if not self.current_book:
            messagebox.showwarning("提示", "请先选择一本书")
            return
        book = self.current_book
        op_id = self._start_op(f"正在下载: {book['title']}")

        def progress_cb(cur, total, ch_title=""):
            if not self._is_active(op_id):
                raise RuntimeError("已停止")
            pct = max(0, min(100, cur * 100 / total))
            status = f"下载中 {cur}/{total}: {ch_title}" if ch_title else f"下载中 {cur}/{total}"
            self.root.after(0, lambda _p=pct, _s=status: (
                self.progress.configure(value=_p),
                self.status_var.set(_s),
            ))

        def worker():
            try:
                path = download_book(
                    self.config["base_url"], book["book_id"],
                    book["title"], book["author"],
                    progress_cb=progress_cb,
                    stop_cb=lambda: not self._is_active(op_id),
                )
                msg = f"下载完成: {os.path.basename(path)}"
                self.root.after(0, lambda _m=msg: self._finish_op(op_id, _m))
            except Exception as e:
                if str(e) == "已停止":
                    return
                log.error("Download failed: %s", e, exc_info=True)
                msg = f"下载失败: {e}"
                self.root.after(0, lambda _m=msg: self._fail_op(op_id, _m))

        threading.Thread(target=worker, daemon=True).start()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    app = App()
    app.run()
