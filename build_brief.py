"""
스윙 데스크 + 하원 의원 매수 + SEC 8-K/분기 재무 + 뉴스 교차 결합 및 Gemini/NotebookLM 브리핑 생성
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "docs" / "data"


def load_json(name: str, default):
    p = OUT_DIR / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def main() -> None:
    swing = load_json("swing.json", {"asOf": "", "items": []})
    ptr = load_json("ptr.json", {"filings": []})
    sec = load_json("sec.json", {"k8": [], "k8names": {}, "fin": {"rows": {}}})
    news = load_json("news.json", {})
    tracker = load_json("tracker.json", {"strategySummary": {}})

    asof = swing.get("asOf") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    now = datetime.now(timezone.utc)
    cutoff_90d = (now - timedelta(days=90)).strftime("%Y-%m-%d")
    cutoff_7d = (now - timedelta(days=7)).strftime("%Y-%m-%d")

    ptr_buys = {}
    for f in ptr.get("filings", []):
        if f.get("filed", "") < cutoff_90d:
            continue
        for row in f.get("rows", []):
            tk = row.get("tk", "")
            if tk and row.get("ty") == "P":
                ptr_buys.setdefault(tk, []).append({
                    "nm": f.get("nm2") or f.get("nm"),
                    "pty": f.get("pty", ""),
                    "d": row.get("d", ""),
                    "amt": row.get("amt", ""),
                })

    k8_names = sec.get("k8names", {})
    k8_recent = {}
    for k in sec.get("k8", []):
        if k.get("d", "") >= cutoff_7d:
            labels = [k8_names.get(it, it) for it in k.get("it", [])] or ["8-K"]
            k8_recent.setdefault(k["s"], []).append({"d": k["d"], "labels": labels, "u": k["u"]})

    fin_rows = sec.get("fin", {}).get("rows", {})

    items = swing.get("items", [])
    for it in items:
        sym = it["symbol"]
        buys = ptr_buys.get(sym, [])
        k8s = k8_recent.get(sym, [])
        fin = fin_rows.get(sym)
        it["badges"] = {
            "ptrBuyCount": len(buys),
            "ptrBuys": buys[:5],
            "k8Count": len(k8s),
            "k8": k8s[:3],
            "revYoY": fin.get("revYoY") if fin else None,
            "niYoY": fin.get("niYoY") if fin else None,
            "news": news.get(sym, [])[:3],
        }

    (OUT_DIR / "swing.json").write_text(json.dumps(swing, ensure_ascii=False, indent=2), encoding="utf-8")

    tm_picks = [it for it in items if it.get("tm") and it["tm"].get("pass")]
    tm_picks.sort(key=lambda x: (x["tm"]["edge"], x["tm"]["avgR"]), reverse=True)

    lines = [
        f"# 미국 스윙 데스크 · 관심종목 통합 브리핑 ({asof})",
        "",
        f"- 스캐너 포착: **{len(items)}종목** / 타임머신 선별(목표 확률 > 손절 확률): **{len(tm_picks)}종목**",
        f"- 분기 재무 기준: `{sec.get('fin', {}).get('q', 'N/A')}`",
        "",
        "## 1. 타임머신 선별 Top 15",
        "| 순위 | 티커 | 셋업 | 종가($) | 1일(%) | 거래대금($M) | 손절/목표($) | 목표확률 vs 손절 | 기대값(R) | 교차 시그널 |",
        "|---:|---|---|---:|---:|---:|---|---:|---:|---|",
    ]

    for idx, p in enumerate(tm_picks[:15], 1):
        tm = p["tm"]
        b = p["badges"]
        sigs = []
        if b["ptrBuyCount"]:
            sigs.append(f"의원매수 {b['ptrBuyCount']}건")
        if b["k8Count"]:
            sigs.append(f"8-K({b['k8'][0]['labels'][0]})")
        if b["revYoY"] is not None:
            sigs.append(f"매출YoY {b['revYoY']:+.1f}%")
        lines.append(
            f"| {idx} | **{p['symbol']}** | {', '.join(p['setups'])} | {p['close']} | {p['ret1d']:+.2f}% | "
            f"{p['dvM']} | {p['plan']['stop']} / {p['plan']['target']} | {tm['pTarget']}% vs {tm['pStop']}% | "
            f"{tm['avgR']:+.2f}R | {' · '.join(sigs) or '-'} |"
        )

    cross_ptr = [p for p in items if p["badges"]["ptrBuyCount"] > 0]
    lines.append("\n## 2. 스윙 포착 + 최근 90일 하원 의원 매수 교집합")
    if cross_ptr:
        for p in cross_ptr:
            b0 = p["badges"]["ptrBuys"][0]
            lines.append(
                f"- **{p['symbol']}** ({', '.join(p['setups'])}, {p['ret1d']:+.2f}%): "
                f"{b0['nm']}({b0['pty']}) {b0['d']} 매수 {b0['amt']} (총 {p['badges']['ptrBuyCount']}건)"
            )
    else:
        lines.append("- 당일 스윙 포착 종목 중 최근 90일 하원 의원 매수 이력 없음")

    lines.append("\n## 3. 선별 종목 주요 8-K 공시 & 최근 뉴스")
    for p in (tm_picks or items)[:10]:
        b = p["badges"]
        parts = []
        if b["k8"]:
            parts.append(f"[8-K {b['k8'][0]['d']}] {', '.join(b['k8'][0]['labels'])}")
        if b["news"]:
            parts.append(b["news"][0]["title"])
        if parts:
            lines.append(f"- **{p['symbol']}**: {' | '.join(parts)}")

    lines.append("\n## 4. 셋업별 사후 성과 요약 (+5거래일 / +20거래일)")
    summ = tracker.get("strategySummary", {})
    if summ:
        for k, v in summ.items():
            d5 = v.get("d5")
            d20 = v.get("d20")
            s5 = f"+5D 평균 {d5['avgPct']:+.2f}% (승률 {d5['winRate']}%, n={d5['count']})" if d5 else "+5D 집계 중"
            s20 = f"+20D 평균 {d20['avgPct']:+.2f}% (승률 {d20['winRate']}%, n={d20['count']})" if d20 else "+20D 집계 중"
            lines.append(f"- **{k}**: {s5} / {s20}")
    else:
        lines.append("- 데이터 누적 초기 단계 (5거래일 경과 후 자동 집계)")

    lines.append("\n> *투자 권유가 아닌 가격·거래량·공시 정량 데이터 정리입니다.*")
    (OUT_DIR / "today_brief.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"build_brief.py 완료: {asof} (타임머신 선별 {len(tm_picks)}종목)")


if __name__ == "__main__":
    main()
