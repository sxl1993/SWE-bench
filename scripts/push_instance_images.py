#!/usr/bin/env python3
"""Push locally built instance images to the registry concurrently.

Reads an image list (default: the verified keep-list produced during image
cleanup), pushes each image with ``docker push`` on a thread pool, retries
transient failures with backoff, and writes a failed-image list for reruns.

docker push is idempotent: layers already present in the registry are
skipped ("Layer already exists"), so rerunning the script after an
interruption only uploads what is missing.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_IMAGE_LIST = REPO_ROOT / "logs" / "image_builder" / "new_images_keep.txt"
FAILED_LIST = REPO_ROOT / "logs" / "image_builder" / "push_failed.txt"
REGISTRY = "asr.antgroup-inc.cn"
# Harbor requires `<project>/<repository>:<tag>` (two path segments) and
# rejects the single-segment local name `arcaslimeagentrl:<tag>` with
# "invalid repository name". Images are re-tagged locally to
# `arcaslimeagentrl/sweb.instance:<tag>` for the push, and the temporary
# tag is removed afterwards so local names stay unchanged.
DEFAULT_TARGET_REPO = "arcaslimeagentrl/sweb.instance"

_print_lock = threading.Lock()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--image-list",
        type=Path,
        default=DEFAULT_IMAGE_LIST,
        help=f"file with one repo:tag per line (default: {DEFAULT_IMAGE_LIST})",
    )
    parser.add_argument("--workers", type=int, default=8, help="concurrent pushes (default: 8)")
    parser.add_argument("--retries", type=int, default=2, help="retries per image (default: 2)")
    parser.add_argument(
        "--target-repo",
        default=DEFAULT_TARGET_REPO,
        help=f"two-segment repo the images are re-tagged to for pushing (default: {DEFAULT_TARGET_REPO})",
    )
    parser.add_argument("--dry-run", action="store_true", help="only run preflight checks")
    return parser.parse_args()


def load_images(path: Path) -> list[str]:
    if not path.is_file():
        sys.exit(f"image list not found: {path}")
    images = [line.strip() for line in path.read_text().splitlines() if line.strip()]
    return list(dict.fromkeys(images))


def check_registry_auth(registry: str) -> None:
    config_path = Path.home() / ".docker" / "config.json"
    try:
        config = json.loads(config_path.read_text())
    except (OSError, json.JSONDecodeError):
        sys.exit(f"cannot read Docker config {config_path}; run `docker login {registry}` first")
    if registry not in config.get("auths", {}):
        sys.exit(f"no credential for {registry} in {config_path}; run `docker login {registry}` first")


def find_missing_locally(images: list[str]) -> list[str]:
    proc = subprocess.run(
        ["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        sys.exit(f"docker images failed: {proc.stderr.strip()}")
    local = set(proc.stdout.split())
    return [image for image in images if image not in local]


def retag_for_push(image: str, target_repo: str) -> str:
    """Map a single-segment `registry/project:tag` name to `registry/target_repo:tag`.

    Names that already contain a two-segment path are returned unchanged.
    """
    prefix = f"{REGISTRY}/"
    if not image.startswith(prefix):
        return image
    rest = image[len(prefix):]
    if "/" in rest:
        return image
    tag = rest.split(":", 1)[1] if ":" in rest else "latest"
    return f"{REGISTRY}/{target_repo}:{tag}"


def push_one(image: str, retries: int, target_repo: str) -> tuple[str, bool, int, str]:
    """Push one image with retry/backoff. Returns (image, ok, attempts, error)."""
    target = retag_for_push(image, target_repo)
    if target != image:
        proc = subprocess.run(["docker", "tag", image, target], capture_output=True, text=True)
        if proc.returncode != 0:
            return image, False, 0, f"docker tag failed: {proc.stderr.strip()}"
    error = ""
    try:
        for attempt in range(1, retries + 2):
            proc = subprocess.run(["docker", "push", target], capture_output=True, text=True)
            if proc.returncode == 0:
                return image, True, attempt, ""
            lines = (proc.stderr or proc.stdout).strip().splitlines()
            error = lines[-1] if lines else "unknown error"
            if attempt <= retries:
                time.sleep(min(2**attempt, 30))
        return image, False, retries + 1, error
    finally:
        if target != image:
            # drop the temporary tag; the original tag keeps the image alive
            subprocess.run(["docker", "rmi", target], capture_output=True, text=True)


def main() -> None:
    args = _parse_args()
    images = load_images(args.image_list)
    print(f"loaded {len(images)} images from {args.image_list}")

    check_registry_auth(REGISTRY)
    missing = find_missing_locally(images)
    if missing:
        print(f"WARNING: {len(missing)} images missing locally, they will be skipped:", file=sys.stderr)
        for image in missing[:10]:
            print(f"  {image}", file=sys.stderr)
    targets = [image for image in images if image not in missing]
    if args.dry_run:
        sample = retag_for_push(targets[0], args.target_repo) if targets else ""
        print(f"dry-run: {len(targets)} images ready to push with {args.workers} workers")
        if targets and sample != targets[0]:
            print(f"dry-run: images will be pushed as {REGISTRY}/{args.target_repo}:<tag>, e.g. {sample}")
        return

    start = time.time()
    ok_count = 0
    failed: list[tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(push_one, image, args.retries, args.target_repo) for image in targets]
        for index, future in enumerate(as_completed(futures), 1):
            image, ok, attempts, error = future.result()
            with _print_lock:
                if ok:
                    ok_count += 1
                    suffix = f" (attempt {attempts})" if attempts > 1 else ""
                    print(f"[{index}/{len(targets)}] OK   {image}{suffix}")
                else:
                    failed.append((image, error))
                    print(f"[{index}/{len(targets)}] FAIL {image}: {error}")

    elapsed = time.time() - start
    print(f"\ndone in {elapsed / 60:.1f} min: {ok_count} pushed, {len(failed)} failed")
    if failed:
        FAILED_LIST.parent.mkdir(parents=True, exist_ok=True)
        FAILED_LIST.write_text("\n".join(image for image, _ in failed) + "\n")
        print(f"failed list written to {FAILED_LIST}; rerun with --image-list {FAILED_LIST}")
        for image, error in failed[:10]:
            print(f"  {image}: {error}")
        sys.exit(1)


if __name__ == "__main__":
    main()
