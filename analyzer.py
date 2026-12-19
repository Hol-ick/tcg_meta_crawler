"""
Marineford Meta Analyzer  (analyzer.py)
=======================================
Reads CSV files produced by main.py and generates:
  • {game_type}_meta_report.xlsx  — Sheet 1: 덱 랭킹  /  Sheet 2: 플레이어 랭킹
  • {game_type}_meta_chart.png    — pie chart (점유율 %)  +  bar chart (입상 횟수)

Usage:
    python analyzer.py --input output/results_20260309.csv
    python analyzer.py --input output/              --out-dir analysis/
    python analyzer.py --input output/              --game-type 유희왕
    python analyzer.py --input output/  --top-n 20 --no-chart

집계 기준
---------
  순수 입상 횟수(Appearances)로만 집계.  가중치·Tier Points 없음.
  배치별 분류(top1 / top2 / top4 / top8)는 횟수 기반 추가 지표로 제공.
  점유율(%) = 해당 덱 입상 횟수 / 전체 입상 횟수 × 100
  동점 처리 : 1차 입상 횟수 내림차순  /  2차 1위 횟수 내림차순

Dependencies: pandas, openpyxl, matplotlib, seaborn
    pip install pandas openpyxl matplotlib seaborn
"""

import sys
import re
import math
import logging
import argparse
import platform
from pathlib import Path

import pandas as pd
import matplotlib.pyplot as plt
import matplotlib.font_manager as fm
from matplotlib.gridspec import GridSpec
import seaborn as sns

logger = logging.getLogger("analyzer")

# ── Constants ──────────────────────────────────────────────────────────────────

# Pie chart: decks whose share is below this fraction are merged into "기타"
PIE_OTHERS_THRESHOLD = 0.05  # 5 %

# How many decks to show in the horizontal bar chart
TOP_N_BAR = 15

# ── Korean font setup ──────────────────────────────────────────────────────────

def setup_korean_font() -> None:
    """
    Configure matplotlib to render Korean characters without boxes.

    Windows: looks for Malgun Gothic → Gulim → Batang in C:\\Windows\\Fonts.
    macOS  : uses AppleGothic (built-in).
    Linux  : tries NanumGothic (apt install fonts-nanum).

    Note: seaborn's set_theme() is NOT called globally here to avoid
    polluting any other matplotlib state. Style settings are applied
    per-axis inside draw_chart() instead.
    """
    system = platform.system()

    if system == "Windows":
        candidates = [
            r"C:\Windows\Fonts\malgun.ttf",   # Malgun Gothic (Windows 7+)
            r"C:\Windows\Fonts\gulim.ttc",    # Gulim
            r"C:\Windows\Fonts\batang.ttc",   # Batang
        ]
        for path in candidates:
            if Path(path).exists():
                fm.fontManager.addfont(path)
                prop = fm.FontProperties(fname=path)
                plt.rcParams["font.family"] = prop.get_name()
                logger.info(
                    "Korean font loaded: %s  (family=%s)", path, prop.get_name()
                )
                break
        else:
            logger.warning(
                "Korean Windows font not found at standard paths. "
                "Korean text may render as boxes. "
                "Install Malgun Gothic, or pass --no-chart to skip charting."
            )

    elif system == "Darwin":
        plt.rcParams["font.family"] = "AppleGothic"

    else:  # Linux / others
        for family in ["NanumGothic", "NanumBarunGothic", "UnDotum"]:
            if fm.findfont(fm.FontProperties(family=family)) != fm.findfont(
                fm.FontProperties()
            ):
                plt.rcParams["font.family"] = family
                logger.info("Korean font selected: %s", family)
                break

    # Prevent minus sign rendering as a box on any OS
    plt.rcParams["axes.unicode_minus"] = False


# ── Ranking parser ─────────────────────────────────────────────────────────────

_DIGIT_RE = re.compile(r"(\d+)")


def parse_rank(value) -> int | None:
    """
    Parse a ranking value to an integer position.

    Handles:  '1', '1위', '2위', '준우승', '우승', 'TOP4', '3-4위', '5~8위', ...
    Returns the *lowest* (= best) integer found, or None if unparseable.

    Still required even without Tier Points — used to compute
    top1 / top2 / top4 / top8 breakdown columns.
    """
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    s = str(value).strip()
    if not s or s == "nan":
        return None

    # Korean shorthand (must check before digit extraction)
    if "우승" in s and "준" not in s:
        return 1
    if "준우승" in s:
        return 2

    nums = [int(m) for m in _DIGIT_RE.findall(s)]
    return min(nums) if nums else None


# ── CSV loading ────────────────────────────────────────────────────────────────

def load_csvs(paths: list[Path]) -> pd.DataFrame:
    """
    Load and concatenate CSV files.
    Deduplicates by (tweet_id, ranking, player_name) to handle overlapping
    run.bat date ranges and accidental double-runs.
    """
    frames: list[pd.DataFrame] = []
    for p in paths:
        try:
            df = pd.read_csv(p, encoding="utf-8-sig", dtype=str)
            frames.append(df)
            logger.info("Loaded  %-40s  (%d rows)", p.name, len(df))
        except Exception as exc:
            logger.error("Cannot read %s: %s", p, exc)

    if not frames:
        logger.error("No data loaded — exiting.")
        sys.exit(1)

    combined = pd.concat(frames, ignore_index=True)
    before = len(combined)

    key_cols = [
        c for c in ("tweet_id", "ranking", "player_name")
        if c in combined.columns
    ]
    if key_cols:
        combined = combined.drop_duplicates(subset=key_cols, keep="first")

    removed = before - len(combined)
    if removed:
        logger.info(
            "Deduplicated: %d → %d rows  (removed %d duplicates)",
            before, len(combined), removed,
        )
    return combined


# ── game_type inference ────────────────────────────────────────────────────────

# Keyword list → canonical game_type name.
# Applied when the game_type column is empty/NaN.
# Order matters: check Hololive OCG before generic Yu-Gi-Oh "ocg".
_GAME_TYPE_MAP: list[tuple[list[str], str]] = [
    (["홀로라이브", "hololiveocg"],                            "홀로라이브OCG"),
    (["섀도우버스", "shadowverse"],                            "섀도우버스이볼브"),
    (["건담카드", "건담 카드", "gundamcardgame", "gundam card"], "건담카드게임"),
    (["울트라맨"],                                             "울트라맨카드게임"),
    (["그랜드아카이브", "그랜드 아카이브", "grandarchive"],     "그랜드아카이브"),
    (["코난카드", "코난 카드", "コナンカード"],                  "코난카드게임"),
    (["리프트바운드", "riftbound"],                            "리프트바운드"),
    (["니벨아레나", "nivelarena"],                             "니벨아레나"),
    (["유희왕", "ocg", "遊戯王", "yugiohtcg", "yugioh"],       "유희왕"),
    (["원피스", "one piece", "onepiece"],                      "원피스카드게임"),
    (["포켓몬", "pokemon", "포켓몬카드"],                      "포켓몬카드게임"),
    (["드래곤볼", "dragon ball", "dragonball"],                "드래곤볼카드게임"),
    (["뱅가드", "vanguard", "カードファイト"],                 "뱅가드"),
    (["디지몬", "digimon"],                                    "디지몬카드게임"),
]


def _infer_game_type(row: pd.Series) -> str:
    gt = str(row.get("game_type", "")).strip()
    if gt and gt != "nan":
        return gt
    text = str(row.get("tweet_text", "")).lower()
    for keywords, name in _GAME_TYPE_MAP:
        if any(k in text for k in keywords):
            return name
    return "Unknown"


# ── Deck name resolver ────────────────────────────────────────────────────────

_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\uFE0F\u200D]")


def _clean_deck_label(val: str) -> str:
    cleaned = _EMOJI_RE.sub("", val or "")
    return re.sub(r"\s+", " ", cleaned).strip()


def _resolve_deck(row: pd.Series) -> str:
    """
    Return the best available deck label:
      1. deck_name_normalized  (already cleaned by normalizer.py)
      2. deck_name_raw         (fallback; useful for debug)
      3. ""                    (no usable name → row will be dropped)
    """
    n = str(row.get("deck_name_normalized", "")).strip()
    if n and n.lower() != "nan":
        cleaned_n = _clean_deck_label(n)
        if cleaned_n:
            return cleaned_n
    r = str(row.get("deck_name_raw", "")).strip()
    if r and r.lower() != "nan":
        return _clean_deck_label(r)
    return ""


def _canonicalize_deck_variants(df: pd.DataFrame) -> pd.Series:
    """
    Within each game_type, unify deck labels that differ only by whitespace
    or ASCII letter casing (e.g. '녹자 루피' vs '녹자루피') into the most
    frequent spelling (tie-break: spaced form first, then alphabetical).
    """
    unified = df["deck"].copy()
    for _, grp in df.groupby("game_type", sort=False):
        counts = grp["deck"].value_counts()
        buckets: dict[str, list[tuple[str, int]]] = {}
        for label, cnt in counts.items():
            key = re.sub(r"\s+", "", str(label)).lower()
            if len(key) < 2:
                continue
            buckets.setdefault(key, []).append((str(label), int(cnt)))
        remap: dict[str, str] = {}
        for variants in buckets.values():
            if len(variants) <= 1:
                continue
            # Highest count first; on tie prefer spaced label, then lexical order.
            variants.sort(key=lambda item: (-item[1], " " not in item[0], item[0]))
            winner = variants[0][0]
            for label, _ in variants[1:]:
                remap[label] = winner
        if remap:
            unified.loc[grp.index] = grp["deck"].replace(remap)
    return unified


# ── Preprocessing ─────────────────────────────────────────────────────────────

def preprocess(df: pd.DataFrame) -> pd.DataFrame:
    """
    Enrich the raw DataFrame:
      1. Fill / infer missing game_type.
      2. Resolve deck name (normalized → raw → drop).
      3. Parse ranking → numeric rank_num (for top-N breakdown columns).
      4. Parse participant_count → numeric (for avg_participants reporting).

    No Tier Points or weighting is computed here.
    Returns a clean DataFrame ready for aggregation.
    """
    df = df.copy()

    df["game_type"] = df.apply(_infer_game_type, axis=1)
    df["deck"]      = df.apply(_resolve_deck,     axis=1)

    # rank_num as float64 so NaN comparisons work safely in agg lambdas
    df["rank_num"] = pd.to_numeric(
        df["ranking"].apply(parse_rank), errors="coerce"
    )

    # Numeric participant count for avg_participants column.
    # pd.to_numeric coerces "nan", "", non-numeric strings → NaN safely.
    p_count_col = (
        df["participant_count"]
        if "participant_count" in df.columns
        else pd.Series("", index=df.index)
    )
    df["participant_count_num"] = pd.to_numeric(p_count_col, errors="coerce")

    before = len(df)
    df = df[df["deck"] != ""].reset_index(drop=True)
    dropped = before - len(df)
    if dropped:
        logger.info("Dropped %d rows with no usable deck name.", dropped)
    if not df.empty:
        df["deck"] = _canonicalize_deck_variants(df)
    logger.info("Ready for analysis: %d rows.", len(df))
    return df


# ── Aggregation ───────────────────────────────────────────────────────────────

def aggregate_decks(df: pd.DataFrame) -> pd.DataFrame:
    """
    Per-deck statistics for one game_type slice.

    Primary sort : appearances descending
    Tie-break    : top1 descending  (more 1st-place wins = higher rank)
    Index        : 1-based rank

    Columns:
      deck, appearances, share_pct, avg_participants, top1, top2, top4, top8
    """
    agg = (
        df.groupby("deck", sort=False)
        .agg(
            # appearances = row count per deck; deck is guaranteed non-empty
            # after preprocess() so ("deck", "count") == row count.
            appearances      =("deck",                 "count"),
            # avg_participants: mean of rows that have participant count data.
            # pandas mean() skips NaN by default — missing values excluded
            # from average without pulling it toward zero.
            avg_participants =("participant_count_num", "mean"),
            top1 =("rank_num", lambda s: int((s == 1).sum())),
            top2 =("rank_num", lambda s: int((s.dropna() <= 2).sum())),
            top4 =("rank_num", lambda s: int((s.dropna() <= 4).sum())),
            top8 =("rank_num", lambda s: int((s.dropna() <= 8).sum())),
        )
        .reset_index()
    )

    # Round avg_participants; leave NaN as-is (no data → blank Excel cell)
    agg["avg_participants"] = agg["avg_participants"].round(1)

    total_appearances = agg["appearances"].sum()
    agg["share_pct"] = (
        (agg["appearances"] / total_appearances * 100).round(2)
        if total_appearances > 0 else 0.0
    )

    # Sort: appearances desc, then top1 desc as tie-break
    agg = (
        agg.sort_values(["appearances", "top1"], ascending=[False, False])
        .reset_index(drop=True)
    )
    agg.index = range(1, len(agg) + 1)
    agg.index.name = "rank"
    return agg


def aggregate_players(df: pd.DataFrame) -> pd.DataFrame:
    """
    Per-player × deck statistics for one game_type slice.
    Sorted by appearances descending.
    """
    if "player_name" not in df.columns:
        return pd.DataFrame()
    sub = df[
        df["player_name"].notna()
        & (df["player_name"] != "nan")
        & (df["player_name"] != "")
    ]
    if sub.empty:
        return pd.DataFrame()

    agg = (
        sub.groupby(["player_name", "deck"], sort=False)
        .agg(
            appearances =("deck",     "count"),
            top1 =("rank_num", lambda s: int((s == 1).sum())),
            top4 =("rank_num", lambda s: int((s.dropna() <= 4).sum())),
        )
        .reset_index()
        .sort_values("appearances", ascending=False)
        .reset_index(drop=True)
    )
    agg.index = range(1, len(agg) + 1)
    agg.index.name = "rank"
    return agg


# ── Excel export ──────────────────────────────────────────────────────────────

_DECK_COL_NAMES = {
    "rank":            "순위",
    "deck":            "Deck Name",
    "appearances":     "입상 횟수",
    "share_pct":       "점유율 %",
    "avg_participants":"평균 참가 인원",
    "top1":            "1위",
    "top2":            "Top 2",
    "top4":            "Top 4",
    "top8":            "Top 8",
}

# Explicit column order — only present columns are included.
_DECK_COL_ORDER = [
    "rank", "deck", "appearances", "share_pct", "avg_participants",
    "top1", "top2", "top4", "top8",
]

_PLAYER_COL_NAMES = {
    "rank":         "순위",
    "player_name":  "플레이어",
    "deck":         "덱",
    "appearances":  "입상 횟수",
    "top1":         "1위",
    "top4":         "Top 4",
}


def _analysis_note_lines() -> list[str]:
    """Return lines describing the analysis method for the note sheet."""
    return [
        "Marineford Collector 메타 분석 -- 집계 방법",
        "",
        "[ 분석 기준 ]",
        "  순수 입상 횟수(Appearances) 기반 집계.",
        "  참가 인원 가중치 없음 — 입상한 횟수가 곧 순위.",
        "",
        "[ 점유율 (Share %) ]",
        "  해당 덱의 입상 횟수 / 전체 입상 횟수 × 100",
        "",
        "[ 배치별 집계 ]",
        "  Top 1 / Top 2 / Top 4 / Top 8 : 각 등수 이내에 입상한 횟수.",
        "",
        "[ 평균 참가 인원 ]",
        "  이 덱이 입상한 대회들의 참가 인원 평균.",
        "  참가 인원 미기록 대회는 평균 계산에서 제외됩니다.",
        "",
        "[ 정렬 기준 ]",
        "  1차 : 입상 횟수 내림차순",
        "  2차 : 1위 횟수 내림차순 (동점 처리)",
    ]


def write_excel(
    deck_df: pd.DataFrame,
    player_df: pd.DataFrame,
    out_path: Path,
) -> None:
    """Write deck ranking, player ranking, and analysis note to one workbook."""
    with pd.ExcelWriter(out_path, engine="openpyxl") as writer:

        # Sheet 1: 메타 덱 랭킹 — explicit column order
        d = deck_df.reset_index()
        ordered_cols = [c for c in _DECK_COL_ORDER if c in d.columns]
        d = d[ordered_cols].rename(columns=_DECK_COL_NAMES)
        d.to_excel(writer, sheet_name="메타 덱 랭킹", index=False)

        # Sheet 2: 플레이어 랭킹 (omit if no player data)
        if not player_df.empty:
            p = player_df.reset_index().rename(columns=_PLAYER_COL_NAMES)
            p.to_excel(writer, sheet_name="플레이어 랭킹", index=False)

        # Sheet 3: 집계 방법 안내
        ws = writer.book.create_sheet("집계_방법_안내")
        for row_idx, line in enumerate(_analysis_note_lines(), start=1):
            ws.cell(row=row_idx, column=1, value=line)
        ws.column_dimensions["A"].width = 55

        # Auto column width for data sheets (not the note sheet)
        for sheet_name, sheet in writer.sheets.items():
            if sheet_name == "집계_방법_안내":
                continue
            for col in sheet.columns:
                max_len = max(
                    (len(str(cell.value)) for cell in col if cell.value is not None),
                    default=8,
                )
                sheet.column_dimensions[col[0].column_letter].width = min(
                    max_len + 3, 50
                )

    logger.info("Excel  → %s", out_path)


# ── Chart generation ──────────────────────────────────────────────────────────

def draw_chart(
    deck_df: pd.DataFrame,
    out_path: Path,
    game_type: str,
    others_threshold: float,
    top_n: int,
) -> None:
    """
    Two-panel figure:
      Left  — Pie chart: meta share % (appearances-based), minor decks → '기타'
      Right — Horizontal bar chart: top-N decks by appearances

    Visual style (seaborn-assisted):
      - Pie  : seaborn 'pastel' palette, clean white edges.
      - Bar  : seaborn 'Blues_r' gradient (darkest = top-ranked deck).
               Spines removed; horizontal gridlines for readability.
               Bold 'N회' label rendered at the right end of each bar.

    Why seaborn color_palette() instead of matplotlib colormaps?
      color_palette() returns perceptually uniform, aesthetically tuned
      colors directly as a list — no manual [0.3 + ...] scalar math needed.
      We do NOT call sns.set_theme() globally to avoid side-effects on
      any future matplotlib calls outside this function.
    """
    # ── Pie data: merge small slices into '기타' ───────────────────────────
    pie_labels, pie_values, others_sum = [], [], 0.0
    for _, row in deck_df.iterrows():
        if row["share_pct"] / 100 >= others_threshold:
            pie_labels.append(row["deck"])
            pie_values.append(float(row["share_pct"]))
        else:
            others_sum += float(row["share_pct"])
    if others_sum > 0:
        pie_labels.append(f"기타 ({others_sum:.1f}%)")
        pie_values.append(others_sum)

    # ── Bar data: top N, reversed so rank-1 appears at the top ────────────
    bar_df  = deck_df.head(top_n)[["deck", "appearances"]].copy()
    bar_lbl = bar_df["deck"].tolist()[::-1]
    bar_val = bar_df["appearances"].tolist()[::-1]

    n_pie  = len(pie_labels)
    n_bars = len(bar_val)

    # ── Color palettes (seaborn) ───────────────────────────────────────────
    # pastel: soft, community-friendly tones for pie slices.
    pie_colors = sns.color_palette("pastel", n_colors=max(n_pie, 1))
    # Blues_r: element-0 is darkest → assigned to the bottom bar in the
    # reversed list, which visually becomes the top (rank-1) bar.
    bar_colors = sns.color_palette("Blues_r", n_colors=max(n_bars, 1))

    # ── Figure & layout ───────────────────────────────────────────────────
    fig_h = max(8.0, top_n * 0.52)
    fig = plt.figure(figsize=(16, fig_h), facecolor="#F7F7F7")
    fig.suptitle(
        f"{game_type}  메타 분석",
        fontsize=16, fontweight="bold", y=1.02, color="#1A1A1A",
    )
    gs = GridSpec(1, 2, figure=fig, width_ratios=[1, 1.6], wspace=0.45)

    # ── Pie chart ──────────────────────────────────────────────────────────
    ax_pie = fig.add_subplot(gs[0])
    ax_pie.set_facecolor("#F7F7F7")

    _wedges, _texts, autotexts = ax_pie.pie(
        pie_values,
        labels=pie_labels,
        autopct="%1.1f%%",
        startangle=90,
        colors=pie_colors,
        wedgeprops={"linewidth": 1.4, "edgecolor": "white"},
        textprops={"fontsize": 8.5},
        pctdistance=0.80,
    )
    for at in autotexts:
        at.set_fontsize(7.5)
        at.set_color("#2A2A2A")

    ax_pie.set_title(
        "메타 점유율 (입상 횟수 기준)",
        fontsize=11, pad=16, fontweight="bold", color="#2A2A2A",
    )

    # ── Horizontal bar chart ───────────────────────────────────────────────
    ax_bar = fig.add_subplot(gs[1])
    ax_bar.set_facecolor("#F7F7F7")

    bars = ax_bar.barh(
        bar_lbl,
        bar_val,
        color=bar_colors[:n_bars] if n_bars > 0 else ["steelblue"],
        edgecolor="white",
        height=0.65,
    )

    # Bold 'N회' label — use labels= kwarg, not fmt=, because fmt= only
    # supports printf-style numeric formatting and cannot append '회'.
    ax_bar.bar_label(
        bars,
        labels=[f"{int(v)}회" for v in bar_val],
        padding=6,
        fontsize=10,
        fontweight="bold",
        color="#1A1A1A",
    )

    ax_bar.set_xlabel("입상 횟수", fontsize=10, labelpad=8, color="#444444")
    ax_bar.set_title(
        f"Top {min(top_n, n_bars)} 덱  입상 횟수",
        fontsize=11, pad=16, fontweight="bold", color="#2A2A2A",
    )
    ax_bar.tick_params(axis="y", labelsize=9, colors="#333333")
    ax_bar.tick_params(axis="x", labelsize=8, colors="#555555")

    if bar_val:
        ax_bar.set_xlim(right=max(bar_val) * 1.25)

    # Remove unnecessary spines for a clean editorial look
    ax_bar.spines[["top", "right", "left"]].set_visible(False)
    ax_bar.xaxis.grid(True, linestyle="--", linewidth=0.5, alpha=0.6, color="#CCCCCC")
    ax_bar.set_axisbelow(True)

    fig.subplots_adjust(top=0.84, wspace=0.28)
    fig.savefig(out_path, dpi=150, bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)
    logger.info("Chart  → %s", out_path)


# ── Filename sanitizer ────────────────────────────────────────────────────────

def _safe_stem(game_type: str) -> str:
    """Remove filesystem-unsafe characters from a game_type string."""
    return re.sub(r'[\\/:*?"<>|]', "_", game_type).strip("_") or "Unknown"


# ── Pipeline ──────────────────────────────────────────────────────────────────

def run(
    input_paths: list[Path],
    out_dir: Path,
    target_game_type: str | None,
    no_chart: bool,
    others_threshold: float,
    top_n: int,
) -> None:
    """Full analysis pipeline: load → preprocess → aggregate → export."""
    if not no_chart:
        setup_korean_font()

    df = load_csvs(input_paths)
    df = preprocess(df)

    all_game_types = sorted(df["game_type"].unique().tolist())
    if target_game_type:
        filtered = [gt for gt in all_game_types if gt == target_game_type]
        if not filtered:
            logger.error(
                "game_type %r not found. Available: %s",
                target_game_type, all_game_types,
            )
            sys.exit(1)
        all_game_types = filtered

    out_dir.mkdir(parents=True, exist_ok=True)
    logger.info("Processing game types: %s", all_game_types)

    outputs: list[tuple[str, Path, Path | None]] = []

    for gt in all_game_types:
        slice_df = df[df["game_type"] == gt].copy()
        logger.info("── %s  (%d rows) ──", gt, len(slice_df))
        if slice_df.empty:
            continue

        deck_df   = aggregate_decks(slice_df)
        player_df = aggregate_players(slice_df)

        stem       = _safe_stem(gt)
        excel_path = out_dir / f"{stem}_meta_report.xlsx"
        chart_path = (out_dir / f"{stem}_meta_chart.png") if not no_chart else None

        write_excel(deck_df, player_df, excel_path)

        if chart_path and len(deck_df) > 0:
            # reset_index() so 'deck' is a regular column accessible by name
            draw_chart(
                deck_df.reset_index(),
                chart_path, gt, others_threshold, top_n,
            )

        outputs.append((gt, excel_path, chart_path))

    # ── Summary banner ────────────────────────────────────────────────────
    print()
    print("=" * 58)
    print("  Meta Analysis Complete")
    print(f"  Output dir : {out_dir.resolve()}")
    for gt, excel, chart in outputs:
        print(f"  [{gt}]")
        print(f"    Excel  : {excel.name}")
        if chart:
            print(f"    Chart  : {chart.name}")
    print("=" * 58)
    print()


# ── CLI ───────────────────────────────────────────────────────────────────────

def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    ap = argparse.ArgumentParser(
        prog="analyzer.py",
        description="Marineford Collector Meta Analyzer — CSV → Excel + Chart",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python analyzer.py --input output/results_20260309.csv\n"
            "  python analyzer.py --input output/  --out-dir analysis/\n"
            "  python analyzer.py --input output/  --game-type 유희왕\n"
            "  python analyzer.py --input output/  --no-chart\n"
            "  python analyzer.py --input output/  --top-n 20\n"
        ),
    )
    ap.add_argument(
        "--input", "-i", required=True, metavar="PATH",
        help=(
            "CSV file or directory containing results_*.csv files. "
            "Multiple CSVs in a directory are concatenated and deduplicated."
        ),
    )
    ap.add_argument(
        "--out-dir", "-o", default="analysis", metavar="DIR",
        help="Output directory for Excel and PNG files (default: analysis/)",
    )
    ap.add_argument(
        "--game-type", "-g", default=None, metavar="NAME",
        help="Process only this game_type (default: all found in data)",
    )
    ap.add_argument(
        "--no-chart", action="store_true",
        help="Skip PNG chart generation (no matplotlib/seaborn required)",
    )
    ap.add_argument(
        "--others-threshold", type=float, default=PIE_OTHERS_THRESHOLD,
        metavar="F",
        help=(
            f"Pie chart: merge decks below this share fraction into '기타' "
            f"(default: {PIE_OTHERS_THRESHOLD} = 5%%)"
        ),
    )
    ap.add_argument(
        "--top-n", type=int, default=TOP_N_BAR, metavar="N",
        help=f"Number of decks to display in bar chart (default: {TOP_N_BAR})",
    )
    args = ap.parse_args()

    # ── Collect input files ────────────────────────────────────────────────
    input_path = Path(args.input)
    if input_path.is_dir():
        csv_files = sorted(input_path.glob("results_*.csv"))
        if not csv_files:
            logger.error("No results_*.csv files found in %s", input_path)
            sys.exit(1)
    elif input_path.is_file():
        csv_files = [input_path]
    else:
        logger.error("--input path not found: %s", args.input)
        sys.exit(1)

    logger.info("Input files: %s", [p.name for p in csv_files])

    run(
        input_paths=csv_files,
        out_dir=Path(args.out_dir),
        target_game_type=args.game_type,
        no_chart=args.no_chart,
        others_threshold=args.others_threshold,
        top_n=args.top_n,
    )


if __name__ == "__main__":
    main()
