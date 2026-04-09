"""
덱 이름 정규화 모듈

deck_aliases.yaml을 기반으로 트윗에서 추출된 덱 이름을
정규 명칭(canonical name)으로 변환한다.
정확 매칭 실패 시 rapidfuzz로 유사도 매칭을 수행한다.
"""

import logging
from pathlib import Path
import yaml

logger = logging.getLogger(__name__)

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
        # canonical_name 리스트
        self._canonical_names: list[str] = []
        self._load_aliases(aliases_path)

    def _load_aliases(self, path: str):
        """YAML 사전 로드"""
        yaml_path = Path(path)
        if not yaml_path.exists():
            logger.warning("덱 사전 파일 없음: %s", path)
            return

        with open(yaml_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        decks = data.get("decks", {})
        for canonical, info in decks.items():
            canonical_lower = canonical.strip()
            self._canonical_names.append(canonical_lower)
            # 정규 명칭 자체도 맵에 등록
            self._alias_map[canonical_lower.lower()] = canonical_lower

            for alias in info.get("aliases", []):
                alias_lower = alias.strip().lower()
                self._alias_map[alias_lower] = canonical_lower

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
            매칭 실패 시 (원시 이름, 0.0)
        """
        if not raw_name or not raw_name.strip():
            return (raw_name, 0.0)

        cleaned = raw_name.strip().lower()

        # 1단계: 정확 매칭
        if cleaned in self._alias_map:
            return (self._alias_map[cleaned], 100.0)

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

        # 매칭 실패
        logger.debug("매칭 실패: '%s'", raw_name)
        return (raw_name.strip(), 0.0)

    def get_all_canonical_names(self) -> list[str]:
        """등록된 모든 정규 덱 이름 반환"""
        return list(self._canonical_names)

    def add_alias(self, canonical: str, alias: str):
        """런타임에 별칭 추가"""
        self._alias_map[alias.strip().lower()] = canonical.strip()
        if canonical.strip() not in self._canonical_names:
            self._canonical_names.append(canonical.strip())
