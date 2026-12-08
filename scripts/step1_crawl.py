# ==============================================================================
# 專案名稱：TXO 週選擇權兩層實戰戰情室 — Step 1 升級版（7大期交所資料爬蟲）
# 檔案名稱：scripts/step1_crawl.py
# 目的用途：抓取期交所 TX/MTX/TMF 行情與三大法人、TXO 選擇權日夜盤、PCR，
#           並新增「三大法人選擇權買賣權分計」，且支援自動偵測缺漏交易日補抓。
# ==============================================================================

import csv
import datetime as dt
import json
import os
import random
import time
from typing import Dict, List, Optional, Tuple
from bs4 import BeautifulSoup
import requests

# ==============================================================================
# 0. 目錄設定（支援 GitHub Actions / 本機 / Colab）
# ==============================================================================
DEFAULT_DRIVE_BASE = "/content/drive/MyDrive/期交所資料/TXO_2Layer_WarRoom"


def get_base_dir() -> str:
    env_base = os.environ.get("TAIFEX_BASE_DIR", "").strip()
    if env_base:
        return env_base
    if os.path.exists("/content/drive/MyDrive"):
        return DEFAULT_DRIVE_BASE
    return os.path.join("data", "TAIFEX")


BASE_DIR = get_base_dir()
RAW_DIR = os.environ.get("TAIFEX_RAW_DIR", "").strip() or os.path.join(BASE_DIR, "Raw_TAIFEX")

SUB_DIRS = {
    "fut_TX": os.path.join(RAW_DIR, "futData_TX"),
    "fut_MTX": os.path.join(RAW_DIR, "futData_MTX"),
    "fut_TMF": os.path.join(RAW_DIR, "futData_TMF"),
    "opt_TXO": os.path.join(RAW_DIR, "optData_TXO"),
    "pc_ratio": os.path.join(RAW_DIR, "pcRatio_TXO"),
    "fut_inst": os.path.join(RAW_DIR, "futContractsDate"),
    "opt_inst": os.path.join(RAW_DIR, "optContractsDate"),
}
for p in [BASE_DIR, RAW_DIR, *SUB_DIRS.values()]:
    os.makedirs(p, exist_ok=True)

# ==============================================================================
# 1. 期交所 7 大官方端點與時區參數
# ==============================================================================
TZ_TAIPEI = dt.timezone(dt.timedelta(hours=8))

FUT_DATA_URL = "https://www.taifex.com.tw/cht/3/futDataDown"
FUT_DATA_REF = "https://www.taifex.com.tw/cht/3/futDailyMarketView"
OPT_DATA_URL = "https://www.taifex.com.tw/cht/3/optDataDown"
OPT_DATA_REF = "https://www.taifex.com.tw/cht/3/optDailyMarketView"
PC_RATIO_URL = "https://www.taifex.com.tw/cht/3/pcRatioDown"
PC_RATIO_REF = "https://www.taifex.com.tw/cht/3/pcRatio"
FUT_INST_MOTHER_URL = "https://www.taifex.com.tw/cht/3/futContractsDate"
FUT_INST_DOWN_URL = "https://www.taifex.com.tw/cht/3/futContractsDateDown"
OPT_INST_MOTHER_URL = "https://www.taifex.com.tw/cht/3/callsAndPutsDate"
OPT_INST_DOWN_URL = "https://www.taifex.com.tw/cht/3/callsAndPutsDateDown"


# ==============================================================================
# 2. HTTP Session、編碼、分類與欄位對齊工具
# ==============================================================================
def create_taifex_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Origin": "https://www.taifex.com.tw",
        "Connection": "keep-alive",
    })
    return session


def decode_taifex_bytes(content: bytes) -> str:
    for enc in ("cp950", "big5", "utf-8-sig", "utf-8"):
        try:
            return content.decode(enc)
        except UnicodeDecodeError:
            continue
    return content.decode("cp950", errors="replace")


def classify_response(content: bytes) -> Tuple[str, str]:
    if not content or len(content.strip()) < 20:
        return "EMPTY", ""
    text = decode_taifex_bytes(content)
    head_lower = text[:1200].lower()

    if (
        "datetime error" in head_lower
        or "日期時間錯誤" in text[:1200]
        or "futcontractsdateview" in head_lower
        or "callsandputsdateview" in head_lower
    ):
        return "DATE_ERR", text

    if (
        "查無資料" in text[:1500]
        or "無任何資料" in text[:1500]
        or "no data" in head_lower
    ):
        return "NO_DATA", text

    if "<html" in head_lower or "<!doctype" in head_lower or "<script" in head_lower:
        return "HTML_ERR", text

    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) >= 2 and "," in lines[0]:
        return "VALID_CSV", text

    if len(lines) == 1 and "," in lines[0]:
        return "NO_DATA", text

    return "HTML_ERR", text


def align_csv_file(filepath: str, encoding: str = "cp950") -> None:
    with open(filepath, "r", encoding=encoding, errors="replace", newline="") as f:
        rows = list(csv.reader(f))
    if not rows:
        return

    header = [h.strip() for h in rows[0]]
    while header and header[-1] == "":
        header.pop()

    expected_len = len(header)
    if expected_len == 0:
        return

    aligned_rows = [header]
    for r in rows[1:]:
        if not any(c.strip() for c in r):
            continue
        if len(r) > expected_len:
            r = r[:expected_len]
        elif len(r) < expected_len:
            r = r + [""] * (expected_len - len(r))
        aligned_rows.append(r)

    with open(filepath, "w", encoding=encoding, newline="") as f:
        writer = csv.writer(f)
        writer.writerows(aligned_rows)


def post_with_retry(
    session: requests.Session,
    url: str,
    data: Dict[str, str],
    referer: str,
    timeout: Tuple[int, int] = (15, 90),
    max_retries: int = 4,
) -> Tuple[str, bytes, str]:
    headers = {"Referer": referer}
    last_err = ""
    for attempt in range(1, max_retries + 1):
        try:
            resp = session.post(url, data=data, headers=headers, timeout=timeout)
            if resp.status_code == 200:
                status, text = classify_response(resp.content)
                if status in ("VALID_CSV", "NO_DATA", "DATE_ERR"):
                    return status, resp.content, text
                last_err = f"非預期內容({status}, {len(resp.content)} bytes)"
            else:
                last_err = f"HTTP {resp.status_code}"
        except (
            requests.exceptions.ReadTimeout,
            requests.exceptions.ConnectTimeout,
            requests.exceptions.ConnectionError,
        ) as e:
            last_err = f"{type(e).__name__}: {e}"
        except Exception as e:
            last_err = f"Unexpected {type(e).__name__}: {e}"

        wait_sec = min(30, (2**attempt) + random.uniform(0.5, 2.0))
        print(f"    [重試 {attempt}/{max_retries}] {url} 失敗 ({last_err})，等待 {wait_sec:.1f}s...", flush=True)
        time.sleep(wait_sec)

    return "FAILED", b"", last_err


def save_csv_bytes(filepath: str, content: bytes, text_preview: str, label: str) -> None:
    with open(filepath, "wb") as f:
        f.write(content)
    align_csv_file(filepath, encoding="cp950")
    lines = [ln for ln in text_preview.splitlines() if ln.strip()]
    print(f"  [OK] {label} -> {filepath} ({len(content):,} bytes, {len(lines)} 行)", flush=True)


# ==============================================================================
# 3. 三大法人（期貨 & 選擇權買賣權分計）下載器
# ==============================================================================
def init_mother_page(session: requests.Session, url: str) -> None:
    try:
        resp = session.get(url, timeout=(15, 30))
        resp.raise_for_status()
        BeautifulSoup(resp.text, "html.parser")
    except Exception as e:
        print(f"  [提醒] 初始化母頁失敗 ({url}): {e}", flush=True)


def build_inst_candidates(date_slash: str, with_commodity_txo: bool = False) -> List[Tuple[str, Dict[str, str]]]:
    base_a = {"queryStartDate": date_slash, "queryEndDate": date_slash}
    base_b = {"down_type": "1", "queryStartDate": date_slash, "queryEndDate": date_slash}
    base_c = {"queryType": "1", "doQuery": "1", "queryStartDate": date_slash, "queryEndDate": date_slash}
    base_d = {"queryType": "1", "goDay": "", "doQuery": "1", "dateaddcnt": "", "queryDate": date_slash}
    if with_commodity_txo:
        cands = []
        for nm, pl in [("A_TXO", base_a), ("B_TXO", base_b), ("C_TXO", base_c), ("D_TXO", base_d)]:
            d = dict(pl)
            d["commodityId"] = "TXO"
            cands.append((nm, d))
        for nm, pl in [("A_ALL", base_a), ("B_ALL", base_b), ("C_ALL", base_c), ("D_ALL", base_d)]:
            cands.append((nm, dict(pl)))
        return cands
    return [
        ("Mode_A_Range", base_a),
        ("Mode_B_DownType", base_b),
        ("Mode_C_QueryType", base_c),
        ("Mode_D_SingleDate", base_d),
    ]


def fetch_inst_csv(
    session: requests.Session,
    label: str,
    down_url: str,
    mother_url: str,
    date_slash: str,
    save_path: str,
    with_commodity_txo: bool = False,
) -> Tuple[bool, bool]:
    """回傳 (是否有交易資料, 是否抓取成功/安全跳過)。"""
    if os.path.exists(save_path) and os.path.getsize(save_path) > 100:
        print(f"  [略過] 已存在有效檔案: {save_path}", flush=True)
        return True, True

    for mode_name, payload in build_inst_candidates(date_slash, with_commodity_txo=with_commodity_txo):
        status, content, text = post_with_retry(
            session=session,
            url=down_url,
            data=payload,
            referer=mother_url,
            timeout=(15, 90),
            max_retries=3,
        )
        if status == "VALID_CSV":
            save_csv_bytes(save_path, content, text, f"{label} ({mode_name})")
            return True, True
        if status == "NO_DATA":
            print(f"  [SKIP] {label} {date_slash} 休市或尚未公布 ({mode_name})", flush=True)
            return False, True
        if status == "DATE_ERR":
            time.sleep(0.8)
            continue
        print(f"  [失敗] {label} {mode_name} -> {status}: {text[:160]}", flush=True)
        time.sleep(1.2)
    return False, False


def fetch_standard_endpoint(
    session: requests.Session,
    name: str,
    url: str,
    referer: str,
    payload: Dict[str, str],
    save_path: str,
) -> bool:
    if os.path.exists(save_path) and os.path.getsize(save_path) > 100:
        print(f"  [略過] 已存在有效檔案: {save_path}", flush=True)
        return True

    status, content, text = post_with_retry(
        session=session, url=url, data=payload, referer=referer, timeout=(15, 60), max_retries=4
    )
    if status == "VALID_CSV":
        save_csv_bytes(save_path, content, text, name)
        return True
    if status == "NO_DATA":
        print(f"  [SKIP] {name} 該日休市或查無資料", flush=True)
        return True
    print(f"  [ERROR] {name} 抓取失敗 ({status}): {text[:160]}", flush=True)
    return False


# ==============================================================================
# 4. 單日抓取與自動補洞日期計算
# ==============================================================================
def get_live_latest_iso_date() -> Optional[str]:
    candidates = [
        "live_data.json",
        os.path.join("docs", "live_data.json"),
        os.path.join(BASE_DIR, "live_data.json"),
    ]
    for fp in candidates:
        if os.path.exists(fp):
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    obj = json.load(f)
                ld = obj.get("meta", {}).get("latest_date", "")
                if not ld and obj.get("WED", {}).get("days"):
                    ld = obj["WED"]["days"][-1]["d"]
                if ld:
                    return ld
            except Exception:
                pass
    return None


def resolve_target_dates() -> List[str]:
    today_dt = dt.datetime.now(TZ_TAIPEI).date()
    env_target = os.environ.get("TARGET_DATE", "").strip()
    if env_target and env_target.upper() != "TODAY":
        d_str = env_target.replace("-", "/")
        parsed = dt.datetime.strptime(d_str, "%Y/%m/%d").date()
        return [parsed.strftime("%Y/%m/%d")]

    latest_iso = get_live_latest_iso_date()
    if latest_iso:
        last_dt = dt.datetime.strptime(latest_iso, "%Y-%m-%d").date()
        start_dt = last_dt + dt.timedelta(days=1)
        if start_dt > today_dt:
            return [today_dt.strftime("%Y/%m/%d")]
        out = []
        cur = start_dt
        while cur <= today_dt:
            if cur.weekday() < 5:  # 只抓週一至週五
                out.append(cur.strftime("%Y/%m/%d"))
            cur += dt.timedelta(days=1)
        return out or [today_dt.strftime("%Y/%m/%d")]

    return [today_dt.strftime("%Y/%m/%d")]


def run_single_day(session: requests.Session, date_slash: str) -> None:
    tag = date_slash.replace("/", "")
    print(f"\n--- 抓取交易日: {date_slash} ---", flush=True)

    # 1. 期貨三大法人（先行偵測是否為有效交易日）
    has_data, _ = fetch_inst_csv(
        session=session,
        label="futContractsDateDown",
        down_url=FUT_INST_DOWN_URL,
        mother_url=FUT_INST_MOTHER_URL,
        date_slash=date_slash,
        save_path=os.path.join(SUB_DIRS["fut_inst"], f"futContractsDate_{tag}_{tag}.csv"),
        with_commodity_txo=False,
    )
    if not has_data:
        print(f"  [INFO] {date_slash} 休市或盤後尚未公布，略過後續商品下載。", flush=True)
        return

    time.sleep(random.uniform(1.0, 1.8))

    # 2. 選擇權三大法人買賣權分計（第7大關鍵報表）
    fetch_inst_csv(
        session=session,
        label="callsAndPutsDateDown",
        down_url=OPT_INST_DOWN_URL,
        mother_url=OPT_INST_MOTHER_URL,
        date_slash=date_slash,
        save_path=os.path.join(SUB_DIRS["opt_inst"], f"optInst_TXO_{tag}_{tag}.csv"),
        with_commodity_txo=True,
    )
    time.sleep(random.uniform(1.0, 1.8))

    # 3. TX / MTX / TMF 每日交易行情（含日盤與盤後）
    for comm in ("TX", "MTX", "TMF"):
        fetch_standard_endpoint(
            session=session,
            name=f"futDataDown_{comm}",
            url=FUT_DATA_URL,
            referer=FUT_DATA_REF,
            payload={
                "down_type": "1",
                "commodity_id": comm,
                "commodity_id2": "",
                "commodity_id2t": "all",
                "queryStartDate": date_slash,
                "queryEndDate": date_slash,
            },
            save_path=os.path.join(SUB_DIRS[f"fut_{comm}"], f"futData_{comm}_{tag}_{tag}.csv"),
        )
        time.sleep(random.uniform(0.9, 1.6))

    # 4. TXO 選擇權每日行情（一般＋盤後）
    fetch_standard_endpoint(
        session=session,
        name="optDataDown_TXO",
        url=OPT_DATA_URL,
        referer=OPT_DATA_REF,
        payload={
            "down_type": "1",
            "commodity_id": "TXO",
            "queryStartDate": date_slash,
            "queryEndDate": date_slash,
        },
        save_path=os.path.join(SUB_DIRS["opt_TXO"], f"optData_TXO_{tag}_{tag}.csv"),
    )
    time.sleep(random.uniform(0.9, 1.6))

    # 5. Put/Call Ratio
    fetch_standard_endpoint(
        session=session,
        name="pcRatioDown_TXO",
        url=PC_RATIO_URL,
        referer=PC_RATIO_REF,
        payload={"queryStartDate": date_slash, "queryEndDate": date_slash},
        save_path=os.path.join(SUB_DIRS["pc_ratio"], f"pcRatio_{tag}_{tag}.csv"),
    )


def run_step1() -> None:
    print(f"[Step 1] RAW_DIR = {RAW_DIR}", flush=True)
    dates_to_crawl = resolve_target_dates()
    print(f"[Step 1] 預計檢查／補抓日期: {dates_to_crawl}", flush=True)

    session = create_taifex_session()
    init_mother_page(session, FUT_INST_MOTHER_URL)
    init_mother_page(session, OPT_INST_MOTHER_URL)
    time.sleep(0.8)

    for d_str in dates_to_crawl:
        run_single_day(session, d_str)
        time.sleep(random.uniform(1.0, 1.8))

    print("\n=== Step 1 期交所 7 大報表抓取完成 ===", flush=True)


if __name__ == "__main__":
    run_step1()
