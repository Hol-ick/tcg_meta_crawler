#!/usr/bin/env python3
"""CLI entrypoint for syncing processed Marineford/CardGombang rating CSV to Community Supabase DB.

Default mode is dry-run (reads live DB, writes backup/plan/review/rollback SQL, makes ZERO writes).
Pass `--apply` to execute batched idempotent inserts with readback verification.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from src.integrations.community_db_sync import execute_community_sync


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync processed winning-deck ratings to CardGombang/Marineford Community Supabase DB.",
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=Path("processed/all_entries_rated.csv"),
        help="Input processed CSV path (default: processed/all_entries_rated.csv)",
    )
    parser.add_argument(
        "--archives-dir",
        type=Path,
        default=Path("data/archives"),
        help="Archives directory with *.jsonl files for media URL hydration (default: data/archives)",
    )
    parser.add_argument(
        "--env",
        type=Path,
        default=None,
        help="Path to .env file containing KIOSK_SUPABASE_URL and KIOSK_SUPABASE_SERVER_KEY",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory for backup, plan, review, rollback SQL, and receipt artifacts",
    )
    parser.add_argument(
        "--store-slug",
        default="marineford",
        help="Target store slug in platform.stores (default: marineford)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute live DB insert (default is dry-run with zero writes)",
    )
    parser.add_argument(
        "--only-with-winner",
        action="store_true",
        help="Exclude no_winner/mini entries entirely",
    )
    parser.add_argument(
        "--stage-no-winner",
        action="store_true",
        help="Keep no_winner/mini entries unpublished (publication_enabled=false, placement=None); default publishes them into ratings",
    )
    parser.add_argument(
        "--ensure-games",
        action="store_true",
        help="Register additional catalog TCGs (Vanguard, Hololive OCG, Shadowverse Evolve, Riftbound, Gundam, Ultraman, Grand Archive, Pokemon) in platform.games",
    )
    parser.add_argument(
        "--no-publish",
        action="store_true",
        help="Keep ALL entries (both has_winner and no_winner) unpublished (publication_enabled=false)",
    )
    parser.add_argument(
        "--batch-id",
        default=None,
        help="Optional explicit import_batch identifier",
    )

    args = parser.parse_args(argv)
    receipt = execute_community_sync(
        csv_path=args.csv,
        archives_dir=args.archives_dir,
        env_path=args.env,
        output_dir=args.output_dir,
        store_slug=args.store_slug,
        apply=args.apply,
        publish_with_winner=not args.no_publish,
        publish_no_winner=(not args.stage_no_winner) and (not args.no_publish),
        include_no_winner=not args.only_with_winner,
        ensure_games=args.ensure_games,
        batch_id=args.batch_id,
    )
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
