"""
Marineford TCG parser validation script.

Crawls @Marineford_TCG, runs each tweet through both the LLM parser
and the regex parser, and prints a side-by-side comparison so you can
verify accuracy before committing to a full pipeline run.

Usage (from project root, with venv active):
    python tests/test_marineford_parser.py
    python tests/test_marineford_parser.py --max-tweets 5
    python tests/test_marineford_parser.py --no-headless      # show browser
    python tests/test_marineford_parser.py --skip-crawl       # parse offline samples
"""

import sys
import asyncio
import argparse
import textwrap
from pathlib import Path
from datetime import date

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.crawler.playwright_crawler import PlaywrightCrawler, TweetData
from src.parser.llm_parser import LLMParser
from src.parser.tweet_parser import TweetParser
from src.parser.normalizer import DeckNormalizer

TARGET_HANDLE = "Marineford_TCG"

# ──────────────────────────────────────────────
#  Offline sample tweets for --skip-crawl mode
#  Replace these with real examples once you've
#  seen the actual tweet format from this account.
# ──────────────────────────────────────────────
OFFLINE_SAMPLES = [
    TweetData(
        tweet_id="sample_1",
        account=TARGET_HANDLE,
        text=(
            "【大会結果】\n"
            "3/8 遊戯王大会 (12名参加)\n"
            "優勝: 田中 - スネークアイ\n"
            "準優勝: 鈴木 - 炎王\n"
            "BEST4: 佐藤 - 天盃龍\n"
            "BEST4: 山田 - キメラフレシア\n"
            "#遊戯王 #Marineford"
        ),
        date="2026-03-08T10:00:00.000Z",
    ),
    TweetData(
        tweet_id="sample_2",
        account=TARGET_HANDLE,
        text=(
            "本日も大会開催しました！\n"
            "参加者8名\n"
            "1位 太郎 スネアイ\n"
            "2位 次郎 ライゼ\n"
            "3位 三郎 センチュリオン"
        ),
        date="2026-03-01T15:30:00.000Z",
    ),
    TweetData(
        tweet_id="sample_3",
        account=TARGET_HANDLE,
        text="本日は営業時間変更のお知らせです。通常通り18:00より開店します。",
        date="2026-03-05T09:00:00.000Z",
    ),
]

DIVIDER = "─" * 64
THICK_DIVIDER = "═" * 64


# ──────────────────────────────────────────────
#  Crawl
# ──────────────────────────────────────────────
async def _crawl(max_tweets: int, headless: bool) -> list[TweetData]:
    crawler = PlaywrightCrawler(
        headless=headless,
        min_delay=4,
        max_delay=9,
    )
    results = await crawler.crawl_multiple([TARGET_HANDLE], max_tweets)
    return results.get(TARGET_HANDLE, [])


def crawl_sync(max_tweets: int, headless: bool) -> list[TweetData]:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_crawl(max_tweets, headless))
    finally:
        loop.close()


# ──────────────────────────────────────────────
#  Formatting helpers
# ──────────────────────────────────────────────
def _fmt_results(parsed_results, normalizer: DeckNormalizer) -> str:
    if not parsed_results:
        return "  (no results extracted)"
    lines = []
    for r in parsed_results:
        norm, conf = normalizer.normalize(r.deck_name_raw)
        conf_tag = f"{conf:.0f}%" if conf > 0 else "no match"
        player = f" [{r.player_name}]" if r.player_name else ""
        lines.append(
            f"  {r.ranking:10s}{player} | raw: '{r.deck_name_raw}'"
            f" → normalized: '{norm}' ({conf_tag})"
        )
    return "\n".join(lines)


def print_tweet_analysis(
    i: int,
    total: int,
    tw: TweetData,
    llm: LLMParser,
    regex: TweetParser,
    normalizer: DeckNormalizer,
):
    tweet_date = None
    if tw.date:
        try:
            from datetime import datetime
            tweet_date = datetime.fromisoformat(
                tw.date.replace("Z", "+00:00")
            ).date()
        except ValueError:
            pass

    print(f"\n{DIVIDER}")
    print(f"Tweet {i}/{total}  |  ID: {tw.tweet_id or 'N/A'}  |  Date: {tweet_date or 'N/A'}")
    print(DIVIDER)
    # Wrap long text
    wrapped = textwrap.fill(tw.text, width=60, subsequent_indent="  ")
    print(f"Text:\n  {wrapped}")

    # ── Regex parser ──
    r = regex.parse(tw.text, tweet_date=tweet_date)
    print(f"\n[REGEX]  is_tournament={r.is_tournament}"
          f"  |  participants={r.participant_count}  |  date={r.tournament_date}")
    print(_fmt_results(r.results, normalizer))

    # ── LLM parser ──
    if llm.is_available:
        l = llm.parse(tw.text, tweet_date=tweet_date)
        print(f"\n[LLM]    is_tournament={l.is_tournament}"
              f"  |  participants={l.participant_count}  |  date={l.tournament_date}")
        print(_fmt_results(l.results, normalizer))

        # Agreement check
        regex_is_t = r.is_tournament
        llm_is_t = l.is_tournament
        if regex_is_t == llm_is_t:
            print(f"\n  [OK] Both parsers agree: is_tournament={regex_is_t}")
        else:
            print(f"\n  [MISMATCH] regex={regex_is_t}, llm={llm_is_t} — manual review needed")
    else:
        print("\n[LLM]    DISABLED (set OPENAI_API_KEY to enable)")


# ──────────────────────────────────────────────
#  Main
# ──────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(
        description="Validate parser accuracy on @Marineford_TCG tweets."
    )
    ap.add_argument("--max-tweets", type=int, default=10,
                    help="Number of tweets to crawl (default: 10)")
    ap.add_argument("--headless", dest="headless", action="store_true", default=True,
                    help="Run browser in headless mode (default)")
    ap.add_argument("--no-headless", dest="headless", action="store_false",
                    help="Show browser window (useful for debugging)")
    ap.add_argument("--skip-crawl", action="store_true",
                    help="Skip live crawl and use offline sample tweets instead")
    args = ap.parse_args()

    # Init parsers
    llm = LLMParser()
    regex_parser = TweetParser()
    normalizer = DeckNormalizer(str(PROJECT_ROOT / "config" / "deck_aliases.yaml"))

    print(f"\n{THICK_DIVIDER}")
    print(f"  Marineford TCG — Parser Validation")
    print(f"  Target  : @{TARGET_HANDLE}")
    print(f"  LLM     : {'ENABLED (' + llm.model + ')' if llm.is_available else 'DISABLED (no OPENAI_API_KEY)'}")
    print(f"  Mode    : {'offline samples' if args.skip_crawl else 'live crawl'}")
    print(f"{THICK_DIVIDER}")

    # Collect tweets
    if args.skip_crawl:
        tweets = OFFLINE_SAMPLES
        print(f"\nUsing {len(tweets)} offline sample tweets.\n")
    else:
        print(f"\nCrawling @{TARGET_HANDLE} (max={args.max_tweets}, headless={args.headless})...")
        tweets = crawl_sync(args.max_tweets, args.headless)
        if not tweets:
            print(
                "\n[WARN] 0 tweets collected.\n"
                "  Possible causes:\n"
                "  1. X is showing a login wall (session not saved yet)\n"
                "  2. Bot detection triggered — wait and retry\n"
                "  3. The account handle may have changed\n"
                "\n  Tip: run with --no-headless to see the browser and diagnose."
            )
            print("\nFalling back to offline samples for parser validation...")
            tweets = OFFLINE_SAMPLES
        else:
            print(f"Collected {len(tweets)} tweets.\n")

    # Analyse each tweet
    tournament_regex = 0
    tournament_llm = 0
    mismatches = 0

    for i, tw in enumerate(tweets, 1):
        print_tweet_analysis(i, len(tweets), tw, llm, regex_parser, normalizer)

        r = regex_parser.parse(tw.text)
        if r.is_tournament:
            tournament_regex += 1
        if llm.is_available:
            l = llm.parse(tw.text)
            if l.is_tournament:
                tournament_llm += 1
            if r.is_tournament != l.is_tournament:
                mismatches += 1

    # Summary
    print(f"\n{THICK_DIVIDER}")
    print(f"  Summary")
    print(f"  Total tweets  : {len(tweets)}")
    print(f"  Regex detected: {tournament_regex} tournament tweets")
    if llm.is_available:
        print(f"  LLM detected  : {tournament_llm} tournament tweets")
        print(f"  Mismatches    : {mismatches}")
        if mismatches:
            print("  [ACTION] Review mismatched tweets above and update")
            print("           deck_aliases.yaml or the LLM system prompt.")
    print(f"{THICK_DIVIDER}\n")


if __name__ == "__main__":
    main()
