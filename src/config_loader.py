"""
설정 파일 로더 유틸리티

config/ 디렉토리의 YAML 파일들을 파이썬 딕셔너리로 로드한다.
"""

from pathlib import Path
import yaml
import logging

logger = logging.getLogger(__name__)

CONFIG_DIR = Path(__file__).parent.parent / "config"


def load_yaml(filename: str) -> dict:
    """config/ 디렉토리의 YAML 파일 로드"""
    filepath = CONFIG_DIR / filename
    if not filepath.exists():
        logger.warning("설정 파일 없음: %s", filepath)
        return {}
    with open(filepath, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_shops() -> list[dict]:
    """매장 목록 로드"""
    data = load_yaml("shops.yaml")
    shops = data.get("shops", [])
    # 활성화된 매장만 필터링
    active = [s for s in shops if s.get("is_active", True)]
    logger.info("매장 %d개 로드 (활성 %d개)", len(shops), len(active))
    return active


def load_settings() -> dict:
    """전역 설정 로드"""
    return load_yaml("settings.yaml")


def get_active_handles() -> list[str]:
    """활성 매장의 X 핸들 리스트 반환"""
    shops = load_shops()
    return [s["x_handle"] for s in shops if s.get("x_handle")]
