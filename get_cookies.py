"""
用 Playwright 打开 2kk PC版网页，绕过 Cloudflare 检测。
使用持久化用户目录，让浏览器看起来像普通 Chrome。
"""
from playwright.sync_api import sync_playwright
import json, os

URL = "http://www.2kk.la"
COOKIE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "2kk_cookies.json")
USER_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chrome_profile")

def main():
    with sync_playwright() as p:
        # 使用持久化上下文 + 反检测参数
        context = p.chromium.launch_persistent_context(
            user_data_dir=USER_DATA_DIR,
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
        page.goto(URL, wait_until="domcontentloaded")

        print(f"Browser opened: {URL}")
        print("Please log in, then CLOSE the browser window to save cookies.")

        try:
            page.wait_for_event("close", timeout=0)
        except Exception:
            pass

        try:
            cookies = context.cookies()
        except Exception:
            cookies = []

        if not cookies:
            print("No cookies captured.")
        else:
            with open(COOKIE_FILE, "w", encoding="utf-8") as f:
                json.dump(cookies, f, ensure_ascii=False, indent=2)
            print(f"\nCaptured {len(cookies)} cookies, saved to: {COOKIE_FILE}")
            for c in cookies:
                print(f"  {c['name']} = {c['value']}")

        try:
            context.close()
        except Exception:
            pass

if __name__ == "__main__":
    main()
