"""Unit tests for scripts/download_free_models.py and catalog schemas."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import download_free_models as dfm  # noqa: E402


class TestBatchingAndLinks(unittest.TestCase):
    def test_parse_next_link(self) -> None:
        hdr = '<https://example.com?page=2>; rel="next", <https://example.com?page=5>; rel="last"'
        self.assertEqual(dfm.parse_next_link(hdr), "https://example.com?page=2")
        self.assertIsNone(dfm.parse_next_link('<https://example.com?page=1>; rel="prev"'))
        self.assertIsNone(dfm.parse_next_link(None))

    def test_plan_batches_is_deterministic_and_bounded(self) -> None:
        items = [("c.glb", 60), ("a.glb", 50), ("b.glb", 50), ("d.glb", 30)]
        b1 = dfm.plan_batches(items, chunk_limit=100)
        b2 = dfm.plan_batches(list(reversed(items)), chunk_limit=100)
        self.assertEqual(b1, b2)
        self.assertEqual([[p for p, _ in b] for b in b1], [["a.glb", "b.glb"], ["c.glb", "d.glb"]])

    def test_chunk_archive_name(self) -> None:
        self.assertEqual(dfm.chunk_archive_name("pack", 1, 1), "pack.zip")
        self.assertEqual(dfm.chunk_archive_name("pack", 1, 3), "pack_part01of03.zip")
        self.assertEqual(dfm.chunk_archive_name("pack", 3, 3), "pack_part03of03.zip")


class TestMetadataFiltering(unittest.TestCase):
    def test_filters_by_keyword_license_size_sort_and_cap(self) -> None:
        records = [
            {"id": "car1", "title": "Abandoned Pickup Truck", "license": "CC-BY-4.0", "quality_score": 9.5, "engine_bytes": 5000},
            {"id": "car2", "title": "Police Car", "license": "CC-BY-NC-4.0", "quality_score": 9.9, "engine_bytes": 5000},
            {"id": "car3", "title": "Huge Truck", "license": "CC0-1.0", "quality_score": 8.0, "engine_bytes": 999999},
            {"id": "cat1", "title": "Cute Cat", "license": "CC0-1.0", "quality_score": 10.0, "engine_bytes": 1000},
            {"id": "wh1", "title": "Industrial Warehouse", "license": "CC0-1.0", "quality_score": 7.5, "engine_bytes": 4000},
        ]
        cfg = {
            "fields": ["title"],
            "keywords": ["truck", "car", "warehouse"],
            "licenses": ["CC0-1.0", "CC-BY-4.0"],
            "sort_by": "quality_score",
            "max_file_bytes": 10000,
            "max_items": 2,
        }
        res = dfm.filter_metadata_records(records, cfg)
        self.assertEqual([r["id"] for r in res], ["car1", "wh1"])


class TestCatalogValidation(unittest.TestCase):
    def test_free_models_catalog_is_valid(self) -> None:
        data = json.loads((ROOT / "catalog" / "free_models.json").read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 1)
        ids = [s["id"] for s in data["sources"]]
        self.assertEqual(len(ids), len(set(ids)), "Duplicate source IDs in free_models.json")
        supported = {"hf_dataset", "polyhaven_models", "freegameui_kits", "blendkit_search", "sketchfab_search", "cc0_library"}
        for s in data["sources"]:
            self.assertIn(s["type"], supported)
            self.assertIn(s["wave"], {"wave1", "wave2", "wave3"})
            self.assertTrue(s.get("archive_prefix"))

    def test_free_animations_catalog_has_no_indie_forge_auto_entries(self) -> None:
        data = json.loads((ROOT / "catalog" / "free_animations.json").read_text(encoding="utf-8"))
        ids = {s["id"] for s in data["sources"]}
        self.assertNotIn("indie-forge-city-car", ids)
        self.assertNotIn("indie-forge-compact-city-car", ids)


if __name__ == "__main__":
    unittest.main()
