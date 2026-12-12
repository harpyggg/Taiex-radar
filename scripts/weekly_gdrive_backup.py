# ==============================================================================
# 專案名稱：雙雷達系統（Taiex-radar + Macro-radar）異地備份引擎
# 檔案名稱：scripts/weekly_gdrive_backup.py
# 目的用途：每週打包 Project 1 與 Project 2 完整數據與程式碼成單一 ZIP，
#           透過既有之 Google Drive Secrets 自動覆蓋備份至您的雲端硬碟。
# ==============================================================================

import json
import os
import sys
import zipfile
from typing import Optional, Tuple

from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

TARGET_ZIP_NAME = "Dual_Radar_Backup_Latest.zip"
MACRO_LOCAL_DIR = os.getenv("MACRO_BACKUP_DIR", "_macro_radar_tmp")
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]

EXCLUDE_DIR_NAMES = {".git", "__pycache__", "_site", ".github_tmp", os.path.basename(MACRO_LOCAL_DIR)}


def add_folder_to_zip(zf: zipfile.ZipFile, src_dir: str, arc_prefix: str) -> int:
    count = 0
    if not os.path.isdir(src_dir):
        print(f"  [WARN] 找不到來源資料夾: {src_dir}")
        return 0
    for root, dirs, files in os.walk(src_dir):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIR_NAMES and not d.startswith(".pytest")]
        for fn in files:
            if fn.endswith(".pyc") or fn == TARGET_ZIP_NAME:
                continue
            full_path = os.path.join(root, fn)
            rel_path = os.path.relpath(full_path, src_dir)
            arc_path = os.path.join(arc_prefix, rel_path)
            zf.write(full_path, arc_path)
            count += 1
    return count


def build_dual_backup_zip(out_zip: str) -> None:
    print(f"=== 開始打包雙系統備份檔: {out_zip} ===", flush=True)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        c1 = add_folder_to_zip(zf, ".", "Taiex-radar")
        c2 = add_folder_to_zip(zf, MACRO_LOCAL_DIR, "Macro-radar")
    size_mb = os.path.getsize(out_zip) / (1024.0 * 1024.0)
    print(f"  ✔ 打包完成！Taiex-radar={c1} 檔 | Macro-radar={c2} 檔 | 總大小={size_mb:.2f} MB", flush=True)


def build_sa_service():
    sa_raw = os.getenv("GDRIVE_SERVICE_ACCOUNT_JSON", "").strip()
    if not sa_raw:
        return None
    info = json.loads(sa_raw)
    creds = service_account.Credentials.from_service_account_info(info, scopes=DRIVE_SCOPES)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def build_oauth_service():
    cid = os.getenv("GDRIVE_OAUTH_CLIENT_ID", "").strip()
    csec = os.getenv("GDRIVE_OAUTH_CLIENT_SECRET", "").strip()
    rtok = os.getenv("GDRIVE_OAUTH_REFRESH_TOKEN", "").strip()
    if not (cid and csec and rtok):
        return None
    creds = Credentials(
        token=None,
        refresh_token=rtok,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=cid,
        client_secret=csec,
        scopes=DRIVE_SCOPES,
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def list_children(service, folder_id: str) -> list:
    resp = service.files().list(
        q=f"'{folder_id}' in parents and trashed = false",
        fields="files(id, name, mimeType)",
        pageSize=200,
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute()
    return resp.get("files", [])


def find_target_in_drive(service, root_folder_id: str) -> Tuple[Optional[str], str]:
    """回傳 (現有檔案ID, 建議建立新檔的目標資料夾ID)"""
    children = list_children(service, root_folder_id)
    target_lower = TARGET_ZIP_NAME.lower()
    sub_folders = []

    for item in children:
        nm = item["name"].lower()
        is_folder = item["mimeType"] == "application/vnd.google-apps.folder"
        if nm == target_lower:
            if not is_folder:
                return item["id"], root_folder_id
            # 若使用者建了同名資料夾，檢查該資料夾內部
            inner = list_children(service, item["id"])
            for sub in inner:
                if sub["name"].lower() == target_lower and sub["mimeType"] != "application/vnd.google-apps.folder":
                    return sub["id"], item["id"]
            return None, item["id"]
        if is_folder:
            sub_folders.append(item)

    # 若第一層沒找到，再往下搜尋第一層子資料夾（例如 TXO_2Layer_WarRoom）
    for sf in sub_folders:
        sub_children = list_children(service, sf["id"])
        for sub in sub_children:
            if sub["name"].lower() == target_lower:
                if sub["mimeType"] != "application/vnd.google-apps.folder":
                    return sub["id"], sf["id"]
                inner2 = list_children(service, sub["id"])
                for f2 in inner2:
                    if f2["name"].lower() == target_lower and f2["mimeType"] != "application/vnd.google-apps.folder":
                        return f2["id"], sub["id"]
                return None, sub["id"]

    return None, root_folder_id


def upload_zip(service, label: str, folder_id: str, zip_path: str) -> bool:
    existing_file_id, dest_folder_id = find_target_in_drive(service, folder_id)
    media = MediaFileUpload(zip_path, mimetype="application/zip", resumable=True)

    if existing_file_id:
        print(f"  [{label}] 偵測到既有檔案 (ID={existing_file_id})，執行覆蓋更新...", flush=True)
        updated = service.files().update(
            fileId=existing_file_id,
            media_body=media,
            supportsAllDrives=True,
        ).execute()
        print(f"  ✔ [{label}] 覆蓋備份成功！檔案名稱={updated.get('name')} | ID={updated.get('id')}", flush=True)
        return True

    print(f"  [{label}] 資料夾 (ID={dest_folder_id}) 內尚無同名檔案，嘗試直接建立新檔...", flush=True)
    created = service.files().create(
        body={"name": TARGET_ZIP_NAME, "parents": [dest_folder_id]},
        media_body=media,
        fields="id, name",
        supportsAllDrives=True,
    ).execute()
    print(f"  ✔ [{label}] 建立並備份成功！檔案名稱={created.get('name')} | ID={created.get('id')}", flush=True)
    return True


def main() -> int:
    folder_id = os.getenv("GDRIVE_TAIFEX_FOLDER_ID", "").strip()
    if not folder_id:
        print("❌ 缺少環境變數 GDRIVE_TAIFEX_FOLDER_ID", file=sys.stderr)
        return 1

    build_dual_backup_zip(TARGET_ZIP_NAME)

    # 優先使用 OAuth（擁有個人空間配額可新建也可覆蓋），失敗或無效時自動切換 Service Account
    for label, builder in [("OAuth", build_oauth_service), ("ServiceAccount", build_sa_service)]:
        svc = None
        try:
            svc = builder()
        except Exception as e:
            print(f"  [WARN] 初始化 {label} 失敗: {e}", flush=True)
            continue
        if svc is None:
            continue
        try:
            if upload_zip(svc, label, folder_id, TARGET_ZIP_NAME):
                return 0
        except Exception as e:
            print(f"  [WARN] {label} 上傳失敗: {e}", flush=True)

    print(
        "❌ 兩種憑證皆無法寫入 Google Drive！若遇到 storageQuotaExceeded，"
        "請確認您在『期交所資料』內上傳的 Dual_Radar_Backup_Latest.zip 是「檔案」而非空「資料夾」。",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
