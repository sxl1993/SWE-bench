"""Explicit base, environment, and instance image specifications."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from swebench.image_builder.arca import buildx_command


Stage = Literal["base", "env", "instance"]

_ARCA_RUNTIME_PATH_PREFIX = "/opt/python/bin:/opt/miniconda3/bin:/usr/local/bin"


def _digest(parts: tuple[str, ...], length: int) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:length]


def _run(commands: tuple[str, ...], prefix: str = "") -> str:
    if not commands:
        return ""
    return "RUN " + prefix + " && \\\n    ".join(commands) + "\n"


def _env_runs(commands: tuple[str, ...]) -> str:
    """Render env commands with inherited metadata and private package caches."""
    conda_cache = (
        "--mount=type=cache,id=swebench-conda-pkgs-v1,"
        "target=/root/.conda/pkgs,sharing=private "
    )
    dnf_cache = (
        "--mount=type=cache,id=swebench-dnf-v1,"
        "target=/var/cache/dnf,sharing=locked "
    )
    runs: list[str] = []
    group: list[str] = []
    group_uses_dnf = False
    for command in commands:
        uses_dnf = command.lstrip().startswith("dnf ")
        if group and uses_dnf != group_uses_dnf:
            runs.append(_run(tuple(group), dnf_cache if group_uses_dnf else conda_cache))
            group = []
        group.append(command)
        group_uses_dnf = uses_dnf
    if group:
        runs.append(_run(tuple(group), dnf_cache if group_uses_dnf else conda_cache))
    return "".join(runs)


def _conda_metadata_prewarm_dockerfile(base_image: str, platform: str) -> str:
    return (
        f"FROM --platform={platform} {base_image}\n"
        "USER root\n"
        "RUN "
        "export CONDA_PKGS_DIRS=/root/.conda/metadata && \\\n+    conda config --system --append default_channels "
        "https://mirror.nju.edu.cn/anaconda/pkgs/main && \\\n+    conda config --system --append default_channels "
        "https://mirror.nju.edu.cn/anaconda/pkgs/r && \\\n+    conda config --system --set channel_alias "
        "https://mirror.nju.edu.cn/anaconda/cloud && \\\n+    export CONDA_REPODATA_FNS=repodata.json && \\\n+    if test -f /root/.conda/metadata/.swebench-full-index-nju-v1; then \\\n+        echo CONDA_METADATA_CACHE_HIT; \\\n+    else \\\n+        echo CONDA_METADATA_CACHE_MISS && \\\n+        conda search --override-channels --channel defaults "
        "--channel conda-forge --platform linux-64 "
        "--repodata-fn repodata.json --json python >/dev/null && \\\n+        touch /root/.conda/metadata/.swebench-full-index-nju-v1 && \\\n+        echo CONDA_METADATA_CACHE_READY; \\\n+    fi\n"
        "USER admin\n"
    ).replace("\n+", "\n")


@dataclass(frozen=True)
class StageBuild:
    stage: Stage
    image_name: str
    dockerfile: str
    instance_id: str


@dataclass(frozen=True)
class ThreeStageImageSpec:
    instance_id: str
    repo: str
    arch: str
    base_commands: tuple[str, ...]
    env_commands: tuple[str, ...]
    instance_commands: tuple[str, ...]
    arca_base_image: str
    claude_version: str
    environment_file: Path | None
    ca_cert: Path | None = None
    runtime_family: str = "python"
    namespace: str | None = None
    tag: str = "latest"
    instance_tag: str | None = None
    base_image_override: str | None = None

    @property
    def platform(self) -> str:
        if self.arch == "amd64":
            return "linux/amd64"
        if self.arch == "arm64":
            return "linux/arm64/v8"
        raise ValueError(f"unsupported architecture: {self.arch}")

    @property
    def repository_key(self) -> str:
        return self.repo.lower().replace("/", "_").replace("__", "_")

    @property
    def base_image_key(self) -> str:
        digest = _digest(
            (
                self.arca_base_image,
                self.runtime_family,
                self.arch,
                self.claude_version,
                str(self.ca_cert) if self.ca_cert else "",
                _ARCA_RUNTIME_PATH_PREFIX,
                *self.base_commands,
            ),
            12,
        )
        image_name = f"sweb.base.{self.runtime_family}.{self.arch}.{digest}:{self.tag}"
        if self.namespace:
            image_name = f"{self.namespace}/{image_name}"
        return image_name

    @property
    def env_image_key(self) -> str:
        environment_digest = (
            hashlib.sha256(self.environment_file.read_bytes()).hexdigest()
            if self.environment_file
            else ""
        )
        digest = _digest(
            (
                self.conda_metadata_image_key,
                environment_digest,
                *self.env_commands,
            ),
            22,
        )
        image_name = f"sweb.env.{self.repository_key}.{self.arch}.{digest}:{self.tag}"
        if self.namespace:
            image_name = f"{self.namespace}/{image_name}"
        return image_name

    @property
    def env_parent_image_key(self) -> str:
        return self.base_image_override or self.base_image_key

    @property
    def conda_metadata_image_key(self) -> str:
        """Stable parent produced by the shared Conda metadata prewarm stage."""
        digest = _digest((self.env_parent_image_key,), 12)
        return f"sweb.conda.metadata.prewarm.{digest}:latest"

    @property
    def instance_image_key(self) -> str:
        if self.namespace:
            return (
                f"{self.namespace}/sweb.instance:{self.instance_id.lower()}-"
                f"claude-code-{self.claude_version}-{self.instance_tag or self.tag}"
            )
        return f"sweb.eval.{self.arch}.{self.instance_id.lower()}:{self.tag}"

    @property
    def base_dockerfile(self) -> str:
        ca_cert_lines = ""
        if self.ca_cert is not None:
            ca_cert_lines = (
                "COPY ca-certificates/nautilus-swg-ca.crt /etc/pki/ca-trust/source/anchors/nautilus-swg-ca.crt\n"
                "RUN update-ca-trust\n"
                "ENV SSL_CERT_FILE=/etc/pki/tls/certs/ca-bundle.crt\n"
                "ENV REQUESTS_CA_BUNDLE=/etc/pki/tls/certs/ca-bundle.crt\n"
            )
        return (
            f"FROM --platform={self.platform} {self.arca_base_image}\n"
            "USER root\n"
            "COPY claude-code/claude /usr/local/bin/claude\n"
            "COPY miniconda.sh /tmp/miniconda.sh\n"
            + ca_cert_lines
            + "ENV PATH=/usr/local/bin:${PATH}\n"
            "RUN chmod 0755 /usr/local/bin/claude && \\\n"
            f'    test "$(/usr/local/bin/claude --version)" = "{self.claude_version} (Claude Code)"\n'
            "RUN bash /tmp/miniconda.sh -b -p /opt/miniconda3 && rm /tmp/miniconda.sh\n"
            f"ENV PATH={_ARCA_RUNTIME_PATH_PREFIX}:${{PATH}}\n"
            + _run(
                self.base_commands,
                "--mount=type=cache,id=swebench-dnf-v1,"
                "target=/var/cache/dnf,sharing=locked ",
            )
            + "USER admin\n"
        )

    @property
    def env_dockerfile(self) -> str:
        return (
            f"FROM --platform={self.platform} {self.conda_metadata_image_key}\n"
            "USER root\n"
            + ("COPY environment.yml /tmp/environment.yml\n" if self.environment_file else "")
            + _env_runs(self.env_commands)
            + "WORKDIR /testbed\n"
            + "USER admin\n"
        )

    @property
    def instance_dockerfile(self) -> str:
        return (
            f"FROM --platform={self.platform} {self.env_image_key}\n"
            "USER root\n"
            + _run(
                self.instance_commands,
                "--mount=type=bind,from=repo_mirror,"
                "target=/repo-mirror,ro "
                "--mount=type=cache,id=swebench-pip-v1,"
                "target=/root/.cache/pip ",
            )
            + "RUN chown -R admin:admin /testbed\n"
            + "WORKDIR /testbed\n"
            + "USER admin\n"
        )


def plan_three_stage_builds(
    specs: list[ThreeStageImageSpec],
    existing_images: set[str],
    stages: tuple[Stage, ...] = ("base", "env", "instance"),
) -> list[StageBuild]:
    """Return a dependency-ordered build plan with shared stages deduplicated."""
    planned: list[StageBuild] = []
    seen = set(existing_images)
    for stage in stages:
        for spec in specs:
            image_name = getattr(spec, f"{stage}_image_key")
            if image_name in seen:
                continue
            planned.append(
                StageBuild(
                    stage=stage,
                    image_name=image_name,
                    dockerfile=getattr(spec, f"{stage}_dockerfile"),
                    instance_id=spec.instance_id,
                )
            )
            seen.add(image_name)
    return planned


def prepare_stage_context(
    build: StageBuild,
    context_dir: Path,
    *,
    claude_binary: Path,
    miniconda_installer: Path,
    environment_file: Path | None,
    ca_cert: Path | None = None,
) -> Path:
    """Materialize exactly the assets owned by one build stage."""
    context_dir.mkdir(parents=True, exist_ok=True)
    (context_dir / "Dockerfile").write_text(build.dockerfile)
    if build.stage == "base":
        if not claude_binary.is_file():
            raise FileNotFoundError(f"Claude binary not found: {claude_binary}")
        if not miniconda_installer.is_file():
            raise FileNotFoundError(
                f"Miniconda installer not found: {miniconda_installer}"
            )
        claude_target = context_dir / "claude-code" / "claude"
        claude_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(claude_binary, claude_target)
        shutil.copy2(miniconda_installer, context_dir / "miniconda.sh")
        if ca_cert is not None:
            if not ca_cert.is_file():
                raise FileNotFoundError(f"CA certificate not found: {ca_cert}")
            ca_cert_target = context_dir / "ca-certificates" / "nautilus-swg-ca.crt"
            ca_cert_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ca_cert, ca_cert_target)
    elif build.stage == "env":
        if environment_file is None or not environment_file.is_file():
            raise FileNotFoundError(
                f"environment.yml not found for {build.instance_id}: {environment_file}"
            )
        shutil.copy2(environment_file, context_dir / "environment.yml")
    return context_dir


def build_three_stage_images(
    specs: list[ThreeStageImageSpec],
    *,
    build_root: Path,
    claude_binary: Path,
    miniconda_installer: Path,
    existing_images: set[str],
    extra_hosts: tuple[str, ...] = (),
    stages: tuple[Stage, ...] = ("base", "env", "instance"),
    dry_run: bool = False,
    nocache: bool = False,
    ca_cert: Path | None = None,
    repo_mirror_root: Path | None = None,
    max_workers: int = 1,
) -> list[StageBuild]:
    """Build every missing layer in dependency order."""
    if max_workers < 1:
        raise ValueError("max_workers must be at least 1")
    plan = plan_three_stage_builds(specs, existing_images, stages)

    def prewarm_conda_metadata() -> str:
        base_images = {spec.env_parent_image_key for spec in specs}
        if len(base_images) != 1:
            raise ValueError("env builds must share one base image for metadata prewarm")
        base_image = next(iter(base_images))
        prewarm_images = {spec.conda_metadata_image_key for spec in specs}
        if len(prewarm_images) != 1:
            raise AssertionError("shared env parent produced inconsistent metadata images")
        image_name = next(iter(prewarm_images))
        digest = _digest((base_image,), 12)
        context_dir = build_root / f"conda-metadata-prewarm-{digest}"
        context_dir.mkdir(parents=True, exist_ok=True)
        dockerfile_path = context_dir / "Dockerfile"
        dockerfile_path.write_text(
            _conda_metadata_prewarm_dockerfile(base_image, "linux/amd64")
        )
        log_path = context_dir / "build.log"
        command = buildx_command(
            image_name=image_name,
            dockerfile_path=dockerfile_path,
            context_dir=context_dir,
            platform="linux/amd64",
            nocache=nocache,
            extra_hosts=extra_hosts,
        )
        with log_path.open("w") as log_file:
            result = subprocess.run(
                command,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                text=True,
            )
        if result.returncode != 0:
            raise RuntimeError(f"failed to prewarm Conda metadata; log: {log_path}")
        return image_name

    environment_files = {
        spec.env_image_key: spec.environment_file for spec in specs
    }
    repositories = {spec.instance_image_key: spec.repository_key for spec in specs}

    def build_one(build: StageBuild, suffix: str) -> None:
        if build.stage == "instance" and repo_mirror_root is None and not dry_run:
            raise ValueError("instance builds require repo_mirror_root")
        if build.stage == "instance" and repo_mirror_root is not None:
            mirror = repo_mirror_root / f"{repositories[build.image_name]}.git"
            if not mirror.is_dir():
                raise FileNotFoundError(
                    f"repository mirror not found for {build.instance_id}: {mirror}"
                )
        print(f"Building {build.stage} image {build.image_name}", flush=True)
        context_dir = build_root / f"{build.stage}{suffix}"
        environment_file = (
            environment_files.get(build.image_name) if build.stage == "env" else None
        )
        prepare_stage_context(
            build,
            context_dir,
            claude_binary=claude_binary,
            miniconda_installer=miniconda_installer,
            environment_file=environment_file,
            ca_cert=ca_cert,
        )
        if dry_run:
            return
        log_path = context_dir / "build.log"
        command = buildx_command(
            image_name=build.image_name,
            dockerfile_path=context_dir / "Dockerfile",
            context_dir=context_dir,
            platform="linux/amd64",
            nocache=nocache,
            extra_hosts=extra_hosts,
            build_contexts=(
                (f"repo_mirror={repo_mirror_root / (repositories[build.image_name] + '.git')}",)
                if build.stage == "instance" and repo_mirror_root is not None
                else ()
            ),
        )
        with log_path.open("w") as log_file:
            result = subprocess.run(
                command,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                text=True,
            )
        if result.returncode != 0:
            raise RuntimeError(
                f"failed to build {build.stage} image {build.image_name}; log: {log_path}"
            )
        print(f"Built {build.stage} image {build.image_name}", flush=True)

    for stage in stages:
        stage_builds = [build for build in plan if build.stage == stage]
        if stage == "env" and stage_builds and not dry_run:
            prewarm_conda_metadata()
        indexed_builds = [
            (build, "" if index == 1 else f"-{index}")
            for index, build in enumerate(stage_builds, start=1)
        ]
        workers = min(max_workers, len(indexed_builds)) or 1
        if workers == 1:
            for build, suffix in indexed_builds:
                build_one(build, suffix)
        else:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = [
                    executor.submit(build_one, build, suffix)
                    for build, suffix in indexed_builds
                ]
                for future in futures:
                    future.result()
    return plan
