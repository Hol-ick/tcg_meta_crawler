"""
덱 이름 정규화 모듈

deck_aliases.yaml을 기반으로 트윗에서 추출된 덱 이름을
정규 명칭(canonical name)으로 변환한다.
정확 매칭 실패 시 rapidfuzz로 유사도 매칭을 수행한다.
"""

import logging
import re
from pathlib import Path
import yaml

logger = logging.getLogger(__name__)

_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\uFE0F\u200D]")


def sanitize_deck_name(raw_name: str) -> str:
    """Remove decorative emojis and normalize whitespace in a deck name."""
    cleaned = _EMOJI_RE.sub("", raw_name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _compact_key(name: str) -> str:
    return re.sub(r"\s+", "", name).lower()

# rapidfuzz가 없으면 기본 유사도 매칭 비활성화
try:
    from rapidfuzz import fuzz, process as rf_process
    HAS_RAPIDFUZZ = True
except ImportError:
    HAS_RAPIDFUZZ = False
    logger.warning("rapidfuzz 미설치 — fuzzy matching 비활성화")


class DeckNormalizer:
    """덱 이름을 정규 명칭으로 변환하는 클래스"""

    def __init__(self, aliases_path: str = "config/deck_aliases.yaml", threshold: int = 75):
        self.threshold = threshold
        # alias → canonical_name 맵
        self._alias_map: dict[str, str] = {}
        # 공백 제거 소문자 키 → canonical_name 맵 (2글자 이상만 등록)
        self._compact_alias_map: dict[str, str] = {}
        # canonical_name 리스트
        self._canonical_names: list[str] = []
        self._load_aliases(aliases_path)

    def _register_alias(self, alias: str, canonical: str) -> None:
        alias_lower = sanitize_deck_name(alias).lower()
        if not alias_lower:
            return
        self._alias_map[alias_lower] = canonical
        ck = _compact_key(alias_lower)
        if len(ck) >= 2:
            self._compact_alias_map[ck] = canonical

    def _load_aliases(self, path: str):
        """YAML 사전 로드"""
        yaml_path = Path(path)
        if not yaml_path.exists():
            logger.warning("덱 사전 파일 없음: %s", path)
            return

        with open(yaml_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

        decks = data.get("decks", {})
        for canonical, info in decks.items():
            canonical_clean = sanitize_deck_name(str(canonical))
            if not canonical_clean:
                continue
            self._canonical_names.append(canonical_clean)
            # 정규 명칭 자체도 맵에 등록
            self._register_alias(canonical_clean, canonical_clean)

            for alias in (info or {}).get("aliases", []):
                self._register_alias(str(alias), canonical_clean)

        logger.info(
            "덱 사전 로드 완료: %d개 정규명, %d개 별칭",
            len(self._canonical_names), len(self._alias_map),
        )

    def normalize(self, raw_name: str) -> tuple[str, float]:
        """
        덱 이름 정규화.

        Args:
            raw_name: 트윗에서 추출된 원시 덱 이름

        Returns:
            (정규화된 이름, 매칭 신뢰도 0~100)
            매칭 실패 시 (정제된 원시 이름, 0.0)
        """
        sanitized = sanitize_deck_name(raw_name)
        if not sanitized:
            return (sanitized, 0.0)

        cleaned = sanitized.lower()

        # 1단계: 정확 매칭
        if cleaned in self._alias_map:
            return (self._alias_map[cleaned], 100.0)

        # 1.5단계: 공백 무시 정확 매칭 (예: "녹자루피" ↔ "녹자 루피")
        ck = _compact_key(cleaned)
        if len(ck) >= 2 and ck in self._compact_alias_map:
            return (self._compact_alias_map[ck], 98.0)

        # 2단계: fuzzy matching
        if HAS_RAPIDFUZZ and self._alias_map:
            all_aliases = list(self._alias_map.keys())
            result = rf_process.extractOne(
                cleaned,
                all_aliases,
                scorer=fuzz.token_sort_ratio,
                score_cutoff=self.threshold,
            )
            if result:
                matched_alias, score, _ = result
                canonical = self._alias_map[matched_alias]
                logger.debug(
                    "Fuzzy 매칭: '%s' → '%s' (신뢰도 %.1f%%)",
                    raw_name, canonical, score,
                )
                return (canonical, score)

        # 매칭 실패 시 이모지·여백만 정제한 원문 유지
        logger.debug("매칭 실패: '%s'", raw_name)
        return (sanitized, 0.0)

    def get_all_canonical_names(self) -> list[str]:
        """등록된 모든 정규 덱 이름 반환"""
        return list(self._canonical_names)

    def add_alias(self, canonical: str, alias: str):
        """런타임에 별칭 추가"""
        canonical_clean = sanitize_deck_name(canonical)
        self._register_alias(alias, canonical_clean)
        if canonical_clean and canonical_clean not in self._canonical_names:
            self._canonical_names.append(canonical_clean)
