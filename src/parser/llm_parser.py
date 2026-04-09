"""
LLM-based tweet parser using OpenAI API.

Replaces regex-only parsing with GPT-4o-mini for unstructured Korean tournament texts.
Falls back to the regex parser automatically when:
  - OPENAI_API_KEY is not set
  - openai package is not installed
  - API call fails or returns invalid JSON
"""

import os
import json
import logging
from datetime import date

from src.parser.tweet_parser import ParsedTournament, ParsedResult, TweetParser

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────
#  System prompt — strict JSON output
# ──────────────────────────────────────────────
_SYSTEM_PROMPT = """You are a Korean Yu-Gi-Oh! trading card game tournament result extractor.

Given a tweet text from a Korean card shop, extract tournament data and return ONLY a JSON object.
No markdown, no explanation — just the JSON.

Output schema:
{
  "is_tournament": <bool>,
  "tournament_date": "<YYYY-MM-DD or null>",
  "participant_count": <int or null>,
  "format": "<string or null>",
  "results": [
    {
      "ranking": "<ranking label, e.g. 우승/준우승/BEST4/3위>",
      "player_name": "<player name or empty string>",
      "deck_name_raw": "<exact deck name as written in the tweet>"
    }
  ]
}

Rules:
- is_tournament: true only if the tweet clearly describes a tournament result.
- tournament_date: infer from the tweet. If the year is missing, use the tweet_date year. If still unclear, return null.
- deck_name_raw: copy the deck name EXACTLY as the author wrote it (e.g. "스네이크아이", "뱀눈", "FK SE", "염왕").
- results: sort by ranking order (1st, 2nd, ...).
- If not a tournament tweet, return is_tournament=false and results=[].
- Current year is 2026.
"""


class LLMParser:
    """
    OpenAI API-based tournament tweet parser.

    Usage:
        parser = LLMParser()
        result = parser.parse(tweet_text, tweet_date=date.today())

    If OPENAI_API_KEY is not set, automatically delegates to TweetParser (regex).
    """

    def __init__(self, model: str = "gpt-4o-mini"):
        self.model = model
        self._client = None
        self._fallback = TweetParser()

        api_key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not api_key:
            logger.info("LLMParser: OPENAI_API_KEY not set — using regex fallback.")
            return

        try:
            from openai import OpenAI
            self._client = OpenAI(api_key=api_key)
            logger.info("LLMParser ready (model=%s)", model)
        except ImportError:
            logger.warning(
                "LLMParser: 'openai' package not installed. "
                "Run: pip install openai. Using regex fallback."
            )

    @property
    def is_available(self) -> bool:
        """True if the LLM backend is active."""
        return self._client is not None

    def parse(self, text: str, tweet_date: date | None = None) -> ParsedTournament:
        """Parse tweet text, using LLM or falling back to regex."""
        if not self._client:
            return self._fallback.parse(text, tweet_date)
        try:
            return self._call_llm(text, tweet_date)
        except Exception as e:
            logger.warning("LLM call failed (%s) — falling back to regex.", e)
            return self._fallback.parse(text, tweet_date)

    # ──────────────────────────────────────────────
    #  Internal
    # ──────────────────────────────────────────────
    def _call_llm(self, text: str, tweet_date: date | None) -> ParsedTournament:
        user_content = f"Tweet:\n{text}"
        if tweet_date:
            user_content += f"\n\nTweet date: {tweet_date.isoformat()}"

        response = self._client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            response_format={"type": "json_object"},
            temperature=0.0,
            max_tokens=512,
        )

        raw = response.choices[0].message.content
        data = json.loads(raw)
        return self._deserialize(data, tweet_date, text)

    def _deserialize(
        self, data: dict, tweet_date: date | None, raw_text: str
    ) -> ParsedTournament:
        result = ParsedTournament(raw_text=raw_text)
        result.is_tournament = bool(data.get("is_tournament", False))
        result.participant_count = data.get("participant_count")
        result.format = data.get("format")

        date_str = data.get("tournament_date")
        if date_str:
            try:
                result.tournament_date = date.fromisoformat(date_str)
            except (ValueError, TypeError):
                result.tournament_date = tweet_date
        else:
            result.tournament_date = tweet_date

        for r in data.get("results", []):
            deck = str(r.get("deck_name_raw", "")).strip()
            if not deck:
                continue
            result.results.append(ParsedResult(
                ranking=str(r.get("ranking", "")).strip(),
                player_name=str(r.get("player_name", "")).strip(),
                deck_name_raw=deck,
            ))

        logger.debug(
            "LLM parsed: is_tournament=%s, %d results",
            result.is_tournament, len(result.results),
        )
        return result
