# ==============================================================================
# 專案名稱：TXO 週選擇權兩層實戰戰情室 — Step 2 升級版（10組 CleanMaster 分年更新）
# 檔案名稱：scripts/step2_clean_master.py
# 目的用途：將 Step 1 抓取的期交所原始 CSV 清理並增量接續至 10 組 .parquet
#           CleanMaster；支援 2026->2027 跨年自動切檔且完全保留歷史欄位型態。
# ==============================================================================

import glob
import os
import re
import sys
import numpy as np
import pandas as pd

# ==============================================================================
# 0. 路徑設定
# ==============================================================================
MASTER_DIR = os.getenv("TAIFEX_MASTER_DIR", os.path.join("data", "TAIFEX"))
RAW_DIR = os.getenv("TAIFEX_RAW_DIR", os.path.join(MASTER_DIR, "Raw_TAIFEX"))
DRY_RUN = os.getenv("DRY_RUN", "false").strip().lower() in ("1", "true", "yes")


# ==============================================================================
# 1. 日期與數值清理工具
# ==============================================================================
def parse_date_to_iso(val) -> str:
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "<na>", "nat"):
        return ""
    m = re.match(r"^(\d{3,4})[-/](\d{1,2})[-/](\d{1,2})$", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 1900:
            y += 1911
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m8 = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m8:
        y, mo, d = int(m8.group(1)), int(m8.group(2)), int(m8.group(3))
        if y < 1900:
            y += 1911
        return f"{y:04d}-{mo:02d}-{d:02d}"
    dt = pd.to_datetime(s, format="mixed", errors="coerce")
    return dt.strftime("%Y-%m-%d") if pd.notna(dt) else ""


def detect_date_style(series: pd.Series) -> str:
    sample = series.dropna().astype(str).str.strip()
    sample = sample[sample != ""]
    if sample.empty:
        return "YYYY-MM-DD"
    v = sample.iloc[-1]
    if re.match(r"^\d{8}$", v):
        return "YYYYMMDD"
    if "/" in v:
        return "YYYY/MM/DD"
    return "YYYY-MM-DD"


def format_iso_to_style(iso_series: pd.Series, style: str) -> pd.Series:
    if style == "YYYYMMDD":
        return iso_series.str.replace("-", "", regex=False)
    if style == "YYYY/MM/DD":
        return iso_series.str.replace("-", "/", regex=False)
    return iso_series


def clean_num(series: pd.Series) -> pd.Series:
    s = (
        series.astype(str)
        .str.replace(",", "", regex=False)
        .str.replace("%", "", regex=False)
        .str.strip()
    )
    s = s.where(~s.isin(["-", "--", "", "nan", "None", "<NA>"]), other=np.nan)
    return pd.to_numeric(s, errors="coerce")


def read_raw_folders(folders) -> pd.DataFrame:
    if isinstance(folders, str):
        folders = [folders]
    dfs = []
    for folder in folders:
        if not folder or not os.path.isdir(folder):
            continue
        for fp in sorted(glob.glob(os.path.join(folder, "*.csv"))):
            for enc in ("cp950", "big5", "utf-8-sig", "utf-8"):
                try:
                    d = pd.read_csv(fp, encoding=enc, index_col=False, low_memory=False)
                    d.columns = [str(c).strip() for c in d.columns]
                    drop_cols = [c for c in d.columns if c.startswith("Unnamed:") and d[c].isna().all()]
                    if drop_cols:
                        d = d.drop(columns=drop_cols)
                    if not d.empty:
                        dfs.append(d)
                    break
                except Exception:
                    continue
    return pd.concat(dfs, ignore_index=True) if dfs else pd.DataFrame()


ALIAS_MAP = {
    "商品代號": ["契約", "商品代號", "商品名稱"],
    "契約": ["契約", "商品代號", "商品名稱"],
    "商品名稱": ["商品名稱", "契約", "商品代號"],
    "是否因訊息面暫停交易": ["是否因訊息面暫停交易", "是否因凱恩訊息"],
    "是否因凱恩訊息": ["是否因凱恩訊息", "是否因訊息面暫停交易"],
    "漲跌幅%": ["漲跌%", "漲跌幅%"],
    "漲跌%": ["漲跌%", "漲跌幅%"],
    "交易日期": ["交易日期", "日期"],
    "日期": ["日期", "交易日期"],
}


def map_and_cast_new_rows(new_df: pd.DataFrame, schema_df: pd.DataFrame, date_col: str, date_style: str) -> pd.DataFrame:
    out = pd.DataFrame(index=new_df.index)
    for col in schema_df.columns:
        target_dtype = schema_df[col].dtype
        src_col = col if col in new_df.columns else None
        if src_col is None and col in ALIAS_MAP:
            for cand in ALIAS_MAP[col]:
                if cand in new_df.columns:
                    src_col = cand
                    break

        if src_col is None:
            out[col] = np.nan
        elif col == date_col:
            out[col] = format_iso_to_style(new_df["_iso_date"], date_style)
        else:
            out[col] = new_df[src_col].values

        if pd.api.types.is_integer_dtype(target_dtype) or str(target_dtype) == "Int64":
            num = clean_num(out[col])
            out[col] = num.round().astype("Int64" if (str(target_dtype) == "Int64" or num.isna().any()) else "int64")
        elif pd.api.types.is_float_dtype(target_dtype):
            out[col] = clean_num(out[col]).astype("float64")
        else:
            s = out[col].where(out[col].notna(), "")
            out[col] = s.astype(str).str.strip().replace({"nan": "", "None": "", "<NA>": ""})
    return out[schema_df.columns]


def normalize_old_for_parquet(old_df: pd.DataFrame) -> pd.DataFrame:
    out = old_df.copy()
    for col in out.columns:
        if out[col].dtype == object:
            s = out[col].where(out[col].notna(), "")
            out[col] = s.astype(str).str.strip()
    return out


def resolve_stem_for_year(stem_pattern: str, year_str: str) -> str:
    yy = year_str[2:]
    cand = stem_pattern.format(YYYY=year_str, YY=yy)
    # 向下相容 2026 年既有夜盤檔名（無 26 字樣）
    if year_str == "2026" and "{YY}" in stem_pattern and "AfterHours" in stem_pattern:
        pq_yy = os.path.join(MASTER_DIR, f"{cand}.parquet")
        pq_plain = os.path.join(MASTER_DIR, "TXO_Daily_AfterHours_CleanMaster.parquet")
        if not os.path.exists(pq_yy) and os.path.exists(pq_plain):
            return "TXO_Daily_AfterHours_CleanMaster"
    return cand


def load_year_or_template(stem: str, fallback_2026_stem: str) -> tuple[pd.DataFrame, bool]:
    pq = os.path.join(MASTER_DIR, f"{stem}.parquet")
    if os.path.exists(pq):
        df = pd.read_parquet(pq)
        df.columns = [str(c).strip() for c in df.columns]
        return df, True
    tpl_pq = os.path.join(MASTER_DIR, f"{fallback_2026_stem}.parquet")
    if os.path.exists(tpl_pq):
        tpl = pd.read_parquet(tpl_pq)
        tpl.columns = [str(c).strip() for c in tpl.columns]
        return tpl, False
    raise FileNotFoundError(f"找不到主檔與範本：{pq} / {tpl_pq}")


def append_master_by_year(
    stem_pattern: str,
    raw_sub_df: pd.DataFrame,
    raw_date_col: str,
    raw_dedup_keys: list,
    master_date_col: str,
) -> None:
    if raw_sub_df.empty:
        return

    work = raw_sub_df.copy()
    work["_iso_date"] = work[raw_date_col].map(parse_date_to_iso)
    work = work[work["_iso_date"] != ""].copy()
    if work.empty:
        return

    for k in raw_dedup_keys:
        if k in work.columns:
            work[k] = work[k].astype(str).str.strip()
    valid_keys = [k for k in raw_dedup_keys if k in work.columns and k != raw_date_col]
    work = work.drop_duplicates(subset=["_iso_date"] + valid_keys, keep="last")
    work["_year"] = work["_iso_date"].str.slice(0, 4)

    for year_str, grp in work.groupby("_year"):
        stem = resolve_stem_for_year(stem_pattern, year_str)
        fallback_2026 = resolve_stem_for_year(stem_pattern, "2026")
        base_df, exists_flag = load_year_or_template(stem, fallback_2026)
        date_style = detect_date_style(base_df[master_date_col])

        if exists_flag:
            old_df = base_df
            old_iso = old_df[master_date_col].map(parse_date_to_iso)
            old_valid_dates = sorted([d for d in old_iso.unique() if d])
            old_max_date = old_valid_dates[-1] if old_valid_dates else ""
        else:
            print(f"  [跨年建檔] 建立 {year_str} 年度新主檔：{stem}.parquet", flush=True)
            old_df = base_df.iloc[0:0].copy()
            old_max_date = ""

        new_to_append = grp[grp["_iso_date"] > old_max_date].sort_values("_iso_date", kind="mergesort").copy()
        new_dates = sorted(new_to_append["_iso_date"].unique())
        print(f"【{stem}】既有最新={old_max_date or '新檔'} | 待補={len(new_dates)} 日 {new_dates}", flush=True)

        if new_to_append.empty:
            continue

        mapped_new = map_and_cast_new_rows(new_to_append, base_df, master_date_col, date_style)
        old_ready = normalize_old_for_parquet(old_df)
        merged = mapped_new if old_ready.empty else pd.concat([old_ready, mapped_new], ignore_index=True)

        for col in base_df.columns:
            dt = base_df[col].dtype
            if str(dt) == "Int64":
                merged[col] = clean_num(merged[col]).round().astype("Int64")
            elif pd.api.types.is_integer_dtype(dt):
                num = clean_num(merged[col])
                merged[col] = num.round().astype("Int64" if num.isna().any() else "int64")
            elif pd.api.types.is_float_dtype(dt):
                merged[col] = clean_num(merged[col]).astype("float64")

        if not DRY_RUN:
            pq_out = os.path.join(MASTER_DIR, f"{stem}.parquet")
            merged.to_parquet(pq_out, index=False, engine="pyarrow")
            print(f"  [寫入完成] {pq_out} -> {len(merged):,} 列", flush=True)


# ==============================================================================
# 2. 執行 10 組 CleanMaster 接續更新
# ==============================================================================
def run_step2() -> int:
    os.makedirs(MASTER_DIR, exist_ok=True)
    print(f"=== Step 2：10 組 CleanMaster 增量合併 (DRY_RUN={DRY_RUN}) ===", flush=True)

    # 1~3. TX / MTX / TMF 日行情
    for sym in ("TX", "MTX", "TMF"):
        raw_fut = read_raw_folders(os.path.join(RAW_DIR, f"futData_{sym}"))
        if not raw_fut.empty and "契約" in raw_fut.columns:
            raw_fut["契約"] = raw_fut["契約"].astype(str).str.strip()
            append_master_by_year(
                stem_pattern=f"{sym}每日交易行情{{YYYY}}_CleanMaster",
                raw_sub_df=raw_fut[raw_fut["契約"] == sym].copy(),
                raw_date_col="交易日期",
                raw_dedup_keys=["交易日期", "契約", "到期月份(週別)", "交易時段"],
                master_date_col="交易日期",
            )

    # 4~6. TX / MTX / TMF 三大法人
    raw_inst = read_raw_folders(os.path.join(RAW_DIR, "futContractsDate"))
    if not raw_inst.empty:
        comm_col = "商品名稱" if "商品名稱" in raw_inst.columns else ("契約" if "契約" in raw_inst.columns else None)
        if comm_col:
            raw_inst[comm_col] = raw_inst[comm_col].astype(str).str.strip()
            for sym, cnames in [("TX", {"臺股期貨", "TX"}), ("MTX", {"小型臺指期貨", "MTX"}), ("TMF", {"微型臺指期貨", "TMF"})]:
                append_master_by_year(
                    stem_pattern=f"{sym}三大法人交易{{YYYY}}_CleanMaster",
                    raw_sub_df=raw_inst[raw_inst[comm_col].isin(cnames)].copy(),
                    raw_date_col="日期",
                    raw_dedup_keys=["日期", comm_col, "身份別"],
                    master_date_col="日期",
                )

    # 7~8. TXO 選擇權日盤 / 夜盤
    raw_opt = read_raw_folders(os.path.join(RAW_DIR, "optData_TXO"))
    if not raw_opt.empty:
        if "契約" in raw_opt.columns:
            raw_opt["契約"] = raw_opt["契約"].astype(str).str.strip()
            txo_opt = raw_opt[raw_opt["契約"] == "TXO"].copy()
        else:
            txo_opt = raw_opt.copy()
        if "交易時段" in txo_opt.columns:
            txo_opt["交易時段"] = txo_opt["交易時段"].astype(str).str.strip()
            for sess, pat in [("一般", "TXO{YY}_Daily_Regular_CleanMaster"), ("盤後", "TXO{YY}_Daily_AfterHours_CleanMaster")]:
                append_master_by_year(
                    stem_pattern=pat,
                    raw_sub_df=txo_opt[txo_opt["交易時段"] == sess].copy(),
                    raw_date_col="交易日期",
                    raw_dedup_keys=["交易日期", "契約", "到期月份(週別)", "履約價", "買賣權", "交易時段"],
                    master_date_col="交易日期",
                )

    # 9. Put/Call Ratio
    raw_pc = read_raw_folders(os.path.join(RAW_DIR, "pcRatio_TXO"))
    if not raw_pc.empty:
        dcol = "日期" if "日期" in raw_pc.columns else "交易日期"
        append_master_by_year(
            stem_pattern="TXO{YY}_PutCallRatio_CleanMaster",
            raw_sub_df=raw_pc.copy(),
            raw_date_col=dcol,
            raw_dedup_keys=[dcol],
            master_date_col="日期",
        )

    # 10. TXO 三大法人選擇權買賣權分計
    raw_opt_inst = read_raw_folders(os.path.join(RAW_DIR, "optContractsDate"))
    if not raw_opt_inst.empty:
        cname_col = "商品名稱" if "商品名稱" in raw_opt_inst.columns else None
        sub_oi = raw_opt_inst[raw_opt_inst[cname_col].astype(str).str.strip().isin({"臺指選擇權", "TXO"})].copy() if cname_col else raw_opt_inst.copy()
        append_master_by_year(
            stem_pattern="TXO{YY}_Institutions_CleanMaster",
            raw_sub_df=sub_oi,
            raw_date_col="日期",
            raw_dedup_keys=["日期", "商品名稱", "買賣權別", "身份別"],
            master_date_col="日期",
        )

    print("=== Step 2 完成 ===", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(run_step2())
