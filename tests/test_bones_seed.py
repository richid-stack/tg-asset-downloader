import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import download_bones_seed as bones  # noqa: E402


class TestSelection(unittest.TestCase):
    def test_keeps_action_clips_and_skips_mirrors(self) -> None:
        def row(name, desc, mirror="False"):
            return {"move_soma_uniform_path": f"soma_uniform/bvh/1/{name}.bvh",
                    "content_short_description": desc, "is_mirror": mirror}

        got = bones.select_clips([
            row("a", "pistol reload"), row("b", "right punch"), row("c", "waving hello"),
            row("d", "pistol reload", "True"), row("e", "begun a speech"),
        ])
        self.assertEqual(got, {"a.bvh": "firearms", "b.bvh": "fighting"})


if __name__ == "__main__":
    unittest.main()
