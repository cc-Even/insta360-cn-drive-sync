import mimetypes
from pathlib import Path

from .drive import Drive
from .insta360 import Insta360
from .state import SyncError, file_md5, key, long_path, private_dir, read_json, write_json


MANIFEST_VERSION = 2  # Version 2 excludes LRV proxy files.


def remote_name(media_id: str, name: str) -> str:
    prefix = "".join(char if char.isalnum() or char in "-_" else "_" for char in media_id)[:64]
    name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or name in {".", ".."}:
        raise SyncError("Insta360 文件名无效。")
    return f"{prefix}__{name}"


def remote_matches(remote: dict | None, size: int, md5: str | None) -> bool:
    return bool(remote and str(remote.get("size")) == str(size) and (not md5 or remote.get("md5Checksum") == md5))


def clean_staging(work: Path, parts: list[dict]) -> None:
    for entry in parts:
        identity = entry["key"]
        (work / "staging" / f"{identity}.part").unlink(missing_ok=True)
        (work / "uploads" / f"{identity}.json").unlink(missing_ok=True)


def sync(source: Insta360, drive: Drive, folder: str, state: Path, limit: int | None, dry_run: bool) -> None:
    drive.check_folder(folder)
    source.check_session(refresh=not dry_run)
    index = drive.index(folder, source.source_key)
    work = long_path(state) / "jobs" / key(folder, source.source_key)
    considered = uploaded = skipped = pending = 0

    for asset in source.assets():
        manifest_file = work / "media" / f"{key(asset.id)}.json"
        previous = read_json(manifest_file)
        if (
            previous and previous.get("version") == MANIFEST_VERSION
            and previous.get("revision") == asset.revision
            and isinstance(previous.get("parts"), list)
            and all(remote_matches(index.get(item["key"]), item["size"], item.get("md5")) for item in previous["parts"])
        ):
            skipped += len(previous["parts"])
            if not dry_run:
                clean_staging(work, previous["parts"])
            continue

        parts = source.parts(asset.id)
        manifest = []
        missing = []
        for position, part in enumerate(parts):
            if part.name.rstrip().lower().endswith(".lrv"):
                continue
            identity = key(source.source_key, asset.id, position, part.name, part.size, part.md5)
            remote = index.get(identity)
            if remote_matches(remote, part.size, part.md5):
                skipped += 1
                manifest.append({"key": identity, "size": part.size, "md5": remote.get("md5Checksum")})
            elif remote:
                raise SyncError("Drive 已有同一素材文件，但大小或 MD5 不一致。")
            else:
                missing.append((identity, part))

        if missing:
            considered += 1
            pending += len(missing)

        if not dry_run:
            for identity, part in missing:
                staged = private_dir(work / "staging") / f"{identity}.part"
                record = work / "uploads" / f"{identity}.json"
                source.download(part, staged)
                checksum = file_md5(staged)
                metadata = {"name": remote_name(asset.id, part.name), "parents": [folder], "appProperties": {
                    "insta360Source": source.source_key, "insta360Part": identity,
                }}
                content_type = mimetypes.guess_type(part.name)[0] or "application/octet-stream"
                index[identity] = drive.upload(staged, record, metadata, content_type, checksum)
                manifest.append({"key": identity, "size": part.size, "md5": checksum})
                uploaded += 1
                print(f"已校验上传第 {uploaded} 个文件（{part.size / 1024**2:.1f} MiB）", flush=True)
            write_json(manifest_file, {"version": MANIFEST_VERSION, "revision": asset.revision, "parts": manifest})
            clean_staging(work, manifest)

        if limit is not None and considered >= limit:
            break

    if dry_run:
        print(f"预览（未上传）　待同步 {considered} 条素材、{pending} 个文件，已存在 {skipped} 个文件。")
    else:
        print(f"同步完成　上传 {uploaded} 个文件，跳过 {skipped} 个已存在文件。")
