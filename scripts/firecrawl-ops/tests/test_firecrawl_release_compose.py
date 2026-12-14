"""Exercise the release artifact using Compose's real merger, without a daemon."""

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "release_compose", ROOT / "scripts/firecrawl-ops/firecrawl_release_compose.py"
)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


def manifest():
    return {
        "revision": "a" * 40,
        "images": {
            name: f"example.invalid/fork/{name}@sha256:{'b' * 64}"
            for name in release.SERVICES
        },
    }


class ReleaseComposeTests(unittest.TestCase):
    def test_missing_and_mutable_pins_fail_closed(self):
        for invalid in ("redis:alpine", "repo@sha256:bad", "${IMAGE}"):
            value = manifest()
            value["images"]["redis"] = invalid
            with self.assertRaises(ValueError):
                release.release_images(value)
        value = manifest()
        del value["images"]["rabbitmq"]
        with self.assertRaises(ValueError):
            release.release_images(value)

    @unittest.skipUnless(
        shutil.which("docker"), "Docker CLI required; no daemon needed"
    )
    def test_standalone_artifact_has_only_pinned_services_and_loopback(self):
        model = release.generate(manifest())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "release.json"
            path.write_text(json.dumps(model))
            result = subprocess.run(
                [
                    "docker",
                    "compose",
                    "--env-file",
                    os.devnull,
                    "-f",
                    str(path),
                    "config",
                    "--format",
                    "json",
                ],
                env={"PATH": os.environ["PATH"], "NUQ_BACKEND": "fdb"},
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        self.assertEqual(
            result.returncode,
            0,
            "real Compose rejected generated artifact; output withheld",
        )
        resolved = json.loads(result.stdout)
        self.assertEqual(set(resolved["services"]), release.SERVICES)
        for name, service in resolved["services"].items():
            self.assertNotIn("build", service)
            self.assertEqual(service["pull_policy"], "missing")
            self.assertEqual(service["image"], manifest()["images"][name])
            for port in service.get("ports", []):
                self.assertEqual(port["host_ip"], "127.0.0.1")
        self.assertEqual(resolved["services"]["api"]["environment"]["NUQ_BACKEND"], "")
        self.assertNotIn("volumes", resolved["services"]["api"])
        self.assertEqual(
            set(resolved["services"]["api"]["depends_on"]), release.SERVICES - {"api"}
        )


if __name__ == "__main__":
    unittest.main()
