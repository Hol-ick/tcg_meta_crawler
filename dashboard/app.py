"""
Marineford Collector — 유희왕 메타 분석 대시보드

Streamlit 기반 웹 대시보드.
크롤링 실행, 수집 데이터 조회, 파싱 결과 확인 등을 UI에서 수행한다.
"""

import sys
from pathlib import Path

# 프로젝트 루트를 sys.path에 추가
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import streamlit as st
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import asyncio
import json
import logging
import threading
from contextlib import contextmanager
from datetime import datetime, date, timedelta

from src.config_loader import load_shops, load_settings, get_active_handles
from src.crawler.playwright_crawler import PlaywrightCrawler, TweetData
from src.parser.tweet_parser import TweetParser
from src.parser.normalizer import DeckNormalizer
from sqlalchemy import func, desc
from src.database.models import (
    init_db, get_session, Shop, RawTweet, Tournament, TournamentResult
)
from src.parser.llm_parser import LLMParser

# ──────────────────────────────────────────────
#  로깅 설정
# ──────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────
#  페이지 설정
# ──────────────────────────────────────────────
st.set_page_config(
    page_title="Marineford Collector - 유희왕 메타 분석",
    page_icon="🎴",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ──────────────────────────────────────────────
#  DB 초기화 (앱 시작 시 1회)
# ──────────────────────────────────────────────
DB_PATH = str(PROJECT_ROOT / "data" / "marineford.db")


@st.cache_resource
def initialize_database():
    """앱 시작 시 DB 초기화"""
    engine = init_db(DB_PATH)
    return engine


engine = initialize_database()


# ──────────────────────────────────────────────
#  유틸리티 함수
# ──────────────────────────────────────────────
def get_db_session():
    """캐시된 엔진으로 세션 반환 (매번 새 엔진 생성 방지)"""
    return get_session(engine=engine)


@contextmanager
def db_session():
    """with 블록으로 안전하게 사용하는 세션 컨텍스트 매니저"""
    session = get_db_session()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@st.cache_resource
def get_parser():
    return TweetParser()


@st.cache_resource
def get_normalizer():
    aliases_path = str(PROJECT_ROOT / "config" / "deck_aliases.yaml")
    return DeckNormalizer(aliases_path=aliases_path)


@st.cache_resource
def get_llm_parser():
    return LLMParser()


# ──────────────────────────────────────────────
#  Meta analytics query helpers
# ──────────────────────────────────────────────
def query_deck_share(days: int) -> pd.DataFrame:
    """Return deck share counts for the last N days."""
    cutoff = date.today() - timedelta(days=days)
    with db_session() as session:
        rows = (
            session.query(
                TournamentResult.deck_name_normalized,
                func.count(TournamentResult.id).label("count"),
            )
            # 현재는 SELECT 컬럼이 TournamentResult 단일 테이블이라 안전하나,
            # 향후 Tournament 컬럼 추가 시 동일 버그가 재발하지 않도록 선제 명시.
            .select_from(TournamentResult)
            .join(Tournament, TournamentResult.tournament_id == Tournament.id)
            .filter(Tournament.tournament_date >= cutoff)
            .group_by(TournamentResult.deck_name_normalized)
            .order_by(desc("count"))
            .all()
        )
    if not rows:
        return pd.DataFrame(columns=["deck", "count"])
    df = pd.DataFrame(rows, columns=["deck", "count"])
    df = df[df["deck"].str.strip() != ""]
    total = df["count"].sum()
    df["share_pct"] = (df["count"] / total * 100).round(1)
    return df


def query_weekly_trend(top_n: int = 5, weeks: int = 6) -> pd.DataFrame:
    """Return weekly counts for the top N decks over the last N weeks."""
    # Determine top decks over full period
    cutoff_all = date.today() - timedelta(weeks=weeks)
    with db_session() as session:
        top_decks_rows = (
            session.query(
                TournamentResult.deck_name_normalized,
                func.count(TournamentResult.id).label("cnt"),
            )
            .select_from(TournamentResult)
            .join(Tournament, TournamentResult.tournament_id == Tournament.id)
            .filter(Tournament.tournament_date >= cutoff_all)
            .group_by(TournamentResult.deck_name_normalized)
            .order_by(desc("cnt"))
            .limit(top_n)
            .all()
        )
    top_decks = [r[0] for r in top_decks_rows if r[0].strip()]
    if not top_decks:
        return pd.DataFrame()

    # Build weekly data
    records = []
    for w in range(weeks - 1, -1, -1):
        week_start = date.today() - timedelta(weeks=w + 1)
        week_end = date.today() - timedelta(weeks=w)
        label = week_start.strftime("%m/%d")
        with db_session() as session:
            for deck in top_decks:
                cnt = (
                    session.query(func.count(TournamentResult.id))
                    .select_from(TournamentResult)
                    .join(Tournament, TournamentResult.tournament_id == Tournament.id)
                    .filter(
                        TournamentResult.deck_name_normalized == deck,
                        Tournament.tournament_date >= week_start,
                        Tournament.tournament_date < week_end,
                    )
                    .scalar()
                ) or 0
                records.append({"week": label, "deck": deck, "count": cnt})

    return pd.DataFrame(records)


def classify_tier(share_pct: float) -> str:
    if share_pct >= 15:
        return "Tier 1"
    if share_pct >= 8:
        return "Tier 2"
    if share_pct >= 3:
        return "Tier 3"
    return "Tier 4"


@st.cache_resource
def ensure_shops_in_db():
    """config의 매장 정보를 DB에 동기화 (앱 시작 시 1회만 실행)"""
    with db_session() as session:
        shops_config = load_shops()
        for shop_data in shops_config:
            existing = session.query(Shop).filter_by(
                x_handle=shop_data["x_handle"]
            ).first()
            if not existing:
                shop = Shop(
                    name=shop_data["name"],
                    x_handle=shop_data["x_handle"],
                    region=shop_data.get("region", ""),
                    game_type=shop_data.get("game_type", "yugioh"),
                    is_active=shop_data.get("is_active", True),
                )
                session.add(shop)


ensure_shops_in_db()


# ──────────────────────────────────────────────
#  크롤링 실행 함수
# ──────────────────────────────────────────────
def run_crawl_sync(handles: list[str], max_tweets: int, headless: bool) -> dict:
    """
    별도 스레드에서 새 이벤트 루프를 생성해 크롤링 실행.

    Streamlit은 자체 이벤트 루프를 사용하므로 asyncio.run()을 직접 호출하면
    'This event loop is already running' 에러가 발생할 수 있다.
    스레드를 분리하면 충돌 없이 독립적인 루프를 실행할 수 있다.
    """
    settings = load_settings()
    crawler_cfg = settings.get("crawler", {})

    crawler = PlaywrightCrawler(
        headless=headless,
        min_delay=crawler_cfg.get("min_delay", 3),
        max_delay=crawler_cfg.get("max_delay", 7),
        timeout=crawler_cfg.get("timeout", 30000),
    )

    result_holder = {}
    error_holder = {}

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result_holder["data"] = loop.run_until_complete(
                crawler.crawl_multiple(handles, max_tweets)
            )
        except Exception as e:
            error_holder["error"] = e
        finally:
            loop.close()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join()

    if "error" in error_holder:
        raise error_holder["error"]
    return result_holder.get("data", {})


def save_tweets_to_db(all_tweets: dict[str, list[TweetData]]) -> int:
    """크롤링 결과를 DB에 저장"""
    saved_count = 0
    with db_session() as session:
        for handle, tweets in all_tweets.items():
            shop = session.query(Shop).filter_by(x_handle=handle).first()
            if not shop:
                continue

            for tw in tweets:
                if tw.tweet_id:
                    exists = session.query(RawTweet).filter_by(
                        tweet_id=tw.tweet_id
                    ).first()
                    if exists:
                        continue

                raw = RawTweet(
                    tweet_id=tw.tweet_id or None,
                    shop_id=shop.id,
                    tweet_text=tw.text,
                    tweet_date=datetime.fromisoformat(tw.date) if tw.date else None,
                    image_urls=json.dumps(tw.image_urls) if tw.image_urls else None,
                    is_tournament=False,
                    is_processed=False,
                )
                session.add(raw)
                saved_count += 1
    return saved_count


def parse_and_save_results():
    """저장된 트윗을 파싱하여 대회 결과를 추출·저장 (LLM 우선, regex 폴백)"""
    llm = get_llm_parser()
    parser = llm if llm.is_available else get_parser()
    normalizer = get_normalizer()
    parsed_count = 0

    with db_session() as session:
        unprocessed = session.query(RawTweet).filter_by(is_processed=False).all()

        for raw in unprocessed:
            tweet_date_obj = raw.tweet_date.date() if raw.tweet_date else date.today()
            parsed = parser.parse(raw.tweet_text, tweet_date=tweet_date_obj)

            raw.is_tournament = parsed.is_tournament
            raw.is_processed = True

            if parsed.is_tournament and parsed.results:
                tournament = Tournament(
                    shop_id=raw.shop_id,
                    raw_tweet_id=raw.id,
                    tournament_date=parsed.tournament_date or tweet_date_obj,
                    participant_count=parsed.participant_count,
                    format=parsed.format,
                    game_type="yugioh",
                )
                session.add(tournament)
                session.flush()

                for res in parsed.results:
                    normalized_name, confidence = normalizer.normalize(res.deck_name_raw)
                    result = TournamentResult(
                        tournament_id=tournament.id,
                        ranking=res.ranking,
                        player_name=res.player_name,
                        deck_name_raw=res.deck_name_raw,
                        deck_name_normalized=normalized_name,
                    )
                    session.add(result)

                parsed_count += 1

    return parsed_count


# ──────────────────────────────────────────────
#  사이드바
# ──────────────────────────────────────────────
with st.sidebar:
    st.image("https://img.icons8.com/color/96/yu-gi-oh.png", width=64)
    st.title("Marineford Collector")
    st.caption("유희왕 메타 분석 시스템")
    st.divider()

    page = st.radio(
        "메뉴",
        ["🏠 대시보드", "🔍 크롤링", "📈 메타 분석", "📊 수집 데이터", "🃏 덱 사전"],
        index=0,
    )

    st.divider()
    st.caption("Phase 1+2+3 빌드")
    st.caption(f"DB: {Path(DB_PATH).name}")


# ══════════════════════════════════════════════
#  PAGE: 대시보드 (홈)
# ══════════════════════════════════════════════
if page == "🏠 대시보드":
    st.title("🎴 Marineford Collector — 유희왕 메타 분석 대시보드")
    st.markdown("오프라인 TCG 매장의 X(트위터) 대회 결과를 수집하고 메타를 분석합니다.")

    # 통계 카드
    with db_session() as session:
        total_tweets = session.query(RawTweet).count()
        tournament_tweets = session.query(RawTweet).filter_by(is_tournament=True).count()
        total_tournaments = session.query(Tournament).count()
        total_results = session.query(TournamentResult).count()
        total_shops = session.query(Shop).filter_by(is_active=True).count()

    col1, col2, col3, col4, col5 = st.columns(5)
    col1.metric("등록 매장", f"{total_shops}개")
    col2.metric("수집 트윗", f"{total_tweets}건")
    col3.metric("대회 트윗", f"{tournament_tweets}건")
    col4.metric("파싱 대회", f"{total_tournaments}건")
    col5.metric("입상 기록", f"{total_results}건")

    st.divider()

    # 최근 파싱 결과 미리보기
    if total_results > 0:
        st.subheader("📋 최근 입상 기록")
        with db_session() as session:
            recent = (
                session.query(
                    TournamentResult.ranking,
                    TournamentResult.player_name,
                    TournamentResult.deck_name_raw,
                    TournamentResult.deck_name_normalized,
                    Tournament.tournament_date,
                    Shop.name.label("shop_name"),
                )
                # select_from: FROM 절의 루트 테이블을 TournamentResult로 고정.
                # 컬럼이 3개 테이블에 걸쳐 있으므로 명시하지 않으면
                # SQLAlchemy가 FROM results, tournaments, shops (크로스 조인)을 만들고
                # 이후 .join()이 모호해져 InvalidRequestError 발생.
                .select_from(TournamentResult)
                .join(Tournament, TournamentResult.tournament_id == Tournament.id)
                .join(Shop, Tournament.shop_id == Shop.id)
                .order_by(Tournament.tournament_date.desc())
                .limit(20)
                .all()
            )

        if recent:
            df = pd.DataFrame(recent, columns=[
                "순위", "플레이어", "원본 덱 이름", "정규화 덱 이름", "대회 날짜", "매장"
            ])
            st.dataframe(df, use_container_width=True, hide_index=True)
    else:
        st.info("아직 수집된 데이터가 없습니다. '크롤링' 메뉴에서 데이터를 수집해 보세요.")


# ══════════════════════════════════════════════
#  PAGE: 크롤링
# ══════════════════════════════════════════════
elif page == "🔍 크롤링":
    st.title("🔍 X(트위터) 크롤링")
    st.markdown("대상 매장 계정의 최근 트윗을 수집합니다.")

    # 매장 선택
    shops = load_shops()
    shop_options = {s["name"]: s["x_handle"] for s in shops}

    st.subheader("크롤링 설정")

    col1, col2 = st.columns(2)

    with col1:
        selected_shops = st.multiselect(
            "대상 매장 선택",
            options=list(shop_options.keys()),
            default=list(shop_options.keys()),
        )

    with col2:
        max_tweets = st.slider("계정당 최대 수집 트윗 수", 5, 50, 20)
        headless = st.checkbox("Headless 모드 (브라우저 숨김)", value=True)

    selected_handles = [shop_options[name] for name in selected_shops]

    st.divider()

    # ── 크롤링 실행 버튼 ──
    if "crawl_running" not in st.session_state:
        st.session_state.crawl_running = False

    if st.button(
        "🚀 크롤링 시작",
        type="primary",
        use_container_width=True,
        disabled=st.session_state.crawl_running,
    ):
        if not selected_handles:
            st.warning("매장을 하나 이상 선택해 주세요.")
        else:
            st.session_state.crawl_running = True
            progress_bar = st.progress(0, text="크롤링 준비 중...")
            st.info(f"대상 계정: {', '.join(selected_handles)}")

            try:
                progress_bar.progress(10, text="브라우저 시작 중...")

                # 별도 스레드에서 이벤트 루프를 생성하여 Streamlit 루프 충돌 방지
                all_tweets = run_crawl_sync(selected_handles, max_tweets, headless)

                progress_bar.progress(60, text="크롤링 완료, DB 저장 중...")
                saved = save_tweets_to_db(all_tweets)

                progress_bar.progress(80, text="트윗 파싱 중...")
                parsed = parse_and_save_results()

                progress_bar.progress(100, text="완료!")

                total_collected = sum(len(tw) for tw in all_tweets.values())
                st.success(
                    f"크롤링 완료!  "
                    f"수집: {total_collected}건 | "
                    f"신규 저장: {saved}건 | "
                    f"대회 파싱: {parsed}건"
                )

                if all_tweets:
                    st.subheader("📥 수집된 트윗 미리보기")
                    rows = []
                    for handle, tweets in all_tweets.items():
                        for tw in tweets:
                            rows.append({
                                "계정": f"@{handle}",
                                "텍스트": tw.text[:200] + ("..." if len(tw.text) > 200 else ""),
                                "날짜": tw.date or "N/A",
                                "이미지": len(tw.image_urls),
                            })
                    if rows:
                        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

            except Exception as e:
                progress_bar.progress(100, text="오류 발생")
                st.error(f"크롤링 중 오류가 발생했습니다: {e}")
                logger.exception("크롤링 오류")
            finally:
                st.session_state.crawl_running = False

    st.divider()

    # ── 수동 텍스트 입력 (테스트용) ──
    st.subheader("📝 수동 입력 테스트")
    st.caption("크롤링 없이 트윗 텍스트를 직접 입력하여 파싱을 테스트할 수 있습니다.")

    sample_text = st.text_area(
        "트윗 텍스트 입력",
        placeholder=(
            "예시:\n"
            "1/15 유희왕 대회결과 (8명 참가)\n"
            "우승: 김철수 - 스네이크아이\n"
            "준우승: 이영희 - 염왕\n"
            "BEST4: 박민수 - 천배룡\n"
            "BEST4: 최지은 - 키메라"
        ),
        height=180,
    )

    if st.button("🧪 파싱 테스트", use_container_width=True):
        if sample_text.strip():
            parser = get_parser()
            normalizer = get_normalizer()
            parsed = parser.parse(sample_text)

            col1, col2 = st.columns(2)

            with col1:
                st.markdown("**파싱 결과**")
                st.write(f"- 대회 트윗 여부: `{parsed.is_tournament}`")
                st.write(f"- 대회 날짜: `{parsed.tournament_date}`")
                st.write(f"- 참가 인원: `{parsed.participant_count}`")

            with col2:
                st.markdown("**추출 결과**")
                if parsed.results:
                    rows = []
                    for r in parsed.results:
                        norm_name, conf = normalizer.normalize(r.deck_name_raw)
                        rows.append({
                            "순위": r.ranking,
                            "플레이어": r.player_name,
                            "원본 덱": r.deck_name_raw,
                            "정규화 덱": norm_name,
                            "신뢰도": f"{conf:.0f}%",
                        })
                    st.dataframe(
                        pd.DataFrame(rows),
                        use_container_width=True,
                        hide_index=True,
                    )
                else:
                    st.warning("추출된 결과가 없습니다.")
        else:
            st.warning("텍스트를 입력해 주세요.")


# ══════════════════════════════════════════════
#  PAGE: 메타 분석
# ══════════════════════════════════════════════
elif page == "📈 메타 분석":
    st.title("📈 메타 분석")
    st.markdown("수집된 대회 데이터를 기반으로 덱 분포와 메타 추이를 시각화합니다.")

    # ── 기간 선택 ──
    col_left, _ = st.columns([1, 3])
    with col_left:
        period_days = st.selectbox("분석 기간", [7, 14, 30, 90], index=1, format_func=lambda x: f"최근 {x}일")

    df_share = query_deck_share(period_days)

    if df_share.empty:
        st.info("해당 기간에 파싱된 대회 결과가 없습니다. 먼저 크롤링 후 파싱을 실행해 주세요.")
    else:
        # ── 1. 덱 쉐어율 파이 차트 ──
        st.subheader("🥧 덱 쉐어율")

        # 5% 미만은 'Others'로 묶기
        df_pie = df_share.copy()
        threshold = 5.0
        minor = df_pie[df_pie["share_pct"] < threshold]
        major = df_pie[df_pie["share_pct"] >= threshold]

        if not minor.empty:
            others_row = pd.DataFrame([{
                "deck": "Others",
                "count": minor["count"].sum(),
                "share_pct": minor["share_pct"].sum(),
            }])
            df_pie = pd.concat([major, others_row], ignore_index=True)

        fig_pie = px.pie(
            df_pie,
            names="deck",
            values="count",
            hover_data={"share_pct": True},
            color_discrete_sequence=px.colors.qualitative.Set3,
        )
        fig_pie.update_traces(
            textposition="inside",
            textinfo="percent+label",
            hovertemplate="<b>%{label}</b><br>입상 수: %{value}<br>비율: %{customdata[0]:.1f}%",
        )
        fig_pie.update_layout(showlegend=True, height=450)
        st.plotly_chart(fig_pie, use_container_width=True)

        st.divider()

        # ── 2. 주간 Top 5 추이 라인 차트 ──
        st.subheader("📉 주간 메타 변동 추이 (Top 5 덱)")

        df_trend = query_weekly_trend(top_n=5, weeks=6)

        if df_trend.empty:
            st.info("주간 추이를 계산할 데이터가 부족합니다.")
        else:
            fig_line = px.line(
                df_trend,
                x="week",
                y="count",
                color="deck",
                markers=True,
                labels={"week": "주간", "count": "입상 수", "deck": "덱"},
                color_discrete_sequence=px.colors.qualitative.Plotly,
            )
            fig_line.update_layout(
                height=400,
                xaxis_title="기준 주차 (시작일)",
                yaxis_title="입상 횟수",
                legend_title="덱 이름",
            )
            st.plotly_chart(fig_line, use_container_width=True)

        st.divider()

        # ── 3. 메타 티어표 ──
        st.subheader("🏆 메타 티어표")
        st.caption("쉐어율 기준: Tier1 ≥15% / Tier2 ≥8% / Tier3 ≥3% / Tier4 <3%")

        df_tier = df_share.copy()
        df_tier["tier"] = df_tier["share_pct"].apply(classify_tier)
        df_tier = df_tier.rename(columns={
            "deck": "덱 이름",
            "count": "입상 수",
            "share_pct": "쉐어율 (%)",
            "tier": "티어",
        })

        tier_colors = {
            "Tier 1": "#FFD700",
            "Tier 2": "#C0C0C0",
            "Tier 3": "#CD7F32",
            "Tier 4": "#AAAAAA",
        }

        for tier_name, color in tier_colors.items():
            tier_df = df_tier[df_tier["티어"] == tier_name]
            if tier_df.empty:
                continue
            st.markdown(
                f'<span style="background:{color};padding:2px 10px;border-radius:4px;'
                f'font-weight:bold;color:#222;">{tier_name}</span>',
                unsafe_allow_html=True,
            )
            st.dataframe(
                tier_df[["덱 이름", "입상 수", "쉐어율 (%)"]],
                use_container_width=True,
                hide_index=True,
            )


# ══════════════════════════════════════════════
#  PAGE: 수집 데이터 조회
# ══════════════════════════════════════════════
elif page == "📊 수집 데이터":
    st.title("📊 수집 데이터 조회")

    tab1, tab2, tab3 = st.tabs(["원시 트윗", "파싱된 대회", "입상 기록"])

    with tab1:
        with db_session() as session:
            raw_tweets = (
                session.query(
                    RawTweet.id,
                    RawTweet.tweet_text,
                    RawTweet.tweet_date,
                    RawTweet.is_tournament,
                    RawTweet.is_processed,
                    Shop.name.label("shop_name"),
                )
                # RawTweet + Shop 컬럼이 섞여 있으므로 select_from + 명시적 ON 필수
                .select_from(RawTweet)
                .join(Shop, RawTweet.shop_id == Shop.id)
                .order_by(RawTweet.created_at.desc())
                .limit(100)
                .all()
            )

        if raw_tweets:
            df = pd.DataFrame(raw_tweets, columns=[
                "ID", "트윗 내용", "트윗 날짜", "대회여부", "처리여부", "매장"
            ])
            st.dataframe(df, use_container_width=True, hide_index=True)
        else:
            st.info("수집된 트윗이 없습니다.")

    with tab2:
        with db_session() as session:
            tournaments = (
                session.query(
                    Tournament.id,
                    Tournament.tournament_date,
                    Tournament.participant_count,
                    Tournament.format,
                    Shop.name.label("shop_name"),
                )
                # Tournament + Shop 컬럼 혼재 → select_from + 명시적 ON 필수
                .select_from(Tournament)
                .join(Shop, Tournament.shop_id == Shop.id)
                .order_by(Tournament.tournament_date.desc())
                .limit(100)
                .all()
            )

        if tournaments:
            df = pd.DataFrame(tournaments, columns=[
                "ID", "대회 날짜", "참가 인원", "형식", "매장"
            ])
            st.dataframe(df, use_container_width=True, hide_index=True)
        else:
            st.info("파싱된 대회가 없습니다.")

    with tab3:
        with db_session() as session:
            results = (
                session.query(
                    TournamentResult.ranking,
                    TournamentResult.player_name,
                    TournamentResult.deck_name_raw,
                    TournamentResult.deck_name_normalized,
                    Tournament.tournament_date,
                    Shop.name.label("shop_name"),
                )
                # 보고된 버그 위치 (원래 724번 줄).
                # 3개 테이블 컬럼 혼재 + 암시적 join → InvalidRequestError.
                # select_from으로 루트 고정 + 모든 join에 명시적 ON 조건 적용.
                .select_from(TournamentResult)
                .join(Tournament, TournamentResult.tournament_id == Tournament.id)
                .join(Shop, Tournament.shop_id == Shop.id)
                .order_by(Tournament.tournament_date.desc())
                .limit(100)
                .all()
            )

        if results:
            df = pd.DataFrame(results, columns=[
                "순위", "플레이어", "원본 덱", "정규화 덱", "날짜", "매장"
            ])
            st.dataframe(df, use_container_width=True, hide_index=True)
        else:
            st.info("입상 기록이 없습니다.")


# ══════════════════════════════════════════════
#  PAGE: 덱 사전 관리
# ══════════════════════════════════════════════
elif page == "🃏 덱 사전":
    st.title("🃏 덱 이름 사전")
    st.markdown("현재 등록된 덱 이름과 별칭 목록입니다.")

    normalizer = get_normalizer()

    # 현재 사전 표시
    aliases_path = PROJECT_ROOT / "config" / "deck_aliases.yaml"
    import yaml
    with open(aliases_path, "r", encoding="utf-8") as f:
        deck_data = yaml.safe_load(f)

    decks = deck_data.get("decks", {})

    for deck_name, info in decks.items():
        aliases = info.get("aliases", [])
        with st.expander(f"**{deck_name}** ({len(aliases)}개 별칭)"):
            for alias in aliases:
                st.markdown(f"  - `{alias}`")

    st.divider()

    # 덱 이름 테스트
    st.subheader("🔎 덱 이름 매칭 테스트")
    test_name = st.text_input("덱 이름 입력", placeholder="예: 뱀눈, FK SE, 센추리온...")

    if test_name:
        norm, conf = normalizer.normalize(test_name)
        if conf > 0:
            st.success(f"**'{test_name}'** → **'{norm}'** (신뢰도: {conf:.0f}%)")
        else:
            st.warning(f"**'{test_name}'** → 매칭 실패 (사전에 미등록)")
