"""Build a bounded batch of three-stage instance images locally on the host."""

from __future__ import annotations

import argparse
import json
import subprocess
import threading
import time

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from swebench.image_builder.arca import (
    ARCA_BASE_IMAGE,
    buildx_command,
    three_stage_gateway_hosts,
)
from swebench.image_builder.three_stage import StageBuild, prepare_stage_context
from swebench.image_builder.three_stage_specs import make_verified_three_stage_spec


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--count", type=int, default=16)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--build-root", type=Path, required=True)
    parser.add_argument("--git-cache", type=Path, required=True)
    parser.add_argument(
        "--env-registry-prefix",
        default="asr.antgroup-inc.cn/arcaslimeagentrl/",
    )
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--instance-tag", default="v1")
    parser.add_argument("--arca-base-image", default=ARCA_BASE_IMAGE)
    parser.add_argument("--base-image-override")
    parser.add_argument("--push", action="store_true")
    parser.add_argument("--push-retries", type=int, default=2)
    parser.add_argument("--registry", default="asr.antgroup-inc.cn")
    return parser.parse_args()


def _load_rows(path: Path, start: int, count: int) -> list[dict]:
    if path.suffix == ".parquet":
        from datasets import load_dataset

        rows = [dict(record) for record in load_dataset(
            "parquet", data_files=str(path), split="train"
        )]
    else:
        rows = []
        for line in path.read_text().splitlines():
            if line.strip():
                record = json.loads(line)
                rows.append(record.get("metadata", {}).get("remote_env_info", record))
    if start < 0 or count <= 0 or start >= len(rows) or len(rows) < start + count:
        raise ValueError(
            f"dataset has {len(rows)} rows; requested slice {start}:{start + count}"
        )
    return rows[start : start + count]


class Batch:
    def __init__(self, root: Path):
        self.root = root
        self.status_path = root / "status.jsonl"
        self._lock = threading.Lock()

    def emit(self, record: dict) -> None:
        line = json.dumps(record, sort_keys=True)
        with self._lock:
            with self.status_path.open("a") as handle:
                handle.write(line + "\n")
            print(line, flush=True)


def check_registry_auth(registry: str) -> None:
    config_path = Path.home() / ".docker" / "config.json"
    try:
        config = json.loads(config_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"cannot read Docker config {config_path}; run `docker login {registry}` first"
        ) from exc
    if registry not in config.get("auths", {}):
        raise RuntimeError(
            f"no credential for {registry} in {config_path}; "
            f"run `docker login {registry}` first"
        )


def push_one(image: str, retries: int) -> dict:
    error = ""
    for attempt in range(1, retries + 2):
        result = subprocess.run(
            ["docker", "push", image],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return {
                "image": image,
                "returncode": 0,
                "attempts": attempt,
                "error": "",
            }
        lines = (result.stderr or result.stdout).strip().splitlines()
        error = lines[-1] if lines else "docker push failed"
        if attempt <= retries:
            time.sleep(min(2**attempt, 30))
    return {
        "image": image,
        "returncode": 1,
        "attempts": retries + 1,
        "error": error,
    }


def _build_one(
    batch: Batch,
    index: int,
    spec,
    git_cache: Path,
    env_registry_prefix: str,
) -> dict:
    context = batch.root / f"instance-{index:03d}-{spec.instance_id}"
    expected_from = f"FROM --platform={spec.platform} {spec.env_image_key}\n"
    env_image = spec.env_image_key
    if env_registry_prefix and not env_image.startswith(env_registry_prefix):
        env_image = f"{env_registry_prefix}{env_image}"
    registry_from = (
        f"FROM --platform={spec.platform} "
        f"{env_image}\n"
    )
    dockerfile = spec.instance_dockerfile
    if env_image != spec.env_image_key:
        dockerfile = dockerfile.replace(expected_from, registry_from, 1)
        if dockerfile == spec.instance_dockerfile:
            raise RuntimeError(f"unexpected env FROM for {spec.instance_id}")
    build = StageBuild(
        stage="instance",
        image_name=spec.instance_image_key,
        dockerfile=dockerfile,
        instance_id=spec.instance_id,
    )
    started = time.time()
    try:
        prepare_stage_context(
            build,
            context,
            claude_binary=Path("/nonexistent"),
            miniconda_installer=Path("/nonexistent"),
            environment_file=None,
        )
        mirror = git_cache / f"{spec.repository_key}.git"
        command = buildx_command(
            image_name=build.image_name,
            dockerfile_path=context / "Dockerfile",
            context_dir=context,
            extra_hosts=three_stage_gateway_hosts(),
            build_contexts=(f"repo_mirror={mirror}",),
        )
        (context / "command.json").write_text(json.dumps(command) + "\n")
        log_path = context / "build.log"
        build_started = time.time()
        batch.emit(
            {
                "event": "build_started",
                "index": index,
                "instance_id": spec.instance_id,
                "image": build.image_name,
                "time": build_started,
            }
        )
        with log_path.open("w") as log:
            result = subprocess.run(
                command,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
            )
        finished = time.time()
        record = {
            "event": "finished" if result.returncode == 0 else "failed",
            "phase": "build",
            "index": index,
            "instance_id": spec.instance_id,
            "image": build.image_name,
            "log": str(log_path),
            "returncode": result.returncode,
            "build_seconds": round(finished - build_started, 3),
            "build_started": build_started,
            "build_finished": finished,
            "seconds": round(finished - started, 3),
            "time": finished,
        }
    except Exception as exc:
        record = {
            "event": "failed",
            "phase": "prepare",
            "index": index,
            "instance_id": spec.instance_id,
            "image": build.image_name,
            "error": repr(exc),
            "returncode": -1,
            "seconds": round(time.time() - started, 3),
            "time": time.time(),
        }
    batch.emit(record)
    return record


def main() -> int:
    args = _parse_args()
    if args.workers <= 0 or args.push_retries < 0:
        raise ValueError("--workers must be positive and --push-retries non-negative")
    if args.push:
        check_registry_auth(args.registry)
    args.build_root.mkdir(parents=True, exist_ok=True)
    if (args.build_root / "status.jsonl").exists():
        raise FileExistsError(f"batch already has status: {args.build_root}")
    batch = Batch(args.build_root)

    rows = _load_rows(args.dataset, args.start, args.count)
    specs = [
        make_verified_three_stage_spec(
            row,
            arca_base_image=args.arca_base_image,
            namespace=args.namespace,
            tag="latest",
            instance_tag=args.instance_tag,
            base_image_override=args.base_image_override,
        )
        for row in rows
    ]
    if len({spec.instance_image_key for spec in specs}) != len(specs):
        raise RuntimeError("instance image tags are not unique")

    for spec in specs:
        mirror = args.git_cache / f"{spec.repository_key}.git"
        if not (mirror / "HEAD").is_file():
            raise FileNotFoundError(f"missing bare git mirror: {mirror}")
        env_image = spec.env_image_key
        if args.env_registry_prefix and not env_image.startswith(
            args.env_registry_prefix
        ):
            env_image = f"{args.env_registry_prefix}{env_image}"
        subprocess.run(
            ["docker", "image", "inspect", env_image],
            check=True,
            stdout=subprocess.DEVNULL,
        )

    batch.emit(
        {
            "event": "batch_started",
            "count": len(specs),
            "start": args.start,
            "workers": args.workers,
            "dataset": str(args.dataset),
            "build_root": str(args.build_root),
            "push": args.push,
            "force_rebuild": True,
            "time": time.time(),
        }
    )
    batch_started = time.time()
    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {
            executor.submit(
                _build_one,
                batch,
                index,
                spec,
                args.git_cache,
                args.env_registry_prefix,
            ): spec
            for index, spec in enumerate(specs, start=1)
        }
        for future in as_completed(futures):
            results.append(future.result())
    build_finished = time.time()

    failures = [item for item in results if item["returncode"] != 0]
    built_images = [item["image"] for item in results if item["returncode"] == 0]
    push_results = []
    if args.push and built_images:
        batch.emit(
            {
                "event": "push_started",
                "count": len(built_images),
                "workers": args.workers,
                "retries": args.push_retries,
                "time": time.time(),
            }
        )
        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = [
                executor.submit(push_one, image, args.push_retries)
                for image in built_images
            ]
            for future in as_completed(futures):
                result = future.result()
                push_results.append(result)
                batch.emit(
                    {
                        "event": "pushed"
                        if result["returncode"] == 0
                        else "push_failed",
                        **result,
                        "time": time.time(),
                    }
                )
    push_failures = [item for item in push_results if item["returncode"] != 0]
    batch_finished = time.time()
    build_starts = [
        item["build_started"]
        for item in results
        if item.get("phase") == "build" and item.get("build_started") is not None
    ]
    build_ends = [
        item["build_finished"]
        for item in results
        if item.get("phase") == "build" and item.get("build_finished") is not None
    ]
    summary = {
        "count": len(specs),
        "workers": args.workers,
        "built": len(results) - len(failures),
        "build_failed": len(failures),
        "failure_images": [item["image"] for item in failures],
        "pushed": len(push_results) - len(push_failures),
        "push_failed": len(push_failures),
        "push_failure_images": [item["image"] for item in push_failures],
        "batch_wall_seconds": round(batch_finished - batch_started, 3),
        "build_wall_seconds": round(build_finished - batch_started, 3),
        "build_window_seconds": round(max(build_ends) - min(build_starts), 3)
        if build_starts and build_ends
        else 0.0,
        "build_seconds": round(
            sum(item.get("build_seconds", 0.0) for item in results), 3
        ),
        "push": args.push,
        "time": batch_finished,
    }
    (args.build_root / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n"
    )
    batch.emit({"event": "batch_finished", **summary})
    returncode = 1 if failures or push_failures else 0
    (args.build_root / "batch.exit").write_text(f"{returncode}\n")
    return returncode


if __name__ == "__main__":
    raise SystemExit(main())
