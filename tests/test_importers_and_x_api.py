"""Unit and integration tests for offline file importer and official X API v2 crawler."""

import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import openpyxl

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.crawler.file_importer import load_tweets_from_files
from src.crawler.x_api_crawler import XApiCrawler, resolve_bearer_token


class FileImporterTests(unittest.TestCase):
    def test_merge_jsonl_dedup_retweet_unknown_author_and_utc_date_filter(self):
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "a.jsonl"
            p2 = Path(td) / "b.jsonl"
            p1.write_text(
                "\n".join(
                    [
                        json.dumps({
                            "id": "101",
                            "authorHandle": "Marineford_TCG",
                            "createdAt": "2026-07-10T10:00:00Z",
                            "text": "2026.7.10 #유희왕 대회 결과\n1위 【테스터】《라이제올》",
                            "isRetweet": False,
                            "media": [{"url": "https://pbs.twimg.com/media/1.jpg"}],
                        }, ensure_ascii=False),
                        json.dumps({
                            "id": "102",
                            "authorHandle": "Marineford_TCG",
                            "createdAt": "2026-07-11T10:00:00Z",
                            "text": "RT @other: retweets should be skipped",
                            "isRetweet": True,
                        }, ensure_ascii=False),
                        # Missing author must NOT be misattributed when handle_filter is set
                        json.dumps({
                            "id": "105",
                            "createdAt": "2026-07-12T10:00:00Z",
                            "text": "unknown author tweet",
                        }),
                    ]
                ),
                encoding="utf-8",
            )
            p2.write_text(
                "\n".join(
                    [
                        # Duplicate id 101 must be deduped
                        json.dumps({
                            "id": "101",
                            "authorHandle": "marineford_tcg",
                            "createdAt": "2026-07-10T10:00:00Z",
                            "text": "duplicate",
                        }),
                        # KST 2026-08-01T01:00:00+09:00 == UTC 2026-07-31T16:00:00Z (falls inside July UTC)
                        json.dumps({
                            "id": "103",
                            "authorHandle": "Marineford_TCG",
                            "createdAt": "2026-08-01T01:00:00+09:00",
                            "text": "2026.8.1 #원피스카드게임 입상덱 【유저2】《녹 조로》",
                        }, ensure_ascii=False),
                        # Invalid trailing date text must NOT pass date filter
                        json.dumps({
                            "id": "106",
                            "authorHandle": "Marineford_TCG",
                            "createdAt": "2026-07-15INVALID",
                            "text": "corrupt date",
                        }),
                    ]
                ),
                encoding="utf-8",
            )

            merged = load_tweets_from_files(
                [p1, p2],
                handle_filter="Marineford_TCG",
                since_date=date(2026, 7, 1),
                until_date=date(2026, 7, 31),
            )
            self.assertEqual(list(merged.keys()), ["Marineford_TCG"])
            # Newest UTC first: 103 (Jul 31 16:00Z) then 101 (Jul 10 10:00Z); 105 & 106 excluded
            self.assertEqual([t.tweet_id for t in merged["Marineford_TCG"]], ["103", "101"])
            self.assertEqual(
                merged["Marineford_TCG"][1].image_urls,
                ["https://pbs.twimg.com/media/1.jpg"],
            )

    def test_x_api_v2_json_includes_and_csv_validation_errors(self):
        with tempfile.TemporaryDirectory() as td:
            jp = Path(td) / "x_v2_export.json"
            jp.write_text(
                json.dumps({
                    "data": [
                        {
                            "id": "201",
                            "author_id": "u1",
                            "created_at": "2026-09-01T00:00:00Z",
                            "text": "#유희왕 1위 【A】《천배룡》",
                            "attachments": {"media_keys": ["3_m1"]},
                        },
                        {
                            "id": "203",
                            "author_id": "u1",
                            "created_at": "2026-09-03T00:00:00Z",
                            "text": "retweet by referenced_tweets",
                            "referenced_tweets": [{"type": "retweeted", "id": "999"}],
                        },
                    ],
                    "includes": {
                        "users": [{"id": "u1", "username": "Marineford_TCG"}],
                        "media": [{"media_key": "3_m1", "url": "https://pbs.twimg.com/media/v2.jpg"}],
                    },
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            cp = Path(td) / "results_20260902.csv"
            with cp.open("w", encoding="utf-8-sig", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=["tweet_id", "x_handle", "tweet_date", "tweet_text"])
                w.writeheader()
                w.writerow({
                    "tweet_id": "202",
                    "x_handle": "Marineford_TCG",
                    "tweet_date": "2026-09-02",
                    "tweet_text": "#유희왕 1위 【B】《청안》",
                })

            res = load_tweets_from_files([jp, cp])
            self.assertEqual([t.tweet_id for t in res["Marineford_TCG"]], ["202", "201"])
            self.assertEqual(res["Marineford_TCG"][1].image_urls, ["https://pbs.twimg.com/media/v2.jpg"])

            # Missing file
            with self.assertRaises(FileNotFoundError):
                load_tweets_from_files([Path(td) / "missing.jsonl"])

            # Invalid JSONL / non-object JSONL
            bad_jsonl = Path(td) / "bad.jsonl"
            bad_jsonl.write_text("[1, 2, 3]\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_tweets_from_files([bad_jsonl])

            # CSV without any text column must fail loudly
            bad_csv = Path(td) / "bad.csv"
            bad_csv.write_text("id,author\n1,Marineford_TCG\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_tweets_from_files([bad_csv])


class XApiCrawlerTests(unittest.TestCase):
    def test_missing_token_raises_clear_error(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError) as cm:
                resolve_bearer_token()
            self.assertIn("X_BEARER_TOKEN", str(cm.exception))

    def test_pagination_auth_header_dedup_and_loop_guard(self):
        calls: list[tuple[str, dict[str, str]]] = []
        secret_tok = "SUPER_SECRET_BEARER_TOKEN_12345"

        def _fake_get(url: str, headers: dict[str, str], timeout: int):
            calls.append((url, headers))
            if "/users/by/username/Marineford_TCG" in url:
                return 200, json.dumps({"data": {"id": "999001", "username": "Marineford_TCG"}})
            if "pagination_token=page2" in url:
                # Repeated next_token="page2" must break cleanly without infinite loop
                return 200, json.dumps({
                    "data": [
                        {"id": "t1", "text": "dup of t1", "created_at": "2026-12-03T10:00:00Z"},
                        {"id": "t2", "text": "second tweet", "created_at": "2026-12-02T10:00:00Z"},
                    ],
                    "meta": {"result_count": 2, "next_token": "page2"},
                })
            return 200, json.dumps({
                "data": [
                    {
                        "id": "t1",
                        "text": "first tweet",
                        "created_at": "2026-12-03T10:00:00Z",
                        "attachments": {"media_keys": ["3_111"]},
                    }
                ],
                "includes": {"media": [{"media_key": "3_111", "url": "https://pbs.twimg.com/media/a.jpg"}]},
                "meta": {"result_count": 1, "next_token": "page2"},
            })

        crawler = XApiCrawler(
            bearer_token=secret_tok,
            since_date=date(2026, 12, 1),
            until_date=date(2026, 12, 5),
            http_get=_fake_get,
        )
        res = crawler.crawl_multiple(["Marineford_TCG"], max_tweets_each=10)
        tweets = res["Marineford_TCG"]
        self.assertEqual([t.tweet_id for t in tweets], ["t1", "t2"])
        self.assertEqual(tweets[0].image_urls, ["https://pbs.twimg.com/media/a.jpg"])
        self.assertEqual(len(calls), 3)
        for _, hdrs in calls:
            self.assertEqual(hdrs.get("Authorization"), f"Bearer {secret_tok}")
        self.assertIn("start_time=2026-12-01T00%3A00%3A00Z", calls[1][0])
        self.assertIn("end_time=2026-12-06T00%3A00%3A00Z", calls[1][0])

    def test_http_errors_and_200_errors_payload_redact_reflected_token(self):
        secret_tok = "TOP_SECRET_TOKEN_XYZ_999"
        # 400 / 500 reflecting raw token in response body must be redacted
        for status_code in (400, 401, 403, 429, 500):
            crawler = XApiCrawler(
                bearer_token=secret_tok,
                http_get=lambda url, headers, timeout, sc=status_code: (
                    sc,
                    json.dumps({"detail": f"Invalid header Bearer {secret_tok}"}),
                ),
            )
            with self.assertRaises(RuntimeError) as cm:
                crawler.crawl_account("Marineford_TCG")
            msg = str(cm.exception)
            self.assertIn(str(status_code), msg)
            self.assertNotIn(secret_tok, msg)

        # HTTP 200 with errors-only on timeline must raise instead of returning []
        def _errors_only(url: str, headers: dict[str, str], timeout: int):
            if "/users/by/username/" in url:
                return 200, json.dumps({"data": {"id": "123"}})
            return 200, json.dumps({"errors": [{"detail": f"Protected account {secret_tok}"}]})

        crawler2 = XApiCrawler(bearer_token=secret_tok, http_get=_errors_only)
        with self.assertRaises(RuntimeError) as cm:
            crawler2.crawl_account("Marineford_TCG")
        self.assertNotIn(secret_tok, str(cm.exception))
        self.assertIn("[REDACTED]", str(cm.exception))


class MainCliOfflineIntegrationTests(unittest.TestCase):
    def test_cli_from_file_creates_verified_csv_and_preprocessed_excel(self):
        with tempfile.TemporaryDirectory() as td:
            src_file = Path(td) / "sample.jsonl"
            out_dir = Path(td) / "out"
            src_file.write_text(
                json.dumps({
                    "id": "9001",
                    "authorHandle": "Marineford_TCG",
                    "createdAt": "2026-07-14T12:25:21.000Z",
                    "text": "『카드킹덤 마린포드』 2026. 7. 14 (화) #원피스카드게임 한글판 대회 입상덱 ▶️【허니피스트】님의 《녹 조로》 🎉",
                    "isRetweet": False,
                }, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    str(PROJECT_ROOT / "main.py"),
                    "--from-file",
                    str(src_file),
                    "--no-llm",
                    "--out-dir",
                    str(out_dir),
                ],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
            csv_files = list(out_dir.glob("results_*.csv"))
            xlsx_files = list(out_dir.glob("results_*_preprocessed.xlsx"))
            self.assertEqual(len(csv_files), 1)
            self.assertEqual(len(xlsx_files), 1)

            with csv_files[0].open("r", encoding="utf-8-sig", newline="") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["game_type"], "원피스카드게임")
            self.assertEqual(rows[0]["player_name"], "허니피스트")
            self.assertEqual(rows[0]["deck_name_raw"], "녹 조로")

            wb = openpyxl.load_workbook(xlsx_files[0], data_only=True)
            self.assertIn("원피스카드게임", wb.sheetnames)
            ws = wb["원피스카드게임"]
            headers = [cell.value for cell in ws[1]]
            self.assertIn("deck_name", headers)
            data_row = [cell.value for cell in ws[2]]
            self.assertIn("허니피스트", data_row)
            self.assertIn("녹 조로", data_row)

            # Mutually exclusive flags must exit 2
            bad_proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    str(PROJECT_ROOT / "main.py"),
                    "--from-file",
                    str(src_file),
                    "--use-x-api",
                ],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(bad_proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
