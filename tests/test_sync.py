import base64
import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from insta360_drive.drive import Drive
from insta360_drive.insta360 import Asset, Insta360, Part
from insta360_drive.state import SyncError, file_md5, key, long_path, read_json, write_json
from insta360_drive.sync import MANIFEST_VERSION, sync


def response(status, payload=None, headers=None, content=None):
    result = requests.Response()
    result.status_code = status
    result.headers.update(headers or {})
    result._content = content if content is not None else json.dumps(payload or {}).encode()
    result._content_consumed = True
    return result


class SourceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        claims = base64.urlsafe_b64encode(b'{"openId":"fixture","exp":4102444800}').decode().rstrip("=")
        session_file = self.directory / "session.json"
        write_json(session_file, {"user_token": f"header.{claims}.signature"})
        self.http = Mock()
        self.source = Insta360(session_file, self.http)

    def test_lists_china_pages_with_normal_session_headers(self):
        self.http.get.side_effect = [response(200, {"code": 0, "data": {"totalCount": 2, "list": [
            {"mediaId": "01", "mediaName": "one.mp4", "size": 8},
        ]}}), response(200, {"code": 0, "data": {"totalCount": 2, "list": [
            {"mediaId": "02", "mediaName": "two.mp4", "size": 9},
        ]}})]
        self.assertEqual([item.id for item in self.source.assets()], ["01", "02"])
        calls = self.http.get.call_args_list
        self.assertEqual([call.kwargs["params"]["pageNumber"] for call in calls], [1, 2])
        self.assertTrue(calls[0].args[0].startswith("https://service-hz.insta360.com/"))
        self.assertEqual(calls[0].kwargs["headers"]["X-MainLand"], "1")

    def test_download_continues_without_sending_the_account_token_to_cdn(self):
        path = self.directory / "sample.part"
        path.write_bytes(b"abc")
        self.http.get.return_value = response(206, headers={"Content-Range": "bytes 3-5/6"}, content=b"def")
        part = Part("clip.mp4", 6, "https://cloud-media-hzf.insta360.com/example")
        self.source.download(part, path)
        self.assertEqual(path.read_bytes(), b"abcdef")
        headers = self.http.get.call_args.kwargs["headers"]
        self.assertEqual(headers["Range"], "bytes=3-")
        self.assertNotIn("Authentication", headers)

    def test_download_restarts_when_the_cdn_ignores_range(self):
        path = self.directory / "sample.part"
        path.write_bytes(b"abc")
        self.http.get.return_value = response(200, content=b"abcdef")
        self.source.download(Part("clip.mp4", 6, "https://cloud-media-hzf.insta360.com/example"), path)
        self.assertEqual(path.read_bytes(), b"abcdef")


class UploadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        self.path = directory / "clip.part"
        self.path.write_bytes(b"abcdefghij")
        self.record = directory / "resume.json"
        self.md5 = file_md5(self.path)
        self.metadata = {"name": "clip.mp4", "parents": ["folder"], "appProperties": {"insta360Source": "account", "insta360Part": "clip"}}
        self.file = dict(self.metadata, id="reserved", size="10", md5Checksum=self.md5)
        self.uri = "https://www.googleapis.com/upload/drive/v3/files?upload_id=fake"
        self.http = Mock()
        self.drive = Drive(self.http)

    @patch("insta360_drive.drive.time.sleep")
    @patch("insta360_drive.drive.CHUNK", 4)
    def test_ambiguous_chunk_recovers_the_server_offset(self, _sleep):
        self.http.request.side_effect = [
            response(200, {"ids": ["reserved"]}), response(404), response(200, headers={"Location": self.uri}),
            requests.ConnectionError(), response(308, headers={"Range": "bytes=0-3"}),
            response(308, headers={"Range": "bytes=0-7"}), response(200), response(200, self.file),
        ]
        self.assertEqual(self.drive.upload(self.path, self.record, self.metadata, "video/mp4", self.md5), self.file)
        puts = [call for call in self.http.request.call_args_list if call.args[0] == "PUT"]
        self.assertEqual([call.kwargs["headers"]["Content-Range"] for call in puts], [
            "bytes 0-3/10", "bytes */10", "bytes 4-7/10", "bytes 8-9/10",
        ])
        self.assertEqual([call.kwargs["data"] for call in puts], [b"abcd", b"", b"efgh", b"ij"])

    def test_expired_session_reuses_preallocated_id(self):
        write_json(self.record, {"id": "reserved", "size": 10, "md5": self.md5, "uri": self.uri})
        self.http.request.side_effect = [response(404), response(404), response(404),
                                        response(200, headers={"Location": self.uri}), response(200), response(200, self.file)]
        self.drive.upload(self.path, self.record, self.metadata, "video/mp4", self.md5)
        self.assertEqual([c.kwargs["json"]["id"] for c in self.http.request.call_args_list if c.args[0] == "POST"], ["reserved"])
        self.assertFalse(any("generateIds" in c.args[1] for c in self.http.request.call_args_list))

    def test_completed_upload_is_verified_before_reuse(self):
        write_json(self.record, {"id": "reserved", "size": 10, "md5": self.md5, "uri": self.uri})
        self.http.request.return_value = response(200, self.file)
        self.assertEqual(self.drive.upload(self.path, self.record, self.metadata, "video/mp4", self.md5), self.file)
        self.http.request.assert_called_once()
        self.http.request.return_value = response(200, dict(self.file, md5Checksum="different"))
        with self.assertRaises(SyncError):
            self.drive.upload(self.path, self.record, self.metadata, "video/mp4", self.md5)


class SyncTests(unittest.TestCase):
    def test_dry_run_then_upload_then_skip(self):
        source = Mock(source_key="account")
        source.assets.return_value = [Asset("asset", "clip.mp4", "revision")]
        proxy = Part("clip.LRV", 2, "https://cloud-media-hzf.insta360.com/proxy")
        original = Part("clip.mp4", 4, "https://cloud-media-hzf.insta360.com/example")
        source.parts.return_value = [proxy, original]
        source.download.side_effect = lambda _part, path: path.write_bytes(b"clip")
        drive = Mock()
        remote = {}
        drive.index.side_effect = lambda _folder, _source: dict(remote)

        def upload(path, _state, metadata, _content_type, checksum):
            file = dict(metadata, size=str(path.stat().st_size), md5Checksum=checksum)
            remote[metadata["appProperties"]["insta360Part"]] = file
            return file

        drive.upload.side_effect = upload
        state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, long_path(state))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            sync(source, drive, "folder", state, limit=1, dry_run=True)
            source.download.assert_not_called()
            drive.upload.assert_not_called()
            self.assertIn("待同步 1 条素材、1 个文件", output.getvalue())
            sync(source, drive, "folder", state, limit=None, dry_run=False)
            sync(source, drive, "folder", state, limit=None, dry_run=False)
            drive.upload.assert_called_once()
            source.download.assert_called_once()
            self.assertEqual(source.download.call_args.args[0], original)
            self.assertEqual(list(remote), [key("account", "asset", 1, original.name, original.size, original.md5)])
            self.assertEqual(source.parts.call_count, 2)
            self.assertFalse(any(long_path(state).rglob("*.part")))

    def test_legacy_manifest_and_proxy_only_assets(self):
        source = Mock(source_key="account")
        source.assets.return_value = [Asset("proxy", "clip.LRV", "revision"), Asset("asset", "clip.mp4", "revision")]
        proxy = Part("clip.LRV", 2, "https://cloud-media-hzf.insta360.com/proxy")
        original = Part("clip.mp4", 4, "https://cloud-media-hzf.insta360.com/example")
        source.parts.side_effect = lambda asset: [proxy] if asset == "proxy" else [proxy, original]
        proxy_key = key("account", "asset", 0, proxy.name, proxy.size, proxy.md5)
        original_key = key("account", "asset", 1, original.name, original.size, original.md5)
        remote = {proxy_key: {"size": "2"}, original_key: {"size": "4", "md5Checksum": "checksum"}}
        drive = Mock()
        drive.index.side_effect = lambda _folder, _source: dict(remote)
        state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, long_path(state))
        media = long_path(state) / "jobs" / key("folder", "account") / "media"
        old_manifest = media / f"{key('asset')}.json"
        write_json(old_manifest, {"revision": "revision", "parts": [
            {"key": proxy_key, "size": 2, "md5": None},
            {"key": original_key, "size": 4, "md5": "checksum"},
        ]})

        with contextlib.redirect_stdout(io.StringIO()) as output:
            sync(source, drive, "folder", state, limit=1, dry_run=False)
            self.assertIn("上传 0 个文件，跳过 1 个已存在文件", output.getvalue())
            self.assertEqual(read_json(old_manifest), {"version": MANIFEST_VERSION, "revision": "revision", "parts": [
                {"key": original_key, "size": 4, "md5": "checksum"},
            ]})
            self.assertEqual(read_json(media / f"{key('proxy')}.json")["parts"], [])
            del remote[proxy_key]
            sync(source, drive, "folder", state, limit=1, dry_run=False)

        source.download.assert_not_called()
        drive.upload.assert_not_called()
        self.assertEqual(source.parts.call_count, 2)


if __name__ == "__main__":
    unittest.main()
