"""
트윗 텍스트 파싱 모듈 (V2)

우선순위:
  0. 브래킷 패턴 (【player】《deck》 / 【player】『deck』) -- 가장 정밀
  1. 브래킷 플레이어 + 일반 텍스트 덱
  2. 브래킷 덱만 (플레이어 없음)
  3. 범용 순위 패턴 (기존 방식, 폴백)

game_type은 #해시태그에서 추출하며 extract_game_type() 함수로 외부 공개.
"""

import re
import logging
from dataclasses import dataclass, field
from datetime import date

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────
#  게임 종목 해시태그 → 정규화 이름 매핑
# ──────────────────────────────────────────────
_GAME_NORM: dict[str, str] = {
    # 유희왕 — 기본 해시태그
    "유희왕":        "유희왕",
    "遊戯王":        "유희왕",
    "遊戱王":        "유희왕",
    # 유희왕 — 포맷 해시태그 (포맷별 직접 매핑; _FORMAT_OVERRIDES 우회)
    "러시듀얼":          "유희왕_러시듀얼",
    "RushDuel":          "유희왕_러시듀얼",
    # 원피스 카드게임
    "원피스카드":        "원피스카드게임",
    "원피스카드게임":    "원피스카드게임",
    "ワンピースカード":  "원피스카드게임",
    # 포켓몬 카드게임
    "포켓몬카드":        "포켓몬카드게임",
    "포켓몬카드게임":    "포켓몬카드게임",
    "ポケモンカード":    "포켓몬카드게임",
    # 디지몬 카드게임
    "디지몬":            "디지몬카드게임",   # #디지몬 단독 해시태그
    "디지몬카드":        "디지몬카드게임",
    "디지몬카드게임":    "디지몬카드게임",
    "デジモンカード":    "디지몬카드게임",
    # 뱅가드
    "뱅가드":            "뱅가드",
    "ヴァンガード":      "뱅가드",
    # MTG
    "MTG":               "MTG",
    "마법사들의모임":    "MTG",
    # 드래곤볼
    "드래곤볼카드":      "드래곤볼카드게임",
    "드래곤볼카드게임":  "드래곤볼카드게임",
    # 니벨아레나
    "니벨아레나":        "니벨아레나",
    "nivelarena":        "니벨아레나",
    # 섀도우버스 이볼브
    "섀도우버스이볼브":  "섀도우버스이볼브",
    "섀도우버스":        "섀도우버스이볼브",
    "shadowverse":       "섀도우버스이볼브",
    # 건담 카드게임
    "건담카드게임":      "건담카드게임",
    "GUNDAMCARDGAME":    "건담카드게임",
    # 홀로라이브 OCG
    "홀로라이브OCG":     "홀로라이브OCG",
    "홀로라이브카드게임": "홀로라이브OCG",
    "hololiveOCG":       "홀로라이브OCG",
    # 울트라맨 카드게임
    "울트라맨카드게임":  "울트라맨카드게임",
    "울트라맨":          "울트라맨카드게임",
    # 그랜드 아카이브
    "그랜드아카이브":    "그랜드아카이브",
    "GrandArchive":      "그랜드아카이브",
    # 코난 카드게임
    "코난카드게임":      "코난카드게임",
    "コナンカード":      "코난카드게임",
    # 리프트바운드
    "리프트바운드":      "리프트바운드",
    "Riftbound":         "리프트바운드",
}

# \w 은 Python 3에서 유니코드 단어 문자(한글·한자 포함)를 기본 포함
_HASHTAG_PAT = re.compile(r"#(\w+)", re.UNICODE)


# ──────────────────────────────────────────────
#  포맷 오버라이드 (종목 내 세부 포맷 분리)
#
#  튜플 구조: (base_game_type, text_keyword, override_game_type)
#
#  base_game_type 이 확인된 직후, 트윗 원문에 text_keyword 가 포함되면
#  override_game_type 으로 교체하여 반환한다.
#  analyzer.py 는 override_game_type 을 독립된 game_type 으로 처리하므로
#  별도 리포트(예: 유희왕_게이트볼_meta_report.xlsx)가 자동 생성된다.
#
#  확장 예:
#    ("유희왕", "러시듀얼",  "유희왕_러시듀얼"),
#    ("유희왕", "스피드듀얼", "유희왕_스피드듀얼"),
# ──────────────────────────────────────────────
_FORMAT_OVERRIDES: list[tuple[str, str, str]] = [
    ("유희왕", "게이트볼", "유희왕_게이트볼"),
]


def _apply_format_overrides(game_type: str, text: str) -> str:
    """
    base game_type 이 결정된 뒤, 트윗 원문 키워드로 세부 포맷을 분리한다.

    _FORMAT_OVERRIDES 를 순서대로 확인하며 첫 번째 일치 항목을 반환.
    일치 항목이 없으면 game_type 을 그대로 반환한다.
    """
    for base, keyword, override in _FORMAT_OVERRIDES:
        if game_type == base and keyword in text:
            return override
    return game_type


# ──────────────────────────────────────────────
#  평문(Plain-text) 키워드 Fallback 테이블
#
#  해시태그 탐지(Pass 1)가 실패했을 때만 사용된다.
#  순서가 매칭 우선순위를 결정하므로 아래 규칙을 반드시 지킨다.
#
#  ① 유희왕 하위 포맷("게이트볼", "러시듀얼") → 반드시 기본 "유희왕"보다 먼저
#     이유: 이런 트윗에는 대부분 "유희왕"도 함께 등장하므로, "유희왕" 항목이
#           먼저 매칭되면 하위 포맷 정보를 영구적으로 잃는다.
#  ② 동일 기본 종목의 영문·한자 표기 → 기본 한국어 항목 직후에 배치
#  ③ 신규 종목 추가 시 이 테이블 하단에 추가
#
#  결과값은 _apply_format_overrides()를 통과하므로, 기본 종목("유희왕")이
#  반환된 경우에도 텍스트에 "게이트볼"이 포함되면 자동으로 상위 포맷으로
#  승격된다 (단, "게이트볼"이 위에서 이미 잡혔다면 이 과정은 스킵된다).
# ──────────────────────────────────────────────
_TEXT_KEYWORDS: list[tuple[str, str]] = [
    # ── 유희왕 하위 포맷 (기본 "유희왕"보다 반드시 앞에) ──────────────────
    ("게이트볼",    "유희왕_게이트볼"),   # 1103 게이트볼, 0403 게이트볼 등
    ("러시듀얼",    "유희왕_러시듀얼"),
    ("Rush Duel",  "유희왕_러시듀얼"),
    # ── 유희왕 기본 ────────────────────────────────────────────────────────
    ("유희왕",      "유희왕"),
    ("遊戯王",      "유희왕"),
    ("Yu-Gi-Oh",   "유희왕"),
    # ── 원피스 ─────────────────────────────────────────────────────────────
    ("원피스",      "원피스카드게임"),
    ("ONE PIECE",  "원피스카드게임"),
    # ── 포켓몬 ─────────────────────────────────────────────────────────────
    ("포켓몬",      "포켓몬카드게임"),
    # ── 디지몬 ─────────────────────────────────────────────────────────────
    ("디지몬",      "디지몬카드게임"),
    # ── 뱅가드 ─────────────────────────────────────────────────────────────
    ("뱅가드",      "뱅가드"),
    # ── 드래곤볼 ───────────────────────────────────────────────────────────
    ("드래곤볼",    "드래곤볼카드게임"),
    # ── 니벨아레나 ─────────────────────────────────────────────────────────
    ("니벨아레나",  "니벨아레나"),
    # ── MTG ────────────────────────────────────────────────────────────────
    ("MTG",        "MTG"),
    ("Magic",      "MTG"),
    # ── 신규·확장 종목 ─────────────────────────────────────────────────────
    ("섀도우버스",     "섀도우버스이볼브"),
    ("건담 카드게임",  "건담카드게임"),
    ("건담카드게임",   "건담카드게임"),
    ("GUNDAM CARD GAME", "건담카드게임"),
    ("홀로라이브",     "홀로라이브OCG"),
    ("울트라맨",       "울트라맨카드게임"),
    ("그랜드아카이브", "그랜드아카이브"),
    ("그랜드 아카이브", "그랜드아카이브"),
    ("Grand Archive",  "그랜드아카이브"),
    ("코난카드",       "코난카드게임"),
    ("코난 카드",      "코난카드게임"),
    ("コナンカード",   "코난카드게임"),
    ("리프트바운드",   "리프트바운드"),
    ("Riftbound",      "리프트바운드"),
]


def extract_game_type(text: str) -> str:
    """
    트윗 본문에서 게임 종목을 추출하고 포맷 오버라이드를 적용해 반환한다.

    두 단계(Pass)로 탐지한다.

    Pass 1 — 해시태그 우선 탐지 (빠름, 정확):
        #해시태그 토큰을 추출해 _GAME_NORM 딕셔너리와 정확 매칭한다.
        실제 종목 해시태그를 단 트윗은 여기서 처리된다.

    Pass 2 — 평문 키워드 Fallback (해시태그 없는 트윗용):
        Pass 1이 실패하면 _TEXT_KEYWORDS 테이블을 순서대로 순회하며
        텍스트 원문에 키워드가 포함되는지 확인한다.
        과거 트윗·일정 안내처럼 해시태그를 생략하는 트윗을 커버한다.

    두 경로 모두 최종적으로 _apply_format_overrides()를 통과하므로,
    기본 종목이 결정된 뒤에도 세부 포맷 키워드("게이트볼" 등)가 있으면
    자동으로 승격된다.

    main.py 에서 직접 import 해 LLM 파서 결과의 fallback 으로도 사용되므로
    오버라이드는 반드시 이 함수 안에서 처리해야 두 파서 경로를 모두 커버한다.
    """
    # ── Pass 1: 해시태그 탐지 ─────────────────────────────────────────────
    for tag in _HASHTAG_PAT.findall(text):
        normalized = _GAME_NORM.get(tag, "")
        if normalized:
            return _apply_format_overrides(normalized, text)

    # ── Pass 2: 평문 키워드 Fallback ──────────────────────────────────────
    for keyword, game_type in _TEXT_KEYWORDS:
        if keyword in text:
            return _apply_format_overrides(game_type, text)

    return ""


# ──────────────────────────────────────────────
#  순위 토큰 (패턴 조합용 원시 문자열)
#
#  매칭 예: 우승, 준우승, 1위, 2위, 3위, 1等, BEST4, 🥇, 🥇1위
# ──────────────────────────────────────────────
_RANK_RAW = (
    r"(?P<rank>"
    r"(?:🥇|🥈|🥉)?"          # 선택적 메달 이모지
    r"\s*"
    r"(?:우승|준우승|준우"
    r"|[1-9]\s*[위位등]"
    r"|BEST\s*[1-9]"
    r"|best\s*[1-9]"
    r")"
    r")"
)


# ──────────────────────────────────────────────
#  데이터 클래스
# ──────────────────────────────────────────────
@dataclass
class ParsedResult:
    """파싱된 대회 결과 1건"""
    ranking: str = ""
    player_name: str = ""
    deck_name_raw: str = ""
    participant_count: int | None = None   # 부별 참가 인원 (없으면 None)


@dataclass
class ParsedTournament:
    """파싱된 대회 정보"""
    tournament_date: date | None = None
    participant_count: int | None = None
    format: str | None = None
    game_type: str = ""          # #해시태그에서 추출한 게임 종목
    results: list[ParsedResult] = field(default_factory=list)
    is_tournament: bool = False
    raw_text: str = ""


# ──────────────────────────────────────────────
#  파서
# ──────────────────────────────────────────────
class TweetParser:
    """트윗 본문에서 대회 결과를 추출하는 파서"""

    TOURNAMENT_KEYWORDS = [
        "대회", "우승", "결과", "입상", "토너먼트",
        "1위", "준우승", "BEST", "best", "Best",
        "스위스", "Swiss", "tournament", "순위",
    ]

    # 이 키워드가 포함된 트윗은 일정/안내 공지이므로 대회 결과에서 제외
    SCHEDULE_KEYWORDS = [
        "스케쥴", "스케줄", "스케쥴안내", "스케줄안내",
        "일정안내", "일정 안내",
        "이벤트/대회", "대회/이벤트",
        "스케쥴 안내", "스케줄 안내",
    ]

    PARTICIPANT_PATTERNS = [
        re.compile(r"(\d+)\s*명\s*참가"),
        re.compile(r"참가\s*(\d+)\s*명"),
        re.compile(r"참가자\s*(\d+)\s*명"),
        re.compile(r"(\d+)\s*명\s*참여"),
        re.compile(r"(\d+)\s*인\s*참가"),
        re.compile(r"참가\s*인원\s*[:\s]*(\d+)"),
        re.compile(r"총\s*(\d+)\s*(?:명|인)(?:의\s*(?:유저|파일럿|플레이어|참가자)|\s*(?:참가|참여|과\s*함께|분들))"),
    ]

    DATE_PATTERNS = [
        re.compile(r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})"),  # 2024.01.15
        re.compile(r"(\d{1,2})[/.](\d{1,2})\s*대회"),         # 1/15 대회
        re.compile(r"(\d{1,2})월\s*(\d{1,2})일"),             # 1월 15일
    ]

    # ── 부(部) 경계 참가 인원 선언 ────────────────────────────
    # 예: (16인), (12명), [6인], [8명] -- 짝이 맞는 소괄호/대괄호만 허용
    SECTION_COUNT_PAT = re.compile(
        r"(?:\(\s*(\d+)\s*(?:인|명)\s*\)|\[\s*(\d+)\s*(?:인|명)\s*\])",
        re.UNICODE,
    )

    # ── Priority 0: 브래킷 완전 패턴 ──────────────────────────
    # 【player】《deck》 / 【player】『deck』 / 《player》「deck」
    # 연결자: '님의', 공백, 또는 없음 (예: 【player】《deck》)
    # 괄호: 【】《》『』「」 모두 지원, 순위 선택(optional)
    BRACKET_FULL_PAT = re.compile(
        r"(?:"                               # 선택적 순위 시작
        + _RANK_RAW +
        r"\s*[.:·\-\s]*)?"                  # 선택적 순위 끝
        r"[【《「](?P<player>[^】》」\n]{1,20})[】》」]"
        r"(?:[ \t]*님의[ \t]*|[ \t]*)"      # '님의', 공백, 또는 연결자 없음
        r"[《『「](?P<deck>[^》』」\n]{1,40})[》』」]",
        re.MULTILINE | re.UNICODE,
    )

    # ── Priority 0.5: 순위 필수 + 일반 텍스트 플레이어 + '님의' + 브래킷 덱 ──
    # 예: 우승 · Sora_oto 님의 《황 라미 단》 / 우승 · 허강 님의 《녹 미호크》
    # 행 시작과 순위 토큰을 필수로 요구해 일반 소개 문구 오탐을 차단한다.
    PLAIN_PLAYER_BRACKET_DECK_PAT = re.compile(
        r"^[ \t]*(?:[▶▷►•\-*🏆🎉]+[ \t]*)?"
        + _RANK_RAW +
        r"[ \t]*[.:·\-]?[ \t]*"
        r"(?P<player>[^\n【《『「】》』」·:]{1,25}?)[ \t]*님의[ \t]*"
        r"[《『「](?P<deck>[^》』」\n]{1,40})[》』」]",
        re.MULTILINE | re.UNICODE,
    )

    # ── Priority 1: 브래킷 플레이어 + 일반 텍스트 덱 ───────────
    # 1위 【홍길동】 - 스네이크아이
    # 순위 필수
    BRACKET_PLAYER_ONLY_PAT = re.compile(
        _RANK_RAW +
        r"\s*[.:·\-\s]*"
        r"[【《「](?P<player>[^】》」\n]{1,20})[】》」]"
        r"[ \t]*[-–—/][ \t]*"
        r"(?P<deck>[^\n【《『「]{2,40})",
        re.MULTILINE | re.UNICODE,
    )

    # ── Priority 2: 브래킷 덱만 (플레이어 없음) ─────────────────
    # 1위 《스네이크아이》
    BRACKET_DECK_ONLY_PAT = re.compile(
        _RANK_RAW +
        r"\s*[.:·\-\s]*"
        r"[《『「](?P<deck>[^》』」\n]{2,40})[》』」]",
        re.MULTILINE | re.UNICODE,
    )

    # ── Priority 3: 범용 순위 패턴 (기존 방식, 폴백) ────────────
    GENERIC_PATTERNS = [
        # "우승: 홍길동 - 스네이크아이"
        re.compile(
            r"(?P<rank>우승|준우승|\d\s*[위등]|BEST\s*\d)"
            r"\s*[:\-\s]\s*"
            r"(?P<player>\S{1,10}?)\s*"
            r"[-–—/]\s*"
            r"(?P<deck>.+?)$",
            re.MULTILINE,
        ),
        # "우승 스네이크아이 (홍길동)" — 덱 먼저, 플레이어 괄호 안
        re.compile(
            r"(?P<rank>우승|준우승|\d\s*[위등]|BEST\s*\d)"
            r"\s+(?P<deck>.+?)\s*"
            r"[(\[【](?P<player>[^)\]】]+)[)\]】]",
            re.MULTILINE,
        ),
        # "우승 홍길동 스네이크아이" — 공백만으로 구분
        re.compile(
            r"(?P<rank>우승|준우승|\d\s*[위등]|BEST\s*\d)"
            r"\s+(?P<player>\S{1,10})\s+"
            r"(?P<deck>[^\n]{2,40})$",
            re.MULTILINE,
        ),
        # "우승 - 스네이크아이" — 플레이어 이름 없음
        re.compile(
            r"(?P<rank>우승|준우승|\d\s*[위등]|BEST\s*\d)"
            r"\s*[-:–]\s*"
            r"(?P<deck>.+?)$",
            re.MULTILINE,
        ),
    ]

    # ── 헬퍼: 중복 방지·정제 후 results 에 추가 ─────────────────
    # 덱 구별 기호(★☆♥♦♣♠ 등)는 보존하고 트로피·축하 등 장식 이모지만 제거한다.
    _EMOJI_PAT = re.compile(r"[\U0001F300-\U0001FAFF\uFE0F\u200D]")

    @classmethod
    def _clean_deck(cls, raw: str) -> str:
        """덱 이름 앞뒤 특수문자·장식 이모지 제거 및 공백 정규화"""
        cleaned = cls._EMOJI_PAT.sub("", raw or "")
        cleaned = re.sub(r"^[\s\-:–—·]+|[\s\-:–—·]+$", "", cleaned)
        return re.sub(r"\s+", " ", cleaned).strip()

    def _collect(
        self,
        results: list[ParsedResult],
        seen: set[str],
        rank: str,
        player: str,
        deck: str,
        participant_count: int | None = None,
    ) -> None:
        rank   = (rank   or "").strip().lstrip("🥇🥈🥉").strip()
        player = (player or "").strip()
        deck   = self._clean_deck(deck or "")
        if not deck:
            return
        key = f"{rank}|{player}|{deck}"
        if key in seen:
            return
        seen.add(key)
        results.append(ParsedResult(
            ranking=rank,
            player_name=player,
            deck_name_raw=deck,
            participant_count=participant_count,
        ))

    # ── 공개 메서드 ──────────────────────────────────────────────
    def is_tournament_tweet(self, text: str) -> bool:
        # 일정/안내 공지 트윗은 대회 결과가 아님
        if any(kw in text for kw in self.SCHEDULE_KEYWORDS):
            return False
        return any(kw in text for kw in self.TOURNAMENT_KEYWORDS)

    def parse(self, text: str, tweet_date: date | None = None) -> ParsedTournament:
        result = ParsedTournament(raw_text=text)
        result.is_tournament = self.is_tournament_tweet(text)
        result.game_type = extract_game_type(text)

        if not result.is_tournament:
            return result

        for pat in self.PARTICIPANT_PATTERNS:
            m = pat.search(text)
            if m:
                result.participant_count = int(m.group(1))
                break

        result.tournament_date = self._extract_date(text, tweet_date)
        result.results = self._extract_results(text)
        return result

    def _extract_date(self, text: str, fallback: date | None) -> date | None:
        import datetime as dt
        for pattern in self.DATE_PATTERNS:
            m = pattern.search(text)
            if m:
                groups = m.groups()
                try:
                    if len(groups) == 3:
                        y, mo, d = int(groups[0]), int(groups[1]), int(groups[2])
                        if y < 100:
                            y += 2000
                        return date(y, mo, d)
                    elif len(groups) == 2:
                        mo, d = int(groups[0]), int(groups[1])
                        year = fallback.year if fallback else dt.date.today().year
                        return date(year, mo, d)
                except (ValueError, TypeError):
                    continue
        return fallback

    def _extract_results(self, text: str) -> list[ParsedResult]:
        results: list[ParsedResult] = []
        seen: set[str] = set()

        # ── 2-패스: 부(部) 경계 및 '참가 인원: N명' 오프셋 → 참가 인원수 목록 ──
        # 결과보다 앞에 선언된 인원수만 정방향으로 배정한다(뒤에 나온 타 대회 인원 역배정 금지).
        boundaries: list[tuple[int, int]] = [
            (m.start(), int(m.group(1) or m.group(2)))
            for m in self.SECTION_COUNT_PAT.finditer(text)
        ]
        for pat in self.PARTICIPANT_PATTERNS:
            for m in pat.finditer(text):
                boundaries.append((m.start(), int(m.group(1))))
        boundaries.sort(key=lambda item: item[0])

        def count_at(pos: int) -> int | None:
            """pos 이전에 마지막으로 선언된 참가 인원수를 반환. 없으면 None."""
            active: int | None = None
            for bpos, bcount in boundaries:
                if bpos <= pos:
                    active = bcount
                else:
                    break  # boundaries는 오프셋 오름차순으로 정렬됨
            return active

        def add(m: re.Match) -> None:
            g = m.groupdict()
            self._collect(results, seen,
                          g.get("rank") or "",
                          g.get("player") or "",
                          g.get("deck") or "",
                          count_at(m.start()))

        # ── Priority 0 & 0.5: 브래킷 완전 패턴 + 신형식(순위+일반 플레이어+브래킷 덱) ──
        # 두 형식이 한 트윗에 섞여 있어도 누락 없이 함께 수집한다.
        for m in self.BRACKET_FULL_PAT.finditer(text):
            add(m)
        for m in self.PLAIN_PLAYER_BRACKET_DECK_PAT.finditer(text):
            add(m)

        if results:
            return results

        # ── Priority 1: 브래킷 플레이어 + 일반 덱 ──
        for m in self.BRACKET_PLAYER_ONLY_PAT.finditer(text):
            add(m)

        if results:
            return results

        # ── Priority 2: 브래킷 덱만 ──
        for m in self.BRACKET_DECK_ONLY_PAT.finditer(text):
            add(m)

        if results:
            return results

        # ── Priority 3: 범용 패턴 (폴백) ──
        for pattern in self.GENERIC_PATTERNS:
            for m in pattern.finditer(text):
                add(m)
            if results:
                break

        return results
