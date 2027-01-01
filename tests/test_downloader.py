"""Unit tests for scripts/download_assets.py."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

SCRIPT_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

import download_assets as da  # noqa: E402


class TestSanitizeAndParsing(unittest.TestCase):
    def test_sanitize_preserves_extension_and_prefixes_msg_id(self) -> None:
        result = da.sanitize_asset_name(42, "My Report (Final) v2.PDF", "application/pdf")
        self.assertEqual(result, "msg42_My_Report_Final_v2.pdf")

    def test_sanitize_truncates_long_names(self) -> None:
        long_name = ("a" * 200) + ".zip"
        result = da.sanitize_asset_name(999, long_name, "application/zip")
        self.assertTrue(result.startswith("msg999_"))
        self.assertTrue(result.endswith(".zip"))
        self.assertLessEqual(len(result), da.MAX_ASSET_NAME_LEN)

    def test_sanitize_guesses_extension_from_mime(self) -> None:
        result = da.sanitize_asset_name(7, "archive", "application/json")
        self.assertEqual(result, "msg7_archive.json")

    def test_sanitize_prevents_collision_with_message_id(self) -> None:
        self.assertNotEqual(
            da.sanitize_asset_name(1, "photo.jpg", "image/jpeg"),
            da.sanitize_asset_name(2, "photo.jpg", "image/jpeg"),
        )

    def test_parse_chat_target(self) -> None:
        self.assertEqual(da.parse_chat_target("me"), "me")
        self.assertEqual(da.parse_chat_target("Saved"), "me")
        self.assertEqual(da.parse_chat_target("-1001234567890"), -1001234567890)
        self.assertEqual(da.parse_chat_target("@mychannel"), "@mychannel")

    def test_parse_extensions(self) -> None:
        self.assertEqual(da.parse_extensions("zip, .PDF, png, zip"), (".zip", ".pdf", ".png"))
        self.assertEqual(da.parse_extensions(""), ())

    def test_matches_media_filter(self) -> None:
        self.assertTrue(da.matches_media_filter("photos", "all"))
        self.assertTrue(da.matches_media_filter("documents", "documents"))
        self.assertFalse(da.matches_media_filter("videos", "photos"))
        self.assertFalse(da.matches_media_filter(None, "all"))

    def test_matches_extensions(self) -> None:
        self.assertTrue(da.matches_extensions("msg1_a.zip", ()))
        self.assertTrue(da.matches_extensions("msg1_a.ZIP", (".zip", ".pdf")))
        self.assertFalse(da.matches_extensions("msg1_a.png", (".zip", ".pdf")))

    def test_classify_photo(self) -> None:
        msg = SimpleNamespace(id=10, media=object(), photo=object(), document=None, file=SimpleNamespace(size=2048))
        kind, name, mime, size = da.classify_message_media(msg)
        self.assertEqual((kind, name, mime, size), ("photos", "photo_10.jpg", "image/jpeg", 2048))

    def test_merge_manifest_deduplicates_and_sorts(self) -> None:
        existing = {
            "schema_version": 1,
            "assets": [
                {"message_id": 5, "asset_name": "msg5_old.pdf"},
                {"message_id": 2, "asset_name": "msg2_first.png"},
            ],
        }
        new_entries = [
            {"message_id": 5, "asset_name": "msg5_old.pdf", "sha256": "abc"},
            {"message_id": 10, "asset_name": "msg10_new.zip"},
        ]
        merged = da.merge_manifest(existing, new_entries)
        self.assertEqual(merged["asset_count"], 3)
        self.assertEqual([a["message_id"] for a in merged["assets"]], [2, 5, 10])
        self.assertEqual(merged["assets"][1]["sha256"], "abc")


class TestGitHubReleaseClient(unittest.TestCase):
    def test_get_or_create_release_creates_on_404(self) -> None:
        session = MagicMock()
        not_found = MagicMock(status_code=404, ok=False, text="Not Found")
        created = MagicMock(status_code=201, ok=True)
        created.json.return_value = {"id": 123, "tag_name": "tg-assets-2026-12", "upload_url": "https://uploads.github.com/u{?name}"}
        session.get.return_value = not_found
        session.post.return_value = created

        client = da.GitHubReleaseClient("owner/repo", "tok", session=session)
        rel = client.get_or_create_release("tg-assets-2026-12", "Telegram Assets")
        self.assertEqual(rel["id"], 123)
        session.post.assert_called_once()

    def test_upload_asset_posts_file_stream(self) -> None:
        session = MagicMock()
        ok_resp = MagicMock(status_code=201, ok=True)
        ok_resp.json.return_value = {"id": 77, "name": "msg1_test.txt"}
        session.post.return_value = ok_resp

        client = da.GitHubReleaseClient("owner/repo", "tok", session=session)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "msg1_test.txt"
            p.write_text("hello", encoding="utf-8")
            result = client.upload_asset(
                "https://uploads.github.com/repos/owner/repo/releases/1/assets{?name,label}",
                p,
                "msg1_test.txt",
                content_type="text/plain",
            )
        self.assertEqual(result["name"], "msg1_test.txt")
        _, kwargs = session.post.call_args
        self.assertEqual(kwargs["params"], {"name": "msg1_test.txt"})
        self.assertEqual(kwargs["headers"]["Content-Length"], "5")

    def test_sha256_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sample.json"
            p.write_text(json.dumps({"ok": True}), encoding="utf-8")
            digest = da.sha256_file(p)
        self.assertEqual(len(digest), 64)


class TestArchivedNames(unittest.TestCase):
    def test_looks_across_releases_and_ignores_broken_uploads(self) -> None:
        client = da.GitHubReleaseClient("owner/repo", "tok", session=MagicMock())
        client.list_releases = MagicMock(return_value=[{"id": 1}, {"id": 2}])
        client.list_assets = MagicMock(
            side_effect=[
                [{"name": "msg1_a.zip", "state": "uploaded"}, {"name": da.MANIFEST_ASSET_NAME}],
                [{"name": "msg2_b.zip", "state": "starter"}],
            ]
        )
        self.assertEqual(client.archived_names(), {"msg1_a.zip"})


class TestSplitting(unittest.TestCase):
    def test_big_file_splits_and_rejoins(self) -> None:
        old, da.PART_BYTES = da.PART_BYTES, 4
        try:
            with tempfile.TemporaryDirectory() as td:
                source = Path(td) / "a.bin"
                source.write_bytes(b"0123456789")
                names = da.part_names("a.bin", 10)
                self.assertEqual(names, ["a.bin.part01of03", "a.bin.part02of03", "a.bin.part03of03"])
                joined = b""
                for index, name in enumerate(names):
                    da.write_part(source, Path(td) / name, index)
                    joined += (Path(td) / name).read_bytes()
                self.assertEqual(joined, b"0123456789")
                self.assertEqual(da.part_names("a.bin", 4), ["a.bin"])
        finally:
            da.PART_BYTES = old


class TestRepeats(unittest.TestCase):
    def test_same_file_is_recognised_from_old_and_new_entries(self) -> None:
        client = da.GitHubReleaseClient("owner/repo", "tok", session=MagicMock())
        client.list_releases = MagicMock(return_value=[{"id": 1}])
        client.list_assets = MagicMock(return_value=[{"id": 9, "name": da.MANIFEST_ASSET_NAME}])
        client.download_asset_json = MagicMock(return_value={"assets": [
            {"original_name": "a.zip", "size_bytes": 5},
            {"tg_file_id": 77, "original_name": "photo_1.jpg", "size_bytes": 3},
        ]})
        known = client.archived_keys()
        self.assertTrue(da.file_keys(1, "a.zip", 5) & known)
        self.assertTrue(da.file_keys(77, "photo_2.jpg", 3) & known)
        self.assertFalse(da.file_keys(2, "a.zip", 6) & known)


if __name__ == "__main__":
    unittest.main()
