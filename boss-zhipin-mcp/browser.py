"""Playwright browser management — connects to existing Chrome via CDP."""

import json
import os
import asyncio
import random
import logging
from playwright.async_api import async_playwright, Browser, BrowserContext, Page
from config import (
    COOKIES_DIR, COOKIES_FILE,
    MIN_DELAY, MAX_DELAY, BOSS_BASE_URL
)

log = logging.getLogger("boss-browser")

# CDP endpoint for Chrome launched with --remote-debugging-port
CDP_URL = os.getenv("BOSS_CDP_URL", "http://localhost:9222")
CDP_DETECT_PORTS = [9222, 9229, 19222]


class BossBrowser:
    """Connects to an existing Chrome via CDP for BOSS 直聘.

    Supports multiple connection strategies:
    1. CDP connect to user-specified port (CDP_URL env var)
    2. Auto-detect Chrome debug port on common ports
    3. Fallback: launch a new Chromium instance
    """

    def __init__(self):
        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None

    async def launch(self):
        """Connect to Chrome via CDP with automatic fallback.

        优先级：
        1. 连用户「自己已登录」的 Chrome（通过 --remote-debugging-port）。
           —— 推荐方式：复用真实登录态，不会新开浏览器、不会登录循环。
        2. 自动探测常见调试端口。
        3. 退回「独立配置文件」模式自启一个 Chrome（每次都用全新 profile，
           避免打包带来的版本冲突/损坏循环），并从 cookies.json 恢复登录。
        4. 最后退回无登录态的裸 Chromium。
        """
        self._playwright = await async_playwright().start()

        # Strategy 1: 配置指定的 CDP 地址（用户自己的 Chrome）
        if await self._try_cdp_connect(CDP_URL):
            log.info(f"已连接到用户的 Chrome (CDP: {CDP_URL})，将复用其登录态")
            return

        # Strategy 2: 自动探测调试端口
        for port in CDP_DETECT_PORTS:
            url = f"http://localhost:{port}"
            if url == CDP_URL:
                continue
            if await self._try_cdp_connect(url):
                log.info(f"自动发现用户 Chrome，端口 {port}")
                return

        # Strategy 3: 没有带调试端口的 Chrome，退回独立配置文件模式
        log.info("未发现带调试端口的 Chrome，启动独立 Chrome 供登录")
        launched_port = await self._launch_system_chrome()
        if launched_port:
            cdp_url = f"http://localhost:{launched_port}"
            if await self._try_cdp_connect(cdp_url, isolated=True):
                log.info(f"已连接独立 Chrome (端口 {launched_port})，已尝试恢复登录态")
                return

        # Strategy 4: 退回裸 Chromium
        log.info("系统 Chrome 启动失败，退回裸 Chromium")
        await self._launch_new_browser()

    async def _launch_system_chrome(self) -> int | None:
        """Launch system Chrome with --remote-debugging-port on the DEFAULT profile.

        Uses the user's real Chrome profile so the existing BOSS login is reused
        (no more independent chrome-profile that can't read the user's session).
        注意：绝不会删除任何用户配置目录。

        Returns the debug port if successful, None otherwise.
        """
        import subprocess
        import platform

        port = 9222
        system = platform.system()
        if system == "Darwin":
            chrome_paths = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
            user_data_dir = os.path.expanduser("~/Library/Application Support/Google/Chrome")
        elif system == "Linux":
            chrome_paths = ["google-chrome", "chromium-browser", "/usr/bin/google-chrome"]
            user_data_dir = os.path.expanduser("~/.config/google-chrome")
        else:
            # Windows: try common install locations
            chrome_paths = [
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
                r"D:\Program Files\Google\Chrome\Application\chrome.exe",
            ]
            user_data_dir = os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data")

        chrome_path = None
        for path in chrome_paths:
            if os.path.exists(path):
                chrome_path = path
                break

        if not chrome_path:
            log.warning(f"Chrome not found. Searched: {chrome_paths}")
            return None

        try:
            subprocess.Popen(
                [chrome_path, f"--remote-debugging-port={port}",
                 f"--user-data-dir={user_data_dir}",
                 "--no-first-run", "--no-default-browser-check"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            log.warning("Chrome launch failed: file not found")
            return None
        except Exception as e:
            log.warning(f"Chrome launch error: {e}")
            return None

        # Wait for Chrome to start and expose the debug port
        import urllib.request
        for _ in range(15):
            await asyncio.sleep(1)
            try:
                urllib.request.urlopen(f"http://localhost:{port}/json/version", timeout=2)
                return port
            except Exception:
                continue

        # 端口没起来：通常是「已有 Chrome 在运行并占用了默认配置（单例）」，
        # 此时新进程只是接管了旧实例、不会绑定 9222。请先关闭所有 Chrome 再试。
        log.warning(
            "Chrome 启动后 9222 端口未就绪。多半是已有 Chrome 在运行并占用默认配置；"
            "请先关闭所有 Chrome 窗口，再重试（或用 start_chrome_debug.bat 一键启动）。"
        )
        return None

    async def _try_cdp_connect(self, url: str, isolated: bool = False) -> bool:
        """通过 CDP 连接用户「已登录」的 Chrome，并『复用』其已打开的标签页。

        关键修复（反爬）：不再 new_page() 新开空白标签，而是优先拾取用户已经
        打开的 BOSS 标签页（含真实登录态）。BOSS 会把「新标签 + 自动化控制」
        判定为异常，导致登录页反复横跳 / 要求重新扫码。复用现有标签可规避。
        """
        try:
            self._browser = await self._playwright.chromium.connect_over_cdp(
                url, timeout=8000
            )
            contexts = self._browser.contexts
            if not contexts:
                # 极少见：连上了但没有任何上下文，才回退新建
                log.warning("CDP 连接成功但没有可用上下文，回退新建上下文")
                self._context = await self._browser.new_context(
                    viewport={"width": 1440, "height": 900},
                    locale="zh-CN",
                )
                self._page = await self._context.new_page()
                if isolated:
                    await self._load_cookies()
                return True

            # 复用浏览器的默认上下文（它持有用户真实的登录 Cookie）
            self._context = contexts[0]

            # 复用已有标签页：先找 BOSS 页，再退而求其次找任意非空页。
            # 轮询几秒以等待 Playwright 把已打开的标签枚举进来。
            self._page = None
            for _ in range(20):
                self._page = self._pick_existing_boss_page() or self._pick_any_page()
                if self._page is not None:
                    break
                await asyncio.sleep(0.3)

            if self._page is None:
                # 极端情况：该上下文下完全没有标签页（如刚启动的裸浏览器），
                # 这时才（极少见地）新开一个——除此之外绝不主动 new_page()。
                log.warning("未找到任何已有标签页，仅此极端情况才新开一个")
                self._page = await self._context.new_page()

            log.info(f"复用已打开的标签页（不新开页面）: {self._page.url}")
            if isolated:
                # 独立模式才需要从文件恢复 COOKIE；用户真实 Chrome 无需此步
                await self._load_cookies()
            return True
        except Exception as e:
            log.warning(f"CDP 连接失败 {url}: {e}")
            return False

    def _pick_existing_boss_page(self) -> "Page | None":
        """在已有标签页中找用户已打开的 BOSS 页面（保留登录态）。"""
        for p in self._context.pages:
            try:
                u = (p.url or "").lower()
                if "zhipin.com" in u or "boss" in u:
                    return p
            except Exception:
                continue
        return None

    def _pick_any_page(self) -> "Page | None":
        """没有 BOSS 页面时，复用第一个已有标签页（随后导航到 BOSS），绝不开新页。

        兜底：哪怕只是空白页/起始页也先复用，避免触发 BOSS 的「新标签」反爬判定。
        """
        for p in self._context.pages:
            try:
                if (p.url or "") and not (p.url or "").startswith("devtools:"):
                    return p
            except Exception:
                continue
        # 实在空无一物时，退而求其次取列表中任意一个（通常仍比 new_page 安全）
        try:
            if self._context.pages:
                return self._context.pages[0]
        except Exception:
            pass
        return None

    async def _launch_new_browser(self):
        """Fallback: launch a new Chromium instance (user must log in manually)."""
        self._browser = await self._playwright.chromium.launch(
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
        )
        self._context = await self._browser.new_context(
            viewport={"width": 1440, "height": 900},
            locale="zh-CN",
        )
        await self._load_cookies()
        self._page = await self._context.new_page()

    async def close(self):
        """Disconnect (does NOT close the user's Chrome)."""
        if self._context:
            await self._save_cookies()
        if self._playwright:
            await self._playwright.stop()
        self._browser = None
        self._context = None
        self._page = None

    @property
    def page(self) -> Page:
        if not self._page:
            raise RuntimeError("Browser not launched. Call launch() first.")
        return self._page

    @property
    def is_alive(self) -> bool:
        """Check if browser is still connected."""
        try:
            return self._browser is not None and self._browser.is_connected()
        except Exception:
            return False

    async def _load_cookies(self):
        """Load cookies from file."""
        if os.path.exists(COOKIES_FILE):
            with open(COOKIES_FILE, "r", encoding="utf-8") as f:
                cookies = json.load(f)
            await self._context.add_cookies(cookies)

    async def _save_cookies(self):
        """Save cookies to file."""
        os.makedirs(COOKIES_DIR, exist_ok=True)
        try:
            cookies = await self._context.cookies()
            with open(COOKIES_FILE, "w", encoding="utf-8") as f:
                json.dump(cookies, f, indent=2)
        except Exception:
            pass

    async def is_logged_in(self) -> bool:
        """Check if currently logged in to BOSS 直聘.

        First tries to check from current page without navigation.
        Only navigates if current page is not a BOSS page.
        """
        # Try checking current page first (no navigation)
        try:
            current_url = self.page.url
            if "zhipin.com" in current_url:
                return await self._check_current_page_logged_in()
        except Exception:
            pass

        # Current page is not BOSS — navigate to check
        await self.page.goto(BOSS_BASE_URL, wait_until="networkidle")
        await asyncio.sleep(3)
        return await self._check_current_page_logged_in()

    async def _check_current_page_logged_in(self) -> bool:
        """Check login state from current page WITHOUT navigating away."""
        current_url = self.page.url
        if "login" in current_url or "/web/user" in current_url or "bticket" in current_url:
            body_class = await self.page.evaluate("document.body.className || ''")
            if "login" in body_class:
                return False
        if "/web/boss/" in current_url or "/web/chat/" in current_url:
            return True
        try:
            logged_in = await self.page.query_selector(".user-nav, .btn-post-job, .nav-figure, .menu-list")
            return logged_in is not None
        except Exception:
            return False

    async def check_and_screenshot_verification(self) -> dict | None:
        """Check if the current page has a verification/CAPTCHA overlay.

        Returns screenshot info if verification detected, None otherwise.
        """
        try:
            has_verify = await self.page.evaluate("""() => {
                const text = document.body.innerText || '';
                const selectors = [
                    '.verify-wrap', '.captcha', '.slider-verify',
                    '[class*="verify"]', '[class*="captcha"]',
                    '.boss-popup__wrapper'
                ];
                for (const sel of selectors) {
                    const el = document.querySelector(sel);
                    if (el && el.offsetWidth > 0) return true;
                }
                return text.includes('安全验证') || text.includes('滑动验证')
                    || text.includes('请完成验证');
            }""")
            if has_verify:
                screenshot_path = os.path.join(
                    os.path.dirname(__file__), "screenshot_verification.png"
                )
                await self.page.screenshot(path=screenshot_path)
                return {
                    "needs_verification": True,
                    "screenshot": screenshot_path,
                    "message": "检测到安全验证，请在浏览器中手动完成验证后告知",
                }
        except Exception:
            pass
        return None

    async def login(self) -> dict:
        """Navigate to login page. User needs to manually complete login."""
        await self.page.goto(f"{BOSS_BASE_URL}/web/user/?ka=header-login", wait_until="domcontentloaded")

        for _ in range(90):
            await asyncio.sleep(2)
            if await self._check_current_page_logged_in():
                await self._save_cookies()
                return {"status": "success", "message": "登录成功，Cookie 已保存"}

        return {"status": "timeout", "message": "登录超时（3分钟），请在浏览器中完成登录后重试"}

    async def random_delay(self):
        """Random delay to mimic human behavior."""
        delay = random.uniform(MIN_DELAY, MAX_DELAY)
        await asyncio.sleep(delay)
