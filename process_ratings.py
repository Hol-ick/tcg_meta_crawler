"""CLI entry point to prepare rated winning-deck datasets split by winner presence.

Usage:
    python process_ratings.py --input output/ --out-dir processed/
    python process_ratings.py --input output/results_20261219.csv --default-participants 8
"""

from __future__ import annotations

import argparse
import io as _io
import logging
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.analytics.rating_processor import (
    DEFAULT_NO_WINNER_MULTIPLIER,
    DEFAULT_PARTICIPANTS,
    export_rating_outputs,
    process_winning_decks,
)

if hasattr(sys.stdout, "buffer"):
    sys.stdout = _io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = _io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("process_ratings")


def _load_input_csvs(input_path: Path) -> pd.DataFrame:
    if input_path.is_file():
        files = [input_path]
    elif input_path.is_dir():
        files = sorted(input_path.glob("results_*.csv"))
    else:
        raise FileNotFoundError(f"Input path not found: {input_path}")

    if not files:
        raise FileNotFoundError(f"No results_*.csv files found in {input_path}")

    frames = []
    for f in files:
        df = pd.read_csv(f, encoding="utf-8-sig", dtype=str)
        frames.append(df)
        logger.info("Loaded %s (%d rows)", f.name, len(df))
    return pd.concat(frames, ignore_index=True)


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Compute Marineford ratings (default 8 players when unspecified) "
        "and split tournaments with vs without a winner."
    )
    ap.add_argument(
        "--input",
        default="output",
        help="CSV file or directory containing results_*.csv (default: output/)",
    )
    ap.add_argument(
        "--out-dir",
        default="processed",
        help="Destination directory for rated CSVs and Excel workbook (default: processed/)",
    )
    ap.add_argument(
        "--default-participants",
        type=int,
        default=DEFAULT_PARTICIPANTS,
        help="Participant count assumed when unspecified (default: 8)",
    )
    ap.add_argument(
        "--no-winner-multiplier",
        type=float,
        default=DEFAULT_NO_WINNER_MULTIPLIER,
        help="Placement multiplier for mini/no-winner tournament entries (default: 0.35)",
    )
    args = ap.parse_args()

    raw_df = _load_input_csvs(Path(args.input))
    result = process_winning_decks(
        raw_df,
        default_participants=args.default_participants,
        no_winner_multiplier=args.no_winner_multiplier,
    )
    paths = export_rating_outputs(result, Path(args.out_dir))

    print()
    print("=" * 64)
    print("  Marineford Rating & Tournament Separation Complete")
    print(f"  Total valid entries       : {len(result.all_entries)}")
    print(f"  With winner (regular)     : {len(result.with_winner)}")
    print(f"  Without winner (mini/etc) : {len(result.without_winner)}")
    if not result.all_entries.empty:
        est_cnt = int(result.all_entries["participant_count_estimated"].sum())
        act_cnt = len(result.all_entries) - est_cnt
        print(f"  Participants actual/est(8): {act_cnt} actual / {est_cnt} defaulted to {args.default_participants}")
    print(f"  Dropped noise rows        : {result.dropped_noise_rows}")
    print(f"  Excel workbook            : {paths['workbook']}")
    print("=" * 64)
    print()


if __name__ == "__main__":
    main()
