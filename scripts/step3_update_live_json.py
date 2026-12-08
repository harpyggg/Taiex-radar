# ==============================================================================
# 專案名稱：TXO 週選擇權兩層實戰戰情室 — Step 3（live_data.json 增量運算引擎）
# 檔案名稱：scripts/step3_update_live_json.py
# 目的用途：讀取 2026/2027 CleanMaster .parquet，增量計算新交易日之 WED/FRI
#           訊號（含 IV/PutOI/連假濾網）、6檔候選價與三層 OI 牆，更新 live_data.json。
# ==============================================================================

import datetime as dt
import glob
import json
import math
import os
import re
import sys
from typing import Dict, List, Optional, Tuple
import numpy as np
import pandas as pd

BASE_DIR = os.getenv("TAIFEX_MASTER_DIR", os.path.join("data", "TAIFEX"))
LIVE_JSON_PATH = os.getenv("LIVE_JSON_PATH", "live_data.json")
TZ_TAIPEI = dt.timezone(dt.timedelta(hours=8))
WD_ZH = {0: "(一)", 1: "(二)", 2: "(三)", 3: "(四)", 4: "(五)", 5: "(六)", 6: "(日)"}


# ==============================================================================
# 1. 日期與數值清理工具
# ==============================================================================
def to_iso(val) -> str:
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "<na>", "nat"):
        return ""
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m8 = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m8:
        return f"{int(m8.group(1)):04d}-{int(m8.group(2)):02d}-{int(m8.group(3)):02d}"
    return ""


def clean_num(series: pd.Series) -> pd.Series:
    s = series.astype(str).str.replace(",", "", regex=False).str.replace("%", "", regex=False).str.strip()
    s = s.where(~s.isin(["-", "--", "", "nan", "None", "<NA>"]), other=np.nan)
    return pd.to_numeric(s, errors="coerce")


def load_multi_year_parquets(patterns: List[str]) -> pd.DataFrame:
    files = []
    for pat in patterns:
        files.extend(glob.glob(os.path.join(BASE_DIR, pat)))
    files = sorted(set(files))
    if not files:
        return pd.DataFrame()
    dfs = [pd.read_parquet(fp) for fp in files]
    df = pd.concat(dfs, ignore_index=True)
    df.columns = [str(c).strip() for c in df.columns]
    return df


# ==============================================================================
# 2. Black-76 選擇權定價與 IV / Delta 反推（純標準 math，免依賴 scipy）
# ==============================================================================
def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs76_price_delta(F: float, K: float, T: float, sigma: float, is_call: bool) -> Tuple[float, float]:
    if F <= 0 or K <= 0 or T <= 0 or sigma <= 0:
        intr = max(0.0, F - K) if is_call else max(0.0, K - F)
        return intr, (1.0 if is_call and F > K else (-1.0 if not is_call and K > F else 0.0))
    sqT = math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * sqT)
    d2 = d1 - sigma * sqT
    if is_call:
        return F * norm_cdf(d1) - K * norm_cdf(d2), norm_cdf(d1)
    return K * norm_cdf(-d2) - F * norm_cdf(-d1), norm_cdf(d1) - 1.0


def implied_vol_bs76(px: float, F: float, K: float, T: float, is_call: bool) -> Optional[float]:
    if px is None or px <= 0 or F <= 0 or K <= 0 or T <= 0:
        return None
    intr = max(0.0, F - K) if is_call else max(0.0, K - F)
    if px <= intr + 0.05:
        return None
    lo, hi = 0.01, 3.0
    for _ in range(50):
        mid = 0.5 * (lo + hi)
        m_px, _ = bs76_price_delta(F, K, T, mid, is_call)
        if m_px > px:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


# ==============================================================================
# 3. 期交所合約到期日與結算週期解析（支援跨年與月/季結算判定）
# ==============================================================================
def nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> dt.date:
    d = dt.date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + dt.timedelta(days=offset + 7 * (n - 1))


def third_wednesday(year: int, month: int) -> dt.date:
    return nth_weekday_of_month(year, month, 2, 3)


def contract_nominal_expiry(code: str) -> Optional[dt.date]:
    code = str(code).strip()
    m_m = re.fullmatch(r"(\d{4})(\d{2})", code)
    if m_m:
        return third_wednesday(int(m_m.group(1)), int(m_m.group(2)))
    m_w = re.fullmatch(r"(\d{4})(\d{2})W(\d)", code)
    if m_w:
        return nth_weekday_of_month(int(m_w.group(1)), int(m_w.group(2)), 2, int(m_w.group(3)))
    m_f = re.fullmatch(r"(\d{4})(\d{2})F(\d)", code)
    if m_f:
        return nth_weekday_of_month(int(m_f.group(1)), int(m_f.group(2)), 4, int(m_f.group(3)))
    return None


def classify_contracts_for_day(opt_day_df: pd.DataFrame, trade_date_iso: str, acct: str) -> Tuple[str, str, str, dt.date, str]:
    """回傳 (curr, next, near, expiry_date, exp_tag)。"""
    t_dt = dt.date.fromisoformat(trade_date_iso)
    codes = sorted(opt_day_df["到期月份(週別)"].astype(str).str.strip().unique())

    monthlies = []
    wed_list = []
    fri_list = []
    for c in codes:
        exp = contract_nominal_expiry(c)
        if not exp or exp < t_dt:
            continue
        if re.fullmatch(r"\d{6}", c):
            monthlies.append((exp, c))
            wed_list.append((exp, c))
        elif re.fullmatch(r"\d{6}W\d", c):
            wed_list.append((exp, c))
        elif re.fullmatch(r"\d{6}F\d", c):
            fri_list.append((exp, c))

    monthlies.sort()
    wed_list.sort()
    fri_list.sort()

    if acct == "WED":
        curr_exp, curr = wed_list[0]
        next_c = wed_list[1][1] if len(wed_list) > 1 else curr
    else:
        curr_exp, curr = fri_list[0]
        next_c = fri_list[1][1] if len(fri_list) > 1 else curr

    # near 為當下或次一個月選契約（若 curr 已為當月結算當日之月選，near 往次月推進）
    near = monthlies[0][1] if monthlies else curr
    if re.fullmatch(r"\d{6}", curr) and curr == near and t_dt == curr_exp and len(monthlies) > 1:
        near = monthlies[1][1]

    exp_tag = ""
    if acct == "WED" and t_dt == third_wednesday(t_dt.year, t_dt.month):
        exp_tag = "QUARTERLY" if t_dt.month in (3, 6, 9, 12) else "MONTHLY"

    return curr, next_c, near, curr_exp, exp_tag


def is_cycle_monthly_overlap(trade_date_iso: str, expiry_dt: dt.date, curr_code: str, acct: str) -> bool:
    if acct == "WED":
        return bool(re.fullmatch(r"\d{6}", curr_code))
    # FRI 若該週（週一至週五）包含當月第三個週三，視為月結週空手
    t_dt = dt.date.fromisoformat(trade_date_iso)
    mon_dt = expiry_dt - dt.timedelta(days=(expiry_dt.weekday()))
    for chk_dt in (mon_dt + dt.timedelta(days=i) for i in range(5)):
        if chk_dt == third_wednesday(chk_dt.year, chk_dt.month):
            return True
    tw = third_wednesday(t_dt.year, t_dt.month)
    return mon_dt <= tw <= expiry_dt


def is_holiday_shifted_fri(cycle_dates: List[str], expiry_dt: dt.date) -> bool:
    # 若週五非正常週五（或週一至週五交易天數 <= 3 且非正常單週節奏），判定連假順延週
    if expiry_dt.weekday() != 4:
        return True
    if len(cycle_dates) <= 3 and expiry_dt == dt.date.fromisoformat(cycle_dates[-1]):
        return True
    return False


# ==============================================================================
# 4. 策略訊號與模擬損益運算
# ==============================================================================
def eval_signal(
    acct: str,
    tmf_net: int,
    tmf_2d: int,
    mtx_r_pct: float,
    fbuy: float,
    fpoib: float,
    foi: int,
    put2_iv: Optional[float],
    monthly_skip: bool,
    holiday_shifted: bool,
) -> Tuple[str, str, str, str]:
    """回傳 (tier_raw, tier, dir, label)。"""
    if monthly_skip:
        return "SKIP_EXP", "MONTHLY_SKIP", "NONE", "月結空手・強制避開"

    if acct == "WED":
        if tmf_net > 20000:
            if put2_iv is not None and put2_iv > 40.0:
                return "FILTERED_IV", "WAIT", "NONE", f"偏空濾網・IV過高({put2_iv:.1f}%)"
            return "TIER1", "TIER1", "PUT", "標準達標・BUY PUT #2 (模式3)"
        if tmf_net < 10000:
            return "TIER2", "TIER2", "CALL", "標準達標・BUY CALL #2"
        return "WAIT", "WAIT", "NONE", "空手觀望・未達門檻"

    # FRI 方案 B
    if fbuy > 8.5 and (tmf_net > 30000 or tmf_2d > 12000):
        if holiday_shifted:
            return "SKIP_HOLIDAY", "WAIT", "NONE", "偏空濾網・連假順延週"
        if fpoib <= 4.0:
            return "FILTERED_POIB", "WAIT", "NONE", "偏空濾網・PutOI不足"
        return "TIER2", "TIER2", "PUT", "方案B達標・BUY PUT #2"

    if tmf_net < 15000 and mtx_r_pct < 20.0 and foi > 0:
        return "TIER1", "TIER1", "CALL", "標準達標・BUY CALL #2"

    return "WAIT", "WAIT", "NONE", "空手觀望・未達門檻"


def sim_15w_pnl(direction: str, n1: Optional[float], exit_px: float, max_mult: float, acct: str) -> Tuple[int, float, str]:
    if not n1 or n1 <= 0 or direction not in ("CALL", "PUT"):
        return 0, 0.0, "未達進場門檻"
    cost1 = n1 * 50.0 * 1.001 + 20.0
    max_cap = 20 if acct == "FRI" else 10
    lots = min(max_cap, int(150000 // cost1))
    if lots <= 0:
        return 0, 0.0, "權利金過高"

    # 分批停利模擬（3x 40%, 4x 30%, 5x/6x 30%）
    tail_m = 6.0 if (acct == "WED" and direction == "PUT") else 5.0
    q1 = round(lots * 0.4)
    q2 = round(lots * 0.3)
    q3 = max(0, lots - q1 - q2)

    gross_in = lots * n1 * 50.0 + lots * 20.0 + round(lots * n1 * 50.0 * 0.001)
    realized = 0.0
    rem = lots

    if max_mult >= 3.0 and q1 > 0:
        p = n1 * 3.0
        g = q1 * p * 50.0
        realized += g - q1 * 20.0 - round(g * 0.001)
        rem -= q1
    if max_mult >= 4.0 and q2 > 0:
        p = n1 * 4.0
        g = q2 * p * 50.0
        realized += g - q2 * 20.0 - round(g * 0.001)
        rem -= q2
    if max_mult >= tail_m and q3 > 0 and rem > 0:
        p = n1 * tail_m
        g = q3 * p * 50.0
        realized += g - q3 * 20.0 - round(g * 0.001)
        rem -= q3

    if rem > 0:
        g = rem * max(0.0, exit_px) * 50.0
        fee = (rem * 20.0 + round(g * 0.001)) if exit_px > 0 else 0.0
        realized += (g - fee)

    pnl = int(round(realized - gross_in))
    if acct == "WED" and direction == "PUT":
        if max_mult >= 4.0:
            note = "模式3：3x/4x雙達標，留30%拚6x"
        elif max_mult >= 3.0:
            note = "模式3：3x達標，餘單週二收盤/結算控管"
        else:
            note = "模式3：未達雙標，週二收盤鎖利"
    else:
        note = "抱至結算日"
    return pnl, round(max_mult, 2), note


# ==============================================================================
# 5. 讀取主檔並執行增量更新
# ==============================================================================
def run_step3() -> int:
    if not os.path.exists(LIVE_JSON_PATH):
        raise FileNotFoundError(f"找不到基準檔 {LIVE_JSON_PATH}")

    with open(LIVE_JSON_PATH, "r", encoding="utf-8") as f:
        live = json.load(f)

    latest_iso = live.get("meta", {}).get("latest_date", "") or live["WED"]["days"][-1]["d"]
    print(f"=== Step 3 增量運算啟動 | live_data.json 目前最新日: {latest_iso} ===", flush=True)

    # 讀取 2026 / 2027 全年 CleanMaster .parquet
    tx_p = load_multi_year_parquets(["TX每日交易行情*_CleanMaster.parquet"])
    mtx_p = load_multi_year_parquets(["MTX每日交易行情*_CleanMaster.parquet"])
    mtx_i = load_multi_year_parquets(["MTX三大法人交易*_CleanMaster.parquet"])
    tmf_i = load_multi_year_parquets(["TMF三大法人交易*_CleanMaster.parquet"])
    opt_reg = load_multi_year_parquets(["TXO*_Daily_Regular_CleanMaster.parquet"])
    opt_ah = load_multi_year_parquets(["TXO*Daily_AfterHours_CleanMaster.parquet"])
    opt_inst = load_multi_year_parquets(["TXO*_Institutions_CleanMaster.parquet"])
    pcr_df = load_multi_year_parquets(["TXO*_PutCallRatio_CleanMaster.parquet"])

    for df, col in [
        (tx_p, "交易日期"), (mtx_p, "交易日期"), (mtx_i, "日期"), (tmf_i, "日期"),
        (opt_reg, "交易日期"), (opt_inst, "日期"), (pcr_df, "日期"),
    ]:
        if df.empty:
            raise RuntimeError("缺少核心 CleanMaster .parquet，無法執行 Step 3！")
        df["_iso"] = df[col].map(to_iso)

    if not opt_ah.empty:
        opt_ah["_iso"] = opt_ah["交易日期"].map(to_iso)
        opt_ah["_k"] = clean_num(opt_ah["履約價"]).round().astype("Int64")
        opt_ah["_vol"] = clean_num(opt_ah["成交量"]).fillna(0).astype(int)
        opt_ah["_contract"] = opt_ah["到期月份(週別)"].astype(str).str.strip()
        opt_ah["_cp"] = opt_ah["買賣權"].astype(str).str.strip()

    # 找出四個核心表都有資料的全新交易日
    valid_dates = (
        set(tx_p["_iso"]) & set(tmf_i["_iso"]) & set(opt_reg["_iso"]) & set(opt_inst["_iso"])
    )
    all_dates = sorted([d for d in valid_dates if d])
    new_dates = [d for d in all_dates if d > latest_iso]

    if not new_dates:
        print(f"  [無須更新] 沒有比 {latest_iso} 更新的完整交易日。", flush=True)
        return 0

    print(f"  偵測到待追加新交易日 ({len(new_dates)} 日): {new_dates}", flush=True)

    # 先清理數值欄位
    for df in (tx_p, mtx_p, opt_reg):
        for c in ["開盤價", "最高價", "最低價", "收盤價", "結算價", "成交量", "未沖銷契約數", "履約價"]:
            if c in df.columns:
                df[c] = clean_num(df[c])

    # 預建夜盤成交量索引（只索引最近需要日期以節省記憶體）
    ah_lookup: Dict[Tuple[str, str, int, str], int] = {}
    if not opt_ah.empty:
        need_dates = set(new_dates)
        sub_ah = opt_ah[opt_ah["_iso"].isin(need_dates)]
        for r in sub_ah.itertuples(index=False):
            if pd.notna(r._k):
                ah_lookup[(r._iso, r._contract, int(r._k), r._cp)] = int(r._vol)

    # 逐日運算並追加至 WED 與 FRI
    for d_iso in new_dates:
        dt_obj = dt.date.fromisoformat(d_iso)
        wd_str = WD_ZH[dt_obj.weekday()]

        # 1. 台指期 TX 日盤主合約（近月、有結算價且成交量最大）
        sub_tx = tx_p[(tx_p["_iso"] == d_iso) & (tx_p["結算價"].notna())].copy()
        sub_tx = sub_tx[~sub_tx["到期月份(週別)"].astype(str).str.contains("/", na=False)]
        if sub_tx.empty:
            print(f"  [略過] {d_iso} 查無 TX 日盤列", flush=True)
            continue
        tx_main = sub_tx.sort_values("成交量", ascending=False).iloc[0]
        fut_o = float(tx_main["開盤價"])
        fut_h = float(tx_main["最高價"])
        fut_l = float(tx_main["最低價"])
        fut_c = float(tx_main["收盤價"])
        prev_c = float(live["WED"]["kline"][-1]["c"]) if live["WED"]["kline"] else fut_c
        chg_pts = round(fut_c - prev_c, 1)
        chg_pct = round((chg_pts / prev_c * 100.0) if prev_c else 0.0, 2)

        # 2. TMF / MTX 散戶淨額 & MTX_R%
        sub_tmf_i = tmf_i[tmf_i["_iso"] == d_iso]
        tmf_inst_sum = int(round(clean_num(sub_tmf_i["多空未平倉口數淨額"]).fillna(0).sum()))
        tmf_net = -tmf_inst_sum

        prev_days_wed = live["WED"]["days"]
        tmf_2d = tmf_net - int(prev_days_wed[-2]["d_tmf"]) if len(prev_days_wed) >= 2 else 0

        sub_mtx_i = mtx_i[mtx_i["_iso"] == d_iso]
        mtx_inst_sum = int(round(clean_num(sub_mtx_i["多空未平倉口數淨額"]).fillna(0).sum()))
        mtx_net = -mtx_inst_sum
        sub_mtx_p = mtx_p[mtx_p["_iso"] == d_iso]
        if "交易時段" in sub_mtx_p.columns:
            sub_mtx_p = sub_mtx_p[sub_mtx_p["交易時段"].astype(str).str.strip() == "一般"]
        mtx_tot_oi = float(sub_mtx_p["未沖銷契約數"].fillna(0).sum())
        mtx_r_pct = (mtx_net / mtx_tot_oi * 100.0) if mtx_tot_oi > 0 else 0.0

        # 3. 外資選擇權籌碼
        sub_oi_inst = opt_inst[opt_inst["_iso"] == d_iso].copy()
        sub_oi_inst["身份別"] = sub_oi_inst["身份別"].astype(str).str.strip()
        sub_oi_inst["買賣權別"] = sub_oi_inst["買賣權別"].astype(str).str.strip()
        f_rows = sub_oi_inst[sub_oi_inst["身份別"].str.contains("外資", na=False)]
        f_call = f_rows[f_rows["買賣權別"] == "CALL"]
        f_put = f_rows[f_rows["買賣權別"] == "PUT"]

        f_c_buy_k = float(clean_num(f_call["買方交易契約金額(千元)"]).fillna(0).sum())
        f_p_buy_k = float(clean_num(f_put["買方交易契約金額(千元)"]).fillna(0).sum())
        fbuy = round((f_c_buy_k + f_p_buy_k) / 100000.0, 2)
        fcoib = round(float(clean_num(f_call["買方未平倉契約金額(千元)"]).fillna(0).sum()) / 100000.0, 2)
        fpoib = round(float(clean_num(f_put["買方未平倉契約金額(千元)"]).fillna(0).sum()) / 100000.0, 2)
        f_c_net_oi_k = float(clean_num(f_call["未平倉契約金額買賣淨額(千元)"]).fillna(0).sum())
        f_p_net_oi_k = float(clean_num(f_put["未平倉契約金額買賣淨額(千元)"]).fillna(0).sum())
        foi = int(round(f_c_net_oi_k - f_p_net_oi_k))

        # 4. PCR
        sub_pcr = pcr_df[pcr_df["_iso"] == d_iso]
        pcr_oi = round(float(clean_num(sub_pcr["買賣權未平倉量比率%"]).iloc[-1]), 1) if not sub_pcr.empty else 0.0

        # 5. TXO 日盤資料與前一日對照（算 ΔOI）
        sub_opt = opt_reg[opt_reg["_iso"] == d_iso].copy()
        sub_opt["_contract"] = sub_opt["到期月份(週別)"].astype(str).str.strip()
        sub_opt["_cp"] = sub_opt["買賣權"].astype(str).str.strip()
        sub_opt["_k"] = sub_opt["履約價"].round().astype("Int64")

        prev_dates = [d for d in all_dates if d < d_iso]
        prev_d = prev_dates[-1] if prev_dates else None
        prev_oi_map: Dict[Tuple[str, int, str], int] = {}
        if prev_d:
            sub_prev_opt = opt_reg[opt_reg["_iso"] == prev_d].copy()
            sub_prev_opt["_contract"] = sub_prev_opt["到期月份(週別)"].astype(str).str.strip()
            sub_prev_opt["_cp"] = sub_prev_opt["買賣權"].astype(str).str.strip()
            sub_prev_opt["_k"] = sub_prev_opt["履約價"].round().astype("Int64")
            for r in sub_prev_opt.itertuples(index=False):
                if pd.notna(r._k):
                    prev_oi_map[(r._contract, int(r._k), r._cp)] = int(r.未沖銷契約數 or 0)

        # 分別更新 WED 與 FRI 兩個專戶
        for acct in ("WED", "FRI"):
            acct_obj = live[acct]
            curr_c, next_c, near_c, exp_dt, exp_tag = classify_contracts_for_day(sub_opt, d_iso, acct)
            dte = max(0, (exp_dt - dt_obj).days)
            T_bs = max(dte, 0.25) / 365.0

            # 判斷週期 cid（沿用上一筆同 expiry，否則推進下一週；跨年歸 W01）
            last_cyc = acct_obj["cycles"][-1]
            last_day = acct_obj["days"][-1]
            last_exp = contract_nominal_expiry(last_day["curr"])
            same_cycle = (last_day["curr"] == curr_c) or (last_exp == exp_dt)

            if same_cycle:
                cid = last_cyc["cid"]
                last_cyc["dates"].append(d_iso)
                cyc_dates = last_cyc["dates"]
            else:
                m_cid = re.match(r"(\d{4})_W(\d+)_(WED|FRI)", last_cyc["cid"])
                last_yr = int(m_cid.group(1)) if m_cid else dt_obj.year
                last_wk = int(m_cid.group(2)) if m_cid else 1
                cyc_yr = exp_dt.year
                wk_num = 1 if cyc_yr > last_yr else (last_wk + 1)
                cid = f"{cyc_yr}_W{wk_num:02d}_{acct}"
                cyc_dates = [d_iso]
                acct_obj["cycles"].append({
                    "cid": cid,
                    "label": f"{cid} ({d_iso[5:].replace('-','/')}-{d_iso[5:].replace('-','/')}) 空手",
                    "dates": cyc_dates,
                })

            cur_cyc = acct_obj["cycles"][-1]
            cyc_days_existing = [x for x in acct_obj["days"] if x["cid"] == cid]

            # 週期區間高低點
            all_lo = [x["lo"] for x in cyc_days_existing] + [fut_l]
            all_hi = [x["hi"] for x in cyc_days_existing] + [fut_h]
            cyc_lo = min(all_lo)
            cyc_hi = max(all_hi)
            wk_pts = int(round(cyc_hi - cyc_lo))
            wk_pct = round((wk_pts / cyc_lo * 100.0) if cyc_lo else 0.0, 2)

            # 建構當週 curr 合約履約價資料表與候選 #1~#3
            cur_opt = sub_opt[sub_opt["_contract"] == curr_c].copy()
            cur_opt["_px"] = np.where(cur_opt["收盤價"].notna() & (cur_opt["收盤價"] > 0), cur_opt["收盤價"], cur_opt["結算價"])

            # ATM IV
            strikes_avail = sorted([int(k) for k in cur_opt["_k"].dropna().unique()])
            atm_k = min(strikes_avail, key=lambda x: abs(x - fut_c)) if strikes_avail else round(fut_c / 50) * 50
            atm_c_row = cur_opt[(cur_opt["_k"] == atm_k) & (cur_opt["_cp"] == "買權")]
            atm_p_row = cur_opt[(cur_opt["_k"] == atm_k) & (cur_opt["買賣權"] == "賣權")]
            iv_samples = []
            for r_df, is_c in ((atm_c_row, True), (atm_p_row, False)):
                if not r_df.empty and pd.notna(r_df["_px"].iloc[0]):
                    v = implied_vol_bs76(float(r_df["_px"].iloc[0]), fut_c, atm_k, T_bs, is_c)
                    if v:
                        iv_samples.append(v)
            atm_iv = float(np.mean(iv_samples)) if iv_samples else 0.25
            atm_iv_pct = round(atm_iv * 100.0, 1)
            reg_str = "事件擴張期" if atm_iv >= 0.28 else ("低檔壓縮期" if atm_iv < 0.18 else "常態波動期")

            # 3 層 OI 牆與日增減
            oi_lookup: Dict[Tuple[str, int, str], int] = {}
            for r in sub_opt[sub_opt["_contract"].isin({curr_c, next_c, near_c})].itertuples(index=False):
                if pd.notna(r._k):
                    oi_lookup[(r._contract, int(r._k), r._cp)] = int(r.未沖銷契約數 or 0)

            ks_wall = sorted(set(k for (_, k, _) in oi_lookup.keys()))
            cc, nc, rc, cp_a, np_a, rp_a = [], [], [], [], [], []
            dcc, dnc, drc, dcp, dnp, drp = [], [], [], [], [], []
            for kv in ks_wall:
                v_cc = oi_lookup.get((curr_c, kv, "買權"), 0)
                v_nc = oi_lookup.get((next_c, kv, "買權"), 0)
                v_rc = oi_lookup.get((near_c, kv, "買權"), 0)
                v_cp = oi_lookup.get((curr_c, kv, "賣權"), 0)
                v_np = oi_lookup.get((next_c, kv, "賣權"), 0)
                v_rp = oi_lookup.get((near_c, kv, "賣權"), 0)
                cc.append(v_cc); nc.append(v_nc); rc.append(v_rc)
                cp_a.append(v_cp); np_a.append(v_np); rp_a.append(v_rp)

                dcc.append(v_cc - prev_oi_map.get((curr_c, kv, "買權"), 0))
                dnc.append(v_nc - prev_oi_map.get((next_c, kv, "買權"), 0))
                drc.append(v_rc - prev_oi_map.get((near_c, kv, "買權"), 0))
                dcp.append(v_cp - prev_oi_map.get((curr_c, kv, "賣權"), 0))
                dnp.append(v_np - prev_oi_map.get((next_c, kv, "賣權"), 0))
                drp.append(v_rp - prev_oi_map.get((near_c, kv, "賣權"), 0))

            acct_obj["oi"][d_iso] = {
                "k": ks_wall, "cc": cc, "nc": nc, "rc": rc, "dcc": dcc, "dnc": dnc, "drc": drc,
                "cp": cp_a, "np": np_a, "rp": rp_a, "dcp": dcp, "dnp": dnp, "drp": drp,
            }

            # 候選價 #1~#3（Call <= fut*1.02 往下, Put >= fut*0.975 往上）
            call_thr = fut_c * 1.02
            put_thr = fut_c * 0.975
            c_rows = cur_opt[(cur_opt["_cp"] == "買權") & (cur_opt["_k"] <= call_thr) & (cur_opt["_px"] > 0)].sort_values("_k", ascending=False).head(3)
            p_rows = cur_opt[(cur_opt["_cp"] == "賣權") & (cur_opt["_k"] >= put_thr) & (cur_opt["_px"] > 0)].sort_values("_k", ascending=True).head(3)

            def build_cand_list(df_side: pd.DataFrame, is_call: bool) -> List[dict]:
                cp_zh = "買權" if is_call else "賣權"
                res = []
                for idx, row in enumerate(df_side.itertuples(index=False), start=1):
                    kv = int(row._k)
                    px_v = round(float(row._px), 1)
                    coi = int(row.未沖銷契約數 or 0)
                    toi = coi + oi_lookup.get((next_c, kv, cp_zh), 0) + (0 if near_c == next_c else oi_lookup.get((near_c, kv, cp_zh), 0))
                    tchg = (coi - prev_oi_map.get((curr_c, kv, cp_zh), 0)) + (
                        oi_lookup.get((next_c, kv, cp_zh), 0) - prev_oi_map.get((next_c, kv, cp_zh), 0)
                    )
                    iv_v = implied_vol_bs76(px_v, fut_c, kv, T_bs, is_call)
                    _, dlt = bs76_price_delta(fut_c, kv, T_bs, iv_v or atm_iv, is_call)
                    intr = max(0.0, fut_c - kv) if is_call else max(0.0, kv - fut_c)
                    tv = round(max(0.0, px_v - intr), 1)
                    av = ah_lookup.get((d_iso, curr_c, kv, cp_zh), None)
                    res.append({
                        "rk": idx, "k": kv, "dp": round(kv - fut_c, 1), "px": px_v,
                        "toi": int(toi), "coi": int(coi), "tchg": int(tchg),
                        "vol": int(row.成交量 or 0),
                        "iv": round(iv_v * 100.0, 1) if iv_v else None,
                        "delta": round(dlt, 3), "tv": tv, "ah_vol": av,
                    })
                return res

            cands_call = build_cand_list(c_rows, True)
            cands_put = build_cand_list(p_rows, False)
            acct_obj["cands"][d_iso] = {"call": cands_call, "put": cands_put}

            put2_iv = cands_put[1]["iv"] if len(cands_put) >= 2 else (cands_put[0]["iv"] if cands_put else None)

            # 單日訊號判定
            monthly_skip = is_cycle_monthly_overlap(d_iso, exp_dt, curr_c, acct)
            hol_shift = is_holiday_shifted_fri(cyc_dates, exp_dt) if acct == "FRI" else False
            d_tier_raw, d_tier, d_dir, d_lbl = eval_signal(
                acct, tmf_net, tmf_2d, mtx_r_pct, fbuy, fpoib, foi, put2_iv, monthly_skip, hol_shift
            )

            # 進場基準日與週期鎖定訊號（WED 週五 / FRI 週二）
            timing_str = "週五夜進 / 週三結" if acct == "WED" else "週二夜進 / 週五結"
            entry_wd = 4 if acct == "WED" else 1
            prior_entry_days = [x for x in cyc_days_existing if x["d"] == x["c_edate"] and x["c_has_edate"]]

            if prior_entry_days:
                ref_e = prior_entry_days[-1]
                c_edate = ref_e["c_edate"]
                c_has_edate = True
                c_tier_raw, c_tier, c_dir, c_lbl = ref_e["c_tier_raw"], ref_e["c_tier"], ref_e["c_dir"], ref_e["c_lbl"]
                e_tmf, e_tmf2d = ref_e["e_tmf"], ref_e["e_tmf2d"]
                e_fbuy, e_fpoib, e_fcoib, e_foi, e_piv = ref_e["e_fbuy"], ref_e["e_fpoib"], ref_e["e_fcoib"], ref_e["e_foi"], ref_e["e_piv"]
                c_k, c_n1 = ref_e["c_k"], ref_e["c_n1"]
            elif dt_obj.weekday() == entry_wd or (dt_obj.weekday() > entry_wd and not prior_entry_days and dte > 0):
                c_edate = d_iso
                c_has_edate = True
                c_tier_raw, c_tier, c_dir, c_lbl = d_tier_raw, d_tier, d_dir, d_lbl
                e_tmf, e_tmf2d, e_fbuy, e_fpoib, e_fcoib, e_foi, e_piv = tmf_net, tmf_2d, fbuy, fpoib, fcoib, foi, put2_iv
                if c_dir == "CALL" and len(cands_call) >= 2:
                    c_k, c_n1 = cands_call[1]["k"], cands_call[1]["px"]
                elif c_dir == "PUT" and len(cands_put) >= 2:
                    c_k, c_n1 = cands_put[1]["k"], cands_put[1]["px"]
                else:
                    c_k, c_n1 = 0, None
            else:
                # 尚未到本週進場基準日（如 WED 的週四、FRI 的週一）
                days_ahead = (entry_wd - dt_obj.weekday()) % 7
                c_edate = (dt_obj + dt.timedelta(days=days_ahead)).isoformat()
                c_has_edate = True
                c_tier_raw, c_tier, c_dir, c_lbl = d_tier_raw, d_tier, d_dir, d_lbl
                e_tmf, e_tmf2d, e_fbuy, e_fpoib, e_fcoib, e_foi, e_piv = tmf_net, tmf_2d, fbuy, fpoib, fcoib, foi, put2_iv
                c_k, c_n1 = 0, None

            # 模擬持倉損益追蹤
            c_pnl15, c_mult, c_m3 = 0, 0.0, ("MONTHLY強制空手" if monthly_skip else ("未達進場門檻" if acct == "FRI" else "未達門檻・空手喝茶"))
            if d_iso >= c_edate and c_dir in ("CALL", "PUT") and c_k > 0 and c_n1:
                cp_zh = "買權" if c_dir == "CALL" else "賣權"
                k_row = cur_opt[(cur_opt["_k"] == c_k) & (cur_opt["_cp"] == cp_zh)]
                cur_px = float(k_row["_px"].iloc[0]) if not k_row.empty and pd.notna(k_row["_px"].iloc[0]) else 0.0
                if d_iso == exp_dt.isoformat():
                    cur_px = max(0.0, fut_c - c_k) if c_dir == "CALL" else max(0.0, c_k - fut_c)
                hi_px = float(k_row["最高價"].iloc[0]) if not k_row.empty and pd.notna(k_row["最高價"].iloc[0]) else cur_px
                prev_mults = [x["c_mult"] for x in cyc_days_existing if x["d"] >= c_edate]
                today_mult = max(cur_px, hi_px) / c_n1
                max_mult = max([today_mult] + prev_mults)
                c_pnl15, c_mult, c_m3 = sim_15w_pnl(c_dir, c_n1, cur_px, max_mult, acct)

            # 更新 kline 與 days
            acct_obj["kline"].append({
                "d": d_iso, "wd": wd_str, "o": fut_o, "h": fut_h, "l": fut_l, "c": fut_c,
                "iv": atm_iv_pct, "chg": chg_pts, "chg_pct": chg_pct, "exp_tag": exp_tag,
            })
            acct_obj["days"].append({
                "d": d_iso, "wd": wd_str, "cid": cid, "dte": dte,
                "fut": int(round(fut_c)), "lo": int(round(cyc_lo)), "hi": int(round(cyc_hi)),
                "wk_pts": wk_pts, "wk_pct": wk_pct,
                "curr": curr_c, "next": next_c, "near": near_c,
                "pcr": pcr_oi, "reg": reg_str, "exp_tag": exp_tag,
                "d_tier_raw": d_tier_raw, "d_tier": d_tier, "d_dir": d_dir, "d_lbl": d_lbl,
                "d_tmf": tmf_net, "d_tmf2d": tmf_2d, "d_fbuy": fbuy, "d_fpoib": fpoib,
                "d_fcoib": fcoib, "d_foi": foi, "d_piv": put2_iv,
                "c_edate": c_edate, "c_has_edate": c_has_edate,
                "c_tier_raw": c_tier_raw, "c_tier": c_tier, "c_dir": c_dir, "c_lbl": c_lbl,
                "e_tmf": e_tmf, "e_tmf2d": e_tmf2d, "e_fbuy": e_fbuy, "e_fpoib": e_fpoib,
                "e_fcoib": e_fcoib, "e_foi": e_foi, "e_piv": e_piv,
                "c_k": int(c_k), "c_n1": c_n1, "c_pnl15": c_pnl15, "c_mult": c_mult,
                "c_m3": c_m3, "c_timing": timing_str,
            })

            # 更新下拉選單標籤
            d0_s = cyc_dates[0][5:].replace("-", "/")
            d1_s = cyc_dates[-1][5:].replace("-", "/")
            if d_iso >= c_edate and c_dir in ("CALL", "PUT") and c_k > 0:
                sign_s = "+" if c_pnl15 >= 0 else ""
                cur_cyc["label"] = f"{cid} ({d0_s}-{d1_s}) {c_dir} {sign_s}{c_pnl15:,}"
            elif monthly_skip:
                cur_cyc["label"] = f"{cid} ({d0_s}-{d1_s}) 月結空手"
            else:
                cur_cyc["label"] = f"{cid} ({d0_s}-{d1_s}) 空手"

    live["meta"]["version"] = "Live_v1.1"
    live["meta"]["generated_at"] = dt.datetime.now(TZ_TAIPEI).strftime("%Y-%m-%d %H:%M:%S")
    live["meta"]["latest_date"] = live["WED"]["days"][-1]["d"]

    with open(LIVE_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(live, f, ensure_ascii=False, separators=(",", ":"))

    print(f"=== Step 3 完成！live_data.json 已更新至 {live['meta']['latest_date']} ===", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(run_step3())
