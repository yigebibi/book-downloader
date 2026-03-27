"""
通用网页爬虫示范程序
功能：抓取网页内容，按章节整理，生成 EPUB 电子书
示例数据源：Project Gutenberg（公共领域书籍）

依赖安装：
    pip install requests beautifulsoup4 ebooklib lxml

用法：
    python scraper.py
"""

import requests
from bs4 import BeautifulSoup
from ebooklib import epub
import re
import time
import os


class WebScraper:
    """通用网页爬虫基类"""

    def __init__(self, base_url, headers=None):
        self.base_url = base_url
        self.session = requests.Session()
        self.session.headers.update(headers or {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/120.0.0.0 Safari/537.36",
        })

    def fetch(self, url):
        """抓取单个页面，自动处理编码"""
        try:
            resp = self.session.get(url, timeout=15)
            resp.raise_for_status()
            # 尝试自动检测编码
            resp.encoding = resp.apparent_encoding
            return resp.text
        except requests.RequestException as e:
            print(f"[错误] 抓取失败: {url} -> {e}")
            return None

    def parse_html(self, html):
        """解析 HTML，返回 BeautifulSoup 对象"""
        return BeautifulSoup(html, "lxml")

    def polite_delay(self, seconds=1):
        """礼貌延迟，避免对服务器造成压力"""
        time.sleep(seconds)


class BookScraper(WebScraper):
    """书籍爬虫 - 抓取章节列表和内容"""

    def __init__(self, base_url, book_name="未命名书籍", author="未知作者"):
        super().__init__(base_url)
        self.book_name = book_name
        self.author = author
        self.chapters = []  # [(章节名, 内容), ...]

    def get_chapter_list(self, html, link_selector, title_selector=None):
        """
        从目录页提取章节链接

        参数:
            html: 目录页 HTML
            link_selector: 章节链接的 CSS 选择器（如 "div.chapter-list a"）
            title_selector: 章节标题选择器，默认用链接文本

        返回:
            [(章节名, 章节URL), ...]
        """
        soup = self.parse_html(html)
        links = soup.select(link_selector)
        chapters = []
        for link in links:
            title = link.get_text(strip=True)
            href = link.get("href", "")
            if href and title:
                # 处理相对路径
                if href.startswith("/"):
                    from urllib.parse import urljoin
                    href = urljoin(self.base_url, href)
                elif not href.startswith("http"):
                    href = self.base_url.rstrip("/") + "/" + href
                chapters.append((title, href))
        return chapters

    def get_chapter_content(self, html, content_selector):
        """
        从章节页提取正文内容

        参数:
            html: 章节页 HTML
            content_selector: 正文内容的 CSS 选择器（如 "div#content"）

        返回:
            纯文本内容
        """
        soup = self.parse_html(html)
        content_div = soup.select_one(content_selector)
        if not content_div:
            return ""

        # 移除脚本和样式
        for tag in content_div.find_all(["script", "style"]):
            tag.decompose()

        # 获取文本，保留段落结构
        paragraphs = []
        for p in content_div.find_all(["p", "br"]):
            text = p.get_text(strip=True)
            if text:
                paragraphs.append(text)

        # 如果没有 <p> 标签，直接取文本按换行分割
        if not paragraphs:
            text = content_div.get_text()
            paragraphs = [line.strip() for line in text.split("\n") if line.strip()]

        return "\n\n".join(paragraphs)

    def scrape_book(self, link_selector, content_selector, max_chapters=None):
        """
        抓取整本书

        参数:
            link_selector: 目录页中章节链接的 CSS 选择器
            content_selector: 章节页中正文的 CSS 选择器
            max_chapters: 最大抓取章节数（用于测试）
        """
        print(f"[信息] 正在抓取目录: {self.base_url}")
        index_html = self.fetch(self.base_url)
        if not index_html:
            print("[错误] 无法获取目录页")
            return

        chapter_list = self.get_chapter_list(index_html, link_selector)
        total = len(chapter_list)
        print(f"[信息] 共找到 {total} 个章节")

        if max_chapters:
            chapter_list = chapter_list[:max_chapters]
            print(f"[信息] 测试模式：仅抓取前 {max_chapters} 章")

        for i, (title, url) in enumerate(chapter_list, 1):
            print(f"[进度] ({i}/{len(chapter_list)}) {title}")
            html = self.fetch(url)
            if html:
                content = self.get_chapter_content(html, content_selector)
                if content:
                    self.chapters.append((title, content))
                else:
                    print(f"  [警告] 章节内容为空: {title}")
            self.polite_delay(1)  # 每次请求间隔1秒

        print(f"[信息] 抓取完成，共获取 {len(self.chapters)} 个章节")


class EpubGenerator:
    """EPUB 电子书生成器"""

    def __init__(self, book_name, author, chapters):
        """
        参数:
            book_name: 书名
            author: 作者
            chapters: [(章节名, 内容), ...]
        """
        self.book_name = book_name
        self.author = author
        self.chapters = chapters

    def generate(self, output_path):
        """生成 EPUB 文件"""
        book = epub.EpubBook()

        # 设置元数据
        book.set_identifier(f"id-{self.book_name}")
        book.set_title(self.book_name)
        book.set_language("zh-CN")
        book.add_author(self.author)

        # 添加 CSS 样式
        style = """
        body { font-family: "Microsoft YaHei", "PingFang SC", sans-serif;
               line-height: 1.8; padding: 1em; }
        h1 { text-align: center; margin-bottom: 1.5em; font-size: 1.3em; }
        p { text-indent: 2em; margin: 0.5em 0; }
        """
        css = epub.EpubItem(
            uid="style",
            file_name="style/default.css",
            media_type="text/css",
            content=style,
        )
        book.add_item(css)

        # 添加章节
        epub_chapters = []
        for i, (title, content) in enumerate(self.chapters, 1):
            chapter = epub.EpubHtml(
                title=title,
                file_name=f"chapter_{i:04d}.xhtml",
                lang="zh-CN",
            )
            # 将内容转为 HTML 段落
            paragraphs_html = "".join(
                f"<p>{self._escape_html(p)}</p>"
                for p in content.split("\n\n")
                if p.strip()
            )
            chapter.content = (
                f"<html><head><link rel='stylesheet' href='style/default.css'/>"
                f"</head><body><h1>{self._escape_html(title)}</h1>"
                f"{paragraphs_html}</body></html>"
            )
            chapter.add_item(css)
            book.add_item(chapter)
            epub_chapters.append(chapter)

        # 设置目录
        book.toc = [(ch, []) for ch in epub_chapters]

        # 添加导航
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())

        # 设置阅读顺序
        book.spine = ["nav"] + epub_chapters

        # 写入文件
        epub.write_epub(output_path, book, {})
        print(f"[完成] EPUB 已生成: {output_path}")

    @staticmethod
    def _escape_html(text):
        """转义 HTML 特殊字符"""
        return (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )


class TxtGenerator:
    """TXT 纯文本生成器（备选方案，兼容性最好）"""

    def __init__(self, book_name, author, chapters):
        self.book_name = book_name
        self.author = author
        self.chapters = chapters

    def generate(self, output_path):
        """生成 TXT 文件"""
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(f"《{self.book_name}》\n")
            f.write(f"作者：{self.author}\n")
            f.write("=" * 40 + "\n\n")

            for title, content in self.chapters:
                f.write(f"\n{'=' * 40}\n")
                f.write(f"{title}\n")
                f.write(f"{'=' * 40}\n\n")
                f.write(content)
                f.write("\n\n")

        print(f"[完成] TXT 已生成: {output_path}")


# ==================== 示例：抓取 Project Gutenberg 公共领域书籍 ====================

def demo_gutenberg():
    """
    示例：从 Project Gutenberg 下载《道德经》（公共领域）
    仅作为爬虫技术演示
    """
    print("=" * 50)
    print("  网页爬虫示范 - Project Gutenberg 公共领域书籍")
    print("=" * 50)

    # 直接下载纯文本版本作为演示
    url = "https://www.gutenberg.org/cache/epub/49965/pg49965.txt"
    scraper = WebScraper(url)
    print(f"\n[信息] 正在下载示例文本...")
    text = scraper.fetch(url)

    if not text:
        print("[错误] 下载失败，请检查网络连接")
        return

    # 简单按章节分割（以 "Chapter" 或数字章节号分割）
    chapters = []
    parts = re.split(r"\n(第[一二三四五六七八九十百千\d]+章[^\n]*)", text)

    if len(parts) > 1:
        for i in range(1, len(parts) - 1, 2):
            title = parts[i].strip()
            content = parts[i + 1].strip()
            if content:
                chapters.append((title, content))

    if not chapters:
        # 如果没有找到章节标记，整体作为一个章节
        chapters = [("全文", text)]

    print(f"[信息] 解析到 {len(chapters)} 个章节")

    # 生成 TXT
    txt_gen = TxtGenerator("道德经", "老子", chapters)
    txt_gen.generate("D:/mybook/output.txt")

    # 生成 EPUB（需要 ebooklib）
    try:
        epub_gen = EpubGenerator("道德经", "老子", chapters)
        epub_gen.generate("D:/mybook/output.epub")
    except ImportError:
        print("[提示] 安装 ebooklib 后可生成 EPUB: pip install ebooklib")


if __name__ == "__main__":
    demo_gutenberg()

    # ==================== 自定义使用示例 ====================
    #
    # 如果你想爬取其他公共领域网站，可以参考以下模板：
    #
    # scraper = BookScraper(
    #     base_url="https://example.com/book/目录页",
    #     book_name="书名",
    #     author="作者",
    # )
    #
    # # 1. 抓取书籍（需要根据目标网站调整 CSS 选择器）
    # scraper.scrape_book(
    #     link_selector="div.chapter-list a",    # 目录页中章节链接的选择器
    #     content_selector="div#content",         # 章节页中正文的选择器
    #     max_chapters=5,                         # 测试时限制章节数
    # )
    #
    # # 2. 生成电子书
    # if scraper.chapters:
    #     # 生成 EPUB（推荐，手机阅读器支持最好）
    #     EpubGenerator("书名", "作者", scraper.chapters).generate("D:/mybook/book.epub")
    #
    #     # 或生成 TXT（兼容性最好）
    #     TxtGenerator("书名", "作者", scraper.chapters).generate("D:/mybook/book.txt")
