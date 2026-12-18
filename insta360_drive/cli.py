import argparse
import getpass
import json
import os
import re
import sys
import time
from pathlib import Path

from filelock import FileLock, Timeout
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from oauthlib.oauth2 import OAuth2Error

from .drive import SCOPE, Drive
from .insta360 import Insta360, new_equipment_code, token_info
from .state import SyncError, long_path, private_dir, read_json, write_json
from .sync import sync


def default_state() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "insta360-cn-drive-sync"


def import_insta(state: Path, source: Path | None) -> None:
    destination = state / "insta360-session.json"
    previous = read_json(destination) or {}
    if not isinstance(previous, dict):
        raise SyncError("已保存的 Insta360 会话格式无效。")
    if source:
        imported = read_json(source) or {}
        if not isinstance(imported, dict):
            raise SyncError("请提供 instapi360 生成的 session.json。")
        token = imported.get("user_token")
        equipment = imported.get("equipment_code")
        if not equipment:
            config = read_json(source.with_name("config.json"))
            equipment = config.get("equipment_code") if isinstance(config, dict) else None
    else:
        equipment = None
        token = os.environ.get("INSTA360_SESSION_TOKEN")
        if not token and sys.stdin.isatty():
            token = getpass.getpass("Insta360 会话 token（隐藏输入）: ")
    if not isinstance(token, str) or not token.strip():
        raise SyncError("请通过 --from-session、INSTA360_SESSION_TOKEN 或终端隐藏输入提供会话。")
    token = token.strip()
    account, expiry = token_info(token)
    if expiry <= time.time():
        raise SyncError("此 Insta360 会话已过期。")
    if not equipment and previous.get("user_token") and token_info(previous["user_token"])[0] == account:
        equipment = previous.get("equipment_code")
    if not isinstance(equipment, str) or not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", equipment):
        equipment = new_equipment_code()
    write_json(destination, {"user_token": token, "equipment_code": equipment})
    print("已保存 Insta360 会话。")


def login_google(state: Path, client_file: Path, no_browser: bool) -> None:
    client = read_json(client_file)
    if not isinstance(client, dict) or not isinstance(client.get("installed"), dict):
        raise SyncError("请选择 Google OAuth 桌面应用的客户端 JSON。")
    installed = client["installed"]
    if installed.get("auth_uri") != "https://accounts.google.com/o/oauth2/auth" or installed.get("token_uri") != "https://oauth2.googleapis.com/token":
        raise SyncError("OAuth 客户端必须使用 Google 官方授权和令牌地址。")
    flow = InstalledAppFlow.from_client_config(client, scopes=[SCOPE], autogenerate_code_verifier=True)
    credentials = flow.run_local_server(host="127.0.0.1", port=0, open_browser=not no_browser,
                                        prompt="consent", timeout_seconds=300)
    write_json(state / "google-token.json", json.loads(credentials.to_json()))
    print("已保存 Google Drive 授权。")


def open_google(state: Path) -> AuthorizedSession:
    token = read_json(state / "google-token.json")
    if not isinstance(token, dict):
        raise SyncError("请先运行 insta360-drive drive-login 进行 Google Drive 授权。")
    if token.get("token_uri") != "https://oauth2.googleapis.com/token":
        raise SyncError("Google Drive 凭据包含非预期的令牌地址。")
    return AuthorizedSession(Credentials.from_authorized_user_info(token, scopes=[SCOPE]))


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("必须大于 0。")
    return number


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="单向同步 Insta360 中国区云素材到 Google Drive。")
    root.add_argument("--state-dir", type=Path, default=default_state(), help="本地凭据、暂存和续传状态目录")
    commands = root.add_subparsers(dest="action", required=True)
    insta = commands.add_parser("insta-login", help="导入 Insta360 中国区会话")
    insta.add_argument("--from-session", type=Path, help="现有 instapi360 session.json 路径")
    google = commands.add_parser("drive-login", help="通过浏览器授权 Google Drive")
    google.add_argument("--client-secrets", type=Path, required=True)
    google.add_argument("--no-browser", action="store_true", help="在终端显示授权网址")
    folder = commands.add_parser("drive-folder", help="创建可由本应用访问的 Drive 文件夹并输出 ID")
    folder.add_argument("--name", default="Insta360 中国区")
    run = commands.add_parser("sync", help="将新增素材批量下载并上传到目标文件夹")
    run.add_argument("--folder-id", required=True, help="Google Drive 目标文件夹 ID")
    run.add_argument("--limit", type=positive, help="本次最多传输几条尚未同步的素材")
    run.add_argument("--dry-run", action="store_true", help="检查待同步文件，跳过下载和上传")
    return root


def main() -> int:
    args = parser().parse_args()
    try:
        state = private_dir(long_path(args.state_dir.expanduser().resolve()))
        with FileLock(state / "sync.lock", timeout=0):
            if args.action == "insta-login":
                import_insta(state, args.from_session)
            elif args.action == "drive-login":
                login_google(state, args.client_secrets, args.no_browser)
            else:
                with open_google(state) as http:
                    drive = Drive(http)
                    if args.action == "drive-folder":
                        print(drive.create_folder(args.name))
                    else:
                        source = Insta360(state / "insta360-session.json")
                        sync(source, drive, args.folder_id, state, args.limit, args.dry_run)
        return 0
    except KeyboardInterrupt:
        print("操作已中止。", file=sys.stderr)
        return 130
    except Timeout:
        print("同一状态目录已有操作在运行。", file=sys.stderr)
    except SyncError as error:
        print(error, file=sys.stderr)
    except (GoogleAuthError, OAuth2Error):
        print("Google Drive 授权失败，请重新运行 drive-login。", file=sys.stderr)
    except (OSError, ValueError, KeyError):
        print("无法完成操作，请检查凭据文件、磁盘空间和目录权限。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
