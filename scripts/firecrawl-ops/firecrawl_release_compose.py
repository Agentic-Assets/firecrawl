#!/usr/bin/env python3
"""Generate an image-only Compose artifact without reading deployment secrets."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVICES = {"api", "playwright-service", "nuq-postgres", "redis", "rabbitmq"}
IMAGE = re.compile(
    r"[a-z0-9][a-z0-9.:-]*(?:/[a-z0-9][a-z0-9._-]*)+@sha256:[0-9a-f]{64}"
)


def release_images(manifest):
    if not isinstance(manifest, dict) or set(manifest) != {"revision", "images"}:
        raise ValueError("release needs exactly revision and images")
    if not isinstance(manifest["revision"], str) or not re.fullmatch(
        r"[0-9a-f]{40}", manifest["revision"]
    ):
        raise ValueError("revision must be a full Git SHA")
    images = manifest["images"]
    if not isinstance(images, dict) or set(images) != SERVICES:
        raise ValueError("release must pin exactly the five supported services")
    if any(
        not isinstance(image, str) or not IMAGE.fullmatch(image)
        for image in images.values()
    ):
        raise ValueError("every image must be a repository@sha256 digest")
    return images


def generate(manifest):
    images = release_images(manifest)
    # No daemon, image lookup, .env read, or interpolation. Preserve deployment
    # placeholders and upstream settings; strip only the release boundary.
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            os.devnull,
            "-f",
            str(ROOT / "docker-compose.yaml"),
            "-f",
            str(ROOT / "docker-compose.loopback.yaml"),
            "config",
            "--no-interpolate",
            "--no-normalize",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode:
        raise ValueError(
            "Compose config failed; no artifact created (diagnostics withheld)"
        )
    model = json.loads(result.stdout)
    if set(model["services"]) != SERVICES | {"foundationdb", "foundationdb-init"}:
        raise ValueError("base services changed; review release boundary")
    model = {key: value for key, value in model.items() if not key.startswith("x-")}
    model["services"] = {name: model["services"][name] for name in sorted(SERVICES)}
    for name, service in model["services"].items():
        service.pop("build", None)
        service["image"] = images[name]
        service["pull_policy"] = (
            "missing"  # A registry outage must not prevent a cached restart.
        )
        service.setdefault("labels", {})["ai.agenticassets.scraper-release"] = manifest[
            "revision"
        ]
    api = model["services"]["api"]
    if api.get("volumes") != [
        {
            "read_only": True,
            "source": "fdb-cluster-file",
            "target": "/var/fdb",
            "type": "volume",
            "volume": {},
        }
    ] or set(model.get("volumes", {})) != {"fdb-data", "fdb-cluster-file"}:
        raise ValueError("base volumes changed; review release boundary")
    api.pop("volumes")  # Only the experimental FDB cluster-file mount.
    api["environment"].update(NUQ_BACKEND="", FDB_CLUSTER_FILE="")
    model.pop("volumes", None)  # Only experimental FDB volumes in this base.
    return model


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        model = generate(json.loads(args.manifest.read_text()))
        with args.output.open(
            "x", opener=lambda path, flags: os.open(path, flags, 0o600)
        ) as stream:
            json.dump(model, stream, indent=2)
            stream.write("\n")
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"release generation refused: {exc}\n")


if __name__ == "__main__":
    main()
