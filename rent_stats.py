#!/usr/bin/env python3
"""아파트 전월세 실거래 → 시군구·평형·월 통계 (2026-12-04 추가)

국토교통부 「아파트 전월세 실거래가 자료」(RTMSDataSvcAptRent)를 브리핑 대상 37개 시군구에서 받아
실거래 흐름판이 쓰는 통계 하나(rent/rent_stats.json)로 만든다. 원자료 행은 저장하지 않는다.

통계 (시군구 × 평형(all·a59·a84·a114) × 계약월, 보증금만 있는 계약 = 전세)
- n_j / n_w       : 전세 건수 / 월세(월세가 0보다 큰) 건수, wolse = 월세 비중(%)
- n_new / n_renew : 전세 중 신규 / 갱신 건수(계약구분이 적힌 것만)
- j_py            : 신규 전세 보증금의 평당(전용 기준) 중앙값(만원) — 신규가 5건 미만이면 전체 전세로, basis에 표시
- js / js_n       : 같은 단지·같은 면적(정수 ㎡) 신규 전세의 전월 대비 변동(%) — 두 달 모두 있는 칸만, 칸 수 가중 평균
- ratio / ratio_n : 전세가율(%) — 전세 보증금 ÷ 같은 단지·같은 면적의 최근 6개월(계약월 포함, 해제 제외) 매매가 중앙값,
                    짝이 맞은 전세 계약의 중앙값. 매매는 같은 저장소의 원장 보관함(ledger/)을 읽는다.

API 호출을 아끼려고 지난 통계 파일이 있으면 최근 RECENT개월만 다시 받고, 더 오래된 달은 지난 파일 값을 그대로 둔다.
6일 안에 성공한 적이 있으면 아무것도 하지 않는다(매일 돌아도 일주일에 한 번만 받음). --force로 무시.
실패해도 기존 파일은 그대로 두고 rent/meta.json에 사유만 적는다. 워크플로에서 continue-on-error.
필요한 것: 공공데이터포털에서 「국토교통부_아파트 전월세 실거래가 자료」 활용신청(매매와 같은 인증키 MOLIT_SERVICE_KEY를 쓴다).
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen
import xml.etree.ElementTree as ET

KST = timezone(timedelta(hours=9))
HERE = os.path.dirname(os.path.abspath(__file__))
BASE = "https://apis.data.go.kr/1613000/RTMSDataSvcAptRent/getRTMSDataSvcAptRent"
OUT_DIR = os.path.join(HERE, "rent")
OUT = os.path.join(OUT_DIR, "rent_stats.json")
META = os.path.join(OUT_DIR, "meta.json")
LEDGER = os.path.join(HERE, "ledger")
PY = 3.305785
KEEP = 12          # 통계 파일에 남기는 달 수
RECENT = 3         # 지난 파일이 있을 때 다시 받는 최근 달 수(신고기한 30일 + 여유)
FIRST = 6          # 처음 받을 때 달 수
SKIP_DAYS = 6
MIN_GAP = 0.25
BANDS = {"all": (0.0, 9999.0), "a59": (57.0, 62.0), "a84": (82.0, 87.0), "a114": (110.0, 120.0)}
CODE_HINTS = {"20": "서비스 접근 거부 — 공공데이터포털에서 「국토교통부_아파트 전월세 실거래가 자료」 활용신청이 필요합니다",
              "22": "하루 호출 한도 초과", "30": "등록되지 않은 인증키", "31": "인증키 기한 만료", "12": "서비스 주소 변경 확인",
              "04": "포털이 국토부 서버에 연결하지 못함", "05": "국토부 서버 응답 시간 초과"}


def now_kst() -> datetime:
    return datetime.now(KST)


def short_name(r: dict) -> str:
    return r["sgg"] if (r["sido"] == "서울" or r["sgg"].endswith("시")) else f'{r["sido"]} {r["sgg"]}'


def months_back(n: int, today: date) -> list[str]:
    out, y, m = [], today.year, today.month
    for _ in range(n):
        out.append(f"{y}{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out[::-1]


def prev_ym(ym: str, k: int = 1) -> str:
    y, m = int(ym[:4]), int(ym[4:])
    for _ in range(k):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return f"{y}{m:02d}"


def _t(node, tag):
    el = node.find(tag)
    return (el.text or "").strip() if el is not None and el.text else ""


def _num(s):
    s = str(s or "").replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


_last = [0.0]
ITEMS = [0]   # 응답에 온 item 수(항목 이름이 바뀌어 하나도 못 읽으면 사유로 남기려고)


def fetch_month(key: str, lawd: str, ym: str, retries: int = 6) -> list[dict]:
    rows, page = [], 1
    while True:
        url = BASE + "?" + urlencode({"serviceKey": key, "LAWD_CD": lawd, "DEAL_YMD": ym, "pageNo": page, "numOfRows": 1000}, safe="%")
        body, err = None, None
        for a in range(retries):
            gap = time.monotonic() - _last[0]
            if gap < MIN_GAP:
                time.sleep(MIN_GAP - gap)
            _last[0] = time.monotonic()
            try:
                with urlopen(url, timeout=45) as r:
                    body = r.read().decode("utf-8", "replace")
                break
            except HTTPError as e:
                err = e
                if e.code in (429, 500, 502, 503, 504):
                    time.sleep(min(60.0, 2.0 * 2 ** a))
                    continue
                raise RuntimeError(f"{lawd}/{ym} HTTP {e.code}") from e
            except (URLError, TimeoutError) as e:
                err = e
                time.sleep(min(30.0, 2.0 * (a + 1)))
        if body is None:
            raise RuntimeError(f"{lawd}/{ym} 조회 실패: {err}")
        try:
            root = ET.fromstring(body)
        except ET.ParseError as e:
            raise RuntimeError(f"{lawd}/{ym} XML 파싱 실패: {body[:200]}") from e
        code = _t(root, ".//resultCode") or _t(root, ".//returnReasonCode")
        if code and code not in ("00", "000"):
            msg = _t(root, ".//resultMsg") or _t(root, ".//returnAuthMsg")
            raise RuntimeError(f"API 오류 [{code}] {msg} — {CODE_HINTS.get(code, '')} ({lawd}/{ym})")
        items = root.findall(".//item")
        ITEMS[0] += len(items)
        for it in items:
            dep = _num(_t(it, "deposit"))
            mon = _num(_t(it, "monthlyRent"))
            area = _num(_t(it, "excluUseAr"))
            if dep is None or area is None or area <= 0:
                continue
            rows.append({"umd": _t(it, "umdNm"), "apt": _t(it, "aptNm"), "area": area, "dep": dep, "mon": mon or 0.0,
                         "type": _t(it, "contractType"), "day": _t(it, "dealDay")})
        total = _t(root, ".//totalCount")
        if not total.isdigit() or page * 1000 >= int(total):
            break
        page += 1
    return rows


def load_sales(lawd: str, ym: str) -> dict:
    """같은 단지·같은 면적(정수 ㎡) → 최근 6개월(ym 포함) 매매가 목록(만원, 해제 제외)."""
    out = defaultdict(list)
    for k in range(6):
        p = os.path.join(LEDGER, lawd, prev_ym(ym, k) + ".json")
        if not os.path.exists(p):
            continue
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        for r in d.get("rows", []):
            umd, apt, area, amt, cancel = r[0], r[1], r[2], r[5], r[6]
            if cancel or not amt or area is None:
                continue
            out[(umd, apt, round(float(area)))].append(amt)
    return out


def ledger_months(lawd: str) -> set:
    d = os.path.join(LEDGER, lawd)
    return {f[:6] for f in os.listdir(d)} if os.path.isdir(d) else set()


def stats_for(rows: list[dict], prev_rows: list[dict] | None, sales: dict | None, lo: float, hi: float) -> dict:
    rs = [r for r in rows if lo <= r["area"] <= hi]
    j = [r for r in rs if r["mon"] == 0 and r["dep"] > 0]
    w = [r for r in rs if r["mon"] > 0]
    new = [r for r in j if r["type"] == "신규"]
    ren = [r for r in j if r["type"] == "갱신"]
    o = {"n_j": len(j), "n_w": len(w), "wolse": round(len(w) / (len(j) + len(w)) * 100, 1) if (j or w) else None,
         "n_new": len(new), "n_renew": len(ren)}
    base = new if len(new) >= 5 else j
    o["basis"] = "신규" if len(new) >= 5 else "전체"
    o["j_py"] = round(statistics.median(r["dep"] / (r["area"] / PY) for r in base), 1) if base else None
    # 같은 단지·같은 면적 신규 전세의 전월 대비 변동
    o["js"], o["js_n"] = None, 0
    if prev_rows is not None:
        def cells(rr):
            c = defaultdict(list)
            for r in rr:
                if lo <= r["area"] <= hi and r["mon"] == 0 and r["dep"] > 0 and r["type"] == "신규":
                    c[(r["umd"], r["apt"], round(r["area"]))].append(r["dep"])
            return c
        a, b = cells(rows), cells(prev_rows)
        ch = [(statistics.median(a[k]) / statistics.median(b[k]) - 1) * 100 for k in a if k in b]
        if ch:
            o["js"], o["js_n"] = round(sum(ch) / len(ch), 2), len(ch)
    # 전세가율
    o["ratio"], o["ratio_n"] = None, 0
    if sales is not None:
        rr = []
        for r in j:
            s = sales.get((r["umd"], r["apt"], round(r["area"])))
            if s:
                rr.append(r["dep"] / statistics.median(s) * 100)
        rr = [x for x in rr if 10 <= x <= 150]   # 짝이 잘못 맞은 것(재건축 입주권 등) 제외
        if rr:
            o["ratio"], o["ratio_n"] = round(statistics.median(rr), 1), len(rr)
    return o


def main() -> int:
    force = "--force" in sys.argv
    os.makedirs(OUT_DIR, exist_ok=True)
    try:
        meta = json.load(open(META, encoding="utf-8"))
    except Exception:
        meta = {}
    if not force and meta.get("ok") and meta.get("ok_at"):
        try:
            if now_kst() - datetime.fromisoformat(meta["ok_at"]) < timedelta(days=SKIP_DAYS):
                print("전월세 통계: 최근 성공", meta["ok_at"], "— 건너뜀")
                return 0
        except ValueError:
            pass
    key = os.environ.get("MOLIT_SERVICE_KEY", "").strip()
    meta["run_at"] = now_kst().isoformat(timespec="seconds")
    if not key:
        meta.update(ok=False, last_error="MOLIT_SERVICE_KEY 없음")
        json.dump(meta, open(META, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print("MOLIT_SERVICE_KEY 없음")
        return 0
    cfg = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
    regions = cfg["regions"]
    try:
        old = json.load(open(OUT, encoding="utf-8"))
    except Exception:
        old = None
    today = now_kst().date()
    n_fetch = RECENT if old else FIRST
    fetch = months_back(n_fetch + 1, today)          # 맨 앞 달은 전월 대비 계산용
    keep = months_back(KEEP, today)
    out_sgg, errors, nrows, sdep = {}, [], 0, 0
    for reg in regions:
        name, lawd = short_name(reg), reg["code"]
        got = {}
        for ym in fetch:
            try:
                got[ym] = fetch_month(key, lawd, ym)
            except Exception as e:
                errors.append(str(e))
                if "[20]" in str(e) or "[30]" in str(e) or "[31]" in str(e) or "[22]" in str(e):
                    meta.update(ok=False, last_error=str(e)[:300])
                    json.dump(meta, open(META, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
                    print("중단:", e)
                    return 0
        have = ledger_months(lawd)
        prev = (old or {}).get("sgg", {}).get(name, {})
        cur = {}
        for b, (lo, hi) in BANDS.items():
            rows_b = {}
            for ym in keep:
                if ym in fetch[1:] and ym in got:
                    p = got.get(prev_ym(ym))
                    rows_b[ym] = stats_for(got[ym], p, load_sales(lawd, ym) if ym in have else None, lo, hi)
                elif ym in prev.get(b, {}):
                    rows_b[ym] = prev[b][ym]
            cur[b] = rows_b
        for ym in fetch[1:]:
            for r in got.get(ym, []):
                nrows += 1
                sdep += int(r["dep"])
        out_sgg[name] = cur
    fetched = [ym for ym in fetch[1:]]
    ok = len(errors) == 0
    if not out_sgg or nrows == 0:
        why = "; ".join(errors[:3]) or ("응답 item %d개를 받았지만 보증금·면적 항목(deposit·excluUseAr)을 읽지 못함 — 응답 항목 이름 확인 필요" % ITEMS[0] if ITEMS[0] else "받은 행 없음")
        meta.update(ok=False, last_error=why[:300])
        json.dump(meta, open(META, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print("전월세 통계 실패:", meta["last_error"])
        return 0
    doc = {"generated_at": now_kst().isoformat(timespec="seconds"), "as_of": today.isoformat(),
           "source": "국토교통부 아파트 전월세 실거래가(RTMSDataSvcAptRent)", "months": keep, "fetched": fetched,
           "bands": list(BANDS), "errors": errors[:20],
           "check": {"rows": nrows, "sum_deposit": sdep, "regions": len(out_sgg)},
           "how": {"전세": "월세 0인 계약", "j_py": "신규 전세 보증금 평당 중앙값(만원, 전용 기준; 신규 5건 미만이면 전체)",
                   "js": "같은 단지·같은 면적 신규 전세의 전월 대비 변동 평균(%)", "ratio": "전세 보증금 ÷ 같은 단지·면적 최근 6개월 매매가 중앙값의 중앙값(%)"},
           "sgg": out_sgg}
    json.dump(doc, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    meta.update(ok=ok or nrows > 0, ok_at=meta["run_at"], last_error=("; ".join(errors[:3]))[:300] if errors else None,
                fetched=fetched, rows=nrows)
    json.dump(meta, open(META, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("전월세 통계:", nrows, "행 ·", len(out_sgg), "개 시군구 ·", fetched, "· 오류", len(errors))
    return 0


if __name__ == "__main__":
    sys.exit(main())
