"""
미국 가격·거래량 기반 스윙 데스크 & 타임머신 관심종목 선별 파이프라인
- 원천: Nasdaq 스크리너 API (유니버스) + Alpaca SIP 일봉 (OHLCV, split 보정)
- 출력: data/bars_cache.parquet, docs/data/{meta.json, universe.json, swing.json, bars_lite.json, history.json, tracker.json}
"""

import hashlib
import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
OUT_DIR = ROOT / "docs" / "data"
CACHE_FILE = DATA_DIR / "bars_cache.parquet"

DATA_DIR.mkdir(parents=True, exist_ok=True)
OUT_DIR.mkdir(parents=True, exist_ok=True)

APCA_KEY = os.environ.get("APCA_KEY_ID", "").strip()
APCA_SECRET = os.environ.get("APCA_SECRET", "").strip()
if not APCA_KEY or not APCA_SECRET:
    raise RuntimeError("APCA_KEY_ID 및 APCA_SECRET 환경변수가 필요합니다.")

ALPACA_HEADERS = {
    "APCA-API-KEY-ID": APCA_KEY,
    "APCA-API-SECRET-KEY": APCA_SECRET,
}
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
}

EXCLUDE_NAME_RE = re.compile(
    r"\b(warrant|rights|unit|units|notes|debenture|preferred|etn|trust|acquisition corp)\b",
    re.IGNORECASE,
)


def fetch_nasdaq_universe(min_cap: float = 5e8) -> pd.DataFrame:
    """Nasdaq 스크리너 API에서 시총 5억 달러 이상 일반 주식 유니버스 확보"""
    url = "https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=10000&download=true"
    r = requests.get(url, headers=HTTP_HEADERS, timeout=30)
    r.raise_for_status()
    rows = r.json()["data"]["rows"]
    df = pd.DataFrame(rows)

    df["marketCap"] = pd.to_numeric(df["marketCap"], errors="coerce").fillna(0.0)
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    df["symbol"] = df["symbol"].astype(str).str.strip()
    df["name"] = df["name"].astype(str).str.strip()

    # 일반 티커(1~5자 대문자) & 교환사채/워런트/SPAC 유닛 제외 & 시총 5억 달러 이상
    df = df[df["symbol"].str.match(r"^[A-Z]{1,5}$", na=False)]
    df = df[~df["name"].str.contains(EXCLUDE_NAME_RE, na=False)]
    df = df[df["marketCap"] >= min_cap].copy()

    df["isAdr"] = df["name"].str.contains(r"\b(ADR|ADS|American Depositary)\b", case=False, regex=True, na=False)
    df["sector"] = df["sector"].replace("", "Unknown").fillna("Unknown")
    df["industry"] = df["industry"].replace("", "Unknown").fillna("Unknown")
    return df[["symbol", "name", "marketCap", "sector", "industry", "isAdr"]].drop_duplicates("symbol")


def fetch_alpaca_bars(symbols: list[str], start_date: str, end_date: str, chunk_size: int = 200) -> pd.DataFrame:
    """Alpaca SIP 일봉 배치 조회 (액면분할 보정)"""
    records = []
    for i in range(0, len(symbols), chunk_size):
        batch = symbols[i : i + chunk_size]
        page_token = None
        while True:
            params = {
                "symbols": ",".join(batch),
                "timeframe": "1Day",
                "start": f"{start_date}T00:00:00Z",
                "end": f"{end_date}T23:59:59Z",
                "adjustment": "split",
                "feed": "sip",
                "limit": 10000,
            }
            import datetime as _dt
            params["end"] = min(params["end"], (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(minutes=16)).strftime("%Y-%m-%dT%H:%M:%SZ"))
            if page_token:
                params["page_token"] = page_token
            r = requests.get(
                "https://data.alpaca.markets/v2/stocks/bars",
                headers=ALPACA_HEADERS,
                params=params,
                timeout=30,
            )
            if r.status_code != 200: print("ALPACA ERROR:", r.status_code, r.text)
            r.raise_for_status()
            payload = r.json()
            for sym, bars in payload.get("bars", {}).items():
                for b in bars:
                    records.append({
                        "symbol": sym,
                        "date": b["t"][:10],
                        "open": float(b["o"]),
                        "high": float(b["h"]),
                        "low": float(b["l"]),
                        "close": float(b["c"]),
                        "volume": int(b["v"]),
                    })
            page_token = payload.get("next_page_token")
            if not page_token:
                break
        time.sleep(0.15)
    return pd.DataFrame(records)


def update_bars_cache(symbols: list[str]) -> pd.DataFrame:
    """최근 180일 롤링 일봉 캐시 증분 갱신"""
    today_utc = datetime.now(timezone.utc)
    end_str = today_utc.strftime("%Y-%m-%d")

    if CACHE_FILE.exists():
        cached = pd.read_parquet(CACHE_FILE)
        # 기존 캐시에 없는 신규 편입 종목은 180일치, 기존 종목은 최근 7일치 증분
        existing_syms = set(cached["symbol"].unique())
        new_syms = [s for s in symbols if s not in existing_syms]

        parts = [cached]
        start_inc = (today_utc - timedelta(days=8)).strftime("%Y-%m-%d")
        fresh_inc = fetch_alpaca_bars(symbols, start_inc, end_str)
        if not fresh_inc.empty:
            parts.append(fresh_inc)
        if new_syms:
            start_new = (today_utc - timedelta(days=190)).strftime("%Y-%m-%d")
            fresh_new = fetch_alpaca_bars(new_syms, start_new, end_str)
            if not fresh_new.empty:
                parts.append(fresh_new)
        df = pd.concat(parts, ignore_index=True)
    else:
        start_str = (today_utc - timedelta(days=190)).strftime("%Y-%m-%d")
        df = fetch_alpaca_bars(symbols, start_str, end_str)

    cutoff = (today_utc - timedelta(days=200)).strftime("%Y-%m-%d")
    df = (
        df[df["date"] >= cutoff]
        .drop_duplicates(subset=["symbol", "date"], keep="last")
        .sort_values(["symbol", "date"])
        .reset_index(drop=True)
    )
    df.to_parquet(CACHE_FILE, index=False)
    return df


def calc_atr_pct(g: pd.DataFrame, period: int = 14) -> float:
    """ATR(14) / 종가 비율"""
    if len(g) < period + 1:
        return 0.0
    h = g["high"].values
    l = g["low"].values
    c = g["close"].values
    prev_c = np.roll(c, 1)
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
    atr = float(np.mean(tr[-period:]))
    return atr / c[-1] if c[-1] > 0 else 0.0


def calc_rsi_wilder(closes: np.ndarray, period: int = 14) -> tuple[float, float]:
    """Wilder 방식 RSI(14) — (전일 RSI, 당일 RSI) 반환"""
    if len(closes) < period + 2:
        return 50.0, 50.0
    sub = closes[-65:] if len(closes) > 65 else closes
    deltas = np.diff(sub)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)

    avg_g = float(np.mean(gains[:period]))
    avg_l = float(np.mean(losses[:period]))
    rsis = []
    for idx in range(period, len(deltas)):
        avg_g = (avg_g * (period - 1) + gains[idx]) / period
        avg_l = (avg_l * (period - 1) + losses[idx]) / period
        if avg_l == 0:
            rsis.append(100.0)
        else:
            rs = avg_g / avg_l
            rsis.append(100.0 - (100.0 / (1.0 + rs)))
    if len(rsis) < 2:
        return 50.0, 50.0
    return float(rsis[-2]), float(rsis[-1])


def run_time_machine(
    g: pd.DataFrame,
    symbol: str,
    asof: str,
    entry: float,
    stop: float,
    target: float,
    hold_days: int = 10,
    n_sims: int = 10000,
) -> dict | None:
    """
    최근 60거래일(최소 40일) 일별 [등락률, 시가/고가/저가 상대위치] 복원추출 10,000회 시뮬레이션.
    결정론적 해시 시드 사용, 하루 변동폭 0.6% 미만 종목은 제외.
    """
    sub = g.tail(61).copy()
    if len(sub) < 41 or entry <= stop or target <= entry:
        return None

    c = sub["close"].values
    o = sub["open"].values
    h = sub["high"].values
    l = sub["low"].values

    prev_c = c[:-1]
    ret = (c[1:] / prev_c) - 1.0
    o_rel = (o[1:] / prev_c) - 1.0
    h_rel = (h[1:] / prev_c) - 1.0
    l_rel = (l[1:] / prev_c) - 1.0

    # 평균 하루 변동폭 0.6% 미만 제외 (인수합병 대기 등 가격 고정 종목)
    avg_range = float(np.mean((h[1:] - l[1:]) / np.maximum(c[1:], 1e-6)))
    if avg_range < 0.006:
        return None

    seed_str = f"{symbol}|{asof}|{entry:.2f}|{stop:.2f}|{target:.2f}|{hold_days}"
    seed = int(hashlib.sha256(seed_str.encode("utf-8")).hexdigest()[:8], 16)
    rng = np.random.default_rng(seed)

    risk = entry - stop
    n_pool = len(ret)
    idx_mat = rng.integers(0, n_pool, size=(n_sims, hold_days))

    prices = np.full(n_sims, entry, dtype=np.float64)
    status = np.zeros(n_sims, dtype=np.int8)  # 0=open, 1=target, -1=stop
    exit_px = np.zeros(n_sims, dtype=np.float64)

    for d in range(hold_days):
        active = status == 0
        if not np.any(active):
            break
        k = idx_mat[active, d]
        p0 = prices[active]
        op = p0 * (1.0 + o_rel[k])
        hi = p0 * (1.0 + h_rel[k])
        lo = p0 * (1.0 + l_rel[k])
        cl = p0 * (1.0 + ret[k])

        st = np.zeros(len(p0), dtype=np.int8)
        ex = cl.copy()

        # 시가 갭 판정 (보수적: 손절 우선)
        gap_stop = op <= stop
        gap_tgt = (~gap_stop) & (op >= target)
        st[gap_stop] = -1
        ex[gap_stop] = op[gap_stop]
        st[gap_tgt] = 1
        ex[gap_tgt] = op[gap_tgt]

        # 장중 판정 (같은 날 둘 다 닿으면 손절)
        rem = st == 0
        hit_stop = rem & (lo <= stop)
        hit_tgt = rem & (~hit_stop) & (hi >= target)
        st[hit_stop] = -1
        ex[hit_stop] = stop
        st[hit_tgt] = 1
        ex[hit_tgt] = target

        active_idx = np.where(active)[0]
        done = st != 0
        status[active_idx[done]] = st[done]
        exit_px[active_idx[done]] = ex[done]
        prices[active_idx[~done]] = cl[~done]

    # 미결 포지션은 만기 종가 청산
    still_open = status == 0
    exit_px[still_open] = prices[still_open]

    r_vals = (exit_px - entry) / risk
    p_target = float(np.mean(status == 1) * 100.0)
    p_stop = float(np.mean(status == -1) * 100.0)
    p_open = float(np.mean(status == 0) * 100.0)
    avg_r = float(np.mean(r_vals))

    return {
        "pTarget": round(p_target, 1),
        "pStop": round(p_stop, 1),
        "pOpen": round(p_open, 1),
        "edge": round(p_target - p_stop, 1),
        "avgR": round(avg_r, 3),
        "pass": p_target > p_stop,
        "avgRangePct": round(avg_range * 100.0, 2),
    }


def scan_swing_candidates(bars: pd.DataFrame, uni: pd.DataFrame, top_n: int = 40) -> tuple[str, list[dict], dict]:
    """스윙 데스크 3대 셋업(+거래대금 급증) 스캐너 & 타임머신 선별"""
    latest_date = str(bars["date"].max())
    meta_map = uni.set_index("symbol").to_dict("index")

    candidates = []
    bars_lite = {}

    for sym, g in bars.groupby("symbol"):
        if len(g) < 60 or str(g["date"].iloc[-1]) != latest_date:
            continue

        info = meta_map.get(sym)
        if not info:
            continue

        g = g.reset_index(drop=True)
        dv = g["close"] * g["volume"]
        dv20_prev = float(dv.iloc[-21:-1].mean())
        dv_today = float(dv.iloc[-1])
        mcap = float(info["marketCap"])

        # 유니버스 1차 필터: 20일 평균 거래대금 $10M↑ 또는 시총 $2B↑ (단, 최소 $5M 유동성)
        if dv20_prev < 5e6 or (dv20_prev < 1e7 and mcap < 2e9):
            continue

        last = g.iloc[-1]
        prev = g.iloc[-2]
        close = float(last["close"])
        prev_close = float(prev["close"])
        ret1d = (close / prev_close - 1.0) if prev_close > 0 else 0.0
        ret20d = (close / float(g["close"].iloc[-21]) - 1.0) if len(g) >= 21 else 0.0
        dv_ratio = dv_today / dv20_prev if dv20_prev > 0 else 0.0
        vol20 = float(g["volume"].iloc[-21:-1].mean())

        atr_pct = calc_atr_pct(g, 14)
        rsi_prev, rsi_now = calc_rsi_wilder(g["close"].values, 14)

        setups = []
        ref_price = close

        # 1) 신고가 돌파: 종가 > 직전 20거래일 최고가 AND 당일 거래대금 >= 20일 평균 * 1.5
        prev20_high = float(g["high"].iloc[-21:-1].max())
        if close > prev20_high and dv_ratio >= 1.5:
            setups.append("신고가돌파")
            ref_price = close

        # 2) 깃발형: 25->5거래일 전 +15%↑, 최근 5일 고저 폭 <= 8%, 종가 >= 25일 고점 * 0.95
        if len(g) >= 26:
            c25 = float(g["close"].iloc[-26])
            c5 = float(g["close"].iloc[-6])
            runup = (c5 / c25 - 1.0) if c25 > 0 else 0.0
            last5_hi = float(g["high"].iloc[-5:].max())
            last5_lo = float(g["low"].iloc[-5:].min())
            box_rng = (last5_hi - last5_lo) / last5_lo if last5_lo > 0 else 1.0
            hi25 = float(g["high"].iloc[-25:].max())
            if runup >= 0.15 and box_rng <= 0.08 and close >= hi25 * 0.95:
                setups.append("깃발형")
                if "신고가돌파" not in setups:
                    ref_price = last5_hi

        # 3) 과매도 반등: 전일 RSI(14) < 30 AND 오늘 종가 > 전일 종가
        if rsi_prev < 30.0 and close > prev_close:
            setups.append("과매도반등")

        # 보조 태그: 거래대금 급증 (양봉 + 3%↑ + 대금 2.5배↑)
        is_bull = close > float(last["open"])
        if ret1d >= 0.03 and is_bull and dv_ratio >= 2.5:
            setups.append("거래대금급증")

        if not setups:
            continue

        # 기본 청산 계획: 손절 = 진입가 * (1 - 2*ATR%), 목표 = 진입가 + 2*(진입가 - 손절)
        stop = round(close * max(1.0 - 2.0 * atr_pct, 0.5), 2)
        target = round(close + 2.0 * (close - stop), 2)

        tm = run_time_machine(g, sym, latest_date, close, stop, target, hold_days=10, n_sims=10000)
        ibs = (close - float(last["low"])) / max(float(last["high"]) - float(last["low"]), 1e-6)

        candidates.append({
            "date": latest_date,
            "symbol": sym,
            "name": info["name"],
            "sector": info["sector"],
            "industry": info["industry"],
            "isAdr": bool(info["isAdr"]),
            "marketCapB": round(mcap / 1e9, 2),
            "close": round(close, 2),
            "ret1d": round(ret1d * 100.0, 2),
            "ret20d": round(ret20d * 100.0, 2),
            "dvM": round(dv_today / 1e6, 1),
            "dv20M": round(dv20_prev / 1e6, 1),
            "dvRatio": round(dv_ratio, 2),
            "vol20": int(vol20),
            "atrPct": round(atr_pct * 100.0, 2),
            "rsi14": round(rsi_now, 1),
            "ibs": round(ibs, 2),
            "setups": setups,
            "refPrice": round(ref_price, 2),
            "plan": {"entry": round(close, 2), "stop": stop, "target": target, "holdDays": 10},
            "tm": tm,
        })

    # 거래대금 큰 순으로 상위 40개 유지 (원본 스윙 데스크 규칙)
    candidates.sort(key=lambda x: x["dvM"], reverse=True)
    top_candidates = candidates[:top_n]

    # 브라우저 타임머신·진입체크용 경량 일봉(최근 70거래일) 저장
    top_syms = {c["symbol"] for c in top_candidates}
    for sym, g in bars[bars["symbol"].isin(top_syms)].groupby("symbol"):
        sub = g.tail(70)
        bars_lite[sym] = [
            [str(r.date), round(float(r.open), 2), round(float(r.high), 2), round(float(r.low), 2), round(float(r.close), 2), int(r.volume)]
            for r in sub.itertuples(index=False)
        ]

    return latest_date, top_candidates, bars_lite


def update_history_and_tracker(latest_date: str, candidates: list[dict], bars: pd.DataFrame) -> dict:
    """최근 60거래일 선별 이력 누적 및 +1D/+5D/+20D 성과 자동 추적"""
    hist_path = OUT_DIR / "history.json"
    history = json.loads(hist_path.read_text(encoding="utf-8")) if hist_path.exists() else {}

    history[latest_date] = [
        {
            "symbol": c["symbol"],
            "close": c["close"],
            "setups": c["setups"],
            "tmPass": bool(c["tm"] and c["tm"]["pass"]),
            "sector": c["sector"],
        }
        for c in candidates
    ]
    recent_dates = sorted(history.keys())[-60:]
    history = {d: history[d] for d in recent_dates}
    hist_path.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")

    trading_dates = sorted(bars["date"].astype(str).unique())
    date_idx = {d: i for i, d in enumerate(trading_dates)}
    close_lookup = bars.set_index(["symbol", "date"])["close"].to_dict()

    stats = {}
    records = []
    for d, items in history.items():
        if d not in date_idx:
            continue
        idx = date_idx[d]
        for it in items:
            sym, entry = it["symbol"], it["close"]
            rec = {"date": d, "symbol": sym, "setups": it["setups"], "tmPass": it.get("tmPass", False), "entry": entry}
            keys = list(it["setups"]) + (["타임머신통과"] if it.get("tmPass") else [])
            for h in (1, 5, 20):
                if idx + h < len(trading_dates):
                    fut_d = trading_dates[idx + h]
                    fut_c = close_lookup.get((sym, fut_d))
                    if fut_c and entry > 0:
                        ret = round((float(fut_c) / entry - 1.0) * 100.0, 2)
                        rec[f"ret{h}d"] = ret
                        for k in keys:
                            stats.setdefault(k, {1: [], 5: [], 20: []})[h].append(ret)
            records.append(rec)

    summary = {}
    for k, buckets in stats.items():
        summary[k] = {}
        for h, vals in buckets.items():
            if vals:
                summary[k][f"d{h}"] = {
                    "count": len(vals),
                    "avgPct": round(sum(vals) / len(vals), 2),
                    "winRate": round(sum(1 for v in vals if v > 0) / len(vals) * 100.0, 1),
                }

    tracker = {"asOf": latest_date, "strategySummary": summary, "recent": records[-200:]}
    (OUT_DIR / "tracker.json").write_text(json.dumps(tracker, ensure_ascii=False, indent=2), encoding="utf-8")
    return tracker


def main() -> None:
    print("[1/4] Nasdaq 유니버스 수집 중...")
    uni = fetch_nasdaq_universe(min_cap=5e8)
    print(f"  -> {len(uni)}개 종목 확보")

    print("[2/4] Alpaca SIP 일봉 캐시 갱신 중...")
    bars = update_bars_cache(uni["symbol"].tolist())
    print(f"  -> 총 {len(bars):,}행, 최신 거래일 {bars['date'].max()}")

    print("[3/4] 스윙 데스크 셋업 & 타임머신 10,000회 선별 중...")
    latest_date, candidates, bars_lite = scan_swing_candidates(bars, uni, top_n=40)
    tm_pass_cnt = sum(1 for c in candidates if c["tm"] and c["tm"]["pass"])
    print(f"  -> 스캐너 후보 {len(candidates)}개, 타임머신 통과 {tm_pass_cnt}개")

    print("[4/4] 성과 추적 및 JSON 저장 중...")
    update_history_and_tracker(latest_date, candidates, bars)

    uni_dict = {
        r.symbol: {"name": r.name, "capB": round(r.marketCap / 1e9, 2), "sector": r.sector, "industry": r.industry}
        for r in uni.itertuples(index=False)
    }
    meta = {
        "asOf": latest_date,
        "universeCount": len(uni),
        "scannerCount": len(candidates),
        "tmPassCount": tm_pass_cnt,
        "updatedAtUtc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }

    (OUT_DIR / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT_DIR / "universe.json").write_text(json.dumps(uni_dict, ensure_ascii=False), encoding="utf-8")
    (OUT_DIR / "swing.json").write_text(json.dumps({"asOf": latest_date, "items": candidates}, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT_DIR / "bars_lite.json").write_text(json.dumps(bars_lite, ensure_ascii=False), encoding="utf-8")
    print("swing_pipe.py 완료.")


if __name__ == "__main__":
    main()
