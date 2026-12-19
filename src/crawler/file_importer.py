"""Offline tweet importer for JSONL, JSON, and CSV archive files.

Supports:
  - TCG_Trade_Web / community-x-import JSONL & CSV archives
  - Official X API v2 JSON exports (data + includes.users / includes.media)
  - tcg_meta_crawler CSV files (results_*.csv)
"""

from __future__ import annotations

import csv
import json
import logging
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

from src.crawler.playwright_crawler import TweetData

logger = logging.getLogger(__name__)

_TEXT_FIELDS = ("text", "tweet_text", "rawText", "full_text")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RESERVED_X_PATHS = frozenset({
    "i", "intent", "search", "hashtag", "home", "explore",
    "notifications", "messages", "settings", "compose", "share", "tos", "privacy",
})
_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,30}$")


def _extract_handle_from_url(raw_url: Any, expected_tweet_id: str = "") -> str:
    text = str(raw_url or "").strip()
    if not text:
        return ""
    try:
        parsed = urlparse(text)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if host not in ("x.com", "www.x.com", "twitter.com", "www.twitter.com"):
        return ""
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 3 and parts[1].lower() == "status":
        status_id = parts[2].strip()
        if not status_id.isdigit():
            return ""
        if expected_tweet_id and status_id != expected_tweet_id:
            return ""
        candidate = parts[0].strip().lstrip("@")
        if candidate.lower() not in _RESERVED_X_PATHS and _HANDLE_RE.match(candidate):
            return candidate
    return ""


def _parse_utc_datetime(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if _DATE_ONLY_RE.match(text):
        try:
            d = date.fromisoformat(text)
            return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes", "y")
    return False


def _extract_media_urls(
    raw: dict[str, Any], media_map: dict[str, str] | None = None
) -> list[str]:
    urls: list[str] = []
    media = raw.get("media") or raw.get("image_urls")
    if isinstance(media, str) and media.strip():
        s = media.strip()
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    media = parsed
            except json.JSONDecodeError:
                media = [p.strip() for p in s.split(",") if p.strip()]
        else:
            media = [p.strip() for p in s.split(",") if p.strip()]
    if isinstance(media, list):
        for item in media:
            if isinstance(item, str) and item.strip():
                urls.append(item.strip())
            elif isinstance(item, dict):
                u = item.get("url") or item.get("mediaUrl") or item.get("preview_image_url")
                if isinstance(u, str) and u.strip():
                    urls.append(u.strip())
    if media_map:
        attachments = raw.get("attachments")
        if isinstance(attachments, dict):
            for mk in attachments.get("media_keys") or []:
                u = media_map.get(str(mk))
                if u and u not in urls:
                    urls.append(u)
    return urls


def _is_retweet_record(raw: dict[str, Any], text: str) -> bool:
    if _is_truthy(raw.get("isRetweet") or raw.get("is_retweet")):
        return True
    if text.startswith("RT @"):
        return True
    refs = raw.get("referenced_tweets")
    if isinstance(refs, list):
        for ref in refs:
            if isinstance(ref, dict) and str(ref.get("type") or "").lower() == "retweeted":
                return True
    return False


def _normalize_record(
    raw: dict[str, Any],
    *,
    user_map: dict[str, str] | None = None,
    media_map: dict[str, str] | None = None,
) -> tuple[TweetData, bool, bool] | None:
    """Convert a raw dict into (TweetData, is_retweet, has_explicit_account)."""
    text = ""
    for field in _TEXT_FIELDS:
        val = raw.get(field)
        if val is not None and str(val).strip():
            text = str(val).strip()
            break
    if not text:
        return None

    tweet_id = str(
        raw.get("id")
        or raw.get("tweet_id")
        or raw.get("tweetId")
        or ""
    ).strip()

    raw_account = (
        raw.get("authorHandle")
        or raw.get("x_handle")
        or raw.get("profileHandle")
        or raw.get("account")
        or raw.get("username")
    )
    if not raw_account and user_map and raw.get("author_id") is not None:
        raw_account = user_map.get(str(raw["author_id"]))
    if not raw_account:
        for url_field in ("url", "sourceUrl"):
            extracted = _extract_handle_from_url(
                raw.get(url_field), expected_tweet_id=tweet_id
            )
            if extracted:
                raw_account = extracted
                break

    account = str(raw_account or "").strip().lstrip("@")
    has_explicit_account = bool(account)

    created = str(
        raw.get("createdAt")
        or raw.get("created_at")
        or raw.get("tweet_date")
        or raw.get("date")
        or raw.get("publishedAt")
        or ""
    ).strip()

    is_rt = _is_retweet_record(raw, text)
    image_urls = _extract_media_urls(raw, media_map=media_map)

    return (
        TweetData(
            tweet_id=tweet_id,
            account=account,
            text=text,
            date=created,
            image_urls=image_urls,
        ),
        is_rt,
        has_explicit_account,
    )


def _iter_raw_records(
    path: Path,
) -> Iterator[tuple[dict[str, Any], dict[str, str], dict[str, str]]]:
    """Stream raw records along with optional X API v2 user/media lookup maps."""
    suffix = path.suffix.lower()
    if suffix in (".jsonl", ".ndjson"):
        with path.open("r", encoding="utf-8-sig") as fh:
            for line_no, line in enumerate(fh, start=1):
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Invalid JSONL at {path.name}:{line_no}: {exc}"
                    ) from exc
                if not isinstance(obj, dict):
                    raise ValueError(
                        f"Expected JSON object at {path.name}:{line_no}, got {type(obj).__name__}."
                    )
                yield obj, {}, {}
        return

    if suffix == ".json":
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {path.name}: {exc}") from exc

        user_map: dict[str, str] = {}
        media_map: dict[str, str] = {}
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            includes = payload.get("includes")
            if isinstance(includes, dict):
                for u in includes.get("users") or []:
                    if isinstance(u, dict) and u.get("id") and u.get("username"):
                        user_map[str(u["id"])] = str(u["username"]).strip().lstrip("@")
                for m in includes.get("media") or []:
                    if isinstance(m, dict) and m.get("media_key"):
                        u = m.get("url") or m.get("preview_image_url")
                        if u:
                            media_map[str(m["media_key"])] = str(u)
            items = None
            for key in ("tweets", "data", "items", "records"):
                val = payload.get(key)
                if isinstance(val, list):
                    items = val
                    break
            if items is None:
                raise ValueError(
                    f"Unsupported JSON object structure in {path.name}: "
                    "expected a list or an object containing 'tweets'/'data'."
                )
        else:
            raise ValueError(f"Unsupported JSON root type in {path.name}.")

        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                raise ValueError(
                    f"Expected JSON object at {path.name}[{idx}], got {type(item).__name__}."
                )
            yield item, user_map, media_map
        return

    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            fieldnames = set(reader.fieldnames or [])
            if not (fieldnames & set(_TEXT_FIELDS)):
                raise ValueError(
                    f"CSV {path.name} is missing a tweet text column "
                    f"(expected one of {', '.join(_TEXT_FIELDS)})."
                )
            for row in reader:
                yield dict(row), {}, {}
        return

    raise ValueError(
        f"Unsupported input format for {path.name}: expected .jsonl, .json, or .csv."
    )


def load_tweets_from_files(
    file_paths: list[Path | str],
    *,
    handle_filter: str | None = None,
    default_handle: str = "unknown",
    since_date: date | None = None,
    until_date: date | None = None,
    include_retweets: bool = False,
) -> dict[str, list[TweetData]]:
    """Load, merge, deduplicate, and filter tweets from one or more local files."""
    if not file_paths:
        raise ValueError("At least one input file path is required.")

    norm_filter = handle_filter.strip().lstrip("@").lower() if handle_filter else None
    seen_keys: set[str] = set()
    grouped: dict[str, list[tuple[datetime | None, TweetData]]] = {}
    canonical_handles: dict[str, str] = {}

    total_read = 0
    skipped_rt = 0
    skipped_dup = 0
    skipped_filter = 0

    for raw_path in file_paths:
        path = Path(raw_path)
        if not path.exists() or not path.is_file():
            raise FileNotFoundError(f"Input archive file not found: {path}")

        for row, user_map, media_map in _iter_raw_records(path):
            total_read += 1
            normalized = _normalize_record(
                row, user_map=user_map, media_map=media_map
            )
            if normalized is None:
                continue
            tw, is_rt, has_explicit_account = normalized

            if is_rt and not include_retweets:
                skipped_rt += 1
                continue

            if not has_explicit_account:
                # Never fabricate a matching handle when --handle filtering is active.
                if norm_filter:
                    skipped_filter += 1
                    continue
                tw.account = default_handle

            acct_lower = tw.account.lower()
            if norm_filter and acct_lower != norm_filter:
                skipped_filter += 1
                continue

            tw_dt = _parse_utc_datetime(tw.date)
            if since_date is not None or until_date is not None:
                if tw_dt is None:
                    skipped_filter += 1
                    continue
                tw_date = tw_dt.date()
                if since_date is not None and tw_date < since_date:
                    skipped_filter += 1
                    continue
                if until_date is not None and tw_date > until_date:
                    skipped_filter += 1
                    continue

            dedup_key = (
                f"id:{tw.tweet_id}"
                if tw.tweet_id
                else f"fallback:{acct_lower}:{tw.date}:{tw.text}"
            )
            if dedup_key in seen_keys:
                skipped_dup += 1
                continue
            seen_keys.add(dedup_key)

            canon = canonical_handles.setdefault(acct_lower, tw.account)
            tw.account = canon
            grouped.setdefault(canon, []).append((tw_dt, tw))

    result: dict[str, list[TweetData]] = {}
    epoch_min = datetime(1970, 1, 1, tzinfo=timezone.utc)
    for canon, items in grouped.items():
        items.sort(key=lambda pair: pair[0] or epoch_min, reverse=True)
        result[canon] = [tw for _, tw in items]

    kept = sum(len(v) for v in result.values())
    logger.info(
        "Imported %d unique tweet(s) from %d file(s) "
        "(read=%d, dup=%d, rt_skipped=%d, filtered=%d).",
        kept,
        len(file_paths),
        total_read,
        skipped_dup,
        skipped_rt,
        skipped_filter,
    )
    return result
