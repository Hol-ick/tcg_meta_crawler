"""
Playwright-based X (Twitter) crawler — V2

Key upgrades over V1:
  - ONE shared browser context per session (cookies persist across accounts)
  - Session persistence: saves/loads cookies to data/browser_session.json
  - Stealth JS injected into every page to remove automation fingerprints
  - Block/rate-limit detection via XHR response interception + DOM inspection
  - Exponential backoff on rate limit (30s → 60s → 120s), then abort
  - Correct single-account strategy: one visit, full scroll, no repeat hammering

NOTE on "集中 scan" (single-account repeated scanning):
  X tracks *which profiles are visited* per session, not just total request count.
  Revisiting the same profile repeatedly is the clearest bot signal.
  Correct approach: one visit per session, collect all available tweets,
  then schedule the next visit hours/days later via an external scheduler.
"""

import asyncio
import random
import logging
from pathlib import Path
from datetime import datetime, date, timedelta
from urllib.parse import quote
from dataclasses import dataclass, field
from playwright.async_api import (
    async_playwright, Browser, BrowserContext, Page,
    TimeoutError as PwTimeout, Response,
)

logger = logging.getLogger(__name__)

SESSION_FILE = Path("data/browser_session.json")

# ──────────────────────────────────────────────
#  Block / rate-limit detection constants
# ──────────────────────────────────────────────
# DOM text fragments that indicate X is blocking/rate-limiting the session.
# These appear in page content when X shows error screens instead of tweets.
_BLOCK_SIGNALS_DOM = [
    "Something went wrong",
    "Try again",
    "Rate limit exceeded",
    "This account doesn't exist",
    "suspended",
]

# X's internal GraphQL/REST API endpoints. A 429 on these is a hard rate limit.
_X_API_PATH = "/i/api/"

# Backoff schedule for rate-limit retries (seconds).
# After 3 failures we abort — hammering X further just deepens the block.
_BACKOFF_STEPS = [30, 60, 120]

# Scroll termination constants.
# _MAX_SCROLL_ATTEMPTS: absolute upper bound on scroll iterations.
#   At ~15 tweets per scroll batch this yields up to ~6 000 tweets —
#   well above any realistic single-account collection goal.
# _EMPTY_SCROLL_LIMIT: consecutive scrolls with zero new tweets before
#   declaring end-of-results or a frozen page and stopping early.
#   3 consecutive empty scrolls are generous enough for slow lazy-loads
#   (especially rate-limited sessions) while still terminating promptly.
_MAX_SCROLL_ATTEMPTS = 400
_EMPTY_SCROLL_LIMIT  = 3

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

# ──────────────────────────────────────────────
#  Stealth JS — injected before each page load
#  Removes automation signals that X uses for bot detection.
# ──────────────────────────────────────────────
_STEALTH_SCRIPT = """
// 1. Remove webdriver flag (primary bot signal)
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });

// 2. Spoof language preferences
Object.defineProperty(navigator, 'languages', {
    get: () => ['ko-KR', 'ko', 'en-US', 'en'],
});

// 3. Restore plugins (headless Chrome has 0 — very suspicious)
Object.defineProperty(navigator, 'plugins', {
    get: () => [1, 2, 3, 4, 5],
});

// 4. Add chrome runtime (missing in headless)
if (!window.chrome) {
    window.chrome = { runtime: {} };
}

// 5. Fix permissions API (broken in headless)
const _origPerms = window.navigator.permissions.query.bind(navigator.permissions);
window.navigator.permissions.query = (params) =>
    params.name === 'notifications'
        ? Promise.resolve({ state: Notification.permission })
        : _origPerms(params);

// 6. Spoof hardware concurrency & memory (too-low values are suspicious)
Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });
Object.defineProperty(navigator, 'deviceMemory',        { get: () => 8 });
"""


@dataclass
class TweetData:
    """Data container for one collected tweet."""
    tweet_id: str = ""
    account: str = ""
    text: str = ""
    date: str = ""
    image_urls: list[str] = field(default_factory=list)


class PlaywrightCrawler:
    """
    Crawls X (Twitter) public timelines with stealth and session persistence.

    Architecture:
      - ONE BrowserContext shared across all accounts per run.
        This lets X cookies accumulate naturally (less bot-like).
      - Session is saved to SESSION_FILE after each run and loaded on the next.
      - Each account gets its own Page (tab), closed after scraping.

    Usage:
        crawler = PlaywrightCrawler()
        results = await crawler.crawl_multiple(["handle1", "handle2"], max_tweets_each=20)
    """

    def __init__(
        self,
        headless: bool = True,
        min_delay: float = 3.0,
        max_delay: float = 7.0,
        timeout: int = 30000,
        cutoff_date: date | None = None,
        since_date: date | None = None,
        until_date: date | None = None,
    ):
        self.headless = headless
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.timeout = timeout
        self.since_date = since_date   # injected into X search URL as since: operator
        self.until_date = until_date   # injected into X search URL as until: operator
        # cutoff_date drives early scroll termination.
        # since_date takes priority (avoids two variables meaning the same thing).
        self.cutoff_date = since_date if since_date is not None else cutoff_date
        self._pw = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        # Rate-limit flag set by XHR response listener
        self._api_rate_limited: bool = False

    # ──────────────────────────────────────────────
    #  Browser lifecycle
    # ──────────────────────────────────────────────
    async def _launch_browser(self):
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=self.headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )

        context_kwargs = dict(
            viewport={"width": 1280, "height": 900},
            user_agent=_USER_AGENT,
            locale="ko-KR",
            timezone_id="Asia/Seoul",
        )

        # Load saved session if available
        if SESSION_FILE.exists():
            context_kwargs["storage_state"] = str(SESSION_FILE)
            logger.info("Loaded browser session from %s", SESSION_FILE)
        else:
            logger.info("No saved session found — starting fresh.")

        self._context = await self._browser.new_context(**context_kwargs)
        logger.info("Browser started (headless=%s)", self.headless)

    async def _close_browser(self):
        """Save session, then close context and browser."""
        if self._context:
            await self._save_session()
            await self._context.close()
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()
        logger.info("Browser closed.")

    async def _save_session(self):
        """Persist cookies/localStorage for the next run."""
        try:
            SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
            await self._context.storage_state(path=str(SESSION_FILE))
            logger.info("Session saved to %s", SESSION_FILE)
        except Exception as e:
            logger.warning("Could not save session: %s", e)

    # ──────────────────────────────────────────────
    #  Page management
    # ──────────────────────────────────────────────
    async def _new_page(self) -> Page:
        """Open a new tab in the shared context with stealth applied."""
        page = await self._context.new_page()
        await page.add_init_script(_STEALTH_SCRIPT)
        page.set_default_timeout(self.timeout)
        # Attach XHR 429 listener ONCE per page here.
        # _navigate_with_backoff reuses the same page across retries and,
        # in chunked mode, across many consecutive chunk navigations.
        # Attaching on every _navigate_with_backoff call would register N
        # duplicate listeners → _on_response fires N times per response.
        page.on("response", self._on_response)
        return page

    # ──────────────────────────────────────────────
    #  Block / rate-limit detection
    # ──────────────────────────────────────────────
    def _on_response(self, response: Response) -> None:
        """
        XHR response listener — detects 429 from X's internal API.

        Playwright fires this for every network response including
        background GraphQL/REST calls made by X's React frontend.
        A 429 here is a hard server-side rate limit.
        """
        if _X_API_PATH in response.url and response.status == 429:
            logger.warning("429 detected on X API: %s", response.url)
            self._api_rate_limited = True

    async def _attach_response_listener(self, page: Page) -> None:
        """Attach the XHR 429 listener to a page."""
        page.on("response", self._on_response)

    async def _is_dom_blocked(self, page: Page) -> bool:
        """
        Check page DOM for block/rate-limit error messages.

        X shows these as React-rendered text rather than HTTP error codes,
        so DOM inspection is the only reliable detection method.
        """
        try:
            content = await page.inner_text("body")
            content_lower = content.lower()
            return any(signal.lower() in content_lower for signal in _BLOCK_SIGNALS_DOM)
        except Exception:
            return False

    async def _navigate_with_backoff(self, page: Page, url: str) -> bool:
        """
        Navigate to URL with exponential backoff on rate limiting.

        Returns True on successful navigation, False if all retries exhausted.

        Design note: We do NOT retry the exact same request immediately —
        that deepens the block. Instead we wait, then re-navigate from
        X's home page first to reset the session's "current state".
        """
        # Reset the flag each navigation attempt; listener is already attached
        # by _new_page() — do NOT call _attach_response_listener() here again.
        self._api_rate_limited = False

        for attempt, wait_secs in enumerate([0] + _BACKOFF_STEPS):
            if wait_secs > 0:
                logger.warning(
                    "Rate limit — waiting %ds before retry %d/%d",
                    wait_secs, attempt, len(_BACKOFF_STEPS),
                )
                await asyncio.sleep(wait_secs)
                # Warm up: briefly visit X home before retrying the target
                try:
                    await page.goto("https://x.com", wait_until="domcontentloaded")
                    await asyncio.sleep(random.uniform(2, 4))
                except Exception:
                    pass

            try:
                await page.goto(url, wait_until="domcontentloaded")
                await asyncio.sleep(3)
            except PwTimeout:
                logger.warning("Timeout on attempt %d for %s", attempt + 1, url)
                continue

            # Check for rate limit after navigation
            if self._api_rate_limited or await self._is_dom_blocked(page):
                self._api_rate_limited = False
                if attempt < len(_BACKOFF_STEPS):
                    continue
                logger.error("All backoff retries exhausted for %s — aborting.", url)
                return False

            # Check for login redirect (different from rate limit).
            # The search endpoint requires an authenticated session; without
            # one X redirects to /i/flow/login instead of showing results.
            # Both /login and /i/flow/login are checked because X uses
            # different redirect targets depending on the referrer.
            current_lower = page.url.lower()
            if "/login" in current_lower or "/i/flow" in current_lower:
                logger.error(
                    "Login redirect detected: %s --> %s  "
                    "Session is missing or expired. "
                    "Run:  python main.py --login  to authenticate.",
                    url, page.url,
                )
                return False

            return True  # Success

        return False

    # ──────────────────────────────────────────────
    #  Delay
    # ──────────────────────────────────────────────
    async def _random_delay(self):
        delay = random.uniform(self.min_delay, self.max_delay)
        logger.debug("Waiting %.1fs...", delay)
        await asyncio.sleep(delay)

    # ──────────────────────────────────────────────
    #  Tweet extraction
    # ──────────────────────────────────────────────
    async def _extract_tweets_from_page(self, page: Page, account: str) -> list[TweetData]:
        tweets: list[TweetData] = []
        tweet_elements = await page.query_selector_all('article[data-testid="tweet"]')

        if not tweet_elements:
            tweet_elements = await page.query_selector_all('article[role="article"]')

        logger.info("Found %d tweet elements on page", len(tweet_elements))

        for elem in tweet_elements:
            try:
                td = TweetData(account=account)

                text_el = await elem.query_selector('[data-testid="tweetText"]')
                td.text = (
                    (await text_el.inner_text()).strip()
                    if text_el
                    else (await elem.inner_text()).strip()
                )

                time_el = await elem.query_selector("time")
                if time_el:
                    td.date = await time_el.get_attribute("datetime") or ""

                for link_el in await elem.query_selector_all('a[href*="/status/"]'):
                    href = await link_el.get_attribute("href")
                    if href and "/status/" in href:
                        td.tweet_id = href.split("/status/")[-1].split("?")[0].split("/")[0]
                        break

                for img_el in await elem.query_selector_all('img[src*="pbs.twimg.com/media"]'):
                    src = await img_el.get_attribute("src")
                    if src:
                        td.image_urls.append(src)

                # Skip promoted tweets (ads).
                # Search results include sponsored cards that use the same
                # article[data-testid="tweet"] element as organic tweets.
                # Profile timelines rarely show ads, but search pages do.
                # Promoted cards contain [data-testid="placementTracking"]
                # which is absent in all organic tweets.
                promo = await elem.query_selector('[data-testid="placementTracking"]')
                if promo:
                    logger.debug("Skipping promoted tweet (ad).")
                    continue

                if td.text:
                    tweets.append(td)

            except Exception as e:
                logger.warning("Error parsing tweet element: %s", e)

        return tweets

    async def _scroll_and_collect(
        self,
        page: Page,
        account: str,
        max_tweets: int,
        cutoff_date: date | None = None,
        seen_ids: set[str] | None = None,
    ) -> list[TweetData]:
        """
        Scroll the page and collect tweets up to max_tweets.

        Parameters:
          cutoff_date : Override self.cutoff_date for this call.
                        Chunked crawling passes each chunk's since_date here
                        so scroll stops at the chunk's lower boundary, not the
                        global since_date.  If None, falls back to self.cutoff_date.
          seen_ids    : Shared dedup set passed by reference.  If provided it is
                        modified in-place so cross-chunk duplicates (tweets near
                        chunk boundaries) are filtered automatically.
                        If None a fresh local set is used (single-query mode).

        Termination conditions (first to trigger wins):
          1. max_tweets reached.
          2. Date cutoff hit — search results are in strict reverse-chronological
             order so all subsequent tweets will be even older.
          3. _EMPTY_SCROLL_LIMIT consecutive scrolls yield zero new tweets.
             This signals end-of-results, a frozen DOM, or heavy rate limiting.
          4. _MAX_SCROLL_ATTEMPTS hard cap (safety net; should not be reached
             under normal operation with a sane max_tweets).
          5. XHR 429 flag (self._api_rate_limited) set by the response listener.
             Stopping immediately avoids deepening the rate-limit block.

        Adaptive sleep:
          - Normal scroll  (added > 0): 1.5 – 3.0 s  (standard human cadence)
          - Empty scroll   (added = 0): 3.0 – 5.0 s  (give lazy-loaded content
                                         extra time before declaring end-of-page)

        Date cutoff note:
          The search URL ?q=from:handle&f=live returns results in strict
          reverse-chronological order with NO pinned tweets injected.
          Therefore, the moment we encounter a tweet older than cutoff_date
          we can safely stop -- all subsequent tweets will be even older.
          No pinned-tweet special-casing is needed for the search endpoint.
        """
        effective_cutoff: date | None = (
            cutoff_date if cutoff_date is not None else self.cutoff_date
        )
        local_seen: set[str] = seen_ids if seen_ids is not None else set()

        all_tweets: list[TweetData] = []
        cutoff_hit = False
        no_new_streak = 0   # consecutive scrolls with zero genuinely new tweets

        for attempt in range(_MAX_SCROLL_ATTEMPTS):
            new_tweets = await self._extract_tweets_from_page(page, account)

            added = 0
            for tw in new_tweets:
                uid = tw.tweet_id or str(hash(tw.text))
                if uid in local_seen:
                    continue
                local_seen.add(uid)

                # ── Date cutoff check ──────────────────────────────────
                # Tweet dates from X are UTC ISO-8601 strings.
                # effective_cutoff is also computed in UTC (main.py / chunk
                # generator both use UTC date objects) so the comparison is
                # timezone-consistent.
                if effective_cutoff is not None and tw.date:
                    try:
                        tweet_date = (
                            datetime.fromisoformat(tw.date.replace("Z", "+00:00"))
                            .date()
                        )
                        if tweet_date < effective_cutoff:
                            logger.info(
                                "@%s: tweet %s dated %s is before cutoff %s "
                                "-- stopping scroll.",
                                account,
                                tw.tweet_id or "[no-id]",
                                tweet_date,
                                effective_cutoff,
                            )
                            cutoff_hit = True
                            break  # exit inner for-loop; outer checks cutoff_hit
                    except (ValueError, AttributeError):
                        pass  # unparseable date -- include tweet, keep scrolling

                all_tweets.append(tw)
                added += 1

            logger.info(
                "Scroll %d/%d: +%d new, %d total (empty_streak=%d)",
                attempt + 1, _MAX_SCROLL_ATTEMPTS, added, len(all_tweets), no_new_streak,
            )

            # ── Termination checks (order matters) ───────────────────
            if cutoff_hit or len(all_tweets) >= max_tweets:
                break

            if self._api_rate_limited:
                logger.warning(
                    "@%s: API 429 detected mid-scroll -- stopping to avoid "
                    "deepening the rate-limit block.",
                    account,
                )
                break

            if added == 0:
                no_new_streak += 1
                if no_new_streak >= _EMPTY_SCROLL_LIMIT:
                    logger.info(
                        "@%s: %d consecutive empty scrolls -- "
                        "end of results or page is frozen. Stopping.",
                        account, no_new_streak,
                    )
                    break
            else:
                no_new_streak = 0  # reset streak on any genuine new tweet

            # ── Scroll down ───────────────────────────────────────────
            await page.evaluate("window.scrollBy(0, window.innerHeight * 2)")
            # Adaptive sleep: longer pause when empty lets lazy-loaded
            # content render before we declare the page exhausted.
            if added == 0:
                await asyncio.sleep(random.uniform(3.0, 5.0))
            else:
                await asyncio.sleep(random.uniform(1.5, 3.0))

        return all_tweets[:max_tweets]

    # ──────────────────────────────────────────────
    #  Date chunking helpers
    # ──────────────────────────────────────────────
    @staticmethod
    def _generate_date_chunks(
        since_date: date,
        until_date: date,
        chunk_days: int = 7,
    ) -> list[tuple[date, date]]:
        """
        Split [since_date, until_date] into chunk_days-sized windows.

        Returns [(chunk_since, chunk_until), ...] in DESCENDING order
        (newest chunk first) so the crawl always collects the most recent
        tweets first — consistent with a human browsing session.

        Both endpoints are inclusive on both sides.
        The URL builder adds +1 day to chunk_until to satisfy X's exclusive
        until: operator.

        Example (since=2026-01-01, until=2026-03-09, chunk_days=7):
          → [(2026-03-03, 2026-03-09),   # 7 days
             (2026-02-24, 2026-03-02),   # 7 days
             ...
             (2026-01-01, 2026-01-07)]   # last chunk (may be shorter)
        """
        if since_date > until_date or chunk_days <= 0:
            return []
        chunks: list[tuple[date, date]] = []
        chunk_end = until_date
        while chunk_end >= since_date:
            chunk_start = max(since_date, chunk_end - timedelta(days=chunk_days - 1))
            chunks.append((chunk_start, chunk_end))
            chunk_end = chunk_start - timedelta(days=1)
        return chunks  # already in descending (newest-first) order

    async def crawl_account_chunked(
        self,
        x_handle: str,
        max_tweets: int = 3000,
        chunk_days: int = 7,
    ) -> list[TweetData]:
        """
        Crawl one account across multiple date-range chunks on a SINGLE page.

        Why single-page reuse matters for bot detection:
          Opening and closing tabs rapidly is a clear bot signal.  Keeping one
          tab alive and navigating between search URLs mimics a human who
          searches, scrolls back through history, then refines the query.
          Cookies and localStorage accumulate naturally within the session.

        Chunk strategy:
          self.since_date → self.until_date is split into chunk_days-day windows
          processed newest-first.  Each chunk issues its own search URL with
          explicit since:/until: operators so the X server does date filtering
          before returning results — the scroll loop only needs to handle the
          smaller per-chunk tweet volume.

        Inter-chunk delays (5-12 s, randomised):
          Simulate reading time between search refinements.  If a 429 is
          detected mid-scroll, an extra 30-60 s cooldown is applied before
          the next chunk to give the rate-limit window time to expire.

        Cross-chunk deduplication:
          A single global seen_ids set is shared across all chunks.  Tweets
          near chunk boundaries (timezone edge cases) are deduplicated
          automatically.

        Falls back to crawl_account() (single query) if since/until not set.
        """
        if not (self.since_date and self.until_date):
            logger.info(
                "@%s: no date range set — falling back to single-query crawl.",
                x_handle,
            )
            return await self.crawl_account(x_handle, max_tweets)

        chunks = self._generate_date_chunks(self.since_date, self.until_date, chunk_days)
        n_chunks = len(chunks)
        logger.info(
            "@%s: chunked crawl — %d chunk(s) × %d day(s) each  (%s → %s)",
            x_handle, n_chunks, chunk_days, self.since_date, self.until_date,
        )

        all_tweets: list[TweetData] = []
        global_seen: set[str] = set()   # shared across all chunks

        page = await self._new_page()
        try:
            for i, (chunk_since, chunk_until) in enumerate(chunks):
                remaining = max_tweets - len(all_tweets)
                if remaining <= 0:
                    logger.info(
                        "@%s: max_tweets (%d) reached — stopping before chunk %d/%d.",
                        x_handle, max_tweets, i + 1, n_chunks,
                    )
                    break

                # ── Inter-chunk delay (skip before the very first chunk) ──
                if i > 0:
                    # Extra cooldown when a 429 was detected in the previous chunk.
                    if self._api_rate_limited:
                        extra = random.uniform(30.0, 60.0)
                        logger.warning(
                            "@%s: rate limit flagged — %.1fs extra cooldown "
                            "before chunk %d/%d.",
                            x_handle, extra, i + 1, n_chunks,
                        )
                        self._api_rate_limited = False
                        await asyncio.sleep(extra)
                    delay = random.uniform(5.0, 12.0)
                    logger.info(
                        "@%s: inter-chunk pause %.1fs  (chunk %d/%d)",
                        x_handle, delay, i + 1, n_chunks,
                    )
                    await asyncio.sleep(delay)

                # ── Build chunk URL (independent of instance since/until) ──
                until_exclusive = chunk_until + timedelta(days=1)
                q = (
                    f"from:{x_handle} "
                    f"since:{chunk_since.isoformat()} "
                    f"until:{until_exclusive.isoformat()}"
                )
                url = f"https://x.com/search?q={quote(q)}&f=live&src=typed_query"
                logger.info(
                    "@%s chunk %d/%d [%s → %s]  need %d more  → %s",
                    x_handle, i + 1, n_chunks,
                    chunk_since, chunk_until, remaining, url,
                )

                # ── Navigate ──────────────────────────────────────────────
                ok = await self._navigate_with_backoff(page, url)
                if not ok:
                    logger.warning(
                        "@%s: navigation failed for chunk [%s → %s] — skipping.",
                        x_handle, chunk_since, chunk_until,
                    )
                    continue

                # ── Dismiss popups (appear after each navigation) ─────────
                try:
                    btn = await page.query_selector(
                        '[data-testid="xMigrationBottomBar"] button'
                    )
                    if btn:
                        await btn.click()
                        await asyncio.sleep(1)
                except Exception:
                    pass
                try:
                    await page.keyboard.press("Escape")
                    await asyncio.sleep(0.5)
                except Exception:
                    pass

                # ── Wait for first tweet card ─────────────────────────────
                try:
                    await page.wait_for_selector(
                        'article[data-testid="tweet"]', timeout=12_000
                    )
                except PwTimeout:
                    body = (await page.inner_text("body")).lower()
                    current = page.url.lower()
                    if "/login" in current or "/i/flow" in current:
                        logger.error(
                            "@%s: login redirect in chunk [%s → %s] — "
                            "session expired. Run: python main.py --login",
                            x_handle, chunk_since, chunk_until,
                        )
                        break  # Can't recover without re-auth; abort all chunks.
                    elif "no results" in body or "찾을 수 없습니다" in body:
                        logger.info(
                            "@%s: chunk [%s → %s] — no results, skipping.",
                            x_handle, chunk_since, chunk_until,
                        )
                    else:
                        logger.warning(
                            "@%s: chunk [%s → %s] — no tweet elements after 12 s. "
                            "Possibly throttled. URL: %s",
                            x_handle, chunk_since, chunk_until, url,
                        )
                    continue

                # ── Scroll & collect (chunk cutoff + shared dedup set) ────
                chunk_tweets = await self._scroll_and_collect(
                    page, x_handle, remaining,
                    cutoff_date=chunk_since,    # stop scrolling past chunk boundary
                    seen_ids=global_seen,       # cross-chunk dedup (modified in-place)
                )
                all_tweets.extend(chunk_tweets)
                logger.info(
                    "@%s: chunk [%s → %s] done — +%d tweets, %d total.",
                    x_handle, chunk_since, chunk_until,
                    len(chunk_tweets), len(all_tweets),
                )

        finally:
            await page.close()

        logger.info(
            "@%s: chunked crawl complete — %d tweet(s) across %d chunk(s).",
            x_handle, len(all_tweets), n_chunks,
        )
        return all_tweets[:max_tweets]

    # ──────────────────────────────────────────────
    #  URL builder
    # ──────────────────────────────────────────────
    def _build_search_url(self, x_handle: str) -> str:
        """
        Build the X search URL for a given handle with optional date operators.

        Operators:
          from:handle   — only tweets by this user (not RT-mentions of them)
          since:DATE    — on or after DATE 00:00 UTC (inclusive)
          until:DATE+1  — X's until: is *exclusive*, so we add +1 day to make
                          the user-supplied --until date inclusive.
          f=live        — chronological "Latest" tab (not algorithmic "For You")
          src=typed_query — mimics a human-typed search; reduces bot signals

        Using urllib.parse.quote() ensures correct percent-encoding for all
        operator characters (colons, spaces) regardless of input.
        """
        q_parts = [f"from:{x_handle}"]
        if self.since_date:
            q_parts.append(f"since:{self.since_date.isoformat()}")
        if self.until_date:
            # X's until: is exclusive: until:2026-03-10 collects up to 03-09.
            # Add 1 day so the user's --until date is included in results.
            until_exclusive = self.until_date + timedelta(days=1)
            q_parts.append(f"until:{until_exclusive.isoformat()}")
        q = " ".join(q_parts)
        return f"https://x.com/search?q={quote(q)}&f=live&src=typed_query"

    # ──────────────────────────────────────────────
    #  Public API: single account
    # ──────────────────────────────────────────────
    async def crawl_account(self, x_handle: str, max_tweets: int = 20) -> list[TweetData]:
        # _build_search_url() constructs the search URL with from:/since:/until:
        # operators so the server does date filtering before returning results.
        # self.cutoff_date (= since_date) provides a secondary early-termination
        # guard during scroll in case the URL filter misses edge cases.
        url = self._build_search_url(x_handle)
        logger.info("Crawling (search/live): %s  (max=%d)", url, max_tweets)

        page = await self._new_page()
        tweets: list[TweetData] = []

        try:
            # Navigate with backoff — handles 429s, DOM blocks, login redirects.
            ok = await self._navigate_with_backoff(page, url)
            if not ok:
                logger.error(
                    "Navigation failed for @%s after retries — skipping.", x_handle
                )
                return tweets

            # Dismiss login popups (may still appear after successful navigation)
            try:
                btn = await page.query_selector('[data-testid="xMigrationBottomBar"] button')
                if btn:
                    await btn.click()
                    await asyncio.sleep(1)
            except Exception:
                pass
            try:
                await page.keyboard.press("Escape")
                await asyncio.sleep(0.5)
            except Exception:
                pass

            # Wait for at least one tweet card to render before scrolling.
            #
            # Search pages are slower than profile pages: X executes a
            # server-side query before returning the first batch of results.
            # Profile and search pages use the SAME React tweet card component
            # (article[data-testid="tweet"]), so the selector is unchanged.
            # 12 seconds is generous; typical load is 2-4 s on a good session.
            try:
                await page.wait_for_selector(
                    'article[data-testid="tweet"]',
                    timeout=12_000,
                )
            except PwTimeout:
                # No tweet card appeared -- determine why from page content.
                body = (await page.inner_text("body")).lower()
                current = page.url.lower()

                if "/login" in current or "/i/flow" in current:
                    logger.error(
                        "@%s: Redirected to login page (%s). "
                        "Session is expired. Run: python main.py --login",
                        x_handle, page.url,
                    )
                elif "no results" in body or "찾을 수 없습니다" in body:
                    logger.warning(
                        "@%s: Search returned no results. "
                        "Account may have no recent tweets or the handle is wrong.",
                        x_handle,
                    )
                else:
                    logger.warning(
                        "@%s: No tweet elements after 12 s. "
                        "Page may be loading slowly or the query is being throttled. "
                        "Try --no-headless to inspect. URL: %s",
                        x_handle, page.url,
                    )
                return tweets

            tweets = await self._scroll_and_collect(page, x_handle, max_tweets)

            if not tweets:
                logger.warning(
                    "0 tweets for @%s — possible soft block or empty search. URL: %s",
                    x_handle, page.url,
                )
            else:
                logger.info("Crawled @%s: %d tweets", x_handle, len(tweets))

        except PwTimeout:
            logger.error("Final timeout for @%s", x_handle)
        except Exception as e:
            logger.error("Crawl error (@%s): %s", x_handle, e)
        finally:
            await page.close()

        return tweets

    # ──────────────────────────────────────────────
    #  Public API: manual login + session save
    # ──────────────────────────────────────────────
    async def login_and_save_session(self) -> None:
        """
        Open a non-headless browser on the X login page, wait for the
        user to authenticate manually, then persist the session to
        SESSION_FILE.  No crawling is performed.

        Design notes:
          * headless is forced False -- the user must see the browser.
          * asyncio.to_thread(input, ...) lets the event loop remain
            alive while blocking on stdin, so Playwright can continue
            processing background XHR / cookie responses during login.
          * After Enter, we navigate to /home and wait 3 seconds so X
            can finish setting all post-login auth cookies.  X only
            completes certain cookie writes after a successful home
            timeline load; saving before this step produces an
            incomplete session that still shows "Top" (unordered) tweets.
          * Session is saved by _close_browser() -> _save_session().
        """
        self.headless = False  # enforce non-headless regardless of __init__
        await self._launch_browser()
        page = await self._new_page()

        try:
            logger.info("Opening X login page...")
            await page.goto(
                "https://x.com/i/flow/login", wait_until="domcontentloaded"
            )

            # Block on stdin without freezing the event loop.
            # asyncio.to_thread() runs input() in a thread-pool thread.
            await asyncio.to_thread(
                input,
                "\n  Complete login in the browser, then press Enter here: ",
            )

            # Navigate to home so X can finish writing all auth cookies.
            logger.info("Navigating to home timeline to settle session cookies...")
            try:
                await page.goto("https://x.com/home", wait_until="domcontentloaded")
                await asyncio.sleep(3)
            except PwTimeout:
                logger.warning("Timeout navigating home -- saving session anyway.")

            # Sanity check: still on a login URL means login was not completed.
            current = page.url.lower()
            if "login" in current or "/i/flow" in current:
                logger.warning(
                    "Still on login page (%s). "
                    "Session may be incomplete -- run --login again.",
                    page.url,
                )
            else:
                logger.info("Login confirmed. URL: %s", page.url)

        except Exception as e:
            logger.error("Login flow error: %s", e)
        finally:
            await page.close()
            await self._close_browser()  # calls _save_session() internally

    # ──────────────────────────────────────────────
    #  Public API: multiple accounts
    # ──────────────────────────────────────────────
    async def crawl_multiple(
        self,
        handles: list[str],
        max_tweets_each: int = 20,
        chunk_days: int = 7,
    ) -> dict[str, list[TweetData]]:
        """
        Crawl multiple accounts sequentially.
        All accounts share one browser context (cookies persist).
        Session is saved automatically at the end.

        chunk_days:
          When self.since_date and self.until_date are set and the date span
          is >= chunk_days, each account is crawled with crawl_account_chunked()
          (one page reused across chunk navigations).
          Set chunk_days=0 to disable chunking and always use a single query.
        """
        await self._launch_browser()
        results: dict[str, list[TweetData]] = {}

        # Chunked mode: date range is set AND span covers at least one full chunk.
        use_chunks = (
            chunk_days > 0
            and self.since_date is not None
            and self.until_date is not None
            and (self.until_date - self.since_date).days >= chunk_days
        )
        if use_chunks:
            logger.info(
                "Chunked crawl mode active — %d-day windows  (%s → %s)",
                chunk_days, self.since_date, self.until_date,
            )

        try:
            for handle in handles:
                await self._random_delay()
                if use_chunks:
                    results[handle] = await self.crawl_account_chunked(
                        handle, max_tweets_each, chunk_days
                    )
                else:
                    results[handle] = await self.crawl_account(handle, max_tweets_each)
        finally:
            await self._close_browser()

        return results


# ──────────────────────────────────────────────
#  Sync wrapper (kept for compatibility)
# ──────────────────────────────────────────────
def crawl_accounts_sync(
    handles: list[str],
    max_tweets_each: int = 20,
    headless: bool = True,
    min_delay: float = 3.0,
    max_delay: float = 7.0,
) -> dict[str, list[TweetData]]:
    crawler = PlaywrightCrawler(
        headless=headless, min_delay=min_delay, max_delay=max_delay
    )
    return asyncio.run(crawler.crawl_multiple(handles, max_tweets_each))
