import base64
import json
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import requests

from .state import SyncError, file_md5, key, read_json, write_json

ACCOUNT = "https://openapi.insta360.com"
MEDIA = "https://service-hz.insta360.com/cloud/service/media"


@dataclass(frozen=True)
class Asset:
    id: str
    name: str
    revision: str


@dataclass(frozen=True)
class Part:
    name: str
    size: int
    url: str
    md5: str | None = None


def token_info(token: str) -> tuple[str, int]:
    try:
        header, payload, signature = token.split(".")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        account = claims["openId"]
        expiry = claims["exp"]
        if not header or not signature or not isinstance(account, (str, int)) or type(expiry) is not int:
            raise ValueError
        return key("insta360-cn", str(account)), expiry
    except (ValueError, KeyError, TypeError, AttributeError):
        raise SyncError("需要 Insta360 会话 JWT，且包含 openId 和 exp。") from None


def api_value(container: dict, *names):
    return next((container[name] for name in names if container.get(name) is not None), None)


def cdn_url(url: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not (parsed.hostname or "").endswith(".insta360.com")
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise SyncError("Insta360 返回了未知的下载地址。")
    return url


class Insta360:
    def __init__(self, session_file: Path, http: requests.Session | None = None):
        stored = read_json(session_file)
        if not isinstance(stored, dict) or not isinstance(stored.get("user_token"), str):
            raise SyncError("请先运行 insta360-drive insta-login 导入中国区会话。")
        self.session_file = session_file
        self.token = stored["user_token"]
        self.source_key, self.expires_at = token_info(self.token)
        self.equipment_code = stored.get("equipment_code") or new_equipment_code()
        self.http = http if http is not None else requests.Session()

    def get(self, endpoint: str, **params):
        headers = {
            "User-Agent": "insta360/studio",
            "app_version": "6.0.2",
            "app_traffic": "release",
            "x-insta360-platform": "pc/windows",
            "X-Equipment-Code": self.equipment_code,
            "X-MainLand": "1",
            "X-Language": "en",
            "Referer": "https://cloud.insta360.com/",
            "X-Insta360-Trace-Id": "pc" + secrets.token_hex(16),
            "Authentication": self.token,
            "X-User-Token": self.token,
        }
        label = urlsplit(endpoint).path.rsplit("/", 1)[-1]
        try:
            response = self.http.get(endpoint, params=params, headers=headers, timeout=(15, 45), allow_redirects=False)
        except requests.RequestException:
            raise SyncError(f"Insta360 {label} 请求失败。") from None
        if response.status_code != 200:
            raise SyncError(f"Insta360 {label} 返回 HTTP {response.status_code}。")
        try:
            envelope = response.json()
            code = envelope.get("code", envelope.get("errCode", 0))
            if code != 0:
                detail = f"，业务码 {code}" if type(code) is int else ""
                raise SyncError(f"Insta360 {label} 拒绝了请求{detail}。")
            return envelope["data"]
        except (ValueError, KeyError, AttributeError):
            raise SyncError(f"Insta360 {label} 响应格式不符合预期。") from None

    def check_session(self, refresh: bool) -> None:
        now = time.time()
        if self.expires_at <= now:
            raise SyncError("Insta360 会话已过期，请重新导入。")
        if not refresh or self.expires_at - now > 3 * 86400:
            return
        try:
            data = self.get(f"{ACCOUNT}/account/v2/refreshToken")
            token = data["token"]
            source_key, expires_at = token_info(token)
        except (KeyError, TypeError, SyncError):
            return  # An unexpired token can still be used if the refresh service is unavailable.
        if source_key != self.source_key or expires_at <= self.expires_at:
            return
        write_json(self.session_file, {"user_token": token, "equipment_code": self.equipment_code})
        self.token, self.expires_at = token, expires_at

    def assets(self):
        page, page_size = 1, 50
        seen = set()
        while True:
            data = self.get(f"{MEDIA}/view/list", pageNumber=page, pageSize=page_size)
            rows = api_value(data, "list", "mediaVos", "mediaInfos", "medias", "items") if isinstance(data, dict) else data
            if not isinstance(rows, list):
                raise SyncError("Insta360 素材列表格式不符合预期。")
            if not rows:
                return
            for row in rows:
                media_id = api_value(row, "mediaId", "id", "uuid") if isinstance(row, dict) else None
                if not isinstance(media_id, str) or not media_id or media_id in seen:
                    raise SyncError("Insta360 分页返回了重复或无效的素材 ID。")
                seen.add(media_id)
                name = str(api_value(row, "mediaName", "name", "fileName") or media_id)
                revision = key(row.get("lastUpdateTime"), api_value(row, "size", "mediaSize", "fileSize"), name)
                yield Asset(media_id, name, revision)
            total = api_value(data, "totalCount", "total_count", "total", "count") if isinstance(data, dict) else None
            if (total is not None and str(total).isdigit() and len(seen) >= int(total)) or (total is None and len(rows) < page_size):
                return
            page += 1

    def parts(self, media_id: str) -> list[Part]:
        data = self.get(f"{MEDIA}/download", mediaId=media_id)
        rows = api_value(data, "paths", "files", "fileList", "downloadList") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not rows:
            raise SyncError("Insta360 下载接口未返回文件清单。")
        parts = []
        for row in rows:
            try:
                name = api_value(row, "name", "fileName", "file_name")
                size = int(api_value(row, "size", "fileSize", "mediaSize"))
                url = cdn_url(api_value(row, "url", "downloadUrl", "download_url", "downloadPath"))
                raw_md5 = api_value(row, "md5", "fileMd5")
                checksum = raw_md5.lower() if isinstance(raw_md5, str) and re.fullmatch(r"[a-fA-F0-9]{32}", raw_md5) else None
                if not isinstance(name, str) or not name or size <= 0:
                    raise ValueError
            except (ValueError, TypeError, AttributeError):
                raise SyncError("Insta360 返回的文件名、大小或下载地址无效。") from None
            parts.append(Part(name, size, url, checksum))
        return parts

    def download(self, part: Part, path: Path) -> None:
        offset = path.stat().st_size if path.exists() else 0
        if offset >= part.size:
            if offset == part.size and (part.md5 is None or file_md5(path) == part.md5):
                return
            path.unlink()
            offset = 0
        headers = {"Accept-Encoding": "identity"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        try:
            with self.http.get(cdn_url(part.url), headers=headers, stream=True, timeout=(15, 90), allow_redirects=False) as response:
                if response.status_code == 200:
                    offset = 0
                elif response.status_code == 206:
                    content_range = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                    if not content_range or tuple(map(int, content_range.groups())) != (offset, part.size - 1, part.size):
                        raise SyncError("Insta360 CDN 返回的续传范围不符合预期。")
                else:
                    raise SyncError(f"Insta360 CDN 返回 HTTP {response.status_code}。下次同步会重新获取下载链接。")
                with path.open("ab" if offset else "wb") as output:
                    for chunk in response.iter_content(1024 * 1024):
                        offset += len(chunk)
                        if offset > part.size:
                            raise SyncError("下载内容超过 Insta360 声明的大小。")
                        output.write(chunk)
        except requests.RequestException:
            raise SyncError("Insta360 下载中断，已保留收到的数据。") from None
        if offset != part.size:
            raise SyncError("Insta360 下载未完成，已保留收到的数据。")
        if part.md5 and file_md5(path) != part.md5:
            path.unlink()
            raise SyncError("Insta360 文件的 MD5 校验失败。")


def new_equipment_code() -> str:
    return ":".join(f"{byte:02X}" for byte in b"\x02" + secrets.token_bytes(5))
