"""Unit tests for expanded game detection, deck sanitization, space-variant unification, and URL handle extraction."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import analyzer
from src.crawler.file_importer import load_tweets_from_files
from src.parser.normalizer import DeckNormalizer, sanitize_deck_name
from src.parser.tweet_parser import TweetParser, extract_game_type


class GameDetectionAndParserTests(unittest.TestCase):
    def test_previously_unknown_games_are_classified(self):
        cases = [
            ("#섀도우버스이볼브 공인샵 토너먼트 결과", "섀도우버스이볼브"),
            ("#건담카드게임 뉴타입 챌린지 결과", "건담카드게임"),
            ("2026. 11. 19 (목) 홀로라이브 OCG 참가 인원: 6명", "홀로라이브OCG"),
            ("#울트라맨카드게임 갤럭시컵 결과", "울트라맨카드게임"),
            ("#그랜드아카이브 스탠다드 우승덱", "그랜드아카이브"),
            ("오늘의 대회 #コナンカード 우승", "코난카드게임"),
            ("리프트바운드 넥서스 나이트 결과", "리프트바운드"),
        ]
        for text, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(extract_game_type(text), expected)

    def test_late_2026_format_rejects_non_rank_prose_and_prevents_backward_participant_leak(self):
        tp = TweetParser()
        tweet = (
            "『카드킹덤 마린포드』\n"
            "2026. 11. 19 (목) 홀로라이브 OCG\n"
            "참가 인원: 6명\n\n"
            "🏆 먼슬리\n"
            "우승 · Sora_oto 님의 《황 라미 단》\n"
        )
        parsed = tp.parse(tweet)
        self.assertTrue(parsed.is_tournament)
        self.assertEqual(parsed.game_type, "홀로라이브OCG")
        self.assertEqual(parsed.participant_count, 6)
        self.assertEqual(len(parsed.results), 1)
        self.assertEqual(parsed.results[0].ranking, "우승")
        self.assertEqual(parsed.results[0].player_name, "Sora_oto")
        self.assertEqual(parsed.results[0].deck_name_raw, "황 라미 단")
        self.assertEqual(parsed.results[0].participant_count, 6)

        # Prose without a rank token must NOT trigger PLAIN_PLAYER_BRACKET_DECK_PAT
        promo = "대회 결과 안내: 오늘은 홍길동 님의 《신규 카드》를 소개합니다!"
        parsed_promo = tp.parse(promo)
        self.assertEqual(parsed_promo.results, [])

        # Participant declaration AFTER event A must NOT leak backward into event A
        multi = (
            "A대회\n"
            "우승 · 알파 님의 《덱A》\n"
            "B대회 참가 인원: 16명\n"
            "우승 · 베타 님의 《덱B》\n"
        )
        parsed_multi = tp.parse(multi)
        self.assertEqual(len(parsed_multi.results), 2)
        self.assertIsNone(parsed_multi.results[0].participant_count)
        self.assertEqual(parsed_multi.results[1].participant_count, 16)

    def test_emoji_sanitization_preserves_meaningful_symbols_and_tests_compact_matching(self):
        # Parser & normalizer both strip trophy emoji while keeping meaningful ★
        tp = TweetParser()
        parsed = tp.parse("#러시듀얼 대회\n1위 【유저】《프라임 로뎀🏆》")
        self.assertEqual(parsed.results[0].deck_name_raw, "프라임 로뎀")
        self.assertEqual(sanitize_deck_name("★스타★🏆"), "★스타★")

        # Exercise compact-key matching (confidence == 98.0) with a spacing variant NOT verbatim in YAML
        norm = DeckNormalizer(str(PROJECT_ROOT / "config" / "deck_aliases.yaml"))
        deck, conf = norm.normalize("미츠루기라이 제올")
        self.assertEqual(deck, "미츠루기 라이제올")
        self.assertEqual(conf, 98.0)


class AnalyzerCanonicalizationTests(unittest.TestCase):
    def test_analyzer_isolates_space_canonicalization_per_game_and_falls_back_on_emoji_only_norm(self):
        df = pd.DataFrame([
            # Game A prefers spaced "알파 베타" (2 vs 1)
            {"game_type": "게임A", "ranking": "1위", "player_name": "P1", "deck_name_normalized": "알파 베타", "deck_name_raw": "알파 베타", "participant_count": "8"},
            {"game_type": "게임A", "ranking": "2위", "player_name": "P2", "deck_name_normalized": "알파 베타", "deck_name_raw": "알파 베타", "participant_count": "8"},
            {"game_type": "게임A", "ranking": "1위", "player_name": "P3", "deck_name_normalized": "알파베타", "deck_name_raw": "알파베타", "participant_count": "8"},
            # Game B prefers unspaced "알파베타" (2 vs 1) — verifies per-game isolation
            {"game_type": "게임B", "ranking": "1위", "player_name": "P4", "deck_name_normalized": "알파베타", "deck_name_raw": "알파베타", "participant_count": "8"},
            {"game_type": "게임B", "ranking": "2위", "player_name": "P5", "deck_name_normalized": "알파베타", "deck_name_raw": "알파베타", "participant_count": "8"},
            {"game_type": "게임B", "ranking": "1위", "player_name": "P6", "deck_name_normalized": "알파 베타", "deck_name_raw": "알파 베타", "participant_count": "8"},
            # Normalized name becomes empty after emoji strip -> must fall back to deck_name_raw
            {"game_type": "원피스카드게임", "ranking": "1위", "player_name": "P7", "deck_name_normalized": "🏆", "deck_name_raw": "녹자 루피", "participant_count": "6"},
        ])
        clean = analyzer.preprocess(df)
        self.assertEqual(list(clean[clean["game_type"] == "게임A"]["deck"]), ["알파 베타"] * 3)
        self.assertEqual(list(clean[clean["game_type"] == "게임B"]["deck"]), ["알파베타"] * 3)
        self.assertEqual(list(clean[clean["game_type"] == "원피스카드게임"]["deck"]), ["녹자 루피"])

    def test_analyzer_infer_game_type_separates_hololive_ocg_and_yugioh_ocg(self):
        self.assertEqual(
            analyzer._infer_game_type(pd.Series({"game_type": "", "tweet_text": "홀로라이브 OCG 먼슬리 우승"})),
            "홀로라이브OCG",
        )
        self.assertEqual(
            analyzer._infer_game_type(pd.Series({"game_type": "", "tweet_text": "OCG 공인대회 우승"})),
            "유희왕",
        )


class FileImporterUrlHandleTests(unittest.TestCase):
    def test_extracts_valid_status_url_and_rejects_reserved_invalid_or_mismatched_urls(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "timeline.jsonl"
            p.write_text(
                "\n".join([
                    json.dumps({
                        "id": "2123391071778644067",
                        "url": "https://x.com/Marineford_TCG/status/2123391071778644067",
                        "createdAt": "2026-11-19T12:20:56.867+00:00",
                        "text": "valid tweet",
                    }),
                    # Broken url must fall back to valid sourceUrl
                    json.dumps({
                        "id": "2123391071778644068",
                        "url": "https://[broken",
                        "sourceUrl": "https://x.com/Marineford_TCG/status/2123391071778644068",
                        "createdAt": "2026-11-19T12:21:00.000+00:00",
                        "text": "fallback sourceUrl tweet",
                    }),
                    # Reserved path /i/status/999 must land in default_handle="unknown", not "i"
                    json.dumps({
                        "id": "999",
                        "url": "https://x.com/i/status/999",
                        "createdAt": "2026-11-19T12:20:56.867+00:00",
                        "text": "reserved path",
                    }),
                    # Non-numeric status ID must land in "unknown", not "Foo"
                    json.dumps({
                        "id": "1000",
                        "url": "https://x.com/Foo/status/invalid",
                        "createdAt": "2026-11-19T12:20:56.867+00:00",
                        "text": "invalid status id",
                    }),
                ]),
                encoding="utf-8",
            )
            res = load_tweets_from_files([p], handle_filter=None, default_handle="unknown")
            self.assertEqual(set(res.keys()), {"Marineford_TCG", "unknown"})
            self.assertEqual(
                {t.tweet_id for t in res["Marineford_TCG"]},
                {"2123391071778644067", "2123391071778644068"},
            )
            self.assertEqual({t.tweet_id for t in res["unknown"]}, {"999", "1000"})


if __name__ == "__main__":
    unittest.main()
