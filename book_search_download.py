import json
import os
import re
import sys
import urllib.parse
import urllib.request


API_URL = "https://gutendex.com/books"
DOWNLOAD_DIR = os.path.join(os.getcwd(), "downloads")


def safe_name(name: str) -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|]+", "_", name).strip()
    return cleaned or "book"


def fetch_json(url: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "BookSearchDownloader/1.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = resp.read().decode("utf-8")
    return json.loads(data)


def search_books(keyword: str) -> list:
    query = urllib.parse.urlencode({"search": keyword})
    data = fetch_json(f"{API_URL}?{query}")
    return data.get("results", [])


def pick_download_link(formats: dict) -> tuple[str, str] | tuple[None, None]:
    preferred = [
        ("epub", "application/epub+zip"),
        ("txt", "text/plain; charset=utf-8"),
        ("txt", "text/plain"),
        ("html", "text/html; charset=utf-8"),
        ("html", "text/html"),
        ("zip", "application/octet-stream"),
    ]
    for ext, mime in preferred:
        link = formats.get(mime)
        if link:
            return ext, link
    return None, None


def display_results(books: list) -> None:
    print("\n搜索结果（最多显示前 20 本）")
    print("-" * 72)
    for idx, item in enumerate(books[:20], start=1):
        title = item.get("title", "未知书名")
        authors = item.get("authors", [])
        author_names = ", ".join(a.get("name", "未知作者") for a in authors) or "未知作者"
        book_id = item.get("id", "N/A")
        print(f"{idx:>2}. {title} | {author_names} | ID: {book_id}")


def download_file(url: str, save_path: str) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "BookSearchDownloader/1.0"})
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

            if total_size:
                percent = downloaded / total_size * 100
                print(f"\r下载中: {percent:6.2f}%", end="", flush=True)
            else:
                print(f"\r下载中: {downloaded / 1024:.1f} KB", end="", flush=True)
    print("\n下载完成")


def main() -> int:
    print("=" * 72)
    print("公共领域电子书搜索下载器（Gutendex / Project Gutenberg）")
    print("说明：仅搜索并下载公共领域书籍，请遵守版权法规。")
    print("=" * 72)

    keyword = input("\n请输入书名关键词: ").strip()
    if not keyword:
        print("未输入关键词，程序结束。")
        return 1

    try:
        books = search_books(keyword)
    except Exception as e:
        print(f"搜索失败: {e}")
        return 1

    if not books:
        print("没有搜索到结果。")
        return 0

    display_results(books)

    choose = input("\n请输入要下载的序号（1-20）: ").strip()
    if not choose.isdigit():
        print("输入无效，程序结束。")
        return 1

    idx = int(choose)
    if idx < 1 or idx > min(20, len(books)):
        print("序号超出范围，程序结束。")
        return 1

    selected = books[idx - 1]
    title = selected.get("title", "未知书名")
    formats = selected.get("formats", {})

    ext, link = pick_download_link(formats)
    if not link:
        print("这本书没有可下载的常见格式（epub/txt/html）。")
        return 1

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    file_name = safe_name(title) + f".{ext}"
    save_path = os.path.join(DOWNLOAD_DIR, file_name)

    print(f"\n开始下载: {title}")
    print(f"格式: {ext}")
    print(f"保存位置: {save_path}")

    try:
        download_file(link, save_path)
    except Exception as e:
        print(f"下载失败: {e}")
        return 1

    print("\n已完成，按回车退出。")
    input()
    return 0


if __name__ == "__main__":
    sys.exit(main())
