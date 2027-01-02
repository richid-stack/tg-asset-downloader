"""Oversized search archives are repacked into valid smaller zips."""

import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import download_free_models as dfm  # noqa: E402


class TestUploadZip(unittest.TestCase):
    def test_splits_into_valid_parts_and_uploads_part01_last(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "pack.zip"
            data = {f"f{i}.glb": os.urandom(400) for i in range(5)}
            with zipfile.ZipFile(src, "w") as z:
                for name, blob in data.items():
                    z.writestr(name, blob)
                z.writestr("huge.blend", os.urandom(2000))
            seen: dict[str, dict[str, bytes]] = {}

            def fake_upload(_tag: str, path: Path) -> None:
                with zipfile.ZipFile(path) as z:
                    seen[path.name] = {n: z.read(n) for n in z.namelist()}

            with mock.patch.object(dfm, "upload_asset", fake_upload):
                names = dfm.upload_zip("t", src, limit=900)
            self.assertEqual(names, ["pack_part01.zip", "pack_part02.zip", "pack_part03.zip"])
            self.assertEqual(list(seen)[-1], "pack_part01.zip")
            merged = {k: v for part in seen.values() for k, v in part.items()}
            self.assertEqual(merged, data)


if __name__ == "__main__":
    unittest.main()
