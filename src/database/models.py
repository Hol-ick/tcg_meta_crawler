"""SQLAlchemy 데이터베이스 모델 정의"""

from datetime import datetime, date
from sqlalchemy import (
    create_engine, text, Column, Integer, String, Text, Boolean,
    DateTime, Date, ForeignKey
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker
from pathlib import Path

Base = declarative_base()


class Shop(Base):
    """크롤링 대상 매장 정보"""
    __tablename__ = "shops"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False)
    x_handle = Column(String(100), unique=True, nullable=False)
    region = Column(String(50))
    game_type = Column(String(50), nullable=False, default="yugioh")
    is_active = Column(Boolean, default=True)

    raw_tweets = relationship("RawTweet", back_populates="shop")
    tournaments = relationship("Tournament", back_populates="shop")


class RawTweet(Base):
    """수집된 원시 트윗 데이터"""
    __tablename__ = "raw_tweets"

    id = Column(Integer, primary_key=True, autoincrement=True)
    tweet_id = Column(String(50), unique=True, nullable=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=False)
    tweet_text = Column(Text, nullable=False)
    tweet_date = Column(DateTime, nullable=True)
    image_urls = Column(Text, nullable=True)  # JSON array as text
    is_tournament = Column(Boolean, default=False)
    is_processed = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.now)

    shop = relationship("Shop", back_populates="raw_tweets")


class Tournament(Base):
    """파싱된 대회 정보"""
    __tablename__ = "tournaments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=False)
    raw_tweet_id = Column(Integer, ForeignKey("raw_tweets.id"), nullable=True)
    tournament_date = Column(Date, nullable=False)
    participant_count = Column(Integer, nullable=True)
    format = Column(String(100), nullable=True)
    game_type = Column(String(50), nullable=False, default="yugioh")

    shop = relationship("Shop", back_populates="tournaments")
    results = relationship("TournamentResult", back_populates="tournament")


class TournamentResult(Base):
    """대회 결과 (순위별 덱 정보)"""
    __tablename__ = "results"

    id = Column(Integer, primary_key=True, autoincrement=True)
    tournament_id = Column(Integer, ForeignKey("tournaments.id"), nullable=False)
    ranking = Column(String(20), nullable=False)
    player_name = Column(String(100), nullable=True)
    deck_name_raw = Column(String(200), nullable=False)
    deck_name_normalized = Column(String(200), nullable=False)

    tournament = relationship("Tournament", back_populates="results")


class DeckAlias(Base):
    """덱 이름 별칭 사전"""
    __tablename__ = "deck_aliases"

    id = Column(Integer, primary_key=True, autoincrement=True)
    canonical_name = Column(String(200), nullable=False)
    alias = Column(String(200), unique=True, nullable=False)
    game_type = Column(String(50), nullable=False, default="yugioh")


def get_engine(db_path: str = "data/marineford.db"):
    """SQLite 엔진 생성 (WAL 모드 + 잠금 타임아웃 20초)"""
    db_file = Path(db_path)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{db_file}",
        echo=False,
        connect_args={"timeout": 20, "check_same_thread": False},
    )
    # WAL 모드: 읽기와 쓰기가 서로를 블로킹하지 않도록 설정
    with engine.connect() as conn:
        conn.execute(text("PRAGMA journal_mode=WAL"))
        conn.execute(text("PRAGMA synchronous=NORMAL"))
    return engine


def init_db(db_path: str = "data/marineford.db"):
    """데이터베이스 초기화 — 테이블 생성"""
    engine = get_engine(db_path)
    Base.metadata.create_all(engine)
    return engine


def get_session(engine=None, db_path: str = "data/marineford.db"):
    """세션 팩토리"""
    if engine is None:
        engine = get_engine(db_path)
    Session = sessionmaker(bind=engine)
    return Session()
