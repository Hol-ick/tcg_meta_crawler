"""Official X API v2 (Bearer Token) tweet collector.

Uses the documented X API v2 endpoints:
  - GET https://api.x.com/2/users/by/username/{username}
  - GET https://api.x.com/2/users/{id}/tweets

Credentials are read exclusively from environment variables
(`X_BEARER_TOKEN`, fallback `TWITTER_BEARER_TOKEN`) and are never logged.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from typing import Any, Callable

from src.crawler.playwright_crawler import TweetData

logger = logging.getLogger(__name__)

X_API_BASE = "https://api.x.com/2"
_DEFAULT_TIMEOUT = 20
_MAX_EMPTY_PAGES = 3
_BEARER_RE = re.compile(r"Bearer\s+\S+", re.IGNORECASE)


def resolve_bearer_token(explicit_token: str | None = None) -> str:
    """Return Bearer token from argument or environment; raise if missing."""
    token = (
        explicit_token
        or os.environ.get("X_BEARER_TOKEN")
        or os.environ.get("TWITTER_BEARER_TOKEN")
        or ""
    ).strip()
    if not token:
        raise RuntimeError(
            "X API Bearer Token is not configured. "
            "Set the X_BEARER_TOKEN (or TWITTER_BEARER_TOKEN) environment variable."
        )
    return token


class XApiCrawler:
    """Collect public user timeline tweets via official X API v2."""

    def __init__(
        self,
        bearer_token: str | None = None,
        *,
        since_date: date | None = None,
        until_date: date | None = None,
        timeout: int = _DEFAULT_TIMEOUT,
        http_get: Callable[[str, dict[str, str], int], tuple[int, str]] | None = None,
    ):
        self._token = resolve_bearer_token(bearer_token)
        self.since_date = since_date
        self.until_date = until_date
        self.timeout = timeout
        self._http_get = http_get or self._default_http_get

    def _redact(self, text: str) -> str:
        redacted = text.replace(self._token, "[REDACTED]") if self._token else text
        return _BEARER_RE.sub("Bearer [REDACTED]", redacted)

    @staticmethod
    def _default_http_get(
        url: str, headers: dict[str, str], timeout: int
    ) -> tuple[int, str]:
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            return exc.code, body
        except urllib.error.URLError as exc:
            raise RuntimeError(f"X API network error: {exc.reason}") from exc

    def _safe_error_detail(self, body: str) -> str:
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                detail = parsed.get("detail") or parsed.get("title")
                if detail:
                    return self._redact(str(detail))[:200]
        except Exception:
            pass
        return self._redact((body or "no response body").strip())[:200]

    def _get_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        url = f"{X_API_BASE}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            "User-Agent": "MarinefordCollector/1.0",
        }
        status, body = self._http_get(url, headers, self.timeout)

        if status == 401:
            raise RuntimeError("X API authentication failed (HTTP 401): check X_BEARER_TOKEN.")
        if status == 403:
            raise RuntimeError("X API access forbidden (HTTP 403): check app tier/permissions.")
        if status == 429:
            raise RuntimeError("X API rate limit exceeded (HTTP 429): retry after window reset.")
        if status >= 400:
            detail = self._safe_error_detail(body)
            raise RuntimeError(f"X API request failed (HTTP {status}): {detail}")

        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"X API returned invalid JSON (HTTP {status}).") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("X API returned unexpected payload structure.")
        return payload

    def _lookup_user_id(self, handle: str) -> str:
        clean = handle.strip().lstrip("@")
        if not clean:
            raise ValueError("X handle must not be empty.")
        payload = self._get_json(f"/users/by/username/{urllib.parse.quote(clean)}")
        data = payload.get("data")
        if not isinstance(data, dict) or not data.get("id"):
            errors = payload.get("errors")
            raw_msg = (
                errors[0].get("detail") or errors[0].get("title")
                if isinstance(errors, list) and errors and isinstance(errors[0], dict)
                else "user not found"
            )
            raise RuntimeError(
                f"X API user lookup failed for @{clean}: {self._redact(str(raw_msg))[:200]}"
            )
        return str(data["id"])

    def crawl_account(self, handle: str, max_tweets: int = 20) -> list[TweetData]:
        clean = handle.strip().lstrip("@")
        user_id = self._lookup_user_id(clean)
        collected: list[TweetData] = []
        seen_ids: set[str] = set()
        seen_tokens: set[str] = set()
        next_token: str | None = None
        target_max = max(1, int(max_tweets))
        max_pages = max(10, (target_max // 5) + 5)
        empty_pages = 0

        for _ in range(max_pages):
            remaining = target_max - len(collected)
            if remaining <= 0:
                break

            batch_size = min(100, max(5, remaining))
            params: dict[str, str] = {
                "max_results": str(batch_size),
                "tweet.fields": "created_at,text,attachments",
                "expansions": "attachments.media_keys",
                "media.fields": "url,preview_image_url",
                "exclude": "retweets,replies",
            }
            if self.since_date is not None:
                params["start_time"] = f"{self.since_date.isoformat()}T00:00:00Z"
            if self.until_date is not None:
                # X API end_time is exclusive; +1 day makes --until inclusive.
                end_excl = self.until_date + timedelta(days=1)
                params["end_time"] = f"{end_excl.isoformat()}T00:00:00Z"
            if next_token:
                params["pagination_token"] = next_token

            payload = self._get_json(f"/users/{user_id}/tweets", params)
            errors = payload.get("errors")
            items = payload.get("data") or []

            if errors and not items:
                raw_msg = (
                    errors[0].get("detail") or errors[0].get("title")
                    if isinstance(errors, list) and errors and isinstance(errors[0], dict)
                    else str(errors)
                )
                raise RuntimeError(
                    f"X API returned error(s) for @{clean}: {self._redact(str(raw_msg))[:200]}"
                )
            if errors and items:
                logger.warning(
                    "X API partial error(s) for @%s: %d error item(s).",
                    clean,
                    len(errors) if isinstance(errors, list) else 1,
                )

            media_map: dict[str, str] = {}
            includes = payload.get("includes")
            if isinstance(includes, dict):
                for m in includes.get("media", []) or []:
                    if isinstance(m, dict) and m.get("media_key"):
                        u = m.get("url") or m.get("preview_image_url")
                        if u:
                            media_map[str(m["media_key"])] = str(u)

            added_this_page = 0
            for item in items:
                if len(collected) >= target_max:
                    break
                if not isinstance(item, dict):
                    continue
                tid = str(item.get("id") or "").strip()
                text = str(item.get("text") or "").strip()
                if not text:
                    continue
                if tid and tid in seen_ids:
                    continue
                if tid:
                    seen_ids.add(tid)

                img_urls: list[str] = []
                attachments = item.get("attachments")
                if isinstance(attachments, dict):
                    for mk in attachments.get("media_keys", []) or []:
                        if mk in media_map:
                            img_urls.append(media_map[mk])
                collected.append(
                    TweetData(
                        tweet_id=tid,
                        account=clean,
                        text=text,
                        date=str(item.get("created_at") or "").strip(),
                        image_urls=img_urls,
                    )
                )
                added_this_page += 1

            meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
            candidate_next = meta.get("next_token")
            if not candidate_next or candidate_next in seen_tokens:
                break
            seen_tokens.add(candidate_next)
            next_token = candidate_next

            if added_this_page == 0:
                empty_pages += 1
                if empty_pages >= _MAX_EMPTY_PAGES:
                    break
            else:
                empty_pages = 0

        logger.info("X API v2 crawled @%s: %d tweet(s).", clean, len(collected))
        return collected

    def crawl_multiple(
        self, handles: list[str], max_tweets_each: int = 20
    ) -> dict[str, list[TweetData]]:
        results: dict[str, list[TweetData]] = {}
        for handle in handles:
            results[handle] = self.crawl_account(handle, max_tweets=max_tweets_each)
        return results
