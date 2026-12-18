import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

from .state import SyncError, read_json, write_json

API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
SCOPE = "https://www.googleapis.com/auth/drive.file"
FOLDER_MIME = "application/vnd.google-apps.folder"
FILE_FIELDS = "id,name,size,md5Checksum,appProperties,parents,trashed"
CHUNK = 8 * 1024 * 1024


class TransportError(SyncError):
    pass


def response_json(response, label: str, accepted=(200,)) -> dict:
    if response.status_code not in accepted:
        raise SyncError(f"Google Drive {label} 返回 HTTP {response.status_code}。")
    try:
        data = response.json()
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    raise SyncError(f"Google Drive {label} 响应格式不符合预期。")


def checked_session(uri: str | None) -> str:
    if not isinstance(uri, str):
        raise SyncError("Google Drive 未提供续传会话地址。")
    parsed = urlsplit(uri)
    if (
        parsed.scheme != "https" or parsed.netloc != "www.googleapis.com"
        or parsed.path != "/upload/drive/v3/files" or parsed.fragment
    ):
        raise SyncError("Google Drive 返回了未知的续传地址。")
    return uri


def retryable(response) -> bool:
    if response.status_code in (429, 500, 502, 503, 504):
        return True
    if response.status_code == 403:
        try:
            return any(
                error.get("reason") in {"rateLimitExceeded", "userRateLimitExceeded"}
                for error in response.json().get("error", {}).get("errors", [])
            )
        except (ValueError, AttributeError, TypeError):
            return False
    return False


def wait_to_retry(attempt: int, response=None) -> None:
    value = response.headers.get("Retry-After", "") if response is not None else ""
    time.sleep(min(60, int(value)) if value.isdecimal() else min(16, 2**attempt))


class Drive:
    def __init__(self, http: requests.Session):
        self.http = http

    def request(self, method: str, url: str, label: str, **options):
        try:
            return self.http.request(method, url, timeout=(15, 90), allow_redirects=False, **options)
        except requests.RequestException:
            raise TransportError(f"Google Drive {label} 请求中断。") from None

    def create_folder(self, name: str) -> str:
        data = response_json(self.request(
            "POST", f"{API}/files", "创建文件夹", params={"fields": "id"},
            json={"name": name, "mimeType": FOLDER_MIME},
        ), "创建文件夹", (200, 201))
        return data["id"]

    def check_folder(self, folder: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", folder):
            raise SyncError("Google Drive 文件夹 ID 格式无效。")
        response = self.request("GET", f"{API}/files/{folder}", "读取目标文件夹", params={
            "fields": "mimeType,trashed,capabilities(canAddChildren)", "supportsAllDrives": "true",
        })
        if response.status_code == 404:
            raise SyncError("OAuth 应用无法访问该文件夹，请用 drive-folder 创建目标文件夹。")
        data = response_json(response, "读取目标文件夹")
        if data.get("mimeType") != FOLDER_MIME or data.get("trashed") or not data.get("capabilities", {}).get("canAddChildren"):
            raise SyncError("目标必须是当前 Google 账号可写入的文件夹。")

    def index(self, folder: str, source: str) -> dict[str, dict]:
        query = f"'{folder}' in parents and trashed = false and appProperties has {{key='insta360Source' and value='{source}'}}"
        params = {"q": query, "pageSize": 100, "fields": f"nextPageToken,files({FILE_FIELDS})",
                  "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
        files = {}
        while True:
            data = response_json(self.request("GET", f"{API}/files", "列出目标素材", params=params), "列出目标素材")
            for item in data.get("files", []):
                part = item.get("appProperties", {}).get("insta360Part")
                if part:
                    files[part] = item
            token = data.get("nextPageToken")
            if not token:
                return files
            params["pageToken"] = token

    def get_file(self, file_id: str) -> dict | None:
        response = self.request("GET", f"{API}/files/{file_id}", "读取文件状态", params={
            "fields": FILE_FIELDS, "supportsAllDrives": "true",
        })
        return None if response.status_code == 404 else response_json(response, "读取文件状态")

    def allocate_id(self) -> str:
        data = response_json(self.request("GET", f"{API}/files/generateIds", "保留文件 ID", params={
            "count": 1, "space": "drive", "type": "files",
        }), "保留文件 ID")
        ids = data.get("ids", [])
        if len(ids) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]+", ids[0]):
            raise SyncError("Google Drive 未返回有效的文件 ID。")
        return ids[0]

    def start(self, metadata: dict, content_type: str, size: int) -> str | None:
        response = self.request("POST", UPLOAD, "创建续传会话", params={
            "uploadType": "resumable", "fields": FILE_FIELDS, "supportsAllDrives": "true",
        }, headers={"X-Upload-Content-Type": content_type, "X-Upload-Content-Length": str(size)}, json=metadata)
        if response.status_code == 409:
            return None
        if response.status_code not in (200, 201):
            raise SyncError(f"Google Drive 创建续传会话返回 HTTP {response.status_code}。")
        return checked_session(response.headers.get("Location"))

    def status(self, uri: str, size: int):
        for attempt in range(5):
            response = None
            try:
                response = self.request("PUT", uri, "查询续传进度", headers={
                    "Content-Length": "0", "Content-Range": f"bytes */{size}",
                }, data=b"")
            except TransportError:
                pass
            if response is not None and not retryable(response):
                return response
            if attempt < 4:
                wait_to_retry(attempt, response)
        raise SyncError("Google Drive 续传进度暂不可用。")

    @staticmethod
    def offset(response, size: int) -> int:
        received = response.headers.get("Range")
        match = re.fullmatch(r"bytes=0-(\d+)", received or "")
        if received and not match:
            raise SyncError("Google Drive 返回了无效的续传范围。")
        offset = int(match[1]) + 1 if match else 0
        if offset > size:
            raise SyncError("Google Drive 记录的续传偏移超过本地文件大小。")
        return offset

    def transfer(self, path: Path, uri: str, size: int, content_type: str, offset: int):
        no_progress = 0
        with path.open("rb") as source:
            while True:
                response = None
                if offset < size:
                    source.seek(offset)
                    chunk = source.read(min(CHUNK, size - offset))
                    if not chunk:
                        raise SyncError("上传期间暂存文件大小发生变化。")
                    try:
                        response = self.request("PUT", uri, "上传文件分块", headers={
                            "Content-Type": content_type, "Content-Length": str(len(chunk)),
                            "Content-Range": f"bytes {offset}-{offset + len(chunk) - 1}/{size}",
                        }, data=chunk)
                    except TransportError:
                        pass
                if response is None or retryable(response):
                    wait_to_retry(no_progress, response)
                    response = self.status(uri, size)
                if response.status_code != 308:
                    return response
                current = self.offset(response, size)
                no_progress = 0 if current > offset else no_progress + 1
                if no_progress >= 5:
                    raise SyncError("Google Drive 上传多次未推进，已保留续传状态。")
                offset = current

    @staticmethod
    def verify(file: dict | None, metadata: dict, size: int, checksum: str) -> dict:
        if (
            not file or file.get("id") != metadata["id"] or file.get("trashed")
            or str(file.get("size")) != str(size) or file.get("md5Checksum") != checksum
            or file.get("appProperties") != metadata["appProperties"]
            or metadata["parents"][0] not in file.get("parents", [])
        ):
            raise SyncError("Google Drive 文件的归属、大小或 MD5 校验失败。")
        return file

    def upload(self, path: Path, state_file: Path, metadata: dict, content_type: str, checksum: str) -> dict:
        size = path.stat().st_size
        record = read_json(state_file)
        if record is None:
            record = {"id": self.allocate_id(), "size": size, "md5": checksum}
            write_json(state_file, record)
        if record.get("size") != size or record.get("md5") != checksum:
            raise SyncError("暂存文件与保存的 Google Drive 续传记录不一致。")
        metadata = dict(metadata, id=record["id"])
        for _ in range(3):
            existing = self.get_file(record["id"])
            if existing:
                return self.verify(existing, metadata, size, checksum)
            uri = record.get("uri")
            offset = 0
            if uri:
                uri = checked_session(uri)
                response = self.status(uri, size)
                if response.status_code in (200, 201):
                    return self.verify(self.get_file(record["id"]), metadata, size, checksum)
                if response.status_code in (404, 410):
                    record.pop("uri")
                    write_json(state_file, record)
                    continue
                if response.status_code != 308:
                    raise SyncError(f"Google Drive 查询续传进度返回 HTTP {response.status_code}。")
                offset = self.offset(response, size)
            else:
                uri = self.start(metadata, content_type, size)
                if uri is None:
                    return self.verify(self.get_file(record["id"]), metadata, size, checksum)
                record["uri"] = uri
                write_json(state_file, record)
            response = self.transfer(path, uri, size, content_type, offset)
            if response.status_code in (200, 201, 409):
                return self.verify(self.get_file(record["id"]), metadata, size, checksum)
            if response.status_code not in (404, 410):
                raise SyncError(f"Google Drive 上传文件返回 HTTP {response.status_code}。")
            record.pop("uri")
            write_json(state_file, record)
        raise SyncError("Google Drive 续传会话反复失效，请重试同步。")
