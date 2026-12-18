# Insta360 中国区 → Google Drive

单向增量备份 Insta360 中国区云相册。按素材解析原始文件（例如 MP4、INSV）并上传到你指定的 Google Drive 文件夹，自动跳过 LRV 低分辨率代理文件。Google Drive 中的文件名包含素材 ID，以便查找同一条素材的文件。

## 安装

需要 Python 3.10 或更新版本。在仓库目录运行 `python -m pip install .`，也可以用 `uv sync` 并将下文命令写成 `uv run insta360-drive ...`。

## 一次性授权

1. 运行 `insta360-drive insta-login --from-session /path/to/instapi360/session.json` 导入已有的中国区会话。也可以运行 `insta360-drive insta-login` 在终端隐藏输入会话 JWT，或通过 `INSTA360_SESSION_TOKEN` 环境变量提供。程序会在有效期剩余不到 3 天时尝试续期。
2. 在 Google Cloud Console 启用 **Google Drive API**，配置 OAuth 同意屏幕，创建类型为 **桌面应用** 的 OAuth 客户端并下载 JSON。运行 `insta360-drive drive-login --client-secrets /path/to/client_secret.json`，在浏览器用你要接收素材的 Google 账号授权。首次授权在能打开浏览器的电脑上运行，回调使用本机回环地址。
3. 运行 `insta360-drive drive-folder --name 'Insta360 中国区'`。程序会创建目标文件夹并输出 ID。OAuth 使用 `drive.file` 权限，因此目标需要是该 OAuth 应用有权访问的文件夹。使用本命令创建即可获得访问权限。

授权后的本地状态目录默认为 `$XDG_STATE_HOME/insta360-cn-drive-sync`，未设置时为 `~/.local/state/insta360-cn-drive-sync`。可在子命令前用 `--state-dir /path/to/private-state` 指定其他目录。保留该目录供同一任务续传，凭据和下载链接应留在你的设备上。

## 同步

```bash
insta360-drive sync --folder-id DRIVE_FOLDER_ID --dry-run --limit 1
insta360-drive sync --folder-id DRIVE_FOLDER_ID --limit 1
insta360-drive sync --folder-id DRIVE_FOLDER_ID
```

- `--dry-run` 读取中国区素材和 Drive 状态，汇报缺失文件，跳过传输。
- `--limit 1` 同步一条待处理素材的文件（排除 LRV）。省略后同步全部待处理素材，重复运行可补上新增内容。
- 下载在本地暂存，支持从已收到的字节续传。Drive 使用 v3 可续传上传，每块 8 MiB。中断后用相同状态目录重新运行原命令。
- Drive 文件按账号和素材文件标识去重。程序用预生成的 Drive 文件 ID 重试未确认的上传，并在删除暂存文件前验证大小和 MD5。源端删除会保留已备份的 Drive 文件。
- 可用系统定时器重复执行 `sync`。同一状态目录有进程锁。不同机器分别使用同一目标时，安排在不同时间运行，避免同时创建同一素材的副本。

## 开发与验证

```bash
python -m pip install -e .
python -m unittest discover -s tests -v
```

中国区账号地址使用 `openapi.insta360.com`，素材列表和下载链接解析使用 `service-hz.insta360.com`。下载内容来自 API 返回的 Insta360 HTTPS CDN。来源流程参考 [instapi360](https://github.com/sunsided/instapi360)，上传遵循 [Google Drive API 可续传上传指南](https://developers.google.com/workspace/drive/api/guides/manage-uploads)。
