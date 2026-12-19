"""Unit tests for X browser launch, verified login flow, and atomic session saving."""

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import main as cli_main
from src.crawler import playwright_crawler as pc


class _FakePage:
    def __init__(self, initial_url: str = "https://x.com/i/flow/login"):
        self.url = initial_url
        self._closed = False
        self.init_scripts: list[str] = []
        self.goto_urls: list[str] = []

    def is_closed(self) -> bool:
        return self._closed

    def set_default_timeout(self, timeout: int) -> None:
        self.timeout = timeout

    def on(self, event: str, handler) -> None:
        pass

    async def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.goto_urls.append(url)
        self.url = url

    async def close(self) -> None:
        self._closed = True


class _FakeContext:
    def __init__(self, page: _FakePage, cookies: list[dict] | None = None):
        self.pages: list[_FakePage] = [page]
        self._cookies: list[dict] = list(cookies or [])
        self.cookie_callbacks: list = []
        self.storage_cookies_override: list[dict] | None = None
        self.closed = False

    async def new_page(self) -> _FakePage:
        return self.pages[0]

    async def cookies(self, urls=None) -> list[dict]:
        for cb in list(self.cookie_callbacks):
            cb(self)
        if not urls:
            return list(self._cookies)
        hosts = [urlparse(u).hostname or "" for u in urls]
        matched = []
        for c in self._cookies:
            dom = str(c.get("domain") or "").lower().lstrip(".")
            if any(h == dom or h.endswith(f".{dom}") for h in hosts):
                matched.append(c)
        return matched

    async def storage_state(self, path: str) -> None:
        cookies_to_write = (
            self.storage_cookies_override
            if self.storage_cookies_override is not None
            else self._cookies
        )
        Path(path).write_text(
            json.dumps({"cookies": cookies_to_write, "origins": []}),
            encoding="utf-8",
        )

    async def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(self, context: _FakeContext, version: str = "159.0.8154.112"):
        self._context = context
        self.version = version
        self.context_kwargs: dict | None = None
        self.closed = False

    async def new_context(self, **kwargs) -> _FakeContext:
        self.context_kwargs = kwargs
        return self._context

    async def close(self) -> None:
        self.closed = True


class _FakeChromium:
    def __init__(self, browser: _FakeBrowser, fail_chrome_channel: bool = False):
        self._browser = browser
        self._fail_chrome_channel = fail_chrome_channel
        self.launch_calls: list[dict] = []

    async def launch(self, **kwargs) -> _FakeBrowser:
        self.launch_calls.append(kwargs)
        if kwargs.get("channel") == "chrome" and self._fail_chrome_channel:
            raise RuntimeError("Chrome channel not installed")
        return self._browser


class _FakePlaywright:
    def __init__(self, chromium: _FakeChromium):
        self.chromium = chromium
        self.stopped = False

    async def start(self):
        return self

    async def stop(self) -> None:
        self.stopped = True


async def _noop_sleep(_):
    return None


class LoginFlowTests(unittest.TestCase):
    def test_login_waits_for_real_transition_and_saves_verified_x_session(self):
        with tempfile.TemporaryDirectory() as td:
            session_path = Path(td) / "browser_session.json"
            page = _FakePage()
            ctx = _FakeContext(page, cookies=[{"name": "guest_id", "value": "g1", "domain": ".x.com"}])

            poll_count = {"n": 0}

            def _simulate_user_login(context: _FakeContext):
                poll_count["n"] += 1
                if poll_count["n"] == 2:
                    # Cookie appears during challenge; must NOT save yet while on challenge URL
                    context._cookies.append({"name": "auth_token", "value": "tok123", "domain": ".x.com"})
                    page.url = "https://x.com/account/login_challenge"
                elif poll_count["n"] == 3:
                    # User completes challenge and X redirects to /home
                    page.url = "https://x.com/home"

            ctx.cookie_callbacks.append(_simulate_user_login)
            browser = _FakeBrowser(ctx)
            chromium = _FakeChromium(browser)
            fake_pw = _FakePlaywright(chromium)

            with (
                patch.object(pc, "SESSION_FILE", session_path),
                patch.object(pc, "async_playwright", return_value=fake_pw),
                patch.object(pc, "_LOGIN_POLL_INTERVAL", 0.01),
                patch.object(pc.asyncio, "sleep", new=_noop_sleep),
            ):
                crawler = pc.PlaywrightCrawler(headless=True)
                ok = asyncio.run(crawler.login_and_save_session(timeout_seconds=5))

            self.assertTrue(ok)
            self.assertEqual(poll_count["n"], 3)
            self.assertTrue(session_path.exists())
            saved = json.loads(session_path.read_text(encoding="utf-8"))
            self.assertTrue(pc._has_auth_cookie(saved["cookies"], x_only=True))
            # No leftover tmp files
            self.assertEqual(list(Path(td).glob("*.tmp")), [])
            # Native non-headless settings preserved
            self.assertEqual(page.init_scripts, [])
            self.assertNotIn("user_agent", browser.context_kwargs)
            self.assertNotIn("storage_state", browser.context_kwargs)
            self.assertEqual(chromium.launch_calls[0].get("channel"), "chrome")
            self.assertEqual(
                chromium.launch_calls[0].get("ignore_default_args"),
                ["--enable-automation"],
            )

    def test_login_preserves_existing_session_when_all_tabs_closed(self):
        with tempfile.TemporaryDirectory() as td:
            session_path = Path(td) / "browser_session.json"
            original = json.dumps(
                {"cookies": [{"name": "auth_token", "value": "old_ok", "domain": ".x.com"}], "origins": []}
            )
            session_path.write_text(original, encoding="utf-8")

            page = _FakePage()
            ctx = _FakeContext(page, cookies=[{"name": "guest_id", "value": "g1", "domain": ".x.com"}])

            def _close_tab(_):
                page._closed = True

            ctx.cookie_callbacks.append(_close_tab)
            browser = _FakeBrowser(ctx)
            chromium = _FakeChromium(browser)
            fake_pw = _FakePlaywright(chromium)

            with (
                patch.object(pc, "SESSION_FILE", session_path),
                patch.object(pc, "async_playwright", return_value=fake_pw),
                patch.object(pc, "_LOGIN_POLL_INTERVAL", 0.01),
                patch.object(pc.asyncio, "sleep", new=_noop_sleep),
            ):
                crawler = pc.PlaywrightCrawler(headless=False)
                ok = asyncio.run(crawler.login_and_save_session(timeout_seconds=5))

            self.assertFalse(ok)
            self.assertEqual(session_path.read_text(encoding="utf-8"), original)
            self.assertTrue(fake_pw.stopped)

    def test_save_session_rejects_toctou_missing_auth_and_cleans_tmp(self):
        with tempfile.TemporaryDirectory() as td:
            session_path = Path(td) / "browser_session.json"
            original = json.dumps(
                {"cookies": [{"name": "auth_token", "value": "valid_tok", "domain": ".x.com"}], "origins": []}
            )
            session_path.write_text(original, encoding="utf-8")

            page = _FakePage("https://x.com/home")
            ctx = _FakeContext(page, cookies=[{"name": "auth_token", "value": "tok", "domain": ".x.com"}])
            # Simulate auth cookie disappearing before storage_state writes
            ctx.storage_cookies_override = [{"name": "guest_id", "value": "g1", "domain": ".x.com"}]

            crawler = pc.PlaywrightCrawler(headless=False)
            crawler._context = ctx

            with patch.object(pc, "SESSION_FILE", session_path):
                saved = asyncio.run(crawler._save_session(require_auth=True))

            self.assertFalse(saved)
            self.assertEqual(session_path.read_text(encoding="utf-8"), original)
            self.assertEqual(list(Path(td).glob("*.tmp")), [])

    def test_unauthenticated_crawl_preserves_authenticated_and_unreadable_files(self):
        with tempfile.TemporaryDirectory() as td:
            for content in (
                json.dumps({"cookies": [{"name": "auth_token", "value": "valid", "domain": ".x.com"}], "origins": []}),
                "{corrupted-json",
            ):
                session_path = Path(td) / "browser_session.json"
                session_path.write_text(content, encoding="utf-8")

                page = _FakePage()
                ctx = _FakeContext(page, cookies=[{"name": "guest_id", "value": "g1", "domain": ".x.com"}])
                crawler = pc.PlaywrightCrawler(headless=True)
                crawler._context = ctx

                with patch.object(pc, "SESSION_FILE", session_path):
                    saved = asyncio.run(crawler._save_session())

                self.assertFalse(saved)
                self.assertEqual(session_path.read_text(encoding="utf-8"), content)
                self.assertEqual(list(Path(td).glob("*.tmp")), [])

    def test_replace_failure_preserves_existing_file_and_cleans_tmp(self):
        with tempfile.TemporaryDirectory() as td:
            session_path = Path(td) / "browser_session.json"
            original = json.dumps(
                {"cookies": [{"name": "auth_token", "value": "old", "domain": ".x.com"}], "origins": []}
            )
            session_path.write_text(original, encoding="utf-8")

            page = _FakePage("https://x.com/home")
            ctx = _FakeContext(page, cookies=[{"name": "auth_token", "value": "new", "domain": ".x.com"}])
            crawler = pc.PlaywrightCrawler(headless=False)
            crawler._context = ctx

            with (
                patch.object(pc, "SESSION_FILE", session_path),
                patch.object(pc.os, "replace", side_effect=OSError("disk locked")) as mock_replace,
            ):
                saved = asyncio.run(crawler._save_session(require_auth=True))

            mock_replace.assert_called_once()
            self.assertFalse(saved)
            self.assertEqual(session_path.read_text(encoding="utf-8"), original)
            self.assertEqual(list(Path(td).glob("*.tmp")), [])

    def test_cookie_domain_expiry_and_oauth_popup_guard(self):
        # Reject subdomain and expired auth cookies
        self.assertFalse(
            pc._has_auth_cookie(
                [{"name": "auth_token", "value": "tok", "domain": ".sub.x.com", "path": "/"}],
                x_only=True,
            )
        )
        self.assertFalse(
            pc._has_auth_cookie(
                [{"name": "auth_token", "value": "tok", "domain": ".x.com", "path": "/", "expires": 1}],
                x_only=True,
            )
        )
        self.assertFalse(pc._is_x_home_url("http://x.com/home"))
        self.assertTrue(pc._is_x_home_url("https://x.com/home"))

        # Must wait while an OAuth popup tab is still open even if /home is open
        with tempfile.TemporaryDirectory() as td:
            session_path = Path(td) / "browser_session.json"
            main_page = _FakePage("https://x.com/home")
            oauth_popup = _FakePage("https://accounts.google.com/o/oauth2/auth")
            ctx = _FakeContext(
                main_page,
                cookies=[{"name": "auth_token", "value": "tok", "domain": ".x.com", "path": "/"}],
            )
            ctx.pages.append(oauth_popup)
            polls = {"n": 0}

            def _close_popup(_):
                polls["n"] += 1
                if polls["n"] == 1:
                    # Main tab reaches /home while OAuth popup is still open -> must wait
                    main_page.url = "https://x.com/home"
                elif polls["n"] == 2:
                    # OAuth popup finishes and closes -> now safe to save
                    oauth_popup._closed = True

            ctx.cookie_callbacks.append(_close_popup)
            browser = _FakeBrowser(ctx)
            chromium = _FakeChromium(browser)
            fake_pw = _FakePlaywright(chromium)

            with (
                patch.object(pc, "SESSION_FILE", session_path),
                patch.object(pc, "async_playwright", return_value=fake_pw),
                patch.object(pc, "_LOGIN_POLL_INTERVAL", 0.01),
                patch.object(pc.asyncio, "sleep", new=_noop_sleep),
            ):
                crawler = pc.PlaywrightCrawler(headless=False)
                ok = asyncio.run(crawler.login_and_save_session(timeout_seconds=5))

            self.assertTrue(ok)
            self.assertEqual(polls["n"], 3)
            self.assertTrue(session_path.exists())

    def test_chrome_channel_fallback_and_cli_exit_code_on_login_failure(self):
        with tempfile.TemporaryDirectory() as td:
            session_path = Path(td) / "browser_session.json"
            session_path.write_text('{"cookies":[]}', encoding="utf-8")
            page = _FakePage()
            ctx = _FakeContext(page)
            browser = _FakeBrowser(ctx, version="131.0.6778.33")
            chromium = _FakeChromium(browser, fail_chrome_channel=True)
            fake_pw = _FakePlaywright(chromium)

            with (
                patch.object(pc, "SESSION_FILE", session_path),
                patch.object(pc, "async_playwright", return_value=fake_pw),
            ):
                crawler = pc.PlaywrightCrawler(headless=True)
                asyncio.run(crawler._launch_browser())
                asyncio.run(crawler._close_browser(save_session=False))

            self.assertEqual(len(chromium.launch_calls), 2)
            self.assertEqual(chromium.launch_calls[0].get("channel"), "chrome")
            self.assertNotIn("channel", chromium.launch_calls[1])
            self.assertIn("Chrome/131.0.0.0", browser.context_kwargs["user_agent"])

            # Verify CLI _do_login invokes login_and_save_session and exits 1 even if SESSION_FILE existed
            called = {"n": 0}

            async def _fake_failed_login(self, timeout_seconds=600):
                called["n"] += 1
                return False

            with (
                patch.object(cli_main, "SESSION_FILE", session_path),
                patch.object(cli_main.PlaywrightCrawler, "login_and_save_session", _fake_failed_login),
            ):
                with self.assertRaises(SystemExit) as cm:
                    cli_main._do_login()
                self.assertEqual(cm.exception.code, 1)
            self.assertEqual(called["n"], 1)


if __name__ == "__main__":
    unittest.main()
