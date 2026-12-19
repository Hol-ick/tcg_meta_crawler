"""Rating & tournament-type processor for Marineford / CardGombang winning deck CSVs.

Applies the canonical Marineford rating formula (aligned with TCG_Trade_Web
`domain/leaderboard.ts`) with explicit user rules:
  1. Missing participant_count is treated as 8 players (`DEFAULT_PARTICIPANTS = 8`)
     so attendance bonus is computed as 8 players (+8 pts), while preserving
     `participant_count_raw` and `participant_count_estimated` for auditability.
  2. Separates tournaments WITH a winner (`has_winner`) from tournaments WITHOUT
     a winner (`no_winner`) at the per-section (per-event) level:
       - Mini tournaments (`미니대회`, `미니토너먼트`, `교류회`, `비기너즈`) are
         ALWAYS placed in `no_winner` even if the tweet informally uses `우승`.
       - Non-mini tournaments with no winner declaration (`우승`/`1위`/`1등`)
         are also placed in `no_winner`.
       - Non-mini tournaments with a confirmed winner are placed in `has_winner`.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import pandas as pd

from src.parser.normalizer import sanitize_deck_name
from src.parser.tweet_parser import extract_game_type

logger = logging.getLogger(__name__)

DEFAULT_PARTICIPANTS = 8
DEFAULT_NO_WINNER_MULTIPLIER = 0.35  # Aligned with TCG_Trade_Web unranked placement (TOP 8 / 0.35)

# Canonical Marineford tier base points (TCG_Trade_Web domain/leaderboard.ts)
EVENT_TIER_BASE_POINTS: dict[str, tuple[str, int]] = {
    "community": ("커뮤니티 오픈", 20),
    "store": ("스토어 정규전", 35),
    "premier": ("프리미어·챌린지", 55),
    "championship": ("챔피언십·초청전", 80),
}

_MINI_EVENT_RE = re.compile(
    r"미니\s*대회|미니\s*토너먼트|교류회|프리\s*대전|비기너즈",
    re.IGNORECASE,
)
# Exclude 준우승, 우승자 없음, 11위, 21등, Championship, and Korean names like 김우승.
_WINNER_WORD_RE = re.compile(
    r"(?:(?<!준)(?<![가-힣])우승(?!\s*자?\s*없)(?!\s*없)|(?<!\d)1\s*(?:위|등)(?!\d)|\b1st\b|\bwinner\b)",
    re.IGNORECASE,
)
_NO_WINNER_NEG_RE = re.compile(r"우승\s*자?\s*없", re.IGNORECASE)
_EXPLICIT_REGULAR_EVENT_RE = re.compile(
    r"(?:쟁탈전|스[탠텐]다드\s*배틀|리미티드\s*배틀|플래그[십쉽]|프리미어|챔피언|발매\s*기념|\bCS\b|공인\s*대회|공인샵\s*토너먼트|에볼루션\s*컵|갤럭시\s*컵|뉴타입|먼슬리)",
    re.IGNORECASE,
)
_GENERIC_PRIZE_ONLY_RE = re.compile(
    r"(?:입상|전승|3승|추첨)",
    re.IGNORECASE,
)
_EVENT_LINE_RE = re.compile(
    r"(?:대회|미니|cs|컵|배틀|토너먼트|쟁탈전|플래그십|발매기념|전승자|교류회|먼슬리|챌린지|챔피언)",
    re.IGNORECASE,
)
_CHAMPIONSHIP_TIER_RE = re.compile(
    r"(?:챔피언십|championship|초청전|파이널|내셔널|월드|지역\s*예선)",
    re.IGNORECASE,
)
_PREMIER_TIER_RE = re.compile(
    r"(?:\bcs\b|cs\b|플래그십|box|박스|쟁탈전|트리오|챌린지|갤럭시컵|뉴타입|에볼루션\s*컵|먼슬리|마리조아|프리미어)",
    re.IGNORECASE,
)
_STORE_TIER_RE = re.compile(
    r"(?:공인샵|공인|비공인|정규|스토어|스탠다드|리미티드|발매기념|매장|샵\s*배틀|샵\s*파이트|넥서스|토너먼트)",
    re.IGNORECASE,
)
_NON_RESULT_NOISE_RE = re.compile(
    r"(?:^\s*#|증정|문의전화|상세\s*안내|오픈톡|스위스\s*라운드|참가비|상품\s*:|모집)",
    re.IGNORECASE,
)
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _round_half_up(value: float) -> int:
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _escape_spreadsheet_cell(val: object) -> object:
    """Prevent spreadsheet formula injection for untrusted string values."""
    if not isinstance(val, str) or not val:
        return val
    if val[0] in _FORMULA_PREFIXES:
        return "'" + val
    return val


def _sanitize_export_df(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col in out.columns:
        if pd.api.types.is_string_dtype(out[col]) or pd.api.types.is_object_dtype(out[col]):
            out[col] = out[col].map(_escape_spreadsheet_cell)
    return out


def get_attendance_bonus(participant_count: int) -> int:
    """Marineford attendance bonus: <8 -> 0, >=8 -> min(40, floor(log2(n/4))*8)."""
    if participant_count < 8:
        return 0
    return min(40, int(math.floor(math.log2(participant_count / 4.0))) * 8)


def get_placement_multiplier(
    placement: int | None,
    *,
    no_winner_multiplier: float = DEFAULT_NO_WINNER_MULTIPLIER,
) -> float:
    if placement is None:
        return no_winner_multiplier
    if placement <= 1:
        return 1.0
    if placement == 2:
        return 0.75
    if placement == 3:
        return 0.6
    if placement == 4:
        return 0.5
    if placement <= 8:
        return 0.35
    if placement <= 16:
        return 0.2
    return 0.1


def parse_placement(ranking: str) -> int | None:
    """Parse explicit ranking text into 1-based placement, ignoring 'N부' prefixes."""
    s = (ranking or "").strip()
    if not s or s.lower() == "nan":
        return None
    if _NO_WINNER_NEG_RE.search(s):
        return None
    if "준우승" in s or "준우" in s:
        return 2
    if re.search(r"(?<!준)우승|\bwinner\b|\bchampion\b", s, re.IGNORECASE):
        return 1
    # Prefer explicit rank suffixes (e.g. '1부 3위' -> 3, 'TOP 4' -> 4, 'BEST8' -> 8)
    m = re.search(r"(?:(?:TOP|BEST)\s*(\d+)|(\d+)\s*(?:위|등|位|st|nd|rd|th))", s, re.IGNORECASE)
    if m:
        val = int(m.group(1) or m.group(2))
        return val if val >= 1 else None
    # Pure integer fallback only (never grab '1' out of '1부')
    if re.fullmatch(r"\d+", s):
        val = int(s)
        return val if val >= 1 else None
    return None


def parse_positive_int(val: object) -> int | None:
    """Strictly parse a positive integer participant count; reject 0, negative, float, inf."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 1 else None
    if isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer():
            return None
        iv = int(val)
        return iv if iv >= 1 else None
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "inf", "-inf", "+inf"):
        return None
    # Exact positive integer or integer with trailing '.0' or '명'/'인'
    m = re.fullmatch(r"(\d+)(?:\.0+)?\s*(?:명|인)?", s)
    if not m:
        return None
    iv = int(m.group(1))
    return iv if iv >= 1 else None


def _split_tweet_sections(tweet_text: str) -> list[tuple[int, str, list[str]]]:
    """Split tweet lines into event sections delimited by 🏆 headers or 'N부' headers."""
    lines = [ln.strip() for ln in str(tweet_text or "").splitlines() if ln.strip()]
    if not lines:
        return [(0, "", [])]

    sections: list[tuple[int, str, list[str]]] = []
    cur_header = ""
    cur_lines: list[str] = []
    sec_idx = 0

    for ln in lines:
        is_section_break = (
            "🏆" in ln
            or bool(re.match(r"^[■▶▶️]*\s*\d+\s*부\b", ln))
        )
        if is_section_break and (cur_header or cur_lines):
            sections.append((sec_idx, cur_header, cur_lines))
            sec_idx += 1
            cur_header = ln
            cur_lines = [ln]
        else:
            if is_section_break and not cur_header:
                cur_header = ln
            cur_lines.append(ln)

    if cur_header or cur_lines:
        sections.append((sec_idx, cur_header, cur_lines))
    return sections


def extract_section_info(
    tweet_text: str,
    player_name: str,
    deck_name: str,
    occurrence: int = 0,
) -> tuple[int, str, str, str]:
    """Locate the specific event section containing this row.

    Returns (section_idx, section_header, section_text, matched_line).
    """
    sections = _split_tweet_sections(tweet_text)
    p_clean = (player_name or "").strip()
    d_clean = (deck_name or "").strip()

    matches: list[tuple[int, str, str, str]] = []
    for sec_idx, header, lines in sections:
        for ln in lines:
            if p_clean and p_clean in ln and (not d_clean or d_clean in ln):
                matches.append((sec_idx, header, "\n".join(lines), ln))
    if not matches and d_clean:
        for sec_idx, header, lines in sections:
            for ln in lines:
                if d_clean in ln:
                    matches.append((sec_idx, header, "\n".join(lines), ln))

    if matches:
        pick = min(occurrence, len(matches) - 1)
        return matches[pick]

    sec_idx, header, lines = sections[0]
    return (sec_idx, header, "\n".join(lines), "")


def _strip_player_for_winner_check(text: str, player_name: str) -> str:
    """Remove player names so a player named '김우승' doesn't trigger winner keywords."""
    cleaned = text
    if player_name and len(player_name.strip()) >= 2:
        cleaned = cleaned.replace(player_name.strip(), " ")
    # Also strip bracketed player names 【...】
    cleaned = re.sub(r"【[^】]{1,25}】", " ", cleaned)
    return cleaned


def detect_event_name(section_header: str, section_text: str, tweet_text: str, game_type: str) -> str:
    """Determine a clean human-readable tournament/event name from the row's own section first."""
    for source in (section_header, section_text, tweet_text):
        for raw_ln in str(source or "").splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            if "🏆" in ln or _EVENT_LINE_RE.search(ln):
                cleaned = re.sub(r"^[🏆📢📌⭐️\s]+", "", ln)
                cleaned = re.sub(r"^\d{2,4}[.\-/ ]+\d{1,2}[.\-/ ]+\d{1,2}\s*(?:\([^)]*\))?\s*", "", cleaned)
                cleaned = re.sub(r"#\S+", "", cleaned)
                cleaned = re.sub(r"▶.*$", "", cleaned)
                cleaned = re.sub(r"\s+", " ", cleaned).strip(" -·:!")
                if cleaned and not cleaned.startswith(("『", "■", "http")):
                    return cleaned[:100]
    return f"{game_type} 매장 대회" if game_type and game_type != "Unknown" else "매장 대회"


def detect_event_tier(event_name: str, is_mini: bool) -> str:
    if is_mini:
        return "community"
    if _CHAMPIONSHIP_TIER_RE.search(event_name):
        return "championship"
    if _PREMIER_TIER_RE.search(event_name):
        return "premier"
    if _STORE_TIER_RE.search(event_name):
        return "store"
    return "community"


def get_season_key(event_date: str) -> str:
    s = str(event_date or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-\d{2}$", s)
    if not m:
        return "Unknown"
    year = int(m.group(1))
    month = int(m.group(2))
    if not (1 <= month <= 12):
        return "Unknown"
    quarter = ((month - 1) // 3) + 1
    return f"{year}-Q{quarter}"


def _is_valid_entry(player_name: str, deck_name: str) -> bool:
    if not deck_name or len(deck_name) > 50:
        return False
    if _NON_RESULT_NOISE_RE.search(deck_name):
        return False
    if player_name and len(player_name) > 40:
        return False
    return True


@dataclass
class RatingProcessingResult:
    all_entries: pd.DataFrame
    with_winner: pd.DataFrame
    without_winner: pd.DataFrame
    ratings_with_winner: pd.DataFrame
    ratings_without_winner: pd.DataFrame
    ratings_combined: pd.DataFrame
    dropped_noise_rows: int
    default_participants: int = DEFAULT_PARTICIPANTS


def _aggregate_player_ratings(df: pd.DataFrame) -> pd.DataFrame:
    cols = [
        "rank",
        "player_name",
        "primary_game",
        "total_points",
        "appearances",
        "wins",
        "podiums",
        "avg_points",
        "latest_date",
        "games",
    ]
    if df.empty:
        return pd.DataFrame(columns=cols)

    valid = df[df["player_name"].astype(str).str.strip() != ""].copy()
    if valid.empty:
        return pd.DataFrame(columns=cols)

    valid["_player_key"] = valid["player_name"].str.strip().str.lower()
    records = []
    for _, grp in valid.groupby("_player_key", sort=False):
        grp_sorted = grp.sort_values("tweet_date", ascending=False, na_position="last")
        display_name = str(grp_sorted.iloc[0]["player_name"]).strip()
        game_pts = grp.groupby("game_type")["rating_points"].sum().sort_values(ascending=False)
        primary_game = str(game_pts.index[0]) if len(game_pts) else "Unknown"
        games_list = ", ".join(str(g) for g in game_pts.index)
        total_pts = int(grp["rating_points"].sum())
        apps = int(len(grp))
        wins = int(grp["is_champion"].sum())
        podiums = int(grp["placement"].apply(lambda x: pd.notna(x) and x <= 3).sum())
        latest_date = str(grp_sorted.iloc[0]["tweet_date"] or "")
        records.append({
            "player_name": display_name,
            "primary_game": primary_game,
            "total_points": total_pts,
            "appearances": apps,
            "wins": wins,
            "podiums": podiums,
            "avg_points": round(total_pts / apps, 1) if apps else 0.0,
            "latest_date": latest_date,
            "games": games_list,
        })

    out = pd.DataFrame(records).sort_values(
        ["total_points", "wins", "podiums", "latest_date", "player_name"],
        ascending=[False, False, False, False, True],
    ).reset_index(drop=True)
    out.insert(0, "rank", range(1, len(out) + 1))
    return out


def _aggregate_combined_ratings(all_df: pd.DataFrame) -> pd.DataFrame:
    cols = [
        "rank",
        "player_name",
        "primary_game",
        "total_points",
        "with_winner_points",
        "without_winner_points",
        "total_appearances",
        "with_winner_appearances",
        "without_winner_appearances",
        "wins",
        "latest_date",
        "games",
    ]
    if all_df.empty:
        return pd.DataFrame(columns=cols)

    valid = all_df[all_df["player_name"].astype(str).str.strip() != ""].copy()
    if valid.empty:
        return pd.DataFrame(columns=cols)

    valid["_player_key"] = valid["player_name"].str.strip().str.lower()
    records = []
    for _, grp in valid.groupby("_player_key", sort=False):
        grp_sorted = grp.sort_values("tweet_date", ascending=False, na_position="last")
        display_name = str(grp_sorted.iloc[0]["player_name"]).strip()
        game_pts = grp.groupby("game_type")["rating_points"].sum().sort_values(ascending=False)
        primary_game = str(game_pts.index[0]) if len(game_pts) else "Unknown"
        games_list = ", ".join(str(g) for g in game_pts.index)
        w_grp = grp[grp["has_winner"]]
        nw_grp = grp[~grp["has_winner"]]
        w_pts = int(w_grp["rating_points"].sum())
        nw_pts = int(nw_grp["rating_points"].sum())
        records.append({
            "player_name": display_name,
            "primary_game": primary_game,
            "total_points": w_pts + nw_pts,
            "with_winner_points": w_pts,
            "without_winner_points": nw_pts,
            "total_appearances": int(len(grp)),
            "with_winner_appearances": int(len(w_grp)),
            "without_winner_appearances": int(len(nw_grp)),
            "wins": int(grp["is_champion"].sum()),
            "latest_date": str(grp_sorted.iloc[0]["tweet_date"] or ""),
            "games": games_list,
        })

    out = pd.DataFrame(records).sort_values(
        ["total_points", "wins", "with_winner_points", "latest_date", "player_name"],
        ascending=[False, False, False, False, True],
    ).reset_index(drop=True)
    out.insert(0, "rank", range(1, len(out) + 1))
    return out


def process_winning_decks(
    raw_df: pd.DataFrame,
    *,
    default_participants: int = DEFAULT_PARTICIPANTS,
    no_winner_multiplier: float = DEFAULT_NO_WINNER_MULTIPLIER,
) -> RatingProcessingResult:
    """Clean, classify per section (has_winner vs no_winner), and compute ratings."""
    if default_participants < 1:
        raise ValueError("default_participants must be >= 1")
    if not math.isfinite(no_winner_multiplier) or no_winner_multiplier <= 0:
        raise ValueError("no_winner_multiplier must be a finite positive number")

    df = raw_df.copy()
    for col in (
        "game_type",
        "tweet_id",
        "shop_name",
        "x_handle",
        "tweet_date",
        "participant_count",
        "ranking",
        "player_name",
        "deck_name_raw",
        "deck_name_normalized",
        "tweet_text",
    ):
        if col not in df.columns:
            df[col] = ""

    # Pass 1: clean, resolve section context per row, and normalize dedup keys
    candidates: list[dict] = []
    dropped_noise = 0
    seen_dedup: set[tuple[str, int, str, str, str, str]] = set()
    occurrence_tracker: dict[tuple[str, str, str], int] = {}

    for _, row in df.iterrows():
        tweet_text = str(row.get("tweet_text") or "")
        player_name = str(row.get("player_name") or "").strip()
        if player_name.lower() == "nan":
            player_name = ""

        deck_norm = sanitize_deck_name(str(row.get("deck_name_normalized") or ""))
        if deck_norm.lower() == "nan":
            deck_norm = ""
        deck_raw = sanitize_deck_name(str(row.get("deck_name_raw") or ""))
        if deck_raw.lower() == "nan":
            deck_raw = ""
        deck_name = deck_norm or deck_raw

        if not _is_valid_entry(player_name, deck_name):
            dropped_noise += 1
            continue

        tid_s = str(row.get("tweet_id") or "").strip()
        if tid_s.lower() == "nan":
            tid_s = ""
        tweet_date = str(row.get("tweet_date") or "").strip()
        if tweet_date.lower() == "nan":
            tweet_date = ""
        raw_ranking = str(row.get("ranking") or "").strip()
        if raw_ranking.lower() == "nan":
            raw_ranking = ""

        occ_key = (tid_s, player_name.lower(), (deck_raw or deck_name).lower())
        occ = occurrence_tracker.get(occ_key, 0)
        occurrence_tracker[occ_key] = occ + 1

        sec_idx, sec_header, sec_text, matched_line = extract_section_info(
            tweet_text, player_name, deck_raw or deck_name, occurrence=occ
        )

        # Normalized dedup key scoped by (tweet_id or date, section_idx, normalized player/deck/rank)
        dedup_key = (
            tid_s or f"notid:{tweet_date}",
            sec_idx,
            raw_ranking.lower(),
            player_name.lower(),
            deck_name.lower(),
            tweet_date,
        )
        if dedup_key in seen_dedup:
            continue
        seen_dedup.add(dedup_key)

        game_type = str(row.get("game_type") or "").strip()
        if not game_type or game_type.lower() == "nan":
            game_type = extract_game_type(tweet_text) or "Unknown"

        event_name = detect_event_name(sec_header, sec_text, tweet_text, game_type)
        # Only inspect tweet preamble BEFORE the first section break (🏆 / N부) so section 1 mini doesn't bleed into section 2
        preamble_lines: list[str] = []
        for raw_ln in tweet_text.splitlines():
            stripped = raw_ln.strip()
            if not stripped:
                continue
            if "🏆" in stripped or re.match(r"^[■▶▶️]*\s*\d+\s*부\b", stripped):
                break
            preamble_lines.append(stripped)
            if len(preamble_lines) >= 3:
                break
        tweet_preamble = "\n".join(preamble_lines)
        header_is_mini = bool(_MINI_EVENT_RE.search(tweet_preamble)) and not bool(
            _EXPLICIT_REGULAR_EVENT_RE.search(sec_header) or _EXPLICIT_REGULAR_EVENT_RE.search(event_name)
        )
        is_mini = bool(
            _MINI_EVENT_RE.search(sec_header)
            or _MINI_EVENT_RE.search(event_name)
            or _MINI_EVENT_RE.search(sec_text)
            or header_is_mini
        )

        raw_placement = parse_placement(raw_ranking)
        line_clean = _strip_player_for_winner_check(matched_line, player_name)
        sec_clean = _strip_player_for_winner_check(sec_text, player_name)
        line_has_winner = bool(_WINNER_WORD_RE.search(line_clean)) and not bool(_NO_WINNER_NEG_RE.search(line_clean))
        sec_has_winner = bool(_WINNER_WORD_RE.search(sec_clean)) and not bool(_NO_WINNER_NEG_RE.search(sec_clean))
        sec_bracket_players = re.findall(r"【[^】]{1,25}】", sec_text)
        sec_nim_mentions = re.findall(r"님의", sec_text)
        sec_is_single_player_in_source = len(sec_bracket_players) == 1 and len(sec_nim_mentions) <= 1
        trophy_regular_candidate = (
            not is_mini
            and "🏆" in sec_header
            and sec_is_single_player_in_source
            and not bool(_NO_WINNER_NEG_RE.search(sec_clean))
            and not bool(_GENERIC_PRIZE_ONLY_RE.search(sec_header))
            and not bool(_GENERIC_PRIZE_ONLY_RE.search(event_name))
            and bool(_EXPLICIT_REGULAR_EVENT_RE.search(sec_header) or _EXPLICIT_REGULAR_EVENT_RE.search(event_name))
            and bool(re.search(r"【[^】]+】\s*님의\s*[《「『【]", matched_line or sec_text))
        )

        sec_group_key = f"{tid_s or tweet_date}::sec{sec_idx}"
        candidates.append({
            "row": row,
            "tweet_text": tweet_text,
            "tid_s": tid_s,
            "tweet_date": tweet_date,
            "player_name": player_name,
            "deck_name": deck_name,
            "game_type": game_type,
            "event_name": event_name,
            "is_mini": is_mini,
            "raw_ranking": raw_ranking,
            "raw_placement": raw_placement,
            "line_has_winner": line_has_winner,
            "sec_has_winner": sec_has_winner,
            "trophy_regular_candidate": trophy_regular_candidate,
            "sec_group_key": sec_group_key,
            "sec_idx": sec_idx,
        })

    # Pass 2: precompute per-section row counts and per-section winner presence (O(N), no cross-section bleed)
    section_row_counts: dict[str, int] = {}
    section_regular_has_winner: dict[str, bool] = {}
    section_trophy_candidates: dict[str, bool] = {}
    for c in candidates:
        sk = c["sec_group_key"]
        section_row_counts[sk] = section_row_counts.get(sk, 0) + 1
        if not c["is_mini"]:
            if c["raw_placement"] == 1 or c["line_has_winner"] or c["sec_has_winner"]:
                section_regular_has_winner[sk] = True
            if c["trophy_regular_candidate"]:
                section_trophy_candidates[sk] = True

    for sk, is_trophy in section_trophy_candidates.items():
        if is_trophy and section_row_counts.get(sk, 0) == 1:
            section_regular_has_winner[sk] = True

    processed_rows: list[dict] = []
    for c in candidates:
        row = c["row"]
        sk = c["sec_group_key"]
        is_mini = c["is_mini"]
        raw_placement = c["raw_placement"]

        if is_mini:
            has_winner = False
            separation_reason = "mini_tournament"
            effective_placement: int | None = None
            is_champion = False
        elif section_regular_has_winner.get(sk, False):
            has_winner = True
            separation_reason = "regular_with_winner"
            if raw_placement is not None:
                effective_placement = raw_placement
            elif (
                c["line_has_winner"]
                or (c["sec_has_winner"] and section_row_counts[sk] == 1)
                or (c["trophy_regular_candidate"] and section_row_counts[sk] == 1)
            ):
                effective_placement = 1
            else:
                effective_placement = 8
            is_champion = effective_placement == 1
        else:
            has_winner = False
            separation_reason = "no_winner_declared"
            effective_placement = None
            is_champion = False

        raw_p_orig = row.get("participant_count")
        raw_p_display = "" if raw_p_orig is None or (isinstance(raw_p_orig, float) and math.isnan(raw_p_orig)) else str(raw_p_orig).strip()
        if raw_p_display.lower() == "nan":
            raw_p_display = ""
        parsed_p = parse_positive_int(raw_p_orig)
        if parsed_p is not None:
            effective_p = parsed_p
            p_estimated = False
        else:
            effective_p = default_participants
            p_estimated = True

        event_tier = detect_event_tier(c["event_name"], is_mini=is_mini)
        tier_label, base_points = EVENT_TIER_BASE_POINTS[event_tier]
        attendance_bonus = get_attendance_bonus(effective_p)
        attendance_bonus_strict = 0 if p_estimated else attendance_bonus
        mult = get_placement_multiplier(
            effective_placement, no_winner_multiplier=no_winner_multiplier
        )
        rating_points = max(1, _round_half_up((base_points + attendance_bonus) * mult))
        rating_points_strict = max(1, _round_half_up((base_points + attendance_bonus_strict) * mult))

        processed_rows.append({
            "tournament_category": "has_winner" if has_winner else "no_winner",
            "tournament_category_kr": "우승자 있는 대회" if has_winner else "우승자 없는 대회(미니·무우승)",
            "has_winner": has_winner,
            "is_mini_tournament": is_mini,
            "separation_reason": separation_reason,
            "section_index": c["sec_idx"],
            "season_key": get_season_key(c["tweet_date"]),
            "tweet_date": c["tweet_date"],
            "game_type": c["game_type"],
            "shop_name": str(row.get("shop_name") or "").strip(),
            "x_handle": str(row.get("x_handle") or "").strip(),
            "event_name": c["event_name"],
            "event_tier": event_tier,
            "event_tier_label": tier_label,
            "participant_count_raw": raw_p_display,
            "participant_count_effective": effective_p,
            "participant_count_estimated": p_estimated,
            "ranking_raw": c["raw_ranking"],
            "placement": effective_placement,
            "is_champion": is_champion,
            "player_name": c["player_name"],
            "deck_name": c["deck_name"],
            "base_points": base_points,
            "attendance_bonus": attendance_bonus,
            "placement_multiplier": mult,
            "rating_points": rating_points,
            "rating_points_no_est_bonus": rating_points_strict,
            "tweet_id": c["tid_s"],
            "tweet_text": c["tweet_text"],
        })

    all_df = pd.DataFrame(processed_rows)
    if all_df.empty:
        empty_ratings = _aggregate_player_ratings(all_df)
        return RatingProcessingResult(
            all_entries=all_df,
            with_winner=all_df.copy(),
            without_winner=all_df.copy(),
            ratings_with_winner=empty_ratings,
            ratings_without_winner=empty_ratings.copy(),
            ratings_combined=_aggregate_combined_ratings(all_df),
            dropped_noise_rows=dropped_noise,
            default_participants=default_participants,
        )

    all_df = all_df.sort_values(["tweet_date", "tweet_id", "section_index"], ascending=[False, False, True]).reset_index(drop=True)
    with_winner_df = all_df[all_df["has_winner"]].reset_index(drop=True)
    without_winner_df = all_df[~all_df["has_winner"]].reset_index(drop=True)

    return RatingProcessingResult(
        all_entries=all_df,
        with_winner=with_winner_df,
        without_winner=without_winner_df,
        ratings_with_winner=_aggregate_player_ratings(with_winner_df),
        ratings_without_winner=_aggregate_player_ratings(without_winner_df),
        ratings_combined=_aggregate_combined_ratings(all_df),
        dropped_noise_rows=dropped_noise,
        default_participants=default_participants,
    )


def export_rating_outputs(result: RatingProcessingResult, out_dir: Path) -> dict[str, Path]:
    """Write separated CSV files and a multi-sheet summary Excel workbook (formula-safe)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {
        "all_entries": out_dir / "all_entries_rated.csv",
        "with_winner": out_dir / "tournaments_with_winner.csv",
        "without_winner": out_dir / "tournaments_without_winner.csv",
        "ratings_with_winner": out_dir / "player_ratings_with_winner.csv",
        "ratings_without_winner": out_dir / "player_ratings_without_winner.csv",
        "ratings_combined": out_dir / "player_ratings_combined.csv",
        "workbook": out_dir / "marineford_ratings_workbook.xlsx",
    }

    safe_all = _sanitize_export_df(result.all_entries)
    safe_with = _sanitize_export_df(result.with_winner)
    safe_without = _sanitize_export_df(result.without_winner)
    safe_r_with = _sanitize_export_df(result.ratings_with_winner)
    safe_r_without = _sanitize_export_df(result.ratings_without_winner)
    safe_r_comb = _sanitize_export_df(result.ratings_combined)

    safe_all.to_csv(paths["all_entries"], index=False, encoding="utf-8-sig")
    safe_with.to_csv(paths["with_winner"], index=False, encoding="utf-8-sig")
    safe_without.to_csv(paths["without_winner"], index=False, encoding="utf-8-sig")
    safe_r_with.to_csv(paths["ratings_with_winner"], index=False, encoding="utf-8-sig")
    safe_r_without.to_csv(paths["ratings_without_winner"], index=False, encoding="utf-8-sig")
    safe_r_comb.to_csv(paths["ratings_combined"], index=False, encoding="utf-8-sig")

    summary_rows = [
        {"항목": "전체 정제 입상 기록", "건수": len(result.all_entries)},
        {"항목": "우승자 있는 대회 기록", "건수": len(result.with_winner)},
        {"항목": "우승자 없는 대회 기록 (미니·무우승)", "건수": len(result.without_winner)},
        {
            "항목": "  └ 미니대회·교류회 분류",
            "건수": int((result.all_entries["separation_reason"] == "mini_tournament").sum()) if not result.all_entries.empty else 0,
        },
        {
            "항목": "  └ 우승 표기 없는 일반 입상",
            "건수": int((result.all_entries["separation_reason"] == "no_winner_declared").sum()) if not result.all_entries.empty else 0,
        },
        {
            "항목": f"참가자 미기재 → {result.default_participants}명 기본 적용 건수",
            "건수": int(result.all_entries["participant_count_estimated"].sum()) if not result.all_entries.empty else 0,
        },
        {
            "항목": "참가자 실제 기재 건수",
            "건수": int((~result.all_entries["participant_count_estimated"]).sum()) if not result.all_entries.empty else 0,
        },
        {"항목": "제외된 비정상/노이즈 행", "건수": result.dropped_noise_rows},
        {"항목": "우승자 있는 대회 고유 선수 수", "건수": len(result.ratings_with_winner)},
        {"항목": "우승자 없는 대회 고유 선수 수", "건수": len(result.ratings_without_winner)},
        {"항목": "전체 통합 고유 선수 수", "건수": len(result.ratings_combined)},
    ]
    summary_df = pd.DataFrame(summary_rows)

    with pd.ExcelWriter(paths["workbook"], engine="openpyxl") as writer:
        summary_df.to_excel(writer, sheet_name="요약", index=False)
        safe_r_with.to_excel(writer, sheet_name="우승자있는대회_레이팅", index=False)
        safe_r_without.to_excel(writer, sheet_name="미니_무우승_레이팅", index=False)
        safe_r_comb.to_excel(writer, sheet_name="전체통합_레이팅", index=False)
        safe_with.drop(columns=["tweet_text"], errors="ignore").to_excel(
            writer, sheet_name="우승자있는대회_원본", index=False
        )
        safe_without.drop(columns=["tweet_text"], errors="ignore").to_excel(
            writer, sheet_name="미니_무우승_원본", index=False
        )

    return paths
