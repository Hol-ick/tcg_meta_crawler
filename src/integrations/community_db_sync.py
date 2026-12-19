"""Safe, idempotent sync from processed Marineford/CardGombang rating CSVs to Supabase `platform.community_decks`.

Hardened against live-DB operational hazards:
- Independent real-name masking + variant handling (`@이름`, `이름(본명)`, `김 철 수`, `【김 철 수】`)
  and an independent post-masking zero-leak audit gate.
- HMAC-SHA256 `player_identity_key` (24-char hex, `cardgombang:player:<normalized>`) matching TCG_Trade_Web.
- Strict invariant enforcement: mini / no-winner / contradictory rows NEVER get `publication_enabled=True`
  or non-null `placement`.
- Post-atomic chunking: rows sharing a `postId` are never split across HTTP batch boundaries.
- Strict `fetch_all` pagination completeness (requires exact `Content-Range` total and unique IDs).
- Unique per-run UUID stamp, exclusive file creation (`x` mode) to prevent overwriting backups/rollback SQL,
  rejection of reused `import_batch` tokens, both planned & actually-applied rollback SQL, and full
  planned-vs-inserted-vs-readback ID set & field verification.
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Canonical 13-game catalog mapping (matches `platform.games` + expanded TCG catalog)
GAME_CATALOG_MAP: dict[str, str] = {
    "유희왕": "유희왕",
    "유희왕_게이트볼": "유희왕",
    "유희왕_러시듀얼": "유희왕 러시 듀얼",
    "니벨아레나": "니벨아레나",
    "원피스카드게임": "원피스 카드게임",
    "디지몬카드게임": "디지몬 카드게임",
    "뱅가드": "뱅가드",
    "홀로라이브OCG": "홀로라이브 OCG",
    "섀도우버스이볼브": "섀도우버스 이볼브",
    "리프트바운드": "리프트바운드",
    "건담카드게임": "건담 카드게임",
    "울트라맨카드게임": "울트라맨 카드게임",
    "그랜드아카이브": "그랜드 아카이브",
    "포켓몬카드게임": "포켓몬 카드게임",
}

# Additional TCG games to register in `platform.games` when `--ensure-games` is enabled.
# Slugs align with `TCG_Trade_Web` `CommunityHub.tsx` (`COMMUNITY_GAME_ORDER` / `localLogos`).
EXTRA_PLATFORM_GAMES: tuple[dict[str, Any], ...] = (
    {"id": "10000000-0000-4000-8000-000000000006", "slug": "vanguard", "name": "뱅가드", "short_name": "뱅가드", "sort_order": 60, "active": True},
    {"id": "10000000-0000-4000-8000-000000000007", "slug": "hololive", "name": "홀로라이브 OCG", "short_name": "홀로라이브", "sort_order": 70, "active": True},
    {"id": "10000000-0000-4000-8000-000000000008", "slug": "shadowverse", "name": "섀도우버스 이볼브", "short_name": "섀도우버스", "sort_order": 80, "active": True},
    {"id": "10000000-0000-4000-8000-000000000009", "slug": "riftbound", "name": "리프트바운드", "short_name": "리프트바운드", "sort_order": 90, "active": True},
    {"id": "10000000-0000-4000-8000-000000000010", "slug": "gundam", "name": "건담 카드게임", "short_name": "건담", "sort_order": 100, "active": True},
    {"id": "10000000-0000-4000-8000-000000000011", "slug": "ultraman", "name": "울트라맨 카드게임", "short_name": "울트라맨", "sort_order": 110, "active": True},
    {"id": "10000000-0000-4000-8000-000000000012", "slug": "grand-archive", "name": "그랜드 아카이브", "short_name": "그랜드아카이브", "sort_order": 120, "active": True},
    {"id": "10000000-0000-4000-8000-000000000013", "slug": "pokemon", "name": "포켓몬 카드게임", "short_name": "포켓몬", "sort_order": 130, "active": True},
)

NO_WINNER_RATING_PLACEMENT = 8  # Maps to 0.35x multiplier in `community-rating-rules.ts` (wins=0, podiums=0)
_EXPLICIT_MINI_WINNER_RANK_FULL_RE = re.compile(
    r"^(?:\d+\s*부\s*)?(?:우승|1\s*(?:위|등)|1st|winner|champion)$",
    re.IGNORECASE,
)

VALID_EVENT_TIERS = frozenset({"community", "store", "premier", "championship"})
DEFAULT_ESTIMATED_PARTICIPANTS = 8

# Exact 1:1 parity with TCG_Trade_Web `_scripts/community-x-import/sync-community-unattended.mjs`
KOREAN_SURNAMES = frozenset([
    "김", "이", "박", "최", "정", "강", "조", "윤", "장", "임", "한", "오", "서", "신", "권", "황", "안", "송", "전", "홍",
    "유", "고", "문", "양", "손", "배", "백", "허", "남", "심", "노", "하", "곽", "성", "차", "주", "우", "구", "나", "민",
    "지", "엄", "채", "원", "천", "방", "공", "현", "함", "변", "염", "여", "추", "도", "소", "석", "선", "설", "마", "길",
    "연", "위", "표", "명", "기", "반", "왕", "금", "옥", "육", "인", "맹", "제", "탁", "국", "어", "은", "편", "용",
])
KOREAN_COMPOUND_SURNAMES = frozenset(["남궁", "선우", "제갈", "황보", "사공", "독고", "서문"])
NON_REAL_3_NICKNAMES = frozenset([
    "네온이", "단단지", "데니아", "마도체", "말랑이", "비비빅", "빌헬맘", "쌀숭이", "캬루루", "쿠로미", "키르노",
    "방구석", "타피오", "오르페", "섬도희", "천연가", "미호크", "카르가",
])
EXPLICIT_2_REAL_NAMES = frozenset(["허강"])

_MINI_EVENT_INVARIANT_RE = re.compile(
    r"미니\s*대회|미니\s*토너먼트|교류회|프리\s*대전|비기너즈",
    re.IGNORECASE,
)
_TEAM_EVENT_RE = re.compile(r"트리오|팀전|팀원|\d+\s*팀\b|팀당", re.IGNORECASE)
_NOISE_ENTRY_RE = re.compile(r"추첨상|인당\s*\d+\s*팩|슬리브\s*\d+|최대\s*\d+\s*팀|참가비|증정", re.IGNORECASE)
_NOISE_EVENT_NAME_RE = re.compile(r"https?://|보답하겠습니다|축하드립니다", re.IGNORECASE)
_MULTI_PLACEMENT_OR_RAFFLE_RE = re.compile(
    r"준우승|준우승자|공동\s*[2-4]|[2-4]위|[2-4]등|🥈|🥉|추첨\s*이벤트"
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
# Cover spaced Korean 3-4 char names like `김 철 수`, `남궁 민 수`
_SPACED_KOREAN_3_4 = r"[가-힣](?:\s*[가-힣]){2,3}"
_NIM_NAME_RE = re.compile(rf"(?<![가-힣])({_SPACED_KOREAN_3_4})(?=\s*님)")
_BRACKET_NAME_RE = re.compile(rf"(【\s*)({_SPACED_KOREAN_3_4})(\s*】)")
_HANGUL_SEGMENT_RE = re.compile(r"[가-힣](?:\s*[가-힣])*")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_PLACEHOLDER_PLAYER_RE = re.compile(r"^[\W_]+$", re.UNICODE)


def clean_str(v: Any) -> str:
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip()


def unescape_spreadsheet_cell(v: Any) -> str:
    """Undo leading single-quote formula escaping written by rating_processor CSV exports."""
    s = clean_str(v)
    if len(s) >= 2 and s[0] == "'" and s[1] in _FORMULA_PREFIXES:
        return s[1:].strip()
    return s


def sha256_hex(v: str) -> str:
    return hashlib.sha256(str(v).encode("utf-8")).hexdigest()


def uuid_for(ns: str, slug: str) -> str:
    h = sha256_hex(f"marineford:{ns}:{slug}")
    return f"{h[0:8]}-{h[8:12]}-4{h[13:16]}-8{h[17:20]}-{h[20:32]}"


def _mask_korean_token(token: str) -> str:
    compact = re.sub(r"\s+", "", token)
    if compact in EXPLICIT_2_REAL_NAMES:
        return f"{compact[0]}*"
    if re.fullmatch(r"[가-힣]{4}", compact) and compact[:2] in KOREAN_COMPOUND_SURNAMES:
        return f"{compact[:2]}*{compact[3]}"
    if (
        re.fullmatch(r"[가-힣]{3}", compact)
        and compact[0] in KOREAN_SURNAMES
        and compact not in NON_REAL_3_NICKNAMES
    ):
        return f"{compact[0]}*{compact[2]}"
    return token


def mask_korean_real_name(raw_name: str) -> str:
    """Mask Korean real names including spaced (`김 철 수`), prefixed (`@김철수`), or annotated (`김철수(본명)`) forms."""
    n = clean_str(raw_name)
    if not n:
        return n
    # Direct whole-string check (handles already-masked names like `김*민` without touching them)
    compact = re.sub(r"\s+", "", n)
    if "*" not in n:
        direct = _mask_korean_token(compact)
        if direct != compact:
            return direct
    # Mask embedded Korean real-name segments even when wrapped with `@`, `(본명)`, trailing `*`, etc.
    return _HANGUL_SEGMENT_RE.sub(lambda m: _mask_korean_token(m.group(0)), n)


def build_player_identity_key(
    raw_name: str,
    secret: str = "",
    *,
    require_secret: bool = False,
) -> str:
    """Compute 24-char HMAC-SHA256 identity key matching TCG_Trade_Web `buildPlayerIdentityKey`."""
    normalized = re.sub(r"\s+", "", clean_str(raw_name)).lower()
    if not normalized:
        return ""
    hmac_secret = secret or os.environ.get("EVENT_PHONE_HMAC_SECRET") or os.environ.get("KIOSK_SUPABASE_SERVER_KEY") or ""
    if hmac_secret:
        return hmac.new(
            hmac_secret.encode("utf-8"),
            f"cardgombang:player:{normalized}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]
    if require_secret:
        raise ValueError("PLAYER_IDENTITY_HMAC_SECRET_REQUIRED")
    return ""


def mask_names_in_text(text: str, raw_names: list[str]) -> str:
    """Mask all known raw player real names plus any Korean real names before '님' or inside '【...】'."""
    result = str(text or "")
    replacements: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name in raw_names:
        orig = clean_str(name)
        if not orig or orig in seen:
            continue
        seen.add(orig)
        masked = mask_korean_real_name(orig)
        if orig != masked:
            replacements.append((orig, masked))
            compact = re.sub(r"\s+", "", orig)
            if compact != orig:
                replacements.append((compact, masked))
    replacements.sort(key=lambda pair: len(pair[0]), reverse=True)
    for orig, masked in replacements:
        result = result.replace(orig, masked)

    # Mask Korean real names (including spaced `김 철 수`) inside 【...】 brackets and immediately before '님'
    result = _BRACKET_NAME_RE.sub(lambda m: f"{m.group(1)}{_mask_korean_token(m.group(2))}{m.group(3)}", result)
    result = _NIM_NAME_RE.sub(lambda m: _mask_korean_token(m.group(1)), result)
    return result


def _is_suspected_korean_real_name_segment(seg: str) -> bool:
    """Independent detector for unmasked Korean real-name segments (does not call mask_korean_real_name)."""
    compact = re.sub(r"\s+", "", seg)
    if compact in EXPLICIT_2_REAL_NAMES:
        return True
    if len(compact) == 4 and all("\uac00" <= ch <= "\ud7a3" for ch in compact):
        return compact[:2] in KOREAN_COMPOUND_SURNAMES
    if len(compact) == 3 and all("\uac00" <= ch <= "\ud7a3" for ch in compact):
        return compact[0] in KOREAN_SURNAMES and compact not in NON_REAL_3_NICKNAMES
    return False


def audit_zero_real_name_leaks(
    deck_rows: list[dict[str, Any]],
    raw_names_by_slug: dict[str, str],
) -> list[str]:
    """Independent post-masking audit verifying zero unmasked real names in player_name/text/summary."""
    violations: list[str] = []
    for row in deck_rows:
        slug = row["slug"]
        player_name = str(row.get("player_name") or "")
        for m in _HANGUL_SEGMENT_RE.finditer(player_name):
            if _is_suspected_korean_real_name_segment(m.group(0)):
                violations.append(f"{slug}: suspected unmasked Korean real name segment in player_name")
                break

        raw_name = clean_str(raw_names_by_slug.get(slug, ""))
        raw_compact = re.sub(r"\s+", "", raw_name)
        raw_has_suspected = any(
            _is_suspected_korean_real_name_segment(m.group(0))
            for m in _HANGUL_SEGMENT_RE.finditer(raw_name)
        )
        src = row.get("source") or {}
        orig_text = str(src.get("original_text") or "")
        summary = str(src.get("summary") or "")
        event_name_val = str(src.get("event_name") or "")
        deck_name_val = str(row.get("deck_name") or "")
        title_val = str(row.get("title") or "")
        leader_name_val = str(src.get("leader_name") or "")
        if raw_has_suspected:
            for field_label, field_val in (
                ("source.original_text", orig_text),
                ("source.summary", summary),
                ("source.event_name", event_name_val),
                ("deck_name", deck_name_val),
                ("title", title_val),
                ("source.leader_name", leader_name_val),
            ):
                if raw_name and raw_name in field_val:
                    violations.append(f"{slug}: raw real name present in {field_label}")
                if raw_compact and raw_compact in re.sub(r"\s+", "", field_val):
                    violations.append(f"{slug}: compact raw real name present in {field_label}")

        for field_label, field_val in (("original_text", orig_text), ("event_name", event_name_val), ("deck_name", deck_name_val), ("title", title_val)):
            for m in _BRACKET_NAME_RE.finditer(field_val):
                if _is_suspected_korean_real_name_segment(m.group(2)):
                    violations.append(f"{slug}: unmasked bracket name in {field_label}")
                    break
            for m in _NIM_NAME_RE.finditer(field_val):
                if _is_suspected_korean_real_name_segment(m.group(1)):
                    violations.append(f"{slug}: unmasked nim-name in {field_label}")
                    break
    return violations


def _is_valid_iso_timestamp(val: Any) -> bool:
    if not isinstance(val, str) or not val.strip():
        return False
    s = val.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return False
    return dt.tzinfo is not None


def audit_publication_invariants(deck_rows: list[dict[str, Any]]) -> list[str]:
    """Verify strict contract invariants before any live DB write."""
    violations: list[str] = []
    for row in deck_rows:
        slug = row.get("slug")
        src = row.get("source") or {}
        pub = row.get("publication_enabled")
        ev_name = str(src.get("event_name") or "")
        is_mini = src.get("is_mini_tournament") is True or bool(_MINI_EVENT_INVARIANT_RE.search(ev_name))
        if not _is_valid_iso_timestamp(src.get("published_at")):
            violations.append(f"{slug}: source.published_at must be a valid ISO-8601 timestamp with timezone")
        if not _is_valid_iso_timestamp(src.get("archivedAt")):
            violations.append(f"{slug}: source.archivedAt must be a valid ISO-8601 timestamp with timezone")
        if pub is True:
            pl = row.get("placement")
            has_winner_val = src.get("has_winner")
            legacy_mini_win = src.get("legacy_mini_winner") is True
            if not isinstance(has_winner_val, bool):
                violations.append(f"{slug}: published row missing boolean source.has_winner")
            if not isinstance(pl, int) or pl < 1:
                violations.append(f"{slug}: published row has invalid placement {pl!r}")
            if src.get("event_tier") not in VALID_EVENT_TIERS:
                violations.append(f"{slug}: invalid event_tier {src.get('event_tier')!r}")
            if not str(row.get("player_name") or "").strip():
                violations.append(f"{slug}: published row has empty player_name")
            if not _DATE_RE.match(str(row.get("occurred_on") or "")):
                violations.append(f"{slug}: published row has invalid occurred_on")
            if is_mini and src.get("event_tier") != "community":
                violations.append(f"{slug}: mini tournament must use 'community' tier, got {src.get('event_tier')!r}")
            if legacy_mini_win and (not is_mini or has_winner_val is not False or pl != 1):
                violations.append(f"{slug}: invalid legacy_mini_winner combination (is_mini={is_mini}, has_winner={has_winner_val}, placement={pl})")
            if has_winner_val is False and not legacy_mini_win and pl != NO_WINNER_RATING_PLACEMENT:
                violations.append(f"{slug}: non-winner published row must have placement={NO_WINNER_RATING_PLACEMENT}, got {pl!r}")
        else:
            if src.get("has_winner") is False and row.get("placement") is not None:
                violations.append(f"{slug}: unpublished no_winner staged row must have placement=None")
    return violations


def normalize_media_url(raw_url: Any) -> str | None:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    try:
        u = urllib.parse.urlsplit(raw_url.strip())
    except Exception:
        return None
    if u.scheme != "https" or u.hostname != "pbs.twimg.com" or not u.path.startswith("/media/"):
        return None
    if u.username or u.password:
        return None
    qs = urllib.parse.parse_qs(u.query)
    fmt = (qs.get("format") or [None])[0]
    if fmt and not re.search(r"\.[a-z0-9]+$", u.path, re.IGNORECASE):
        return f"https://pbs.twimg.com{u.path}.{fmt.lower()}"
    return f"https://pbs.twimg.com{u.path}"


def format_rank_label(placement: int | None, *, has_winner: bool, is_mini: bool) -> str:
    if not has_winner or placement is None:
        return "미니대회 입상" if is_mini else "입상"
    if placement <= 1:
        return "우승"
    if placement == 2:
        return "준우승"
    if placement in (3, 4):
        return f"{placement}위"
    if placement <= 8:
        return "TOP 8"
    if placement <= 16:
        return "TOP 16"
    return f"{placement}위"


def parse_bool_cell(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in {"true", "1", "yes", "y"}


def parse_int_cell(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip()
    if not s or s.lower() == "nan":
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    if not f.is_integer():
        return None
    return int(f)


def canonical_handle(raw_handle: str, shop_name: str = "") -> str:
    h = clean_str(raw_handle).lstrip("@").lower()
    if h == "cardgombang_tcg" or "카드공방" in str(shop_name or ""):
        return "CardGombang_TCG"
    return "Marineford_TCG"


def load_env_file(env_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not env_path.exists():
        return out
    with env_path.open("r", encoding="utf-8-sig") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            out[k] = v
    return out


def load_archive_media_index(archives_dir: Path) -> dict[str, dict[str, Any]]:
    """Index `tweet_id -> {media_urls, created_at, author_handle}` from JSONL archives."""
    index: dict[str, dict[str, Any]] = {}
    if not archives_dir.exists():
        return index
    for path in sorted(archives_dir.glob("*.jsonl")):
        try:
            with path.open("r", encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    tid = str(obj.get("id") or obj.get("tweet_id") or "").strip()
                    if not tid or not tid.isdigit():
                        continue
                    raw_media = obj.get("media") or obj.get("media_urls") or obj.get("imgs") or []
                    urls: list[str] = []
                    for item in raw_media:
                        u = normalize_media_url(item if isinstance(item, str) else (item or {}).get("url"))
                        if u and u not in urls:
                            urls.append(u)
                    created_at = obj.get("createdAt") or obj.get("created_at") or obj.get("date") or ""
                    handle = obj.get("authorHandle") or obj.get("author_handle") or obj.get("author") or ""
                    prev = index.get(tid)
                    if not prev:
                        index[tid] = {
                            "media_urls": urls,
                            "created_at": str(created_at or ""),
                            "author_handle": str(handle or ""),
                        }
                    else:
                        if len(urls) > len(prev["media_urls"]):
                            prev["media_urls"] = urls
                        if not prev["created_at"] and created_at:
                            prev["created_at"] = str(created_at)
                        if not prev["author_handle"] and handle:
                            prev["author_handle"] = str(handle)
        except OSError:
            continue
    return index


def group_rows_by_post_chunks(rows: list[dict[str, Any]], chunk_size: int = 50) -> list[list[dict[str, Any]]]:
    """Group rows into chunks without ever splitting rows that share the same `source.postId`."""
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    groups: list[list[dict[str, Any]]] = []
    by_post: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for idx, row in enumerate(rows):
        pid = str((row.get("source") or {}).get("postId") or "").strip()
        key = f"post:{pid}" if pid else f"solo:{idx}"
        if key not in by_post:
            by_post[key] = []
            order.append(key)
        by_post[key].append(row)
    for k in order:
        groups.append(by_post[k])

    chunks: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for g in groups:
        if cur and len(cur) + len(g) > chunk_size:
            chunks.append(cur)
            cur = []
        cur.extend(g)
    if cur:
        chunks.append(cur)
    return chunks


@dataclass
class SyncPlan:
    batch: str
    store_id: str
    store_slug: str
    deck_rows: list[dict[str, Any]]
    raw_names_by_slug: dict[str, str]
    held_rows: list[dict[str, Any]]
    summary: dict[str, Any]


def build_sync_plan(
    processed_rows: list[dict[str, Any]],
    *,
    store_id: str,
    store_slug: str,
    games_by_name: dict[str, dict[str, Any]],
    existing_decks: list[dict[str, Any]],
    hmac_secret: str,
    batch: str,
    timestamp_iso: str | None = None,
    publish_with_winner: bool = True,
    publish_no_winner: bool = True,
    include_no_winner: bool = True,
    require_secret: bool = False,
    archive_index: dict[str, dict[str, Any]] | None = None,
) -> SyncPlan:
    """Build deterministic, deduplicated, masked Supabase `platform.community_decks` insert rows."""
    archive_index = archive_index or {}
    archived_at_iso = timestamp_iso or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    existing_post_ids: set[str] = {
        str((d.get("source") or {}).get("postId") or "").strip()
        for d in existing_decks
        if (d.get("source") or {}).get("postId")
    }
    existing_slugs: set[str] = {str(d.get("slug") or "").strip() for d in existing_decks if d.get("slug")}
    seen_slugs: set[str] = set(existing_slugs)

    # Pre-group raw player names and row counts by tweet_id so text masking covers all co-mentioned players
    players_by_tid: dict[str, list[str]] = {}
    rows_count_by_tid: Counter[str] = Counter()
    for r in processed_rows:
        tid = clean_str(r.get("tweet_id"))
        if tid:
            rows_count_by_tid[tid] += 1
            p = unescape_spreadsheet_cell(r.get("player_name"))
            if p and not _PLACEHOLDER_PLAYER_RE.match(p):
                players_by_tid.setdefault(tid, []).append(p)

    deck_rows: list[dict[str, Any]] = []
    raw_names_by_slug: dict[str, str] = {}
    held_rows: list[dict[str, Any]] = []
    held_reasons: Counter[str] = Counter()
    orig_idx_by_tid: Counter[str] = Counter()
    held_tids: set[str] = set()

    for r in processed_rows:
        tid = clean_str(r.get("tweet_id"))
        # Preserve original row position within this tweet BEFORE any hold/skip
        orig_pos = orig_idx_by_tid[tid]
        orig_idx_by_tid[tid] += 1

        game_type = clean_str(r.get("game_type"))
        category = clean_str(r.get("tournament_category"))
        has_winner_col = r.get("has_winner")
        has_winner_flag = parse_bool_cell(has_winner_col) if has_winner_col not in (None, "") else (category == "has_winner")
        if not category:
            category = "has_winner" if has_winner_flag else "no_winner"
        is_mini = parse_bool_cell(r.get("is_mini_tournament"))
        event_name = unescape_spreadsheet_cell(r.get("event_name"))
        separation_reason = clean_str(r.get("separation_reason")) or ("regular_with_winner" if category == "has_winner" else "no_winner_declared")

        # Strict contradiction guard: mini tournament or conflicting flags MUST NEVER slip into published winners
        contradictory = (
            (category == "has_winner" and not has_winner_flag)
            or (category == "no_winner" and has_winner_flag)
            or (category not in ("has_winner", "no_winner"))
            or (category == "has_winner" and (is_mini or bool(_MINI_EVENT_INVARIANT_RE.search(event_name))))
        )
        if contradictory:
            held_reasons["contradictory-mini-or-winner"] += 1
            held_rows.append({"tweet_id": tid, "game_type": game_type, "reason": "contradictory-mini-or-winner"})
            if tid:
                held_tids.add(tid)
            continue

        has_winner = category == "has_winner"

        if not has_winner and not include_no_winner:
            held_reasons["excluded-no-winner-flag"] += 1
            held_rows.append({"tweet_id": tid, "game_type": game_type, "reason": "excluded-no-winner-flag"})
            if tid:
                held_tids.add(tid)
            continue

        mapped_game_name = GAME_CATALOG_MAP.get(game_type)
        if not mapped_game_name:
            held_reasons["game-not-in-store-catalog"] += 1
            held_rows.append({"tweet_id": tid, "game_type": game_type, "reason": "game-not-in-store-catalog"})
            if tid:
                held_tids.add(tid)
            continue

        game = games_by_name.get(mapped_game_name)
        if not game:
            held_reasons["game-missing-in-db"] += 1
            held_rows.append({"tweet_id": tid, "game_type": game_type, "mapped_game": mapped_game_name, "reason": "game-missing-in-db"})
            if tid:
                held_tids.add(tid)
            continue

        if tid and tid in existing_post_ids:
            held_reasons["existing-post-id"] += 1
            held_rows.append({"tweet_id": tid, "game_type": game_type, "reason": "existing-post-id"})
            held_tids.add(tid)
            continue

        occurred_on = clean_str(r.get("tweet_date"))
        if not _DATE_RE.match(occurred_on):
            held_reasons["invalid-occurred-on"] += 1
            held_rows.append({"tweet_id": tid, "game_type": game_type, "reason": "invalid-occurred-on"})
            if tid:
                held_tids.add(tid)
            continue

        raw_player = unescape_spreadsheet_cell(r.get("player_name"))
        if not raw_player or _PLACEHOLDER_PLAYER_RE.match(raw_player):
            held_reasons["missing-player-name"] += 1
            held_rows.append({"tweet_id": tid, "game_type": game_type, "reason": "missing-player-name"})
            if tid:
                held_tids.add(tid)
            continue

        deck_name = unescape_spreadsheet_cell(r.get("deck_name"))
        if not deck_name:
            held_reasons["missing-deck-name"] += 1
            held_rows.append({"tweet_id": tid, "game_type": game_type, "reason": "missing-deck-name"})
            if tid:
                held_tids.add(tid)
            continue

        raw_tweet_text_check = str(r.get("tweet_text") or "")
        if _NOISE_ENTRY_RE.search(raw_player) or _NOISE_ENTRY_RE.search(deck_name):
            held_reasons["noise-entry"] += 1
            held_rows.append({"tweet_id": tid, "game_type": game_type, "reason": "noise-entry"})
            if tid:
                held_tids.add(tid)
            continue

        if _TEAM_EVENT_RE.search(raw_player) or _TEAM_EVENT_RE.search(event_name) or _TEAM_EVENT_RE.search(raw_tweet_text_check):
            held_reasons["team-event"] += 1
            held_rows.append({"tweet_id": tid, "game_type": game_type, "reason": "team-event"})
            if tid:
                held_tids.add(tid)
            continue

        placement_int = parse_int_cell(r.get("placement"))
        ranking_raw = unescape_spreadsheet_cell(r.get("ranking_raw"))
        ranking_norm = clean_str(ranking_raw).strip("[]()【】·:-!")
        legacy_mini_winner = (
            not has_winner
            and is_mini
            and bool(_EXPLICIT_MINI_WINNER_RANK_FULL_RE.fullmatch(ranking_norm))
        )
        if has_winner:
            if placement_int is None or placement_int < 1:
                held_reasons["invalid-winner-placement"] += 1
                held_rows.append({"tweet_id": tid, "game_type": game_type, "reason": "invalid-winner-placement"})
                if tid:
                    held_tids.add(tid)
                continue
            db_placement: int | None = placement_int
            event_tier = clean_str(r.get("event_tier"))
            if event_tier not in VALID_EVENT_TIERS:
                event_tier = "store"
            publication_enabled = bool(publish_with_winner)
        elif publish_no_winner:
            # Include mini / no-winner tournaments in ratings:
            # - Legacy mini tournaments with explicit '우승' rank keep placement=1 under 'community' tier (20 pts).
            # - Other mini / no-winner tournaments use placement=8 (0.35x multiplier, wins=0, podiums=0).
            db_placement = 1 if legacy_mini_winner else NO_WINNER_RATING_PLACEMENT
            if is_mini:
                event_tier = "community"
            else:
                raw_tier = clean_str(r.get("event_tier"))
                event_tier = raw_tier if raw_tier in VALID_EVENT_TIERS else "community"
            publication_enabled = True
        else:
            db_placement = None
            event_tier = "community"
            publication_enabled = False

        est = parse_bool_cell(r.get("participant_count_estimated"))
        raw_cnt = parse_int_cell(r.get("participant_count_raw"))
        eff_cnt = parse_int_cell(r.get("participant_count_effective"))
        if est or raw_cnt is None or raw_cnt < 2:
            est = True
            participant_count = DEFAULT_ESTIMATED_PARTICIPANTS
        else:
            participant_count = eff_cnt if (eff_cnt is not None and eff_cnt >= 2) else raw_cnt

        masked_player = mask_korean_real_name(raw_player)
        identity_key = build_player_identity_key(raw_player, hmac_secret, require_secret=require_secret)

        all_tweet_players = list(players_by_tid.get(tid, []))
        if raw_player not in all_tweet_players:
            all_tweet_players.append(raw_player)
        cleaned_event_name = event_name if (event_name and not _NOISE_EVENT_NAME_RE.search(event_name)) else ""
        final_event_name = mask_names_in_text(cleaned_event_name or f"{mapped_game_name} 매장 대회", all_tweet_players)
        masked_deck_name = mask_names_in_text(deck_name, all_tweet_players)
        section_index = parse_int_cell(r.get("section_index")) or 0
        if legacy_mini_winner:
            rank_label = "우승"
        else:
            rank_label = format_rank_label(db_placement, has_winner=has_winner, is_mini=is_mini)

        slug_actor = identity_key or masked_player
        slug_prefix = f"mc-{tid}" if tid else f"mc-d{occurred_on.replace('-', '')}"
        slug_seed = f"{occurred_on}|{category}|{db_placement or 0}|{section_index}|{slug_actor}|{final_event_name}|{masked_deck_name}"
        slug = f"{slug_prefix}-{sha256_hex(slug_seed)[:12]}"
        if slug in seen_slugs:
            held_reasons["duplicate-slug"] += 1
            held_rows.append({"tweet_id": tid, "game_type": game_type, "slug": slug, "reason": "duplicate-slug"})
            if tid:
                held_tids.add(tid)
            continue
        seen_slugs.add(slug)

        arch = archive_index.get(tid) or {}
        handle = canonical_handle(
            unescape_spreadsheet_cell(r.get("x_handle")) or str(arch.get("author_handle") or ""),
            unescape_spreadsheet_cell(r.get("shop_name")),
        )
        post_url = f"https://x.com/{handle}/status/{tid}" if tid else ""
        raw_tweet_text = str(r.get("tweet_text") or "")
        tweet_text = unescape_spreadsheet_cell(raw_tweet_text) if raw_tweet_text.startswith("'") else raw_tweet_text
        masked_text = mask_names_in_text(tweet_text, all_tweet_players)

        media_urls: list[str] = list(arch.get("media_urls") or [])
        tid_total = rows_count_by_tid[tid] if tid else 1
        has_multi_or_raffle = bool(_MULTI_PLACEMENT_OR_RAFFLE_RE.search(tweet_text))
        leader_image_url: str | None = None
        if not has_multi_or_raffle and media_urls:
            if tid_total == 1:
                leader_image_url = media_urls[0]
            elif tid_total == len(media_urls) and orig_pos < len(media_urls):
                leader_image_url = media_urls[orig_pos]

        cnt_label = f"{participant_count}명 (추정)" if est else f"{participant_count}명 참가"
        if has_winner or legacy_mini_winner:
            summary_text = f"{cnt_label} · {rank_label}"
        elif publication_enabled:
            summary_text = f"{cnt_label} · {rank_label} (레이팅 포함)"
        else:
            summary_text = f"{cnt_label} · {rank_label} (우승자 없음 분리)"

        source_payload: dict[str, Any] = {
            "platform": "x",
            "accountHandle": handle,
            "postId": tid,
            "url": post_url,
            "archivedAt": archived_at_iso,
            "original_text": masked_text,
            "original_created_at": str(arch.get("created_at") or f"{occurred_on}T00:00:00+09:00"),
            "media_urls": media_urls,
            "archive_transport": "tcg-meta-crawler-sync",
            "parser_version": 4,
            "text_sha256": sha256_hex(tweet_text) if tweet_text else "",
            "source_import": "meta-crawler-csv",
            "import_batch": batch,
            "game_name": mapped_game_name,
            "source_game_type": game_type,
            "event_name": final_event_name,
            "event_tier": event_tier,
            "participant_count": participant_count,
            "participant_count_estimated": est,
            "rank": rank_label,
            "leader_name": masked_deck_name,
            "summary": summary_text,
            "published_at": archived_at_iso,
            "tournament_category": category,
            "has_winner": has_winner,
            "is_mini_tournament": is_mini,
            "legacy_mini_winner": legacy_mini_winner,
            "separation_reason": separation_reason,
            "section_index": section_index,
        }
        if identity_key:
            source_payload["player_identity_key"] = identity_key
        if leader_image_url:
            source_payload["leader_image_url"] = leader_image_url

        deck_rows.append({
            "id": uuid_for("x-results", slug),
            "slug": slug,
            "store_id": store_id,
            "game_ref_id": game["id"],
            "player_name": masked_player,
            "deck_name": masked_deck_name,
            "title": masked_deck_name,
            "placement": db_placement,
            "occurred_on": occurred_on,
            "deck_list": [],
            "publication_enabled": publication_enabled,
            "source": source_payload,
        })
        raw_names_by_slug[slug] = raw_player

    # Safety pass: if any row in a multi-row tweet was held/skipped, drop ambiguous leader_image_url for that tweet
    if held_tids:
        for row in deck_rows:
            pid = str((row.get("source") or {}).get("postId") or "")
            if pid in held_tids and rows_count_by_tid[pid] > 1:
                row["source"].pop("leader_image_url", None)

    by_category = Counter(r["source"]["tournament_category"] for r in deck_rows)
    by_published = Counter(bool(r["publication_enabled"]) for r in deck_rows)
    by_game = Counter(r["source"]["game_name"] for r in deck_rows)
    by_game_published = Counter(r["source"]["game_name"] for r in deck_rows if r["publication_enabled"])
    by_tier_published = Counter(r["source"]["event_tier"] for r in deck_rows if r["publication_enabled"])
    by_est_published = Counter(bool(r["source"]["participant_count_estimated"]) for r in deck_rows if r["publication_enabled"])
    by_reason = Counter(r["source"]["separation_reason"] for r in deck_rows)
    masked_count = sum(1 for slug, raw_p in raw_names_by_slug.items() if mask_korean_real_name(raw_p) != raw_p)
    dates_pub = [r["occurred_on"] for r in deck_rows if r["publication_enabled"]]

    summary = {
        "batch": batch,
        "store_slug": store_slug,
        "input_total": len(processed_rows),
        "existing_live_decks": len(existing_decks),
        "pending_total": len(deck_rows),
        "pending_published_total": by_published[True],
        "pending_published_with_winner": sum(1 for r in deck_rows if r["publication_enabled"] and r["source"]["has_winner"]),
        "pending_published_no_winner": sum(1 for r in deck_rows if r["publication_enabled"] and not r["source"]["has_winner"]),
        "pending_legacy_mini_winners": sum(1 for r in deck_rows if r["source"].get("legacy_mini_winner")),
        "pending_staged_no_winner": by_published[False],
        "pending_by_category": dict(by_category),
        "pending_by_separation_reason": dict(by_reason),
        "pending_by_game_all": dict(by_game),
        "pending_by_game_published": dict(by_game_published),
        "pending_by_tier_published": dict(by_tier_published),
        "pending_by_estimated_published": {
            "estimated_8": by_est_published[True],
            "actual": by_est_published[False],
        },
        "published_date_range": [min(dates_pub), max(dates_pub)] if dates_pub else [],
        "real_names_masked": masked_count,
        "held_total": len(held_rows),
        "held_by_reason": dict(held_reasons),
    }

    return SyncPlan(
        batch=batch,
        store_id=store_id,
        store_slug=store_slug,
        deck_rows=deck_rows,
        raw_names_by_slug=raw_names_by_slug,
        held_rows=held_rows,
        summary=summary,
    )


def generate_rollback_sql(store_id: str, batch: str, deck_rows: list[dict[str, Any]]) -> str:
    """Generate an exact, transactional rollback SQL for this import batch."""
    if not _UUID_RE.match(store_id):
        raise ValueError("Invalid store_id UUID for rollback SQL")
    if not batch or "'" in batch or "\n" in batch or "\r" in batch:
        raise ValueError("Invalid batch token for rollback SQL")
    ids = [r["id"] for r in deck_rows]
    for uid in ids:
        if not _UUID_RE.match(uid):
            raise ValueError(f"Invalid row UUID for rollback SQL: {uid}")

    header = [
        f"-- Rollback SQL for tcg_meta_crawler community DB sync batch: {batch}",
        f"-- Target store_id: {store_id}",
        f"-- Target row count: {len(ids)}",
        "BEGIN;",
    ]
    if not ids:
        header.append("-- No rows scheduled for insertion in this batch.")
        header.append("COMMIT;")
        return "\n".join(header) + "\n"

    id_lines = ",\n  ".join(f"'{uid}'::uuid" for uid in ids)
    body = [
        "DELETE FROM platform.community_decks",
        f"WHERE store_id = '{store_id}'::uuid",
        f"  AND source->>'import_batch' = '{batch}'",
        "  AND id IN (",
        f"  {id_lines}",
        ");",
        "COMMIT;",
    ]
    return "\n".join(header + body) + "\n"


def _parse_content_range_total(header_val: str | None) -> int | None:
    if not header_val:
        return None
    m = re.search(r"/(\d+)$", header_val.strip())
    return int(m.group(1)) if m else None


def _write_exclusive(path: Path, text: str) -> None:
    """Write artifact file exclusively (`x` mode) so concurrent or repeated runs never clobber backups."""
    with path.open("x", encoding="utf-8") as f:
        f.write(text)


class SupabasePlatformClient:
    """Minimal stdlib HTTP client for Supabase PostgREST `platform` schema."""

    def __init__(self, base_url: str, server_key: str, timeout: int = 60) -> None:
        self.base_url = base_url.rstrip("/")
        self.server_key = server_key
        self.timeout = timeout

    def _request(
        self,
        table: str,
        query: str,
        *,
        method: str = "GET",
        rows: list[dict[str, Any]] | None = None,
        item_range: str | None = None,
    ) -> tuple[Any, str]:
        url = f"{self.base_url}/rest/v1/{table}?{query}"
        headers = {
            "apikey": self.server_key,
            "Authorization": f"Bearer {self.server_key}",
            "Accept-Profile": "platform",
        }
        data: bytes | None = None
        if item_range:
            headers["Range"] = item_range
            headers["Range-Unit"] = "items"
            headers["Prefer"] = "count=exact"
        if rows is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Profile"] = "platform"
            headers["Prefer"] = "resolution=ignore-duplicates,return=representation"
            data = json.dumps(rows, ensure_ascii=False).encode("utf-8")

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body), resp.headers.get("Content-Range", "")
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            raise RuntimeError(f"Supabase {method} {table} HTTP {exc.code}: {err_body}") from None

    def fetch_all(self, table: str, query: str, *, page_size: int = 1000, max_pages: int = 50) -> list[dict[str, Any]]:
        all_rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        offset = 0
        total: int | None = None
        for _ in range(max_pages):
            end = offset + page_size - 1
            batch, content_range = self._request(table, query, method="GET", item_range=f"{offset}-{end}")
            if not isinstance(batch, list):
                raise RuntimeError(f"Supabase {table} returned non-list payload")
            parsed_total = _parse_content_range_total(content_range)
            if parsed_total is None:
                raise RuntimeError(
                    f"Supabase {table} missing exact Content-Range total (got {content_range!r}); refusing partial snapshot"
                )
            if total is not None and parsed_total != total:
                raise RuntimeError(
                    f"Supabase {table} total changed during pagination ({total} -> {parsed_total}); retry safely"
                )
            total = parsed_total
            if not batch:
                break
            for item in batch:
                rid = item.get("id") if isinstance(item, dict) else None
                if rid is not None:
                    rid_s = str(rid)
                    if rid_s in seen_ids:
                        raise RuntimeError(f"Supabase {table} pagination returned duplicate id {rid_s}")
                    seen_ids.add(rid_s)
            all_rows.extend(batch)
            offset += len(batch)
            if offset >= total:
                break
        if total is None or len(all_rows) != total:
            raise RuntimeError(f"Supabase {table} incomplete pagination: fetched {len(all_rows)} of {total}")
        return all_rows

    def insert_ignore_duplicates(
        self,
        table: str,
        rows: list[dict[str, Any]],
        *,
        on_conflict: str = "slug",
        chunk_size: int = 50,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Insert rows in post-atomic chunks; returns `(inserted_rows, chunk_log)`."""
        chunks = group_rows_by_post_chunks(rows, chunk_size=chunk_size)
        inserted: list[dict[str, Any]] = []
        chunk_log: list[dict[str, Any]] = []
        for idx, chunk in enumerate(chunks):
            res, _ = self._request(
                table,
                f"on_conflict={urllib.parse.quote(on_conflict)}",
                method="POST",
                rows=chunk,
            )
            if not isinstance(res, list):
                raise RuntimeError(f"Supabase POST {table} chunk {idx} returned non-list response")
            inserted.extend(res)
            chunk_log.append({
                "chunk_index": idx,
                "planned": len(chunk),
                "inserted": len(res),
                "inserted_ids": [r.get("id") for r in res],
            })
        return inserted, chunk_log


def load_processed_csv(csv_path: Path) -> list[dict[str, Any]]:
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def generate_games_rollback_sql(game_rows: list[dict[str, Any]]) -> str:
    """Generate transactional rollback SQL strictly scoped by both (id, slug) for newly added `platform.games` rows."""
    pairs: list[tuple[str, str]] = []
    for g in game_rows:
        uid = str(g.get("id") or "")
        slug = str(g.get("slug") or "")
        if not _UUID_RE.match(uid):
            raise ValueError(f"Invalid game UUID for rollback SQL: {uid}")
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
            raise ValueError(f"Invalid game slug for rollback SQL: {slug}")
        pairs.append((uid, slug))
    lines = [
        f"-- Rollback SQL for newly added platform.games rows ({len(pairs)})",
        "BEGIN;",
    ]
    if not pairs:
        lines.append("-- No new games added.")
        lines.append("COMMIT;")
        return "\n".join(lines) + "\n"
    predicates = "\n  OR ".join(f"(id = '{uid}'::uuid AND slug = '{slug}')" for uid, slug in pairs)
    lines.extend([
        "DELETE FROM platform.games",
        "WHERE " + predicates + ";",
        "COMMIT;",
    ])
    return "\n".join(lines) + "\n"


def resolve_pending_new_games(
    existing_games: list[dict[str, Any]],
    *,
    ensure_games: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate catalog compatibility and return `(effective_active_games, pending_new_games)`."""
    by_id = {str(g.get("id") or ""): g for g in existing_games}
    by_slug = {str(g.get("slug") or ""): g for g in existing_games}
    by_name = {str(g.get("name") or ""): g for g in existing_games}

    pending_new_games: list[dict[str, Any]] = []
    if ensure_games:
        for cand in EXTRA_PLATFORM_GAMES:
            cid, cslug, cname = cand["id"], cand["slug"], cand["name"]
            m_id = by_id.get(cid)
            m_slug = by_slug.get(cslug)
            m_name = by_name.get(cname)
            if m_id and (m_id.get("slug") != cslug or m_id.get("name") != cname):
                raise RuntimeError(f"GAME_CATALOG_CONFLICT: UUID {cid} already used by {m_id.get('slug')}/{m_id.get('name')}")
            if m_slug and m_slug.get("name") != cname:
                raise RuntimeError(f"GAME_CATALOG_CONFLICT: slug '{cslug}' already maps to '{m_slug.get('name')}' (expected '{cname}')")
            if m_name and m_name.get("slug") != cslug:
                raise RuntimeError(f"GAME_CATALOG_CONFLICT: name '{cname}' already maps to slug '{m_name.get('slug')}' (expected '{cslug}')")
            existing_match = m_slug or m_name or m_id
            if existing_match:
                if existing_match.get("active") is False:
                    raise RuntimeError(f"GAME_CATALOG_CONFLICT: game '{cname}' ({cslug}) exists but is inactive")
                continue
            pending_new_games.append(dict(cand))

    effective_active = [g for g in existing_games if g.get("active") is not False] + pending_new_games
    return effective_active, pending_new_games


def execute_community_sync(
    *,
    csv_path: Path,
    archives_dir: Path,
    env_path: Path | None,
    output_dir: Path,
    store_slug: str = "marineford",
    apply: bool = False,
    publish_with_winner: bool = True,
    publish_no_winner: bool = True,
    include_no_winner: bool = True,
    ensure_games: bool = False,
    batch_id: str | None = None,
) -> dict[str, Any]:
    """Run full dry-run or live apply sync with backup, zero-leak/invariant gates, rollback SQL, and readback verification."""
    file_env = load_env_file(env_path) if env_path else {}
    base_url = (os.environ.get("KIOSK_SUPABASE_URL") or file_env.get("KIOSK_SUPABASE_URL") or "").strip().rstrip("/")
    server_key = (os.environ.get("KIOSK_SUPABASE_SERVER_KEY") or file_env.get("KIOSK_SUPABASE_SERVER_KEY") or "").strip()
    hmac_secret = (
        os.environ.get("EVENT_PHONE_HMAC_SECRET")
        or file_env.get("EVENT_PHONE_HMAC_SECRET")
        or server_key
    ).strip()

    if not base_url or not server_key:
        raise ValueError("KIOSK_SUPABASE_URL and KIOSK_SUPABASE_SERVER_KEY are required")

    client = SupabasePlatformClient(base_url, server_key)

    stores = client.fetch_all("stores", f"slug=eq.{urllib.parse.quote(store_slug)}&active=eq.true&select=id,slug,name")
    if len(stores) != 1:
        raise RuntimeError(f"Expected exactly 1 active store for slug '{store_slug}', found {len(stores)}")
    store = stores[0]

    games = client.fetch_all("games", "select=id,slug,name,short_name,sort_order,active&order=sort_order.asc")
    effective_games, pending_new_games = resolve_pending_new_games(games, ensure_games=ensure_games)
    games_by_name = {g["name"]: g for g in effective_games}

    existing_decks = client.fetch_all(
        "community_decks",
        f"store_id=eq.{store['id']}&select=*&order=id.asc",
    )

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat().replace("+00:00", "Z")
    run_uid = uuid.uuid4().hex[:8]
    stamp = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{run_uid}"
    batch = batch_id or f"tcg-meta-sync-{stamp}"

    # Refuse batch reuse if this import_batch already exists in live DB
    existing_batches = {
        str((d.get("source") or {}).get("import_batch") or "").strip()
        for d in existing_decks
        if (d.get("source") or {}).get("import_batch")
    }
    if batch in existing_batches:
        raise RuntimeError(f"DUPLICATE_IMPORT_BATCH_BLOCKED: batch '{batch}' already exists in live DB")

    processed_rows = load_processed_csv(csv_path)
    archive_index = load_archive_media_index(archives_dir)

    plan = build_sync_plan(
        processed_rows,
        store_id=store["id"],
        store_slug=store["slug"],
        games_by_name=games_by_name,
        existing_decks=existing_decks,
        hmac_secret=hmac_secret,
        batch=batch,
        timestamp_iso=now_iso,
        publish_with_winner=publish_with_winner,
        publish_no_winner=publish_no_winner,
        include_no_winner=include_no_winner,
        require_secret=True,
        archive_index=archive_index,
    )

    # Mandatory pre-write safety gates
    leak_violations = audit_zero_real_name_leaks(plan.deck_rows, plan.raw_names_by_slug)
    if leak_violations:
        raise RuntimeError(f"REAL_NAME_LEAK_BLOCKED ({len(leak_violations)} violations): {leak_violations[:5]}")

    invariant_violations = audit_publication_invariants(plan.deck_rows)
    if invariant_violations:
        raise RuntimeError(f"PUBLICATION_INVARIANT_BLOCKED ({len(invariant_violations)} violations): {invariant_violations[:5]}")

    output_dir.mkdir(parents=True, exist_ok=True)
    backup_path = output_dir / f"{stamp}-backup.json"
    plan_path = output_dir / f"{stamp}-plan.json"
    review_path = output_dir / f"{stamp}-review.json"
    rollback_planned_path = output_dir / f"{stamp}-rollback.sql"
    rollback_applied_path = output_dir / f"{stamp}-rollback-applied.sql"
    rollback_games_path = output_dir / f"{stamp}-rollback-games.sql"
    rollback_games_applied_path = output_dir / f"{stamp}-rollback-games-applied.sql"
    receipt_path = output_dir / f"{stamp}-receipt.json"

    _write_exclusive(
        backup_path,
        json.dumps(
            {
                "backed_up_at": now.isoformat(),
                "store": store,
                "games": games,
                "community_decks_count": len(existing_decks),
                "community_decks": existing_decks,
            },
            ensure_ascii=False,
            indent=2,
        ),
    )
    _write_exclusive(rollback_planned_path, generate_rollback_sql(store["id"], batch, plan.deck_rows))
    if pending_new_games:
        _write_exclusive(rollback_games_path, generate_games_rollback_sql(pending_new_games))
    _write_exclusive(
        plan_path,
        json.dumps(
            {
                "mode": "apply" if apply else "dry-run",
                "pending_new_games": pending_new_games,
                "summary": plan.summary,
                "leak_audit_violations": 0,
                "invariant_violations": 0,
                "deck_rows": plan.deck_rows,
            },
            ensure_ascii=False,
            indent=2,
        ),
    )
    _write_exclusive(
        review_path,
        json.dumps(
            {
                "batch": batch,
                "held_total": len(plan.held_rows),
                "held_by_reason": plan.summary["held_by_reason"],
                "held_rows": plan.held_rows,
            },
            ensure_ascii=False,
            indent=2,
        ),
    )

    before_pub = sum(1 for d in existing_decks if d.get("publication_enabled") is not False and not d.get("archived_at"))
    before_unpub = len(existing_decks) - before_pub

    receipt: dict[str, Any] = {
        "mode": "apply" if apply else "dry-run",
        "batch": batch,
        "store": {"id": store["id"], "slug": store["slug"], "name": store.get("name")},
        "games": {
            "before": len(games),
            "pending_new": len(pending_new_games),
            "inserted": 0,
            "new_names": [g["name"] for g in pending_new_games],
        },
        "summary": plan.summary,
        "leak_audit_violations": 0,
        "invariant_violations": 0,
        "before": {"total": len(existing_decks), "published": before_pub, "unpublished": before_unpub},
        "inserted": {"total": 0, "published": 0, "unpublished": 0},
        "artifacts": {
            "backup": str(backup_path),
            "plan": str(plan_path),
            "review": str(review_path),
            "rollback_sql": str(rollback_planned_path),
            **({"rollback_games_sql": str(rollback_games_path)} if pending_new_games else {}),
            "receipt": str(receipt_path),
        },
    }

    if apply and pending_new_games:
        ins_games, _ = client.insert_ignore_duplicates("games", pending_new_games, on_conflict="slug", chunk_size=20)
        _write_exclusive(rollback_games_applied_path, generate_games_rollback_sql(ins_games))
        receipt["artifacts"]["rollback_games_applied_sql"] = str(rollback_games_applied_path)
        receipt["games"]["inserted"] = len(ins_games)
        planned_game_pairs = {(g["id"], g["slug"]) for g in pending_new_games}
        inserted_game_pairs = {(g.get("id"), g.get("slug")) for g in ins_games}
        if inserted_game_pairs != planned_game_pairs:
            raise RuntimeError(
                f"GAMES_INSERT_MISMATCH: planned {sorted(planned_game_pairs)}, inserted {sorted(inserted_game_pairs)}"
            )
        after_games = client.fetch_all("games", "active=eq.true&select=id,slug,name&order=sort_order.asc")
        after_game_pairs = {(g.get("id"), g.get("slug")) for g in after_games}
        if not planned_game_pairs.issubset(after_game_pairs):
            raise RuntimeError("GAMES_READBACK_MISMATCH: newly inserted games not verified in active platform.games")
        receipt["games"]["after_active"] = len(after_games)

    if apply and plan.deck_rows:
        inserted_rows: list[dict[str, Any]] = []
        chunk_log: list[dict[str, Any]] = []
        chunks = group_rows_by_post_chunks(plan.deck_rows, chunk_size=50)
        try:
            for idx, chunk in enumerate(chunks):
                res, _ = client._request(
                    "community_decks",
                    "on_conflict=slug",
                    method="POST",
                    rows=chunk,
                )
                if not isinstance(res, list):
                    raise RuntimeError(f"Supabase POST community_decks chunk {idx} returned non-list response")
                inserted_rows.extend(res)
                chunk_log.append({
                    "chunk_index": idx,
                    "planned": len(chunk),
                    "inserted": len(res),
                    "inserted_ids": [r.get("id") for r in res],
                })
        finally:
            if inserted_rows:
                _write_exclusive(rollback_applied_path, generate_rollback_sql(store["id"], batch, inserted_rows))
                receipt["artifacts"]["rollback_applied_sql"] = str(rollback_applied_path)
        receipt["chunks"] = len(chunk_log)

        ins_pub = sum(1 for r in inserted_rows if r.get("publication_enabled") is True)
        ins_unpub = len(inserted_rows) - ins_pub
        receipt["inserted"] = {"total": len(inserted_rows), "published": ins_pub, "unpublished": ins_unpub}

        planned_ids = {r["id"] for r in plan.deck_rows}
        inserted_ids = {r["id"] for r in inserted_rows}
        if inserted_ids != planned_ids:
            missing_ids = sorted(planned_ids - inserted_ids)
            raise RuntimeError(
                f"INSERT_ID_SET_MISMATCH: planned {len(planned_ids)}, inserted {len(inserted_ids)}, missing={missing_ids[:5]}"
            )

        after_decks = client.fetch_all(
            "community_decks",
            f"store_id=eq.{store['id']}&select=id,slug,game_ref_id,player_name,placement,occurred_on,publication_enabled,archived_at,source&order=id.asc",
        )
        after_pub = sum(1 for d in after_decks if d.get("publication_enabled") is not False and not d.get("archived_at"))
        after_unpub = len(after_decks) - after_pub
        batch_rows_in_db = [d for d in after_decks if (d.get("source") or {}).get("import_batch") == batch]
        db_batch_ids = {d["id"] for d in batch_rows_in_db}

        readback_invariant_errors = audit_publication_invariants(batch_rows_in_db)
        receipt["after"] = {
            "total": len(after_decks),
            "published": after_pub,
            "unpublished": after_unpub,
            "batch_verified_in_db": len(batch_rows_in_db),
            "readback_invariant_errors": len(readback_invariant_errors),
        }
        if len(after_decks) != len(existing_decks) + len(planned_ids):
            raise RuntimeError(
                f"READBACK_COUNT_MISMATCH: expected {len(existing_decks) + len(planned_ids)}, got {len(after_decks)}"
            )
        if db_batch_ids != planned_ids:
            raise RuntimeError(
                f"READBACK_BATCH_ID_MISMATCH: expected {len(planned_ids)} exact IDs, got {len(db_batch_ids)}"
            )
        if readback_invariant_errors:
            raise RuntimeError(f"READBACK_INVARIANT_FAILED: {readback_invariant_errors[:5]}")

    _write_exclusive(receipt_path, json.dumps(receipt, ensure_ascii=False, indent=2))
    return receipt
