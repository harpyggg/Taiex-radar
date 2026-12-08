# ==============================================================================
# 專案名稱：TXO 週選擇權兩層實戰戰情室 — Google Drive 輕量雙向同步腳本
# 檔案名稱：scripts/sync_to_gdrive.py
# 目的用途：從 TXO_2Layer_WarRoom 拉取核心 .parquet CleanMaster 總表進行運算，
#           並將更新後的 10 組 .parquet 與 live_data.json 備份寫回雲端硬碟。
# ==============================================================================

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Dict

from google.auth.transport.requests import Request
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

SCOPES = ["https://www.googleapis.com/auth/drive"]
TOKEN_URI = "https://oauth2.googleapis.com/token"


def get_drive_service():
    client_id = os.getenv("GDRIVE_OAUTH_CLIENT_ID", "").strip()
    client_secret = os.getenv("GDRIVE_OAUTH_CLIENT_SECRET", "").strip()
    refresh_token = os.getenv("GDRIVE_OAUTH_REFRESH_TOKEN", "").strip()

    if client_id and client_secret and refresh_token:
        creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri=TOKEN_URI,
            client_id=client_id,
            client_secret=client_secret,
            scopes=SCOPES,
        )
        creds.refresh(Request())
        return build("drive", "v3", credentials=creds, cache_discovery=False)

    raw_json = os.getenv("GDRIVE_SERVICE_ACCOUNT_JSON", "").strip()
    if raw_json:
        info = json.loads(raw_json)
        creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
        return build("drive", "v3", credentials=creds, cache_discovery=False)

    raise RuntimeError("缺少 Google Drive 憑證環境變數！")


def list_files_in_folder(service, folder_id: str) -> Dict[str, str]:
    q = f"'{folder_id}' in parents and mimeType != 'application/vnd.google-apps.folder' and trashed = false"
    res = service.files().list(q=q, fields="files(id, name)", pageSize=300).execute()
    return {f["name"]: f["id"] for f in res.get("files", [])}


def upsert_file(service, local_path: Path, folder_id: str, existing_map: Dict[str, str]):
    name = local_path.name
    media = MediaFileUpload(str(local_path), resumable=True)
    if name in existing_map:
        service.files().update(fileId=existing_map[name], media_body=media).execute()
        print(f"  [UPDATE] {name}", flush=True)
    else:
        meta = {"name": name, "parents": [folder_id]}
        created = service.files().create(body=meta, media_body=media, fields="id").execute()
        existing_map[name] = created["id"]
        print(f"  [CREATE] {name}", flush=True)


def download_file(service, file_id: str, local_path: Path):
    local_path.parent.mkdir(parents=True, exist_ok=True)
    request = service.files().get_media(fileId=file_id)
    with open(local_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


def is_core_master_parquet(filename: str) -> bool:
    return filename.endswith("_CleanMaster.parquet")


def sync_pull(local_root: Path, gdrive_root_id: str):
    service = get_drive_service()
    local_root.mkdir(parents=True, exist_ok=True)
    root_files = list_files_in_folder(service, gdrive_root_id)
    for name, file_id in sorted(root_files.items()):
        if is_core_master_parquet(name):
            download_file(service, file_id, local_root / name)
            print(f"  [PULL] {name}", flush=True)
    # 若倉庫根目錄尚無 live_data.json，可從雲端補拉一份
    if "live_data.json" in root_files and not Path("live_data.json").exists():
        download_file(service, root_files["live_data.json"], Path("live_data.json"))
        print("  [PULL] live_data.json -> repo root", flush=True)


def sync_push(local_root: Path, gdrive_root_id: str):
    service = get_drive_service()
    existing_root = list_files_in_folder(service, gdrive_root_id)

    for fp in sorted(local_root.glob("*_CleanMaster.parquet")):
        upsert_file(service, fp, gdrive_root_id, existing_root)

    repo_live = Path("live_data.json")
    if repo_live.exists():
        shutil.copy2(repo_live, local_root / "live_data.json")
        upsert_file(service, repo_live, gdrive_root_id, existing_root)


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "push"
    local_root = Path(os.getenv("TAIFEX_BASE_DIR", "data/TAIFEX"))
    gdrive_root_id = os.getenv("GDRIVE_TAIFEX_FOLDER_ID", "").strip()
    if not gdrive_root_id:
        raise RuntimeError("缺少環境變數 GDRIVE_TAIFEX_FOLDER_ID")

    if mode == "pull":
        print(f"⬇️ 從 TXO_2Layer_WarRoom 拉取核心 CleanMaster (.parquet) 至 {local_root} ...", flush=True)
        sync_pull(local_root, gdrive_root_id)
    elif mode == "push":
        print(f"⬆️ 將更新後之 CleanMaster 與 live_data.json 備份回 TXO_2Layer_WarRoom ...", flush=True)
        sync_push(local_root, gdrive_root_id)
    else:
        raise ValueError(f"不支援的同步模式: {mode}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
