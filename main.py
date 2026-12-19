"""
Marineford Collector -- CLI pipeline entry point

Crawls X (Twitter) tournament tweets, parses them with LLM or regex,
normalizes deck names, and appends results to a daily CSV file.

Usage (from project root, with venv active):
    python main.py
    python main.py --handle Marineford_TCG --max-tweets 30
    python main.py --no-llm --no-headless
    python main.py --all-tweets --out-dir data/raw

Output:
    output/results_YYYYMMDD.csv  -- one row per tournament result,
                                    appended each run, deduped by tweet_id.

CSV columns:
    tweet_id, crawled_at, shop_name, x_handle, tweet_date,
    ranking, player_name, deck_name_raw, deck_name_normalized,
    confidence_pct, parser_used, tweet_text
"""

import sys
import re
import csv
import asyncio
import logging
import argparse
import threading
from pathlib import Path
from datetime import datetime, date, timedelta

PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.crawler.playwright_crawler import PlaywrightCrawler, TweetData, SESSION_FILE
from src.crawler.file_importer import load_tweets_from_files
from src.crawler.x_api_crawler import XApiCrawler
from src.parser.llm_parser import LLMParser
from src.parser.tweet_parser import TweetParser, extract_game_type
from src.parser.normalizer import DeckNormalizer
from src.config_loader import load_shops

# ──────────────────────────────────────────────
#  Logging
# ──────────────────────────────────────────────
import io as _io
if hasattr(sys.stdout, "buffer"):
    sys.stdout = _io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = _io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("marineford")

# ──────────────────────────────────────────────
#  CSV schema
# ──────────────────────────────────────────────
CSV_COLUMNS = [
    "game_type",            # 게임 종목 (#해시태그 추출) -- 최우선 컬럼
    "tweet_id",
    "crawled_at",
    "shop_name",
    "x_handle",
    "tweet_date",
    "participant_count",    # 부별 참가 인원 (예: (16인) → 16, 없으면 공백)
    "ranking",
    "player_name",
    "deck_name_raw",
    "deck_name_normalized",
    "confidence_pct",
    "parser_used",
    "tweet_text",
]


# ──────────────────────────────────────────────
#  Async crawl wrapper (avoids event-loop conflicts)
# ──────────────────────────────────────────────
def _crawl_in_thread(
    handles: list[str],
    max_tweets: int,
    headless: bool,
    since_date: date | None = None,
    until_date: date | None = None,
    chunk_days: int = 7,
) -> dict[str, list[TweetData]]:
    """
    Run the async crawl on a dedicated thread with a fresh event loop.

    This avoids RuntimeError when an outer event loop is already running
    (e.g. in Jupyter or frameworks that own the loop).

    since_date / until_date:
        When set, X's since:/until: search operators are injected into the
        query URL so the server filters by date before returning results.
        since_date also becomes cutoff_date inside the crawler for early
        scroll termination as a secondary safety net.

    chunk_days:
        Split the date range into windows of this many days so each chunk
        stays within X's scroll depth limit (~200–400 tweets per query).
        Pass 0 to disable chunking and issue a single query (not recommended
        for ranges longer than chunk_days days).
    """
    result: dict[str, list[TweetData]] = {}
    error_holder: list[Exception] = []

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            crawler = PlaywrightCrawler(
                headless=headless,
                min_delay=4,
                max_delay=9,
                since_date=since_date,
                until_date=until_date,
            )
            result.update(
                loop.run_until_complete(
                    crawler.crawl_multiple(handles, max_tweets, chunk_days)
                )
            )
        except Exception as e:
            error_holder.append(e)
        finally:
            loop.close()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join()

    if error_holder:
        raise error_holder[0]
    return result


# ──────────────────────────────────────────────
#  Dedup helpers
# ──────────────────────────────────────────────
def _load_seen_ids(out_dir: Path) -> set[str]:
    """
    Scan all results_*.csv files in out_dir and return the set of
    tweet_ids already written there.

    Only non-empty IDs are tracked -- tweets without a parseable
    tweet_id are never skipped on account of being "seen".
    """
    seen: set[str] = set()
    for csv_file in sorted(out_dir.glob("results_*.csv")):
        try:
            with open(csv_file, "r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    tid = row.get("tweet_id", "").strip()
                    if tid:
                        seen.add(tid)
        except Exception as e:
            logger.warning("Could not read %s for dedup: %s", csv_file.name, e)
    return seen


# ──────────────────────────────────────────────
#  Date helper
# ──────────────────────────────────────────────
def _tweet_date_str(tw: TweetData) -> str:
    """
    Convert TweetData.date (ISO-8601 string from X's API, e.g.
    '2026-03-08T10:00:00.000Z') to a plain YYYY-MM-DD string.
    Returns '' on failure.
    """
    if not tw.date:
        return ""
    try:
        return (
            datetime.fromisoformat(tw.date.replace("Z", "+00:00"))
            .date()
            .isoformat()
        )
    except ValueError:
        # Best-effort fallback: take the first 10 characters
        return tw.date[:10] if len(tw.date) >= 10 else tw.date


# ──────────────────────────────────────────────
#  Core processing loop
# ──────────────────────────────────────────────
def _process_tweets(
    tweets: list[TweetData],
    shop_name: str,
    x_handle: str,
    llm: LLMParser,
    regex: TweetParser,
    normalizer: DeckNormalizer,
    seen_ids: set[str],
    writer: csv.DictWriter,
    all_tweets: bool,
    use_llm: bool,
) -> tuple[int, int, int]:
    """
    Parse each tweet and write qualifying rows to the CSV writer.

    Strategy:
      - Tournament tweets with parsed results : one row per result
      - Tournament tweets with no parsed results : one row, result fields blank
      - Non-tournament tweets                 : skip unless --all-tweets

    Returns:
        (new_tweet_count, tournament_tweet_count, result_row_count)
    """
    new_count = 0
    tournament_count = 0
    result_count = 0
    crawled_at = datetime.now().isoformat(timespec="seconds")

    for tw in tweets:
        # ── Dedup ──
        tid = (tw.tweet_id or "").strip()
        if tid and tid in seen_ids:
            logger.debug("Skip duplicate tweet_id=%s", tid)
            continue
        if tid:
            seen_ids.add(tid)   # register so later tweets in this batch are deduped too

        new_count += 1

        # ── Resolve tweet date ──
        tweet_date_s = _tweet_date_str(tw)
        try:
            tweet_date_obj = date.fromisoformat(tweet_date_s) if tweet_date_s else None
        except ValueError:
            tweet_date_obj = None

        # ── Parse ──
        if use_llm and llm.is_available:
            parsed = llm.parse(tw.text, tweet_date=tweet_date_obj)
            parser_used = "llm"
        else:
            parsed = regex.parse(tw.text, tweet_date=tweet_date_obj)
            parser_used = "regex"

        if parsed.is_tournament:
            tournament_count += 1

        # ── Filter ──
        if not parsed.is_tournament and not all_tweets:
            continue

        # ── Write rows ──
        # game_type: prefer parser's result; fall back to direct hashtag scan.
        # The fallback matters when the LLM parser is used and its ParsedTournament
        # game_type field is empty (LLM doesn't extract game type from hashtags).
        game_type = parsed.game_type or extract_game_type(tw.text)

        base = {
            "game_type":  game_type,
            "tweet_id":   tid,
            "crawled_at": crawled_at,
            "shop_name":  shop_name,
            "x_handle":   x_handle,
            "tweet_date": tweet_date_s,
            "parser_used": parser_used,
            "tweet_text": tw.text,
        }

        if parsed.results:
            for r in parsed.results:
                norm, conf = normalizer.normalize(r.deck_name_raw)
                writer.writerow({
                    **base,
                    "participant_count":     r.participant_count if r.participant_count is not None else "",
                    "ranking":              r.ranking,
                    "player_name":          r.player_name,
                    "deck_name_raw":        r.deck_name_raw,
                    "deck_name_normalized": norm,
                    "confidence_pct":       f"{conf:.1f}",
                })
                result_count += 1
        else:
            # Tournament detected but no results extracted (or all-tweets mode)
            writer.writerow({
                **base,
                "participant_count":     "",
                "ranking":              "",
                "player_name":          "",
                "deck_name_raw":        "",
                "deck_name_normalized": "",
                "confidence_pct":       "",
            })

    return new_count, tournament_count, result_count


# ──────────────────────────────────────────────
#  Login helper
# ──────────────────────────────────────────────
def _do_login() -> None:
    """
    Open a non-headless browser, wait for the user to log in manually
    to X (Twitter), then save the session cookie to SESSION_FILE.
    Crawling is NOT performed.

    Why a separate mode rather than just --no-headless?
      crawl_multiple() closes the browser right after scraping and does
      not let the user interact first.  Login requires keyboard time,
      and the session must be settled (home page loaded) before saving.
    """
    error_holder: list[Exception] = []
    login_ok: list[bool] = [False]

    def _run() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            crawler = PlaywrightCrawler(headless=False)
            login_ok[0] = bool(loop.run_until_complete(crawler.login_and_save_session()))
        except Exception as e:
            error_holder.append(e)
        finally:
            loop.close()

    had_existing_session = SESSION_FILE.exists()
    print()
    print("=" * 60)
    print("  LOGIN MODE")
    print("  A Chrome window will open at x.com/i/flow/login.")
    print("  Complete login (email/username login recommended).")
    print("  The window will close and save automatically once /home loads.")
    print()
    if had_existing_session:
        print(f"  NOTE: Existing session at {SESSION_FILE}")
        print("        will be replaced ONLY if login succeeds.")
    print("=" * 60)
    print()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join()

    if error_holder:
        logger.error("Login flow failed: %s", error_holder[0])
        sys.exit(1)

    print()
    if login_ok[0] and SESSION_FILE.exists():
        print(f"  [OK] Session verified and saved to {SESSION_FILE}")
        print("  Run 'python main.py' (without --login) to start crawling.")
    else:
        if had_existing_session:
            print("  [WARN] Login was not completed. Existing session was preserved.")
        else:
            print("  [WARN] Login was not completed. No session file was created.")
        print("  Run --login again and sign in with email/username or phone.")
        print()
        sys.exit(1)
    print()


# ──────────────────────────────────────────────
#  Preprocessed Excel export
# ──────────────────────────────────────────────
def export_preprocessed_excel(out_file: Path) -> "Path | None":
    """
    Read the daily CSV and write a user-editable Excel workbook where each
    sheet corresponds to one game_type.

    Intended for manual deck-name correction before analyzer.py is run.

    Column policy:
      - Kept  : columns that help the user understand and fix data.
      - Kept  : deck_name_raw   — shows what the parser extracted.
      - Kept  : confidence_pct  — low score signals rows needing attention.
      - Kept  : tweet_text      — original source for verification.
      - Renamed: deck_name_normalized → deck_name  (the column to edit).
      - Dropped: parser_used   — pure internal system metadata.

    Sheet name safety (Excel hard limits):
      - Max 31 characters
      - Forbidden chars: \\ / * ? : [ ]

    Returns the Path of the written workbook, or None on failure / no data.
    Failures are logged as warnings and never crash the calling pipeline.
    """
    try:
        import pandas as pd
        import openpyxl  # noqa: F401 — used by pd.ExcelWriter engine="openpyxl"
    except ImportError as exc:
        logger.warning(
            "Preprocessed Excel export skipped — missing dependency: %s. "
            "Run: pip install pandas openpyxl",
            exc,
        )
        return None

    if not out_file.exists():
        return None

    try:
        df = pd.read_csv(out_file, encoding="utf-8-sig", dtype=str)
    except Exception as exc:
        logger.warning("Cannot read %s for Excel export: %s", out_file, exc)
        return None

    if df.empty:
        logger.info("No data in %s — skipping Excel export.", out_file.name)
        return None

    # ── Column selection and rename ──────────────────────────────────────
    # Ordered: most-edited columns (deck_name, ranking) near the front;
    # reference context (tweet_text) last so it doesn't crowd the view.
    KEEP_ORDER = [
        "game_type",
        "tweet_date",
        "shop_name",
        "participant_count",
        "player_name",
        "deck_name_normalized",  # → renamed to deck_name
        "tweet_text",
        "tweet_id",
    ]
    keep = [c for c in KEEP_ORDER if c in df.columns]
    df = df[keep].rename(columns={"deck_name_normalized": "deck_name"})

    # ── player_name / deck_name 둘 다 공란인 행 제거 (입상 기록 아님) ──────
    def _has_value(col: str) -> bool:
        if col not in df.columns:
            return False
        s = df[col]
        return s.notna() & (s.str.strip() != "")

    mask = _has_value("player_name") | _has_value("deck_name")
    df = df[mask].reset_index(drop=True)

    # ── Sheet name sanitizer ─────────────────────────────────────────────
    _BAD_CHARS = re.compile(r'[\\/*?:\[\]]')

    def _sheet_name(gt: str) -> str:
        cleaned = _BAD_CHARS.sub("_", str(gt)).strip()
        return (cleaned or "Unknown")[:31]   # Excel hard limit: 31 chars

    # ── Determine sheet groups ───────────────────────────────────────────
    gt_col = "game_type"
    game_types: list[str] = (
        sorted(df[gt_col].dropna().unique().tolist())
        if gt_col in df.columns else []
    )
    if not game_types:
        logger.warning("No game_type data — skipping Excel export.")
        return None

    # ── Write workbook ────────────────────────────────────────────────────
    excel_path = out_file.with_name(out_file.stem + "_preprocessed.xlsx")
    try:
        with pd.ExcelWriter(excel_path, engine="openpyxl") as writer:
            for gt in game_types:
                sname    = _sheet_name(gt)
                sheet_df = (
                    df[df[gt_col] == gt]
                    .drop(columns=[gt_col], errors="ignore")
                )
                # Sort newest-first for easier manual review.
                # tweet_date is a "YYYY-MM-DD" string — ISO 8601 sorts
                # correctly as plain text, so no datetime conversion needed.
                # na_position="last" keeps dateless rows at the bottom.
                if "tweet_date" in sheet_df.columns:
                    sheet_df = sheet_df.sort_values(
                        "tweet_date", ascending=False, na_position="last"
                    )
                sheet_df = sheet_df.reset_index(drop=True)
                if sheet_df.empty:
                    continue
                sheet_df.to_excel(writer, sheet_name=sname, index=False)

                # Auto column width; capped at 60 so tweet_text stays readable
                ws = writer.sheets[sname]
                for col in ws.columns:
                    max_len = max(
                        (len(str(cell.value)) for cell in col if cell.value is not None),
                        default=8,
                    )
                    ws.column_dimensions[col[0].column_letter].width = min(
                        max_len + 3, 60
                    )
    except Exception as exc:
        logger.warning("Preprocessed Excel export failed: %s", exc)
        return None

    logger.info("Preprocessed Excel → %s", excel_path)
    return excel_path


# ──────────────────────────────────────────────
#  Main
# ──────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(
        description="Marineford Collector -- crawl X (Twitter) tournament results to CSV.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python main.py\n"
            "  python main.py --handle Marineford_TCG --max-tweets 30\n"
            "  python main.py --from-file archive/tweets.jsonl --out-dir output\n"
            "  python main.py --use-x-api --handle Marineford_TCG --days 7\n"
            "  python main.py --no-llm --no-headless\n"
            "  python main.py --all-tweets --out-dir data/raw\n"
        ),
    )
    ap.add_argument(
        "--handle",
        metavar="HANDLE",
        help="Crawl a single X handle (overrides shops.yaml)",
    )
    ap.add_argument(
        "--max-tweets",
        type=int,
        default=20,
        help="Max tweets to collect per account (default: 20)",
    )
    ap.add_argument(
        "--no-llm",
        action="store_true",
        help="Force regex parser; ignore OPENAI_API_KEY",
    )
    ap.add_argument(
        "--headless",
        dest="headless",
        action="store_true",
        default=True,
        help="Run browser headless (default)",
    )
    ap.add_argument(
        "--no-headless",
        dest="headless",
        action="store_false",
        help="Show browser window (useful for debugging bot detection)",
    )
    ap.add_argument(
        "--out-dir",
        default="output",
        metavar="DIR",
        help="Output directory for CSV files (default: output/)",
    )
    ap.add_argument(
        "--all-tweets",
        action="store_true",
        help="Write ALL tweets to CSV, not just tournament results",
    )
    ap.add_argument(
        "--login",
        action="store_true",
        help=(
            "Open browser for manual X login and save session cookie. "
            "Run once before crawling. Skips all crawling."
        ),
    )
    ap.add_argument(
        "--since",
        metavar="YYMMDD",
        help=(
            "Collect tweets on or after this date (inclusive, UTC). "
            "Format: YYMMDD (e.g. 260101 for 2026-01-01). "
            "Injects since: into the X search URL - server-side filtering. "
            "Takes priority over --days."
        ),
    )
    ap.add_argument(
        "--until",
        metavar="YYMMDD",
        help=(
            "Collect tweets on or before this date (inclusive, UTC). "
            "Format: YYMMDD (e.g. 260131 for 2026-01-31). "
            "Injects until: into the X search URL - +1 day applied automatically "
            "because X's until: operator is exclusive. Takes priority over --days."
        ),
    )
    ap.add_argument(
        "--days",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Shorthand for --since (today-N) --until today (UTC). "
            "Ignored when --since or --until are explicitly provided."
        ),
    )
    ap.add_argument(
        "--from-file",
        action="append",
        dest="from_files",
        metavar="PATH",
        help=(
            "Import tweets from local JSONL/JSON/CSV archive file(s) instead of "
            "launching Playwright. Repeat --from-file to merge multiple archives."
        ),
    )
    ap.add_argument(
        "--include-retweets",
        action="store_true",
        help="Include retweets when using --from-file (excluded by default).",
    )
    ap.add_argument(
        "--use-x-api",
        action="store_true",
        help=(
            "Collect tweets using official X API v2 instead of Playwright. "
            "Requires X_BEARER_TOKEN (or TWITTER_BEARER_TOKEN) environment variable."
        ),
    )
    ap.add_argument(
        "--chunk-days",
        type=int,
        default=7,
        metavar="N",
        help=(
            "Split the date range into N-day windows to work around X's "
            "scroll-depth limit per query (~200-400 tweets max per search). "
            "Each chunk issues its own search URL and uses one shared browser "
            "page (no tab open/close overhead). Default: 7. "
            "Set to 0 to disable chunking (single query, not recommended for "
            "ranges longer than a week)."
        ),
    )
    args = ap.parse_args()

    # ── Login mode: save session and exit (no crawling) ──
    if args.login:
        _do_login()
        sys.exit(0)

    if args.from_files and args.use_x_api:
        logger.error("--from-file and --use-x-api cannot be combined.")
        sys.exit(2)

    # ── Resolve date range ──
    # Priority: --since/--until > --days > no filter.
    # Validation is done here with clear error messages so the user gets
    # a precise diagnosis before any browser launch overhead.
    since_date: date | None = None
    until_date: date | None = None

    def _parse_date_arg(s: str, flag: str) -> date:
        for fmt, label in [("%y%m%d", "YYMMDD"), ("%Y-%m-%d", "YYYY-MM-DD")]:
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                continue
        logger.error("%s: invalid date %r (expected YYMMDD, e.g. 260101)", flag, s)
        sys.exit(1)

    if args.since or args.until:
        if args.since:
            since_date = _parse_date_arg(args.since, "--since")
        if args.until:
            until_date = _parse_date_arg(args.until, "--until")
        # When --since is given without --until (e.g. run.bat left "To" blank),
        # default --until to today (UTC).  This gives the X search URL an
        # explicit upper bound and makes the banner display unambiguous.
        if until_date is None:
            from datetime import timezone
            until_date = datetime.now(timezone.utc).date()
        if since_date and since_date > until_date:
            logger.error(
                "--since (%s) must not be later than --until (%s)",
                since_date, until_date,
            )
            sys.exit(1)
    elif args.days is not None:
        from datetime import timezone
        today = datetime.now(timezone.utc).date()
        since_date = today - timedelta(days=args.days)
        until_date = today

    # ── Output file ──
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    today_str = date.today().strftime("%Y%m%d")
    out_file = out_dir / f"results_{today_str}.csv"

    # ── Load existing tweet IDs for dedup ──
    seen_ids = _load_seen_ids(out_dir)
    logger.info("Loaded %d seen tweet IDs from %s/", len(seen_ids), out_dir)

    # ── Resolve crawl targets ──
    if args.handle:
        shops = [{"name": args.handle, "x_handle": args.handle}]
    else:
        shops = load_shops()
        if not shops and not args.from_files:
            logger.error("No active shops found in config/shops.yaml -- aborting.")
            sys.exit(1)

    handles = [s["x_handle"] for s in shops]
    shop_map = {s["x_handle"]: s["name"] for s in shops}
    shop_map_lower = {k.lower(): v for k, v in shop_map.items()}
    default_handle = handles[0] if handles else "Marineford_TCG"

    # ── Init parsers ──
    llm = LLMParser()
    regex = TweetParser()
    normalizer = DeckNormalizer(str(PROJECT_ROOT / "config" / "deck_aliases.yaml"))
    use_llm = not args.no_llm

    # ── Determine source mode ──
    if args.from_files:
        source_mode = f"OFFLINE FILE ({len(args.from_files)} file(s))"
    elif args.use_x_api:
        source_mode = "OFFICIAL X API v2 (Bearer Token)"
    else:
        source_mode = f"PLAYWRIGHT (headless={args.headless})"

    # ── Resolve chunk count for banner ──
    chunk_days = args.chunk_days
    n_chunks: int | None = None
    if (
        not args.from_files
        and not args.use_x_api
        and chunk_days > 0
        and since_date is not None
        and until_date is not None
        and (until_date - since_date).days >= chunk_days
    ):
        span = (until_date - since_date).days + 1
        n_chunks = (span + chunk_days - 1) // chunk_days

    # ── Banner ──
    print()
    print("=" * 60)
    print("  Marineford Collector")
    print(f"  Source  : {source_mode}")
    if args.from_files:
        print(f"  Filter  : @{args.handle}" if args.handle else "  Filter  : all handles in file(s)")
    else:
        print(f"  Targets : {', '.join('@' + h for h in handles)}")
    if use_llm and llm.is_available:
        print(f"  LLM     : ENABLED ({llm.model})")
    else:
        print("  LLM     : DISABLED (set OPENAI_API_KEY to enable)")
    if since_date or until_date:
        since_s = since_date.isoformat() if since_date else "all time"
        until_s = until_date.isoformat() if until_date else "now"
        print(f"  Date    : {since_s} → {until_s}")
    if n_chunks is not None:
        print(f"  Chunks  : {n_chunks} × {chunk_days}-day window(s)")
    elif not args.from_files and not args.use_x_api and since_date and until_date:
        print(f"  Chunks  : disabled (range fits in a single query)")
    print(f"  Output  : {out_file}")
    print("=" * 60)
    print()

    # ── Collect tweets (offline file / official X API v2 / Playwright) ──
    try:
        if args.from_files:
            crawl_results = load_tweets_from_files(
                args.from_files,
                handle_filter=args.handle,
                default_handle="unknown",
                since_date=since_date,
                until_date=until_date,
                include_retweets=args.include_retweets,
            )
        elif args.use_x_api:
            logger.info(
                "Starting official X API v2 collection (max_tweets=%d, since=%s, until=%s)...",
                args.max_tweets, since_date, until_date,
            )
            api_crawler = XApiCrawler(
                since_date=since_date,
                until_date=until_date,
            )
            crawl_results = api_crawler.crawl_multiple(handles, args.max_tweets)
        else:
            logger.info(
                "Starting crawl (max_tweets=%d, headless=%s, since=%s, until=%s, chunk_days=%d)...",
                args.max_tweets, args.headless, since_date, until_date, chunk_days,
            )
            crawl_results = _crawl_in_thread(
                handles, args.max_tweets, args.headless, since_date, until_date,
                chunk_days,
            )
    except Exception as e:
        logger.error("Collection failed: %s", e)
        sys.exit(1)

    total_tweets = sum(len(v) for v in crawl_results.values())
    account_count = len(crawl_results)
    logger.info(
        "Collection complete: %d tweet(s) collected across %d account(s).",
        total_tweets, account_count,
    )

    if total_tweets == 0:
        print()
        print("[WARN] No tweets collected.")
        if args.from_files:
            print("  Check the input file format, --handle filter, or date range.")
        elif args.use_x_api:
            print("  No tweets matched the handle/date range via X API v2.")
        else:
            print("  Possible causes:")
            print("  1. X is showing a login wall -- session may be expired")
            print("  2. Bot detection triggered -- wait and retry later")
            print("  3. The account handle may have changed")
            print()
            print("  Tip: use --from-file <archive.jsonl> or --use-x-api as alternatives.")
        sys.exit(0)

    # ── Parse + write CSV ──
    is_new_file = not out_file.exists()
    grand_new = grand_tournament = grand_results = 0

    # utf-8-sig writes a BOM at the start of new files so Korean Excel
    # can open them without character garbling.
    # Existing files are appended with plain utf-8 -- writing BOM mid-file
    # would corrupt the CSV structure.
    csv_encoding = "utf-8-sig" if is_new_file else "utf-8"

    with open(out_file, "a", encoding=csv_encoding, newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        if is_new_file:
            writer.writeheader()

        for handle, tweets in crawl_results.items():
            shop_name = shop_map.get(handle) or shop_map_lower.get(handle.lower(), handle)
            logger.info(
                "Processing @%s: %d tweet(s) (shop=%s)",
                handle, len(tweets), shop_name,
            )

            new_c, tourn_c, result_c = _process_tweets(
                tweets=tweets,
                shop_name=shop_name,
                x_handle=handle,
                llm=llm,
                regex=regex,
                normalizer=normalizer,
                seen_ids=seen_ids,
                writer=writer,
                all_tweets=args.all_tweets,
                use_llm=use_llm,
            )
            grand_new += new_c
            grand_tournament += tourn_c
            grand_results += result_c

            logger.info(
                "@%s: %d new, %d tournament, %d result row(s) written.",
                handle, new_c, tourn_c, result_c,
            )

    # ── Export preprocessed Excel ──────────────────────────────────────────
    # Reads the freshly written CSV and splits it into per-game_type sheets
    # for manual deck-name correction before analyzer.py is run.
    pre_excel = export_preprocessed_excel(out_file)

    # ── Summary ──
    print()
    print("=" * 60)
    print("  Summary")
    print(f"  Accounts processed: {account_count}")
    print(f"  Tweets collected  : {total_tweets}")
    print(f"  New (deduped)     : {grand_new}")
    print(f"  Tournament tweets : {grand_tournament}")
    print(f"  Result rows added : {grand_results}")
    print(f"  Output file       : {out_file}")
    if pre_excel:
        print(f"  Preprocessed XLS  : {pre_excel}")
    print("=" * 60)
    print()


if __name__ == "__main__":
    main()
