"""The files Unreal Canvas reads line up with each other."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class ManifestTests(unittest.TestCase):
    def test_contributions_exist_and_agree(self):
        manifest = load(ROOT / "manifest.json")
        self.assertEqual(manifest["apiVersion"], 1)
        self.assertEqual(manifest["name"], "TapNow for Unreal Canvas")
        worker = load(ROOT / "worker-specs" / "tapnow-canvas-worker.json")
        self.assertEqual(worker["id"], manifest["contributes"]["workers"][0])
        self.assertTrue((ROOT / worker["scriptSubdir"] / worker["script"]).is_file())
        services = {}
        for path in (ROOT / "schemas" / "services").glob("*.json"):
            document = load(path)
            services[document["id"]] = document
            self.assertEqual(path.stem, document["id"])
        self.assertEqual(set(services), set(manifest["contributes"]["schemas"]))
        for service_id, job in worker["jobs"].items():
            self.assertIn(service_id, services)
            self.assertEqual(services[service_id]["transport"]["worker"], service_id)
            self.assertTrue(job.isidentifier())
        image = services["tapnow-canvas-image"]
        self.assertEqual(image["transport"]["outputs"]["image"], "image_paths")
        self.assertIn("img2img", image["capabilities"])
        self.assertNotIn("txt2img", image["capabilities"])
        models = {item["value"] for item in next(p for p in image["params"] if p["key"] == "model")["options"]}
        self.assertEqual(models, {"seedream-5-pro", "seedream-5-lite"})
        card = (ROOT / "dist" / "index.js").read_text(encoding="utf-8")
        self.assertIn("tapnowCanvas.seedream", card)
        self.assertIn("tapnowCanvas.${op}", card)
        for kind in manifest["contributes"]["nodeKinds"]:
            if kind == "tapnowCanvas.seedream":
                continue
            self.assertIn(kind.split(".", 1)[1] + ":", card)
        provider = load(ROOT / "schemas" / "providers" / "tapnow-canvas.json")
        model = load(ROOT / "schemas" / "models" / "tapnow-canvas-image-model.json")
        self.assertEqual(image["provider"], provider["id"])
        self.assertEqual(image["modelId"], model["id"])

    def test_version_matches_the_changelog(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from publishing.check_version import main
        self.assertEqual(main(), 0)

    def test_card_module_parses(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        subprocess.run([node, "--check", str(ROOT / "dist" / "index.js")], check=True)


if __name__ == "__main__":
    unittest.main()
