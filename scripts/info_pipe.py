"""
하원 의원 거래(PTR) + SEC 8-K/분기 재무(XBRL) + 선별 종목 Yahoo RSS 뉴스 수집 파이프라인
- 원천: House Clerk PTR (PDF -> pdftotext/pypdf), SEC EDGAR (Atom & XBRL frames), Yahoo Finance RSS
- 출력: docs/data/{ptr.json, ptrh.json, sec.json, news.json}
"""

import io
import json
import os
import re
import subprocess
import time
import zipfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
OUT_DIR = ROOT / "docs" / "data"
PTR_CACHE = DATA_DIR / "ptr_cache"

PTR_CACHE.mkdir(parents=True, exist_ok=True)
OUT_DIR.mkdir(parents=True, exist_ok=True)

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; USWatchlistBot/1.0)"}
SEC_CONTACT = os.environ.get("SEC_CONTACT", "").strip()

K8_NAMES = {
    "1.01": "중요 계약 체결",
    "1.02": "중요 계약 종료",
    "1.03": "파산·회생",
    "1.05": "사이버보안 사고",
    "2.01": "인수·매각 완료",
    "2.02": "실적 발표",
    "2.03": "직접 금융채무",
    "2.05": "구조조정 비용",
    "2.06": "자산 손상",
    "3.01": "상장폐지·규정통지",
    "3.02": "미등록 주식 발행",
    "4.01": "회계법인 변경",
    "4.02": "재무제표 재작성",
    "5.01": "지배권 변경",
    "5.02": "임원·이사 변경",
    "5.03": "정관 변경",
    "5.07": "주총 투표 결과",
    "7.01": "Reg FD 공시",
    "8.01": "기타 중요 사건",
}

TXN_RE = re.compile(
    r"^(?:(SP|JT|DC)\s+)?(.+?)\s+(P|S\s*\(partial\)|S|E)\s+(\d{1,2}/\d{1,2}/\d{4})\s+(\d{1,2}/\d{1,2}/\d{4})\s+(\$[0-9,]+(?:\s*-\s*\$[0-9,]+|\s*\+)?)",
    re.MULTILINE,
)
TICKER_RE = re.compile(r"\(([A-Za-z]{1,5})\)")
BAD_TICKERS = {"INC", "CORP", "LTD", "LLC", "PLC", "CO", "LP", "NA", "NV", "SA", "AG", "SE", "ETF", "ST", "OP", "OT", "GS"}


def load_universe() -> dict:
    p = OUT_DIR / "universe.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def parse_amt_range(amt_str: str) -> tuple[int, int]:
    nums = [int(x.replace(",", "")) for x in re.findall(r"\$([0-9,]+)", amt_str)]
    if not nums:
        return 0, 0
    if len(nums) == 1:
        return nums[0], nums[0]
    return nums[0], nums[1]


def pdf_to_text(pdf_bytes: bytes) -> str:
    """pdftotext -layout 우선 사용, 없으면 pypdf 폴백"""
    try:
        proc = subprocess.run(
            ["pdftotext", "-layout", "-", "-"],
            input=pdf_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=True,
        )
        return proc.stdout.decode("utf-8", errors="ignore")
    except Exception:
        try:
            reader = PdfReader(io.BytesIO(pdf_bytes))
            return "\n".join((p.extract_text() or "") for p in reader.pages)
        except Exception:
            return ""


def parse_ptr_text(text: str, doc_id: str) -> tuple[bool, list[dict]]:
    """하원 PTR PDF 본문 파싱"""
    clean = text.strip()
    if len(clean) < 200 or doc_id.startswith("8"):
        return True, []

    merged = re.sub(r"(\$[0-9,]+\s*-\s*)\n\s*(\$[0-9,]+)", r"\1\2", clean)
    is_amended = bool(re.search(r"FILING\s+STATUS\s*:\s*Amended", merged, re.IGNORECASE))

    rows = []
    for m in TXN_RE.finditer(merged):
        owner = (m.group(1) or "").strip()
        asset = re.sub(r"\s+", " ", m.group(2)).strip()
        tx_raw = m.group(3).strip()
        tx_type = "SP" if "partial" in tx_raw.lower() else tx_raw
        tx_date_raw, notif_raw, amt_str = m.group(4), m.group(5), m.group(6)

        try:
            tx_date = datetime.strptime(tx_date_raw, "%m/%d/%Y").strftime("%Y-%m-%d")
            notif_date = datetime.strptime(notif_raw, "%m/%d/%Y").strftime("%Y-%m-%d")
        except ValueError:
            continue

        at_m = re.search(r"\[([A-Z]{2})\]", asset)
        asset_type = at_m.group(1) if at_m else ""

        tks = [t.upper() for t in TICKER_RE.findall(asset) if t.upper() not in BAD_TICKERS]
        ticker = tks[-1] if tks else ""

        lo, hi = parse_amt_range(amt_str)
        rows.append({
            "o": owner,
            "a": asset[:100],
            "tk": ticker,
            "at": asset_type,
            "ty": tx_type,
            "d": tx_date,
            "nd": notif_date,
            "amt": amt_str.strip(),
            "lo": lo,
            "hi": hi,
            "st": "A" if is_amended else "",
        })
    return False, rows


def fetch_legislators_map() -> dict:
    """현직 의원 정당/이름 매핑 (unitedstates/congress-legislators)"""
    url = "https://raw.githubusercontent.com/unitedstates/congress-legislators/main/legislators-current.json"
    try:
        r = requests.get(url, headers=HTTP_HEADERS, timeout=20)
        r.raise_for_status()
        out = {}
        for leg in r.json():
            terms = leg.get("terms", [])
            if not terms:
                continue
            last_t = terms[-1]
            if last_t.get("type") != "rep":
                continue
            st = last_t.get("state", "")
            dist = f"{int(last_t.get('district', 0)):02d}"
            key = f"{st}{dist}"
            out[key] = {
                "pty": last_t.get("party", "")[:1],
                "nm2": leg.get("name", {}).get("official_full", ""),
                "bio": leg.get("id", {}).get("bioguide", ""),
            }
        return out
    except Exception:
        return {}


def collect_house_ptr(days_back: int = 90) -> dict:
    """미국 하원 PTR 최근 공시 수집 + 기존 데이터 병합·중복 제거"""
    ptr_path = OUT_DIR / "ptr.json"
    existing = {}
    if ptr_path.exists():
        old = json.loads(ptr_path.read_text(encoding="utf-8"))
        for f in old.get("filings", []):
            existing[f["id"]] = f

    now = datetime.now(timezone.utc)
    cutoff_keep = (now - timedelta(days=120)).strftime("%Y-%m-%d")
    cutoff_fetch = (now - timedelta(days=days_back if not existing else 35)).strftime("%Y-%m-%d")
    years = sorted({now.year, (now - timedelta(days=days_back)).year})

    leg_map = fetch_legislators_map()
    to_download = []

    for yr in years:
        zip_url = f"https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{yr}FD.zip"
        try:
            r = requests.get(zip_url, headers=HTTP_HEADERS, timeout=30)
            if r.status_code != 200:
                continue
            with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
                xml_name = next((n for n in zf.namelist() if n.endswith(".xml")), None)
                if not xml_name:
                    continue
                root = ET.fromstring(zf.read(xml_name))
                for member in root.findall("Member"):
                    if (member.findtext("FilingType") or "").strip() != "P":
                        continue
                    doc_id = (member.findtext("DocID") or "").strip()
                    fdate_raw = (member.findtext("FilingDate") or "").strip()
                    try:
                        filed = datetime.strptime(fdate_raw, "%m/%d/%Y").strftime("%Y-%m-%d")
                    except ValueError:
                        continue
                    if filed < cutoff_fetch or doc_id in existing:
                        continue
                    dst = (member.findtext("StateDst") or "").strip()
                    nm = f"{(member.findtext('First') or '').strip()} {(member.findtext('Last') or '').strip()}".strip()
                    to_download.append({"id": doc_id, "yr": yr, "nm": nm, "dst": dst, "filed": filed})
        except Exception as e:
            print(f"  [PTR 경고] {yr} 색인 실패: {e}")

    def worker(item: dict) -> dict | None:
        url = f"https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{item['yr']}/{item['id']}.pdf"
        for _ in range(3):
            try:
                r = requests.get(url, headers=HTTP_HEADERS, timeout=25)
                if r.status_code == 200:
                    scan, rows = parse_ptr_text(pdf_to_text(r.content), item["id"])
                    linfo = leg_map.get(item["dst"], {})
                    return {
                        "id": item["id"],
                        "nm": item["nm"],
                        "nm2": linfo.get("nm2", item["nm"]),
                        "dst": item["dst"],
                        "pty": linfo.get("pty", ""),
                        "filed": item["filed"],
                        "url": url,
                        "scan": scan,
                        "rows": rows,
                    }
            except Exception:
                time.sleep(0.5)
        return None

    if to_download:
        print(f"  -> 신규 하원 PTR PDF {len(to_download)}건 파싱 중...")
        with ThreadPoolExecutor(max_workers=3) as ex:
            for res in ex.map(worker, to_download[:120]):
                if res:
                    existing[res["id"]] = res

    filings = [f for f in existing.values() if f["filed"] >= cutoff_keep]
    filings.sort(key=lambda x: (x["filed"], x["id"]), reverse=True)

    ptrh_path = OUT_DIR / "ptrh.json"
    archive = json.loads(ptrh_path.read_text(encoding="utf-8")) if ptrh_path.exists() else {"filings": {}}
    for f in filings:
        archive["filings"][f["id"]] = f
    archive["asof"] = now.strftime("%Y-%m-%d")
    archive["count"] = len(archive["filings"])
    ptrh_path.write_text(json.dumps(archive, ensure_ascii=False), encoding="utf-8")

    out = {
        "asof": now.strftime("%Y-%m-%d"),
        "since": cutoff_keep,
        "count": len(filings),
        "filings": filings,
    }
    ptr_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def collect_sec_data(uni: dict) -> dict:
    """SEC EDGAR 8-K(최근 30일) + XBRL 분기 재무(매출·순이익·희석EPS) 수집"""
    sec_path = OUT_DIR / "sec.json"
    if not SEC_CONTACT:
        out = {"off": True, "reason": "SEC_CONTACT 시크릿 미설정", "k8": [], "fin": {}}
        sec_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        return out

    headers = {"User-Agent": f"USWatchlist-Desk {SEC_CONTACT}", "Accept-Encoding": "gzip, deflate"}
    now = datetime.now(timezone.utc)
    today_str = now.strftime("%Y-%m-%d")

    cik_map = {}
    try:
        r = requests.get("https://www.sec.gov/files/company_tickers.json", headers=headers, timeout=25)
        r.raise_for_status()
        for v in r.json().values():
            tk = str(v.get("ticker", "")).upper()
            if tk in uni:
                cik_map[f"{int(v['cik_str']):010d}"] = tk
        time.sleep(0.15)
    except Exception as e:
        print(f"  [SEC 경고] company_tickers 실패: {e}")

    existing_k8 = {}
    if sec_path.exists():
        old = json.loads(sec_path.read_text(encoding="utf-8"))
        for item in old.get("k8", []):
            existing_k8[item["u"]] = item

    cutoff_4d = (now - timedelta(days=4)).strftime("%Y-%m-%d")
    cutoff_30d = (now - timedelta(days=30)).strftime("%Y-%m-%d")
    ns = {"a": "http://www.w3.org/2005/Atom"}

    for start in range(0, 1500, 100):
        url = (
            "https://www.sec.gov/cgi-bin/browse-edgar"
            f"?action=getcurrent&type=8-K&company=&dateb=&owner=include&start={start}&count=100&output=atom"
        )
        try:
            r = requests.get(url, headers=headers, timeout=25)
            if r.status_code != 200:
                break
            root = ET.fromstring(r.text)
            entries = root.findall("a:entry", ns)
            if not entries:
                break
            stop_early = False
            for ent in entries:
                updated = (ent.findtext("a:updated", "", ns) or "")[:10]
                if updated and updated < cutoff_4d:
                    stop_early = True
                    break
                title = ent.findtext("a:title", "", ns) or ""
                summary = ent.findtext("a:summary", "", ns) or ""
                link_el = ent.find("a:link", ns)
                href = link_el.attrib.get("href", "") if link_el is not None else ""
                cik_m = re.search(r"\((\d{10})\)", title)
                if not cik_m:
                    continue
                tk = cik_map.get(cik_m.group(1))
                if not tk:
                    continue
                items = [it for it in re.findall(r"Item\s+(\d\.\d{2})", summary) if it != "9.01"]
                items = sorted(set(items))
                existing_k8[href] = {
                    "d": updated,
                    "s": tk,
                    "nm": uni[tk]["name"],
                    "it": items,
                    "u": href,
                }
            time.sleep(0.15)
            if stop_early:
                break
        except Exception as e:
            print(f"  [SEC 8-K 경고] start={start} 실패: {e}")
            break

    k8_list = [v for v in existing_k8.values() if v["d"] >= cutoff_30d]
    k8_list.sort(key=lambda x: (x["d"], x["s"]), reverse=True)

    old_fin = {}
    if sec_path.exists():
        old_fin = json.loads(sec_path.read_text(encoding="utf-8")).get("fin", {})

    need_fin = (not old_fin.get("rows")) or (now.weekday() == 5)
    fin = old_fin
    if need_fin and cik_map:
        q_idx = (now.year * 4) + ((now.month - 1) // 3)
        q_end_month = ((now.month - 1) // 3) * 3
        if q_end_month == 0:
            q_end = datetime(now.year - 1, 12, 31, tzinfo=timezone.utc)
        else:
            q_end = datetime(now.year, q_end_month, 28, tzinfo=timezone.utc)
        back = 2 if (now - q_end).days < 50 else 1

        def fmt_q(idx: int) -> str:
            return f"CY{idx // 4}Q{(idx % 4) + 1}"

        q_cur = fmt_q(q_idx - back)
        q_prev = fmt_q(q_idx - back - 1)
        q_yoy = fmt_q(q_idx - back - 4)

        def get_frame(concept: str, unit: str, q_str: str) -> dict:
            u = f"https://data.sec.gov/api/xbrl/frames/us-gaap/{concept}/{unit}/{q_str}.json"
            try:
                resp = requests.get(u, headers=headers, timeout=25)
                time.sleep(0.15)
                if resp.status_code != 200:
                    return {}
                out_m = {}
                for row in resp.json().get("data", []):
                    cik_str = f"{int(row['cik']):010d}"
                    tk = cik_map.get(cik_str)
                    if tk:
                        out_m[tk] = float(row["val"])
                return out_m
            except Exception:
                return {}

        rev_concepts = [
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "Revenues",
            "RevenueFromContractWithCustomerIncludingAssessedTax",
            "SalesRevenueNet",
        ]

        def get_rev(q_str: str) -> dict:
            merged = {}
            for c in rev_concepts:
                d = get_frame(c, "USD", q_str)
                for tk, val in d.items():
                    if tk not in merged:
                        merged[tk] = val
            return merged

        rev_c, rev_p, rev_y = get_rev(q_cur), get_rev(q_prev), get_rev(q_yoy)
        ni_c = get_frame("NetIncomeLoss", "USD", q_cur)
        ni_y = get_frame("NetIncomeLoss", "USD", q_yoy)
        eps_c = get_frame("EarningsPerShareDiluted", "USD-per-shares", q_cur)
        eps_y = get_frame("EarningsPerShareDiluted", "USD-per-shares", q_yoy)

        rows = {}
        for tk in set(rev_c) | set(ni_c):
            rc, ry = rev_c.get(tk), rev_y.get(tk)
            nc, ny = ni_c.get(tk), ni_y.get(tk)
            rev_yoy = round((rc / ry - 1.0) * 100.0, 1) if (rc is not None and ry and ry > 0) else None
            ni_yoy = round((nc / ny - 1.0) * 100.0, 1) if (nc is not None and ny and ny > 0) else None
            rows[tk] = {
                "nm": uni[tk]["name"],
                "capB": uni[tk]["capB"],
                "revM": round(rc / 1e6, 1) if rc is not None else None,
                "revYoY": rev_yoy,
                "niM": round(nc / 1e6, 1) if nc is not None else None,
                "niYoY": ni_yoy,
                "eps": round(eps_c[tk], 2) if tk in eps_c else None,
                "epsYoY": round(eps_y[tk], 2) if tk in eps_y else None,
            }
        fin = {"q": q_cur, "qp": q_prev, "qy": q_yoy, "asof": today_str, "rows": rows}

    out = {"asof": today_str, "off": False, "k8names": K8_NAMES, "k8": k8_list, "fin": fin}
    sec_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def collect_watchlist_news() -> dict:
    """스윙 데스크 선별 종목(최대 40개) 전용 Yahoo RSS 뉴스 수집"""
    swing_path = OUT_DIR / "swing.json"
    if not swing_path.exists():
        return {}
    items = json.loads(swing_path.read_text(encoding="utf-8")).get("items", [])
    news_map = {}
    for it in items:
        sym = it["symbol"]
        url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={sym}&region=US&lang=en-US"
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=10)
            if r.status_code == 200:
                root = ET.fromstring(r.text)
                news_map[sym] = [
                    {
                        "title": (el.findtext("title") or "").strip(),
                        "link": (el.findtext("link") or "").strip(),
                        "pubDate": (el.findtext("pubDate") or "").strip(),
                    }
                    for el in root.findall("./channel/item")[:4]
                ]
        except Exception:
            news_map[sym] = []
        time.sleep(0.1)

    (OUT_DIR / "news.json").write_text(json.dumps(news_map, ensure_ascii=False, indent=2), encoding="utf-8")
    return news_map


def main() -> None:
    uni = load_universe()
    print("[1/3] 미국 하원 의원 거래(PTR) 수집 중...")
    ptr = collect_house_ptr(days_back=90)
    print(f"  -> 최근 120일 공시 {ptr.get('count', 0)}건")

    print("[2/3] SEC 8-K & 분기 재무(XBRL) 수집 중...")
    sec = collect_sec_data(uni)
    print(f"  -> 8-K {len(sec.get('k8', []))}건 / 분기재무 {len(sec.get('fin', {}).get('rows', {}))}사")

    print("[3/3] 관심종목 Yahoo RSS 뉴스 수집 중...")
    news = collect_watchlist_news()
    print(f"  -> {len(news)}종목 뉴스 수집 완료")


if __name__ == "__main__":
    main()
