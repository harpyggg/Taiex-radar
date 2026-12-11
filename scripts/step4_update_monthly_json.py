# ==============================================================================
# 專案名稱：TXO 兩層作戰室 — Step 4（純月選波段 monthly_data.json 運算引擎）
# 檔案名稱：scripts/step4_update_monthly_json.py
# 目的用途：獨立讀取 CleanMaster .parquet，產出 2026+ 全歷史純月選資料
#           (自動換月 DTE>15、千點關卡量>=50、純月結 OI 牆)，零風險不影響週選。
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
MONTHLY_JSON_PATH = os.getenv("MONTHLY_JSON_PATH", "monthly_data.json")
TZ_TAIPEI = dt.timezone(dt.timedelta(hours=8))
WD_ZH = {0: "(一)", 1: "(二)", 2: "(三)", 3: "(四)", 4: "(五)", 5: "(六)", 6: "(日)"}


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


def third_wednesday(year: int, month: int) -> dt.date:
    d = dt.date(year, month, 1)
    offset = (2 - d.weekday()) % 7
    return d + dt.timedelta(days=offset + 14)


def build_monthly_expiry_map(opt_m: pd.DataFrame, latest_all_date: str) -> Dict[str, dt.date]:
    """修正春節/國定假日順延之真實月結算日（例如 202602 順延至 2026-02-23）"""
    max_dates = opt_m.groupby("c_contract")["c_iso"].max().to_dict()
    exp_map: Dict[str, dt.date] = {}
    for code, max_d in max_dates.items():
        y, m = int(code[:4]), int(code[4:6])
        nom = third_wednesday(y, m)
        if max_d < latest_all_date:
            exp_map[code] = dt.date.fromisoformat(max_d)
        else:
            latest_dt = dt.date.fromisoformat(latest_all_date)
            exp_map[code] = max(nom, latest_dt)
    return exp_map


def pick_monthly_cands(df_side: pd.DataFrame, fut_c: float, T_bs: float, atm_iv: float,
                       is_call: bool, next_c: str, target_c: str,
                       oi_lookup: Dict[Tuple[str, int, str], int],
                       prev_oi_map: Dict[Tuple[str, int, str], int],
                       ah_lookup: Dict[Tuple[str, str, int, str], int],
                       d_iso: str) -> List[dict]:
    """套用 2026 四萬點回測規格：優先挑選千點/500點關卡、量>=50口、最貼近黃金價外甜區"""
    cp_zh = "買權" if is_call else "賣權"
    sub = df_side[(df_side["c_cp"] == cp_zh) & (df_side["c_px"] > 0)].copy()
    if sub.empty:
        return []

    sub["otm_pct"] = (sub["c_k"] - fut_c) / fut_c * 100.0
    if is_call:
        sub = sub[(sub["otm_pct"] >= 4.0) & (sub["otm_pct"] <= 22.0)]
        ideal_otm = 11.0
        sweet_lo, sweet_hi = 7.5, 15.5
    else:
        sub = sub[(sub["otm_pct"] <= -5.0) & (sub["otm_pct"] >= -25.0)]
        ideal_otm = -15.5
        sweet_lo, sweet_hi = -19.5, -11.5

    if sub.empty:
        return []

    # 評分排序：優先選 量>=50口 -> 落在黃金甜區 -> 千點關卡(其次500點關卡) -> 貼近理想價外%
    sub["liq50"] = (sub["c_vol"] >= 50).astype(int)
    sub["in_sweet"] = ((sub["otm_pct"] >= sweet_lo) & (sub["otm_pct"] <= sweet_hi)).astype(int)
    sub["r1k"] = (sub["c_k"] % 1000 == 0).astype(int)
    sub["r500"] = (sub["c_k"] % 500 == 0).astype(int)
    sub["dist"] = (sub["otm_pct"] - ideal_otm).abs()

    ranked = sub.sort_values(
        by=["liq50", "in_sweet", "r1k", "r500", "dist", "c_vol"],
        ascending=[False, False, False, False, True, False]
    ).head(4)

    res = []
    for idx, row in enumerate(ranked[["c_k", "c_px", "c_oi", "c_vol", "otm_pct"]].itertuples(index=False), start=1):
        kv = int(row.c_k)
        px_v = round(float(row.c_px), 1)
        coi = int(row.c_oi)
        toi = coi + (0 if next_c == target_c else oi_lookup.get((next_c, kv, cp_zh), 0))
        tchg = (coi - prev_oi_map.get((target_c, kv, cp_zh), 0)) + (
            0 if next_c == target_c else (oi_lookup.get((next_c, kv, cp_zh), 0) - prev_oi_map.get((next_c, kv, cp_zh), 0))
        )
        iv_v = implied_vol_bs76(px_v, fut_c, kv, T_bs, is_call)
        _, dlt = bs76_price_delta(fut_c, kv, T_bs, iv_v or atm_iv, is_call)
        intr = max(0.0, fut_c - kv) if is_call else max(0.0, kv - fut_c)
        tv = round(max(0.0, px_v - intr), 1)
        av = ah_lookup.get((d_iso, target_c, kv, cp_zh), None)
        res.append({
            "rk": idx,
            "k": kv,
            "dp": round(kv - fut_c, 1),
            "otm": round(float(row.otm_pct), 1),
            "px": px_v,
            "toi": int(toi),
            "coi": int(coi),
            "tchg": int(tchg),
            "vol": int(row.c_vol),
            "iv": round(iv_v * 100.0, 1) if iv_v else None,
            "delta": round(dlt, 3),
            "tv": tv,
            "ah_vol": av,
            "r1k": (kv % 1000 == 0),
        })
    return res


def run_step4() -> int:
    print("=== Step 4 純月選資料運算啟動 ===", flush=True)
    tx_p = load_multi_year_parquets(["TX每日交易行情*_CleanMaster.parquet"])
    tmf_i = load_multi_year_parquets(["TMF三大法人交易*_CleanMaster.parquet"])
    opt_reg = load_multi_year_parquets(["TXO*_Daily_Regular_CleanMaster.parquet"])
    opt_ah = load_multi_year_parquets(["TXO*Daily_AfterHours_CleanMaster.parquet"])
    opt_inst = load_multi_year_parquets(["TXO*_Institutions_CleanMaster.parquet"])
    pcr_df = load_multi_year_parquets(["TXO*_PutCallRatio_CleanMaster.parquet"])

    for df, col in [
        (tx_p, "交易日期"), (tmf_i, "日期"), (opt_reg, "交易日期"),
        (opt_inst, "日期"), (pcr_df, "日期"),
    ]:
        if df.empty:
            raise RuntimeError("缺少核心 CleanMaster .parquet，無法執行 Step 4！")
        df["c_iso"] = df[col].map(to_iso)

    for df in (tx_p, opt_reg):
        for c in ["開盤價", "最高價", "最低價", "收盤價", "結算價", "成交量", "未沖銷契約數", "履約價"]:
            if c in df.columns:
                df[c] = clean_num(df[c])

    # 只保留純月合約 (6 碼數字)
    opt_reg["c_contract"] = opt_reg["到期月份(週別)"].astype(str).str.strip()
    opt_m = opt_reg[opt_reg["c_contract"].str.fullmatch(r"\d{6}")].copy()
    opt_m["c_cp"] = opt_m["買賣權"].astype(str).str.strip()
    opt_m["c_k"] = opt_m["履約價"].round().astype("Int64")
    opt_m["c_oi"] = opt_m["未沖銷契約數"].fillna(0).astype(int)
    opt_m["c_vol"] = opt_m["成交量"].fillna(0).astype(int)
    opt_m["c_px"] = np.where(
        opt_m["收盤價"].notna() & (opt_m["收盤價"] > 0), opt_m["收盤價"], opt_m["結算價"]
    )

    ah_lookup: Dict[Tuple[str, str, int, str], int] = {}
    if not opt_ah.empty:
        opt_ah["c_iso"] = opt_ah["交易日期"].map(to_iso)
        opt_ah["c_contract"] = opt_ah["到期月份(週別)"].astype(str).str.strip()
        opt_ah_m = opt_ah[opt_ah["c_contract"].str.fullmatch(r"\d{6}")].copy()
        opt_ah_m["c_k"] = clean_num(opt_ah_m["履約價"]).round().astype("Int64")
        opt_ah_m["c_vol"] = clean_num(opt_ah_m["成交量"]).fillna(0).astype(int)
        opt_ah_m["c_cp"] = opt_ah_m["買賣權"].astype(str).str.strip()
        for r in opt_ah_m[["c_iso", "c_contract", "c_k", "c_cp", "c_vol"]].itertuples(index=False):
            if pd.notna(r.c_k):
                ah_lookup[(r.c_iso, r.c_contract, int(r.c_k), r.c_cp)] = int(r.c_vol)

    valid_dates = sorted(
        d for d in (set(tx_p["c_iso"]) & set(tmf_i["c_iso"]) & set(opt_m["c_iso"]) & set(opt_inst["c_iso"])) if d
    )
    if not valid_dates:
        raise RuntimeError("查無共同交易日！")

    latest_all_date = valid_dates[-1]
    exp_map = build_monthly_expiry_map(opt_m, latest_all_date)

    # 預先依日期分群加速
    opt_m_by_date = {d: g for d, g in opt_m.groupby("c_iso")}
    tx_by_date = {d: g for d, g in tx_p.groupby("c_iso")}
    tmf_by_date = {d: g for d, g in tmf_i.groupby("c_iso")}
    inst_by_date = {d: g for d, g in opt_inst.groupby("c_iso")}
    pcr_by_date = {d: g for d, g in pcr_df.groupby("c_iso")}

    kline_list, days_list, cycles_list = [], [], []
    cands_dict, oi_dict = {}, {}
    prev_oi_map: Dict[Tuple[str, int, str], int] = {}
    tmf_history: List[int] = []

    for d_iso in valid_dates:
        dt_obj = dt.date.fromisoformat(d_iso)
        wd_str = WD_ZH[dt_obj.weekday()]

        sub_tx = tx_by_date[d_iso]
        sub_tx = sub_tx[sub_tx["結算價"].notna() & (~sub_tx["到期月份(週別)"].astype(str).str.contains("/", na=False))]
        if sub_tx.empty:
            continue
        tx_main = sub_tx.sort_values("成交量", ascending=False).iloc[0]
        fut_o, fut_h, fut_l, fut_c = float(tx_main["開盤價"]), float(tx_main["最高價"]), float(tx_main["最低價"]), float(tx_main["收盤價"])
        prev_c = float(kline_list[-1]["c"]) if kline_list else fut_c
        chg_pts = round(fut_c - prev_c, 1)
        chg_pct = round((chg_pts / prev_c * 100.0) if prev_c else 0.0, 2)

        tmf_inst_sum = int(round(clean_num(tmf_by_date[d_iso]["多空未平倉口數淨額"]).fillna(0).sum()))
        tmf_net = -tmf_inst_sum
        tmf_2d = (tmf_net - tmf_history[-2]) if len(tmf_history) >= 2 else 0
        tmf_history.append(tmf_net)

        sub_oi_inst = inst_by_date[d_iso].copy()
        sub_oi_inst["身份別"] = sub_oi_inst["身份別"].astype(str).str.strip()
        sub_oi_inst["買賣權別"] = sub_oi_inst["買賣權別"].astype(str).str.strip()
        f_rows = sub_oi_inst[sub_oi_inst["身份別"].str.contains("外資", na=False)]
        f_call = f_rows[f_rows["買賣權別"] == "CALL"]
        f_put = f_rows[f_rows["買賣權別"] == "PUT"]
        fbuy = round((float(clean_num(f_call["買方交易契約金額(千元)"]).fillna(0).sum()) +
                      float(clean_num(f_put["買方交易契約金額(千元)"]).fillna(0).sum())) / 100000.0, 2)
        fcoib = round(float(clean_num(f_call["買方未平倉契約金額(千元)"]).fillna(0).sum()) / 100000.0, 2)
        fpoib = round(float(clean_num(f_put["買方未平倉契約金額(千元)"]).fillna(0).sum()) / 100000.0, 2)
        foi = int(round(float(clean_num(f_call["未平倉契約金額買賣淨額(千元)"]).fillna(0).sum()) -
                        float(clean_num(f_put["未平倉契約金額買賣淨額(千元)"]).fillna(0).sum())))

        sub_pcr = pcr_by_date.get(d_iso, pd.DataFrame())
        pcr_oi = round(float(clean_num(sub_pcr["買賣權未平倉量比率%"]).iloc[-1]), 1) if not sub_pcr.empty else 0.0

        sub_opt = opt_m_by_date[d_iso]
        avail_m = sorted([(exp_map[c], c) for c in sub_opt["c_contract"].unique() if c in exp_map and exp_map[c] >= dt_obj])
        if not avail_m:
            continue

        near_exp, near_c = avail_m[0]
        next_exp, next_c = avail_m[1] if len(avail_m) > 1 else (near_exp, near_c)
        near_dte = max(0, (near_exp - dt_obj).days)
        next_dte = max(0, (next_exp - dt_obj).days)

        # 自動換月鐵律：近月 DTE <= 15 天，主盯合約切入次月合約（確保 25~45 天跑道）
        if near_dte <= 15 and next_c != near_c:
            target_c, target_exp, target_dte = next_c, next_exp, next_dte
            rolled = True
        else:
            target_c, target_exp, target_dte = near_c, near_exp, near_dte
            rolled = False

        T_bs = max(target_dte, 0.25) / 365.0
        cid = f"{near_c[:4]}_M{near_c[4:6]}"
        exp_tag = ""
        if dt_obj == near_exp:
            exp_tag = "QUARTERLY" if int(near_c[4:6]) in (3, 6, 9, 12) else "MONTHLY"

        if not cycles_list or cycles_list[-1]["cid"] != cid:
            cycles_list.append({"cid": cid, "label": "", "dates": [d_iso]})
        else:
            cycles_list[-1]["dates"].append(d_iso)

        cyc_dates = cycles_list[-1]["dates"]
        cyc_days_existing = [x for x in days_list if x["cid"] == cid]
        cyc_lo = min([x["lo"] for x in cyc_days_existing] + [fut_l])
        cyc_hi = max([x["hi"] for x in cyc_days_existing] + [fut_h])
        wk_pts = int(round(cyc_hi - cyc_lo))
        wk_pct = round((wk_pts / cyc_lo * 100.0) if cyc_lo else 0.0, 2)

        # 計算目標月合約之 ATM IV
        tgt_opt = sub_opt[sub_opt["c_contract"] == target_c]
        strikes_avail = sorted([int(k) for k in tgt_opt["c_k"].dropna().unique()])
        atm_k = min(strikes_avail, key=lambda x: abs(x - fut_c)) if strikes_avail else round(fut_c / 100) * 100
        iv_samples = []
        for cp_zh, is_c in (("買權", True), ("賣權", False)):
            r_df = tgt_opt[(tgt_opt["c_k"] == atm_k) & (tgt_opt["c_cp"] == cp_zh)]
            if not r_df.empty and pd.notna(r_df["c_px"].iloc[0]):
                v = implied_vol_bs76(float(r_df["c_px"].iloc[0]), fut_c, atm_k, T_bs, is_c)
                if v:
                    iv_samples.append(v)
        atm_iv = float(np.mean(iv_samples)) if iv_samples else 0.25
        atm_iv_pct = round(atm_iv * 100.0, 1)
        reg_str = "事件擴張期" if atm_iv >= 0.28 else ("低檔壓縮期" if atm_iv < 0.18 else "常態波動期")

        # 純月結雙層 OI 牆（cc/cp = 近月, nc/np = 次月）
        oi_lookup: Dict[Tuple[str, int, str], int] = {}
        sub_wall = sub_opt[sub_opt["c_contract"].isin({near_c, next_c})]
        for r in sub_wall[["c_contract", "c_k", "c_cp", "c_oi"]].itertuples(index=False):
            if pd.notna(r.c_k):
                oi_lookup[(r.c_contract, int(r.c_k), r.c_cp)] = int(r.c_oi)

        ks_wall = sorted(set(k for (_, k, _) in oi_lookup.keys()))
        cc, nc, dcc, dnc, cp_a, np_a, dcp, dnp = [], [], [], [], [], [], [], []
        for kv in ks_wall:
            v_cc = oi_lookup.get((near_c, kv, "買權"), 0)
            v_nc = 0 if next_c == near_c else oi_lookup.get((next_c, kv, "買權"), 0)
            v_cp = oi_lookup.get((near_c, kv, "賣權"), 0)
            v_np = 0 if next_c == near_c else oi_lookup.get((next_c, kv, "賣權"), 0)
            cc.append(v_cc); nc.append(v_nc)
            cp_a.append(v_cp); np_a.append(v_np)
            dcc.append(v_cc - prev_oi_map.get((near_c, kv, "買權"), 0))
            dnc.append(0 if next_c == near_c else v_nc - prev_oi_map.get((next_c, kv, "買權"), 0))
            dcp.append(v_cp - prev_oi_map.get((near_c, kv, "賣權"), 0))
            dnp.append(0 if next_c == near_c else v_np - prev_oi_map.get((next_c, kv, "賣權"), 0))

        oi_dict[d_iso] = {
            "k": ks_wall, "cc": cc, "nc": nc, "dcc": dcc, "dnc": dnc,
            "cp": cp_a, "np": np_a, "dcp": dcp, "dnp": dnp,
        }

        cands_call = pick_monthly_cands(tgt_opt, fut_c, T_bs, atm_iv, True, next_c, target_c, oi_lookup, prev_oi_map, ah_lookup, d_iso)
        cands_put = pick_monthly_cands(tgt_opt, fut_c, T_bs, atm_iv, False, next_c, target_c, oi_lookup, prev_oi_map, ah_lookup, d_iso)
        cands_dict[d_iso] = {"call": cands_call, "put": cands_put}

        put1_iv = cands_put[0]["iv"] if cands_put else None
        call1_iv = cands_call[0]["iv"] if cands_call else None

        kline_list.append({
            "d": d_iso, "wd": wd_str, "o": fut_o, "h": fut_h, "l": fut_l, "c": fut_c,
            "iv": atm_iv_pct, "chg": chg_pts, "chg_pct": chg_pct, "exp_tag": exp_tag,
        })
        days_list.append({
            "d": d_iso, "wd": wd_str, "cid": cid, "dte": target_dte,
            "near_dte": near_dte, "next_dte": next_dte, "rolled": rolled,
            "fut": int(round(fut_c)), "lo": int(round(cyc_lo)), "hi": int(round(cyc_hi)),
            "wk_pts": wk_pts, "wk_pct": wk_pct,
            "curr": target_c, "next": next_c, "near": near_c,
            "pcr": pcr_oi, "reg": reg_str, "exp_tag": exp_tag,
            "d_tmf": tmf_net, "d_tmf2d": tmf_2d, "d_fbuy": fbuy, "d_fpoib": fpoib,
            "d_fcoib": fcoib, "d_foi": foi, "d_piv": put1_iv, "d_civ": call1_iv,
            "c_edate": d_iso, "c_has_edate": True,
        })

        d0_s, d1_s = cyc_dates[0][5:].replace("-", "/"), cyc_dates[-1][5:].replace("-", "/")
        cycles_list[-1]["label"] = f"{cid} ({d0_s}-{d1_s}) 月波段"

        # 更新前日 OI 對照表
        new_prev = {}
        for r in sub_opt[["c_contract", "c_k", "c_cp", "c_oi"]].itertuples(index=False):
            if pd.notna(r.c_k):
                new_prev[(r.c_contract, int(r.c_k), r.c_cp)] = int(r.c_oi)
        prev_oi_map = new_prev

    # === 內建防 Bug 自我稽核 ===
    assert len(days_list) > 0 and len(days_list) == len(kline_list), "稽核失敗：days 與 kline 筆數不一致"
    assert all(x["d"] in oi_dict and x["d"] in cands_dict for x in days_list), "稽核失敗：缺少 oi 或 cands 鍵值"

    latest_day = days_list[-1]
    latest_cands = cands_dict[latest_day["d"]]
    print(f"  ✔ 自我稽核通過！總交易日={len(days_list)} 天 | 月週期={len(cycles_list)} 個 | 最新日={latest_day['d']}")
    print(f"  ✔ 最新主盯合約={latest_day['curr']} (DTE={latest_day['dte']}天, 自動換月={latest_day['rolled']}) | Call候選={len(latest_cands['call'])}檔 / Put候選={len(latest_cands['put'])}檔")

    out = {
        "meta": {
            "version": "Monthly_v1.0",
            "generated_at": dt.datetime.now(TZ_TAIPEI).strftime("%Y-%m-%d %H:%M:%S"),
            "latest_date": latest_day["d"],
            "total_days": len(days_list),
        },
        "MON": {
            "wt": "MON",
            "kline": kline_list,
            "cycles": cycles_list,
            "days": days_list,
            "cands": cands_dict,
            "oi": oi_dict,
        },
    }

    with open(MONTHLY_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    size_kb = os.path.getsize(MONTHLY_JSON_PATH) / 1024.0
    print(f"=== Step 4 完成！已產出 {MONTHLY_JSON_PATH} ({size_kb:.1f} KB) ===", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(run_step4())
