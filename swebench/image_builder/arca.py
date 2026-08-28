"""ARCA compatibility helpers for the official instance-image builder."""

from __future__ import annotations

import re

from pathlib import Path


ARCA_BASE_IMAGE = "asr.antgroup-inc.cn/arca-default/linux_almalinux:1.0.0"
THETA_EGRESS_IP = "33.151.8.26"
THREE_STAGE_EGRESS_HOSTS = (
    f"github.com:{THETA_EGRESS_IP}",
    f"codeload.github.com:{THETA_EGRESS_IP}",
    f"mirrors.aliyun.com:{THETA_EGRESS_IP}",
    f"mirror.nju.edu.cn:{THETA_EGRESS_IP}",
)

_UBUNTU_PACKAGE_MAP = {
    "build-essential": ("gcc", "gcc-c++", "make"),
    "curl": ("curl",),
    "git": ("git",),
    "jq": ("jq",),
    "libffi-dev": ("libffi-devel",),
    "libtiff-dev": ("libtiff-devel",),
    "locales": ("glibc-langpack-en", "glibc-locale-source"),
    "locales-all": ("glibc-langpack-en", "glibc-locale-source"),
    "python-is-python3": (),
    "python3": ("python3",),
    "python3-pip": ("python3-pip",),
    "tzdata": ("tzdata",),
    "wget": ("wget",),
}

_APT_INSTALL = re.compile(
    r"RUN\s+apt(?:-get)?\s+update\s*&&\s*apt(?:-get)?\s+install\s+-y\s+"
    r"(?P<packages>.*?)(?:\s*&&\s*rm\s+-rf\s+/var/lib/apt/lists/\*)?"
    r"(?=\n[A-Z][A-Z0-9_]*\b|\Z)",
    re.DOTALL,
)
_UBUNTU_FROM = re.compile(
    r"^FROM(?:\s+(?P<platform>--platform=[^\s]+))?\s+ubuntu:[^\s]+\s*$",
    re.MULTILINE,
)


def buildx_command(
    image_name: str,
    dockerfile_path: Path,
    context_dir: Path,
    *,
    platform: str = "linux/amd64",
    nocache: bool = False,
    extra_hosts: tuple[str, ...] = (),
    build_contexts: tuple[str, ...] = (),
) -> list[str]:
    """Return the local-image Buildx invocation used by the image builder."""
    command = [
        "docker",
        "buildx",
        "build",
        "--network=host",
        *[f"--add-host={host}" for host in extra_hosts],
        *[f"--build-context={context}" for context in build_contexts],
        f"--platform={platform}",
        f"--tag={image_name}",
        f"--file={dockerfile_path}",
        "--progress=plain",
        "--load",
    ]
    if nocache:
        command.append("--no-cache")
    command.append(str(context_dir))
    return command


def three_stage_gateway_hosts(extra_hosts: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Return the ARCA egress mappings required by three-stage builds."""
    return tuple(dict.fromkeys((*THREE_STAGE_EGRESS_HOSTS, *extra_hosts)))


def _translate_apt_install(match: re.Match[str]) -> str:
    package_text = re.sub(
        r"\s*&&\s*rm\s+-rf\s+/var/lib/apt/lists/\*\s*$",
        "",
        match.group("packages"),
    )
    packages = [token for token in package_text.replace("\\", " ").split() if token]
    translated: list[str] = []
    unmapped: list[str] = []
    for package in packages:
        mapped = _UBUNTU_PACKAGE_MAP.get(package)
        if mapped is None:
            unmapped.append(package)
        else:
            translated.extend(mapped)
    if unmapped:
        raise ValueError(f"unmapped Ubuntu packages: {', '.join(unmapped)}")
    return "RUN dnf install -y " + " ".join(dict.fromkeys(translated))


def transform_dockerfile(dockerfile: str, *, arca_base_image: str = ARCA_BASE_IMAGE) -> str:
    """Convert supported official Ubuntu base instructions to ARCA AlmaLinux.

    The converter intentionally fails for an unknown Ubuntu package so an
    instance cannot silently lose a system dependency.
    """
    transformed, replacements = _UBUNTU_FROM.subn(
        lambda match: "FROM "
        + (f"{match.group('platform')} " if match.group("platform") else "")
        + arca_base_image
        + "\nUSER root",
        dockerfile,
        count=1,
    )
    if replacements == 0:
        raise ValueError("expected an Ubuntu base image in Dockerfile")
    transformed = _APT_INSTALL.sub(_translate_apt_install, transformed)
    transformed = re.sub(
        r"RUN\s+adduser\s+--disabled-password\s+--gecos\s+['\"][^'\"]*['\"]\s+(\S+)",
        r"RUN useradd -m \1",
        transformed,
    )
    return transformed
