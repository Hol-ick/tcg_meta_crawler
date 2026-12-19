"""Unit tests for Marineford rating computation and winner/no-winner tournament separation."""

import sys
import tempfile
import unittest
from pathlib import Path

import openpyxl
import pandas as pd

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.analytics.rating_processor import (
    export_rating_outputs,
    get_attendance_bonus,
    parse_placement,
    parse_positive_int,
    process_winning_decks,
)
from src.parser.tweet_parser import TweetParser


class RatingProcessorTests(unittest.TestCase):
    def test_attendance_bonus_and_strict_parsing(self):
        self.assertEqual(get_attendance_bonus(5), 0)
        self.assertEqual(get_attendance_bonus(7), 0)
        self.assertEqual(get_attendance_bonus(8), 8)
        self.assertEqual(get_attendance_bonus(16), 16)
        self.assertEqual(get_attendance_bonus(32), 24)
        self.assertEqual(get_attendance_bonus(128), 40)
        self.assertEqual(get_attendance_bonus(256), 40)

        # Strict participant parser rejects 0, negatives, floats, inf
        self.assertEqual(parse_positive_int("8"), 8)
        self.assertEqual(parse_positive_int("16명"), 16)
        self.assertIsNone(parse_positive_int("0"))
        self.assertIsNone(parse_positive_int("-5"))
        self.assertIsNone(parse_positive_int("-16명"))
        self.assertIsNone(parse_positive_int("8.9"))
        self.assertIsNone(parse_positive_int(float("inf")))

        # Placement parser ignores '1부' prefix and rejects '우승자 없음'
        self.assertEqual(parse_placement("1부 3위"), 3)
        self.assertEqual(parse_placement("준우승"), 2)
        self.assertEqual(parse_placement("TOP 8"), 8)
        self.assertIsNone(parse_placement("우승자 없음"))

    def test_mixed_sections_winner_separation_combined_ratings_and_formula_escape(self):
        mixed_tweet = (
            "2026.11.27 #유희왕\n"
            "🏆 일본판 미니대회 1부 (5인)\n"
            "우승 · 최승한 님의 《낙인》\n"
            "🏆 공인샵 토너먼트 (16인)\n"
            "우승 · 김우승 님의 《킬러튠》\n"
            "준우승 · =SUM(A1) 님의 《섬도희》\n"
        )
        no_win_tweet = (
            "2026.12.18 #니벨아레나\n"
            "🏆 발매기념 대회\n"
            "입상 · 김우승 님의 《자황 니키》\n"
        )
        # Note: player named '김우승' in a no-winner tweet must NOT falsely trigger winner detection!
        df = pd.DataFrame([
            # Section 0: Mini tournament (5 players) -> no_winner, 20*0.35 = 7
            {
                "game_type": "유희왕",
                "tweet_id": "2001",
                "tweet_date": "2026-11-27",
                "participant_count": "5",
                "ranking": "우승",
                "player_name": "최승한",
                "deck_name_raw": "낙인",
                "deck_name_normalized": "낙인",
                "tweet_text": mixed_tweet,
            },
            # Section 1: Regular store tournament (16 players), winner -> with_winner, (35+16)*1.0 = 51
            {
                "game_type": "유희왕",
                "tweet_id": "2001",
                "tweet_date": "2026-11-27",
                "participant_count": "16",
                "ranking": "",
                "player_name": "김우승",
                "deck_name_raw": "킬러튠",
                "deck_name_normalized": "킬러튠",
                "tweet_text": mixed_tweet,
            },
            # Duplicate of 김우승 with extra spaces -> must dedup and NOT double-count!
            {
                "game_type": "유희왕",
                "tweet_id": "2001",
                "tweet_date": "2026-11-27",
                "participant_count": "16",
                "ranking": "",
                "player_name": "  김우승  ",
                "deck_name_raw": "킬러튠",
                "deck_name_normalized": "킬러튠",
                "tweet_text": mixed_tweet,
            },
            # Section 1 runner-up with Excel formula name -> with_winner, (35+16)*0.75 = 38.25 -> 38
            {
                "game_type": "유희왕",
                "tweet_id": "2001",
                "tweet_date": "2026-11-27",
                "participant_count": "16",
                "ranking": "준우승",
                "player_name": "=SUM(A1)",
                "deck_name_raw": "섬도희",
                "deck_name_normalized": "섬도희",
                "tweet_text": mixed_tweet,
            },
            # Separate no-winner tweet for 김우승 with missing participants -> default 8 (+8), store(35)+8=43*0.35=15.05->15
            {
                "game_type": "니벨아레나",
                "tweet_id": "2002",
                "tweet_date": "2026-12-18",
                "participant_count": "",
                "ranking": "",
                "player_name": "김우승",
                "deck_name_raw": "자황 니키",
                "deck_name_normalized": "자황 니키",
                "tweet_text": no_win_tweet,
            },
        ])

        res = process_winning_decks(df)
        self.assertEqual(len(res.all_entries), 4)
        self.assertEqual(len(res.with_winner), 2)
        self.assertEqual(len(res.without_winner), 2)

        # Verify section isolation inside tweet 2001
        t2001 = res.all_entries[res.all_entries["tweet_id"] == "2001"]
        choi = t2001[t2001["player_name"] == "최승한"].iloc[0]
        kim_win = t2001[t2001["player_name"] == "김우승"].iloc[0]
        formula_p = t2001[t2001["player_name"] == "=SUM(A1)"].iloc[0]

        self.assertFalse(choi["has_winner"])
        self.assertEqual(choi["separation_reason"], "mini_tournament")
        self.assertEqual(int(choi["rating_points"]), 7)

        # Multi-row section with winner line must award placement=1 to the actual winner!
        self.assertTrue(kim_win["has_winner"])
        self.assertTrue(kim_win["is_champion"])
        self.assertEqual(int(kim_win["placement"]), 1)
        self.assertEqual(int(kim_win["rating_points"]), 51)

        self.assertTrue(formula_p["has_winner"])
        self.assertFalse(formula_p["is_champion"])
        self.assertEqual(int(formula_p["rating_points"]), 38)

        # Verify '김우승' in no_win_tweet was NOT falsely treated as winner
        t2002 = res.all_entries[res.all_entries["tweet_id"] == "2002"].iloc[0]
        self.assertFalse(t2002["has_winner"])
        self.assertEqual(t2002["separation_reason"], "no_winner_declared")
        self.assertEqual(int(t2002["participant_count_effective"]), 8)
        self.assertEqual(int(t2002["rating_points"]), 15)

        # Verify ratings_combined actually sums with_winner (51) + without_winner (15) = 66
        kim_comb = res.ratings_combined[res.ratings_combined["player_name"] == "김우승"].iloc[0]
        self.assertEqual(int(kim_comb["with_winner_points"]), 51)
        self.assertEqual(int(kim_comb["without_winner_points"]), 15)
        self.assertEqual(int(kim_comb["total_points"]), 66)
        self.assertEqual(int(kim_comb["wins"]), 1)

        # Verify formula escaping & actual values in exported Excel workbook
        with tempfile.TemporaryDirectory() as td:
            paths = export_rating_outputs(res, Path(td))
            wb = openpyxl.load_workbook(paths["workbook"], data_only=False)
            ws_with = wb["우승자있는대회_레이팅"]
            names = [row[1] for row in ws_with.iter_rows(min_row=2, values_only=True)]
            self.assertIn("'=SUM(A1)", names)
            ws_sum = wb["요약"]
            summary_map = {row[0]: row[1] for row in ws_sum.iter_rows(min_row=2, values_only=True)}
            self.assertEqual(summary_map["전체 정제 입상 기록"], 4)
            self.assertEqual(summary_map["우승자 있는 대회 기록"], 2)
            self.assertEqual(summary_map["우승자 없는 대회 기록 (미니·무우승)"], 2)

    def test_validation_rejects_non_positive_multiplier_and_mismatched_brackets(self):
        with self.assertRaises(ValueError):
            process_winning_decks(pd.DataFrame(), no_winner_multiplier=-0.5)

        tp = TweetParser()
        # Mismatched bracket [6인) must NOT parse participant count; valid [6인] must parse 6
        bad = tp.parse("『성수 카드공방』 #원피스카드게임 입상\n🏆 리미티드 배틀 [6인) ▶ 【뻘탱】 님의 《적녹 클리크》")
        self.assertIsNone(bad.results[0].participant_count)
        good = tp.parse("『성수 카드공방』 #원피스카드게임 입상\n🏆 리미티드 배틀 [6인] ▶ 【뻘탱】 님의 《적녹 클리크》")
        self.assertEqual(good.results[0].participant_count, 6)


if __name__ == "__main__":
    unittest.main()
