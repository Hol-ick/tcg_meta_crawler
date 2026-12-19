"""Unit tests for Community Supabase DB sync (masking, HMAC, dedup, separation, rollback SQL)."""

from __future__ import annotations

import hashlib
import hmac
import unittest

from src.integrations.community_db_sync import (
    EXTRA_PLATFORM_GAMES,
    SupabasePlatformClient,
    audit_publication_invariants,
    audit_zero_real_name_leaks,
    build_player_identity_key,
    build_sync_plan,
    execute_community_sync,
    generate_games_rollback_sql,
    generate_rollback_sql,
    group_rows_by_post_chunks,
    mask_korean_real_name,
    mask_names_in_text,
    normalize_media_url,
    resolve_pending_new_games,
    uuid_for,
)

STORE_ID = "00000000-0000-4000-8000-000000000001"
GAMES_BY_NAME = {
    "유희왕": {"id": "10000000-0000-4000-8000-000000000001", "name": "유희왕"},
    "니벨아레나": {"id": "10000000-0000-4000-8000-000000000002", "name": "니벨아레나"},
    "원피스 카드게임": {"id": "10000000-0000-4000-8000-000000000003", "name": "원피스 카드게임"},
    "디지몬 카드게임": {"id": "10000000-0000-4000-8000-000000000004", "name": "디지몬 카드게임"},
    "유희왕 러시 듀얼": {"id": "10000000-0000-4000-8000-000000000005", "name": "유희왕 러시 듀얼"},
}


class TestCommunityDbSync(unittest.TestCase):
    def test_mask_korean_real_name_and_nicknames(self) -> None:
        self.assertEqual(mask_korean_real_name("김유민"), "김*민")
        self.assertEqual(mask_korean_real_name("김 유민"), "김*민")
        self.assertEqual(mask_korean_real_name("남궁민수"), "남궁*수")
        self.assertEqual(mask_korean_real_name("허강"), "허*")
        # Non-real 3-char nicknames preserved
        self.assertEqual(mask_korean_real_name("쌀숭이"), "쌀숭이")
        self.assertEqual(mask_korean_real_name("말랑이"), "말랑이")
        self.assertEqual(mask_korean_real_name("뻘탱"), "뻘탱")
        self.assertEqual(mask_korean_real_name("김*민"), "김*민")

    def test_hmac_player_identity_key_parity(self) -> None:
        secret = "test-hmac-secret"
        expected = hmac.new(
            secret.encode("utf-8"),
            b"cardgombang:player:" + "김유민".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]
        self.assertEqual(build_player_identity_key("김 유민", secret, require_secret=True), expected)
        with self.assertRaises(ValueError):
            build_player_identity_key("김유민", "", require_secret=True)

    def test_mask_names_in_text_covers_brackets_and_nim(self) -> None:
        text = "🏆 원피스 스텐다드 배틀 [5인]\n▶ 【김유민】 님의 《청황 나미》\n박철수 님 축하드립니다!\n▶ 【쌀숭이】 님"
        masked = mask_names_in_text(text, ["김유민"])
        self.assertNotIn("김유민", masked)
        self.assertNotIn("박철수", masked)
        self.assertIn("【김*민】", masked)
        self.assertIn("박*수 님", masked)
        self.assertIn("【쌀숭이】", masked)

    def test_normalize_media_url(self) -> None:
        self.assertEqual(
            normalize_media_url("https://pbs.twimg.com/media/ABC123?format=jpg&name=large"),
            "https://pbs.twimg.com/media/ABC123.jpg",
        )
        self.assertEqual(
            normalize_media_url("https://pbs.twimg.com/media/ABC123.png"),
            "https://pbs.twimg.com/media/ABC123.png",
        )
        self.assertIsNone(normalize_media_url("https://evil.example.com/media/a.jpg"))
        self.assertIsNone(normalize_media_url("http://pbs.twimg.com/media/a.jpg"))

    def test_build_sync_plan_separation_dedup_and_audit(self) -> None:
        existing_decks = [
            {
                "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                "slug": "x-999999-deadbeef1234",
                "source": {"postId": "999999"},
            }
        ]
        rows = [
            # 1) Regular winner with estimated 8 players + real name
            {
                "tournament_category": "has_winner",
                "has_winner": "True",
                "is_mini_tournament": "False",
                "separation_reason": "regular_with_winner",
                "section_index": "1",
                "tweet_date": "2026-12-18",
                "game_type": "원피스카드게임",
                "shop_name": "카드공방",
                "x_handle": "@CardGombang_TCG",
                "event_name": "원피스 리미티드 배틀",
                "event_tier": "store",
                "participant_count_raw": "",
                "participant_count_effective": "8",
                "participant_count_estimated": "True",
                "placement": "1.0",
                "player_name": "김유민",
                "deck_name": "적녹 클리크",
                "tweet_id": "2133895931107983408",
                "tweet_text": "🏆 원피스 리미티드 배틀\n▶ 【김유민】 님의 《적녹 클리크》",
            },
            # 2) Mini tournament (no_winner) -> MUST be unpublished & placement=None
            {
                "tournament_category": "no_winner",
                "has_winner": "False",
                "is_mini_tournament": "True",
                "separation_reason": "mini_tournament",
                "section_index": "1",
                "tweet_date": "2026-11-27",
                "game_type": "유희왕_게이트볼",
                "shop_name": "마린포드",
                "x_handle": "@Marineford_TCG",
                "event_name": "일본판 미니대회 1부",
                "event_tier": "community",
                "participant_count_raw": "5",
                "participant_count_effective": "5",
                "participant_count_estimated": "False",
                "placement": "",
                "player_name": "쌀숭이",
                "deck_name": "낙인 빛과 어둠",
                "tweet_id": "2126280659748729999",
                "tweet_text": "🏆 일본판 미니대회 1부\n▶ 【쌀숭이】 님의 《낙인 빛과 어둠》",
            },
            # 3) Existing live postId -> MUST skip
            {
                "tournament_category": "has_winner",
                "has_winner": "True",
                "is_mini_tournament": "False",
                "separation_reason": "regular_with_winner",
                "section_index": "1",
                "tweet_date": "2026-12-10",
                "game_type": "니벨아레나",
                "shop_name": "카드공방",
                "x_handle": "@CardGombang_TCG",
                "event_name": "니벨아레나 발매기념 대회",
                "event_tier": "store",
                "participant_count_raw": "8",
                "participant_count_effective": "8",
                "participant_count_estimated": "False",
                "placement": "1",
                "player_name": "뻘탱",
                "deck_name": "자녹 니키",
                "tweet_id": "999999",
                "tweet_text": "existing post",
            },
            # 4) Unknown game -> held
            {
                "tournament_category": "has_winner",
                "has_winner": "True",
                "is_mini_tournament": "False",
                "separation_reason": "regular_with_winner",
                "section_index": "1",
                "tweet_date": "2026-11-20",
                "game_type": "Unknown",
                "shop_name": "마린포드",
                "x_handle": "@Marineford_TCG",
                "event_name": "미상 대회",
                "event_tier": "store",
                "participant_count_raw": "8",
                "participant_count_effective": "8",
                "participant_count_estimated": "False",
                "placement": "1",
                "player_name": "뻘탱",
                "deck_name": "에바",
                "tweet_id": "2120000000000000001",
                "tweet_text": "unknown",
            },
            # 5) Empty player name -> held
            {
                "tournament_category": "has_winner",
                "has_winner": "True",
                "is_mini_tournament": "False",
                "separation_reason": "regular_with_winner",
                "section_index": "1",
                "tweet_date": "2026-11-01",
                "game_type": "원피스카드게임",
                "shop_name": "마린포드",
                "x_handle": "@Marineford_TCG",
                "event_name": "스탠다드 배틀",
                "event_tier": "store",
                "participant_count_raw": "8",
                "participant_count_effective": "8",
                "participant_count_estimated": "False",
                "placement": "1",
                "player_name": "",
                "deck_name": "청황 행콕",
                "tweet_id": "2116798075331350886",
                "tweet_text": "missing player",
            },
        ]

        plan = build_sync_plan(
            rows,
            store_id=STORE_ID,
            store_slug="marineford",
            games_by_name=GAMES_BY_NAME,
            existing_decks=existing_decks,
            hmac_secret="unit-test-secret",
            batch="tcg-meta-sync-test",
            publish_with_winner=True,
            publish_no_winner=False,
            include_no_winner=True,
            require_secret=True,
            archive_index={
                "2133895931107983408": {
                    "media_urls": ["https://pbs.twimg.com/media/TEST123.jpg"],
                    "created_at": "2026-12-18T12:00:00Z",
                    "author_handle": "CardGombang_TCG",
                }
            },
        )

        self.assertEqual(len(plan.deck_rows), 2)
        self.assertEqual(plan.summary["pending_published_with_winner"], 1)
        self.assertEqual(plan.summary["pending_staged_no_winner"], 1)
        self.assertEqual(plan.summary["held_by_reason"]["existing-post-id"], 1)
        self.assertEqual(plan.summary["held_by_reason"]["game-not-in-store-catalog"], 1)
        self.assertEqual(plan.summary["held_by_reason"]["missing-player-name"], 1)

        pub_row = next(r for r in plan.deck_rows if r["publication_enabled"] is True)
        self.assertEqual(pub_row["player_name"], "김*민")
        self.assertEqual(pub_row["placement"], 1)
        self.assertEqual(pub_row["source"]["participant_count"], 8)
        self.assertTrue(pub_row["source"]["participant_count_estimated"])
        self.assertTrue(pub_row["source"]["has_winner"])
        self.assertEqual(pub_row["source"]["leader_image_url"], "https://pbs.twimg.com/media/TEST123.jpg")
        self.assertEqual(len(pub_row["source"]["player_identity_key"]), 24)
        self.assertNotIn("김유민", pub_row["source"]["original_text"])

        staged_row = next(r for r in plan.deck_rows if r["publication_enabled"] is False)
        self.assertEqual(staged_row["game_ref_id"], GAMES_BY_NAME["유희왕"]["id"])
        self.assertIsNone(staged_row["placement"])
        self.assertEqual(staged_row["source"]["event_tier"], "community")
        self.assertFalse(staged_row["source"]["has_winner"])
        self.assertTrue(staged_row["source"]["is_mini_tournament"])
        self.assertEqual(staged_row["player_name"], "쌀숭이")

        # Zero real-name leaks
        self.assertEqual(audit_zero_real_name_leaks(plan.deck_rows, plan.raw_names_by_slug), [])

        # Rollback SQL generation
        sql = generate_rollback_sql(STORE_ID, "tcg-meta-sync-test", plan.deck_rows)
        self.assertIn("DELETE FROM platform.community_decks", sql)
        self.assertIn("source->>'import_batch' = 'tcg-meta-sync-test'", sql)
        self.assertIn(pub_row["id"], sql)
        self.assertIn(staged_row["id"], sql)

    def test_audit_catches_leaked_real_name(self) -> None:
        bad_row = {
            "slug": "mc-1-abc",
            "player_name": "김철수",
            "source": {"original_text": "김철수 님 우승", "summary": "8명 · 우승"},
        }
        violations = audit_zero_real_name_leaks([bad_row], {"mc-1-abc": "김철수"})
        self.assertGreaterEqual(len(violations), 2)

    def test_rollback_sql_rejects_bad_inputs(self) -> None:
        with self.assertRaises(ValueError):
            generate_rollback_sql("not-a-uuid", "batch", [])
        with self.assertRaises(ValueError):
            generate_rollback_sql(STORE_ID, "bad'batch", [])
        self.assertEqual(len(uuid_for("x-results", "mc-1-abc")), 36)

    def test_unescapes_csv_formula_prefix_and_holds_placeholder_player(self) -> None:
        rows = [
            {
                "tournament_category": "has_winner",
                "has_winner": "True",
                "is_mini_tournament": "False",
                "separation_reason": "regular_with_winner",
                "section_index": "0",
                "tweet_date": "2026-06-01",
                "game_type": "유희왕",
                "shop_name": "마린포드",
                "x_handle": "'@Marineford_TCG",
                "event_name": "유희왕 매장 대회",
                "event_tier": "store",
                "participant_count_raw": "8",
                "participant_count_effective": "8",
                "participant_count_estimated": "False",
                "placement": "1",
                "player_name": "'@seokjugod",
                "deck_name": "섬도희",
                "tweet_id": "2063617278273602015",
                "tweet_text": "우승 · @seokjugod 님의 《섬도희》",
            },
            {
                "tournament_category": "has_winner",
                "has_winner": "True",
                "is_mini_tournament": "False",
                "separation_reason": "regular_with_winner",
                "section_index": "0",
                "tweet_date": "2024-08-01",
                "game_type": "유희왕",
                "shop_name": "마린포드",
                "x_handle": "'@Marineford_TCG",
                "event_name": "우승 - 프라임 로뎀",
                "event_tier": "store",
                "participant_count_raw": "",
                "participant_count_effective": "8",
                "participant_count_estimated": "True",
                "placement": "1",
                "player_name": "'-",
                "deck_name": "프라임 로뎀",
                "tweet_id": "1819248172537205078",
                "tweet_text": "우승 - 프라임 로뎀",
            },
        ]
        plan = build_sync_plan(
            rows,
            store_id=STORE_ID,
            store_slug="marineford",
            games_by_name=GAMES_BY_NAME,
            existing_decks=[],
            hmac_secret="unit-test-secret",
            batch="tcg-meta-sync-test",
            require_secret=True,
        )
        self.assertEqual(len(plan.deck_rows), 1)
        self.assertEqual(plan.deck_rows[0]["player_name"], "@seokjugod")
        self.assertEqual(plan.deck_rows[0]["source"]["accountHandle"], "Marineford_TCG")
        self.assertEqual(plan.summary["held_by_reason"]["missing-player-name"], 1)

    def test_holds_team_events_noise_entries_and_sanitizes_url_event_name(self) -> None:
        rows = [
            {
                "tournament_category": "has_winner", "has_winner": "True", "is_mini_tournament": "False",
                "section_index": "0", "tweet_date": "2026-10-25", "game_type": "원피스카드게임",
                "event_name": "나 먼저 간다 CS (참가 인원 : 13팀)", "event_tier": "premier",
                "participant_count_raw": "", "participant_count_effective": "8", "participant_count_estimated": "True",
                "placement": "1", "player_name": "홍길동팀", "deck_name": "흑 크로커다일",
                "tweet_id": "2114320088434397670", "tweet_text": "팀전 결과",
            },
            {
                "tournament_category": "has_winner", "has_winner": "True", "is_mini_tournament": "False",
                "section_index": "0", "tweet_date": "2026-03-13", "game_type": "원피스카드게임",
                "event_name": "원피스카드게임 매장 대회", "event_tier": "store",
                "participant_count_raw": "", "participant_count_effective": "8", "participant_count_estimated": "True",
                "placement": "1", "player_name": "최대 3팀, 9개", "deck_name": "인당 5팩 - 추첨상 : 팀당 원피스 슬리브 1개",
                "tweet_id": "2032435597403729965", "tweet_text": "상품 안내",
            },
            {
                "tournament_category": "has_winner", "has_winner": "True", "is_mini_tournament": "False",
                "section_index": "0", "tweet_date": "2024-05-05", "game_type": "원피스카드게임",
                "event_name": "더 멋진 대회로 보답하겠습니다! https://t.co/abc", "event_tier": "store",
                "participant_count_raw": "8", "participant_count_effective": "8", "participant_count_estimated": "False",
                "placement": "1", "player_name": "뻘탱", "deck_name": "적녹 로",
                "tweet_id": "1787116229544886509", "tweet_text": "우승",
            },
        ]
        plan = build_sync_plan(
            rows, store_id=STORE_ID, store_slug="marineford", games_by_name=GAMES_BY_NAME,
            existing_decks=[], hmac_secret="sec", batch="b-clean", require_secret=True,
        )
        self.assertEqual(len(plan.deck_rows), 1)
        self.assertEqual(plan.deck_rows[0]["source"]["event_name"], "원피스 카드게임 매장 대회")
        self.assertEqual(plan.summary["held_by_reason"]["team-event"], 1)
        self.assertEqual(plan.summary["held_by_reason"]["noise-entry"], 1)

    def test_variant_real_name_masking_and_independent_audit(self) -> None:
        self.assertEqual(mask_korean_real_name("@김철수"), "@김*수")
        self.assertEqual(mask_korean_real_name("김철수(본명)"), "김*수(본명)")
        self.assertEqual(mask_korean_real_name("김 철 수"), "김*수")
        self.assertEqual(mask_korean_real_name("김철수*"), "김*수*")
        masked_txt = mask_names_in_text("▶ 【김 철 수】 님의 《낙인》", ["김 철 수"])
        self.assertEqual(masked_txt, "▶ 【김*수】 님의 《낙인》")

        # Independent audit catches variant leaks even when '*' exists elsewhere
        leaked = {
            "slug": "mc-1-x",
            "player_name": "김철수(본명)",
            "source": {"original_text": "【김 철 수】 님", "summary": "8명 · 우승"},
        }
        v = audit_zero_real_name_leaks([leaked], {"mc-1-x": "김철수(본명)"})
        self.assertGreaterEqual(len(v), 2)

    def test_contradictory_mini_held_and_invariant_gate_blocks(self) -> None:
        bad_rows = [
            {
                "tournament_category": "has_winner",
                "has_winner": "True",
                "is_mini_tournament": "True",
                "separation_reason": "regular_with_winner",
                "section_index": "0",
                "tweet_date": "2026-11-27",
                "game_type": "유희왕",
                "event_name": "일본판 미니대회 1부",
                "event_tier": "store",
                "participant_count_raw": "8",
                "participant_count_effective": "8",
                "participant_count_estimated": "False",
                "placement": "1",
                "player_name": "쌀숭이",
                "deck_name": "낙인",
                "tweet_id": "2199999999999999991",
                "tweet_text": "mini",
            },
            {
                "tournament_category": "has_winner",
                "has_winner": "False",
                "is_mini_tournament": "False",
                "separation_reason": "regular_with_winner",
                "section_index": "0",
                "tweet_date": "2026-11-27",
                "game_type": "유희왕",
                "event_name": "정규 대회",
                "event_tier": "store",
                "participant_count_raw": "8",
                "participant_count_effective": "8",
                "participant_count_estimated": "False",
                "placement": "1",
                "player_name": "쌀숭이",
                "deck_name": "낙인",
                "tweet_id": "2199999999999999992",
                "tweet_text": "conflict",
            },
        ]
        plan = build_sync_plan(
            bad_rows,
            store_id=STORE_ID,
            store_slug="marineford",
            games_by_name=GAMES_BY_NAME,
            existing_decks=[],
            hmac_secret="unit-test-secret",
            batch="tcg-meta-sync-test",
            require_secret=True,
        )
        self.assertEqual(len(plan.deck_rows), 0)
        self.assertEqual(plan.summary["held_by_reason"]["contradictory-mini-or-winner"], 2)

        # Direct invariant check catches mini with wrong tier, non-winner with placement=1, and non-ISO published_at
        tampered = [{
            "slug": "mc-bad",
            "publication_enabled": True,
            "placement": 1,
            "player_name": "쌀숭이",
            "occurred_on": "2026-11-27",
            "source": {
                "has_winner": False,
                "legacy_mini_winner": False,
                "tournament_category": "no_winner",
                "is_mini_tournament": True,
                "event_name": "미니대회",
                "event_tier": "store",
                "published_at": "not-an-iso-timestamp",
                "archivedAt": "not-an-iso-timestamp",
            },
        }]
        inv_errors = audit_publication_invariants(tampered)
        self.assertTrue(any("community" in e for e in inv_errors))
        self.assertTrue(any("placement=8" in e for e in inv_errors))
        self.assertTrue(any("published_at" in e for e in inv_errors))
        self.assertTrue(any("archivedAt" in e for e in inv_errors))

        # Also catch non-winner with placement=2, non-mini with legacy_mini_winner=True, and missing has_winner
        extra_bad = [
            {
                "slug": "mc-bad2", "publication_enabled": True, "placement": 2,
                "player_name": "쌀숭이", "occurred_on": "2026-11-27",
                "source": {"has_winner": False, "legacy_mini_winner": False, "is_mini_tournament": False, "event_name": "정규", "event_tier": "store", "published_at": "2026-12-19T00:00:00Z", "archivedAt": "2026-12-19T00:00:00Z"},
            },
            {
                "slug": "mc-bad3", "publication_enabled": True, "placement": 1,
                "player_name": "쌀숭이", "occurred_on": "2026-11-27",
                "source": {"has_winner": False, "legacy_mini_winner": True, "is_mini_tournament": False, "event_name": "정규", "event_tier": "store", "published_at": "2026-12-19T00:00:00Z", "archivedAt": "2026-12-19T00:00:00Z"},
            },
        ]
        inv2 = audit_publication_invariants(extra_bad)
        self.assertTrue(any("placement=8" in e for e in inv2))
        self.assertTrue(any("invalid legacy_mini_winner" in e for e in inv2))

    def test_publish_no_winner_includes_mini_ratings_legacy_mini_winner_and_extra_games(self) -> None:
        all_games = {**GAMES_BY_NAME, **{g["name"]: g for g in EXTRA_PLATFORM_GAMES}}
        rows = [
            # 1) Regular no-winner mini tournament -> published with community tier + placement=8 (0.35x, wins=0)
            {
                "tournament_category": "no_winner", "has_winner": "False", "is_mini_tournament": "True",
                "separation_reason": "mini_tournament", "section_index": "0",
                "tweet_date": "2026-11-15", "game_type": "뱅가드", "shop_name": "마린포드",
                "event_name": "뱅가드 미니대회", "event_tier": "community",
                "participant_count_raw": "", "participant_count_effective": "8", "participant_count_estimated": "True",
                "ranking_raw": "", "placement": "", "player_name": "쌀숭이", "deck_name": "에바",
                "tweet_id": "2210000000000000001", "tweet_text": "뱅가드 미니대회",
            },
            # 2) Legacy mini tournament with explicit '우승' -> published with community tier + placement=1
            {
                "tournament_category": "no_winner", "has_winner": "False", "is_mini_tournament": "True",
                "separation_reason": "mini_tournament", "section_index": "0",
                "tweet_date": "2026-11-16", "game_type": "홀로라이브OCG", "shop_name": "마린포드",
                "event_name": "홀로라이브 미니대회", "event_tier": "community",
                "participant_count_raw": "6", "participant_count_effective": "6", "participant_count_estimated": "False",
                "ranking_raw": "우승", "placement": "", "player_name": "뻘탱", "deck_name": "페코라",
                "tweet_id": "2210000000000000002", "tweet_text": "홀로라이브 미니대회 우승",
            },
            # 3) Non-mini no_winner_declared -> published with store tier + placement=8 (0.35x, wins=0)
            {
                "tournament_category": "no_winner", "has_winner": "False", "is_mini_tournament": "False",
                "separation_reason": "no_winner_declared", "section_index": "0",
                "tweet_date": "2026-03-07", "game_type": "리프트바운드", "shop_name": "마린포드",
                "event_name": "리프트바운드 매장 대회", "event_tier": "store",
                "participant_count_raw": "10", "participant_count_effective": "10", "participant_count_estimated": "False",
                "ranking_raw": "", "placement": "", "player_name": "말랑이", "deck_name": "아칼리",
                "tweet_id": "2210000000000000003", "tweet_text": "리프트바운드 입상",
            },
        ]
        plan = build_sync_plan(
            rows,
            store_id=STORE_ID,
            store_slug="marineford",
            games_by_name=all_games,
            existing_decks=[],
            hmac_secret="sec",
            batch="b-mini-pub",
            publish_with_winner=True,
            publish_no_winner=True,
            include_no_winner=True,
            require_secret=True,
        )
        self.assertEqual(len(plan.deck_rows), 3)
        self.assertEqual(audit_publication_invariants(plan.deck_rows), [])

        r_vg = next(r for r in plan.deck_rows if r["source"]["game_name"] == "뱅가드")
        self.assertTrue(r_vg["publication_enabled"])
        self.assertEqual(r_vg["placement"], 8)
        self.assertEqual(r_vg["source"]["event_tier"], "community")
        self.assertEqual(r_vg["source"]["rank"], "미니대회 입상")
        self.assertFalse(r_vg["source"]["legacy_mini_winner"])

        r_hl = next(r for r in plan.deck_rows if r["source"]["game_name"] == "홀로라이브 OCG")
        self.assertTrue(r_hl["publication_enabled"])
        self.assertEqual(r_hl["placement"], 1)
        self.assertEqual(r_hl["source"]["event_tier"], "community")
        self.assertEqual(r_hl["source"]["rank"], "우승")
        self.assertTrue(r_hl["source"]["legacy_mini_winner"])

        r_rb = next(r for r in plan.deck_rows if r["source"]["game_name"] == "리프트바운드")
        self.assertTrue(r_rb["publication_enabled"])
        self.assertEqual(r_rb["placement"], 8)
        self.assertEqual(r_rb["source"]["event_tier"], "store")
        self.assertEqual(r_rb["source"]["rank"], "입상")

        gsql = generate_games_rollback_sql(list(EXTRA_PLATFORM_GAMES))
        self.assertIn("DELETE FROM platform.games", gsql)
        self.assertIn("id = '10000000-0000-4000-8000-000000000006'::uuid AND slug = 'vanguard'", gsql)
        self.assertIn("id = '10000000-0000-4000-8000-000000000013'::uuid AND slug = 'pokemon'", gsql)

    def test_false_mini_winner_ranks_rejected_and_event_deck_names_masked(self) -> None:
        all_games = {**GAMES_BY_NAME, **{g["name"]: g for g in EXTRA_PLATFORM_GAMES}}
        false_ranks = ["우승자 없음", "준 우승", "공동 1위", "no winner", "11위"]
        rows = [
            {
                "tournament_category": "no_winner", "has_winner": "False", "is_mini_tournament": "True",
                "separation_reason": "mini_tournament", "section_index": str(i),
                "tweet_date": "2026-11-15", "game_type": "유희왕", "shop_name": "마린포드",
                "event_name": "김유민 님 미니대회", "event_tier": "community",
                "participant_count_raw": "8", "participant_count_effective": "8", "participant_count_estimated": "False",
                "ranking_raw": rk, "placement": "", "player_name": "김유민", "deck_name": "낙인",
                "tweet_id": f"222000000000000000{i}", "tweet_text": f"미니대회 {rk}",
            }
            for i, rk in enumerate(false_ranks)
        ]
        plan = build_sync_plan(
            rows, store_id=STORE_ID, store_slug="marineford", games_by_name=all_games,
            existing_decks=[], hmac_secret="sec", batch="b-strict", publish_no_winner=True, require_secret=True,
        )
        self.assertEqual(len(plan.deck_rows), len(false_ranks))
        for r in plan.deck_rows:
            self.assertFalse(r["source"]["legacy_mini_winner"])
            self.assertEqual(r["placement"], 8)
            self.assertNotIn("김유민", r["source"]["event_name"])
            self.assertIn("김*민", r["source"]["event_name"])
        self.assertEqual(audit_zero_real_name_leaks(plan.deck_rows, plan.raw_names_by_slug), [])

        # Audit catches unmasked real name inside event_name / title / deck_name
        leaked_meta = [{
            "slug": "mc-meta-leak",
            "player_name": "김*민",
            "deck_name": "김유민 덱",
            "title": "김유민 덱",
            "source": {"original_text": "ok", "summary": "ok", "event_name": "김유민 기념 대회", "leader_name": "김유민 덱"},
        }]
        v = audit_zero_real_name_leaks(leaked_meta, {"mc-meta-leak": "김유민"})
        self.assertTrue(any("event_name" in msg for msg in v))
        self.assertTrue(any("deck_name" in msg for msg in v))

    def test_game_catalog_conflicts_blocked(self) -> None:
        # UUID collision with another game
        with self.assertRaises(RuntimeError) as ctx1:
            resolve_pending_new_games(
                [{"id": "10000000-0000-4000-8000-000000000006", "slug": "other-game", "name": "다른게임", "active": True}],
                ensure_games=True,
            )
        self.assertIn("GAME_CATALOG_CONFLICT", str(ctx1.exception))
        # Inactive existing game collision
        with self.assertRaises(RuntimeError) as ctx2:
            resolve_pending_new_games(
                [{"id": "10000000-0000-4000-8000-000000000006", "slug": "vanguard", "name": "뱅가드", "active": False}],
                ensure_games=True,
            )
        self.assertIn("GAME_CATALOG_CONFLICT", str(ctx2.exception))

    def test_post_atomic_chunking_and_held_first_row_drops_ambiguous_image(self) -> None:
        # Post-atomic chunking must never split two rows with same postId across chunk boundary
        sample = [
            {"id": "1", "source": {"postId": "p1"}},
            {"id": "2", "source": {"postId": "p2"}},
            {"id": "3", "source": {"postId": "p2"}},
        ]
        chunks = group_rows_by_post_chunks(sample, chunk_size=2)
        self.assertEqual(len(chunks), 2)
        self.assertEqual([r["id"] for r in chunks[0]], ["1"])
        self.assertEqual([r["id"] for r in chunks[1]], ["2", "3"])

        # If row 0 of a 2-row tweet is held, row 1 must NOT steal image[0]
        rows = [
            {
                "tournament_category": "has_winner", "has_winner": "True", "is_mini_tournament": "False",
                "section_index": "0", "tweet_date": "2026-12-01", "game_type": "원피스카드게임",
                "event_name": "스탠다드 배틀", "event_tier": "store", "participant_count_raw": "8",
                "participant_count_effective": "8", "participant_count_estimated": "False",
                "placement": "1", "player_name": "", "deck_name": "덱A",
                "tweet_id": "2200000000000000001", "tweet_text": "1부 2부",
            },
            {
                "tournament_category": "has_winner", "has_winner": "True", "is_mini_tournament": "False",
                "section_index": "1", "tweet_date": "2026-12-01", "game_type": "원피스카드게임",
                "event_name": "스탠다드 배틀 2부", "event_tier": "store", "participant_count_raw": "8",
                "participant_count_effective": "8", "participant_count_estimated": "False",
                "placement": "1", "player_name": "뻘탱", "deck_name": "덱B",
                "tweet_id": "2200000000000000001", "tweet_text": "1부 2부",
            },
        ]
        plan = build_sync_plan(
            rows, store_id=STORE_ID, store_slug="marineford", games_by_name=GAMES_BY_NAME,
            existing_decks=[], hmac_secret="sec", batch="b1", require_secret=True,
            archive_index={"2200000000000000001": {
                "media_urls": ["https://pbs.twimg.com/media/IMG0.jpg", "https://pbs.twimg.com/media/IMG1.jpg"],
                "created_at": "2026-12-01T10:00:00Z", "author_handle": "CardGombang_TCG",
            }},
        )
        self.assertEqual(len(plan.deck_rows), 1)
        self.assertNotIn("leader_image_url", plan.deck_rows[0]["source"])

    def test_fetch_all_rejects_missing_total_and_duplicate_ids(self) -> None:
        client = SupabasePlatformClient("https://example.supabase.co", "key")
        client._request = lambda *a, **kw: ([{"id": "1"}], "")  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            client.fetch_all("community_decks", "select=id")

        pages = iter([
            ([{"id": "1"}], "0-0/2"),
            ([{"id": "1"}], "1-1/2"),
        ])
        client._request = lambda *a, **kw: next(pages)  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            client.fetch_all("community_decks", "select=id", page_size=1)

    def test_execute_blocks_duplicate_batch_and_partial_insert_mismatch(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            csv_p = td_path / "rated.csv"
            csv_p.write_text(
                "tournament_category,has_winner,is_mini_tournament,separation_reason,section_index,tweet_date,game_type,shop_name,x_handle,event_name,event_tier,participant_count_raw,participant_count_effective,participant_count_estimated,placement,player_name,deck_name,tweet_id,tweet_text\n"
                "has_winner,True,False,regular_with_winner,0,2026-12-18,원피스카드게임,카드공방,@CardGombang_TCG,리미티드 배틀,store,6,6,False,1,뻘탱,적녹 클리크,2133895931107983408,우승\n",
                encoding="utf-8",
            )
            env_p = td_path / ".env"
            env_p.write_text("KIOSK_SUPABASE_URL=https://example.supabase.co\nKIOSK_SUPABASE_SERVER_KEY=test-key\n", encoding="utf-8")

            # 1) Reused batch blocked
            with patch.object(SupabasePlatformClient, "fetch_all") as m_fetch:
                m_fetch.side_effect = [
                    [{"id": STORE_ID, "slug": "marineford", "name": "카드공방"}],
                    list(GAMES_BY_NAME.values()),
                    [{"id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "slug": "old", "source": {"import_batch": "dup-batch"}}],
                ]
                with self.assertRaises(RuntimeError) as ctx:
                    execute_community_sync(
                        csv_path=csv_p, archives_dir=td_path, env_path=env_p,
                        output_dir=td_path / "out1", apply=True, batch_id="dup-batch",
                    )
                self.assertIn("DUPLICATE_IMPORT_BATCH_BLOCKED", str(ctx.exception))

            # 2) Partial/dropped insert (0 returned for 1 planned) blocked
            with patch.object(SupabasePlatformClient, "fetch_all") as m_fetch, \
                 patch.object(SupabasePlatformClient, "_request") as m_req:
                m_fetch.side_effect = [
                    [{"id": STORE_ID, "slug": "marineford", "name": "카드공방"}],
                    list(GAMES_BY_NAME.values()),
                    [],
                ]
                m_req.return_value = ([], "")
                with self.assertRaises(RuntimeError) as ctx2:
                    execute_community_sync(
                        csv_path=csv_p, archives_dir=td_path, env_path=env_p,
                        output_dir=td_path / "out2", apply=True, batch_id="fresh-batch",
                    )
                self.assertIn("INSERT_ID_SET_MISMATCH", str(ctx2.exception))


if __name__ == "__main__":
    unittest.main()
