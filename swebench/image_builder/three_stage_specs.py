"""Historical SWE-bench Verified Python semantics adapted to bundled env files."""

from __future__ import annotations

from pathlib import Path

from swebench.image_builder.three_stage import ThreeStageImageSpec
from swebench.image_builder.three_stage_python_specs import (
    MAP_REPO_TO_INSTALL_PY,
    MAP_REPO_VERSION_TO_SPECS_PY,
)


_ALMALINUX_PRE_INSTALL_COMMANDS = {
    # The ARCA AlmaLinux base already has a usable UTF-8 locale.  Its DNF
    # repositories are deliberately unavailable during instance builds, so
    # Ubuntu-only locale provisioning cannot be translated to a DNF install.
    "apt-get update && apt-get install -y locales": "true",
    "echo 'en_US UTF-8' > /etc/locale.gen": "true",
    "locale-gen en_US.UTF-8": "true",
    "apt-get update && apt-get install -y graphviz": (
        "dnf --setopt=max_parallel_downloads=10 --disablerepo='epel*' "
        "install -y graphviz"
    ),
}

_MATPLOTLIB_WITH_QHULL = frozenset(
    ("3.0", "3.1", "3.2", "3.3", "3.4", "3.5", "3.6", "3.7", "3.8", "3.9")
)

_MATPLOTLIB_TEXLIVE_PACKAGES = (
    "texlive "
    "texlive-collection-fontsrecommended texlive-xetex texlive-luatex "
    "texlive-cm-super texlive-dvipng"
)

_ASTROPY_HELPERS = {
    "1.3": "1.3.1",
    "3.1": "3.2.1",
}


PYTHON_BASE_COMMANDS = (
    "sed -i "
    "'s#https://mirrors.aliyun.com/almalinux/#"
    "https://mirror.nju.edu.cn/almalinux/#g' "
    "/etc/yum.repos.d/almalinux*.repo",
    "dnf --setopt=max_parallel_downloads=10 "
    "--setopt=install_weak_deps=False "
    "--disablerepo='epel*' install -y "
    "gcc gcc-c++ make libffi-devel libtiff-devel",
    "test -x /opt/miniconda3/bin/conda",
)


def _verified_python_env_commands(repo: str) -> tuple[str, ...]:
    commands = (
        "export CONDA_PKGS_DIRS=/root/.conda/pkgs,/opt/miniconda3/pkgs",
        "cp -a /root/.conda/metadata/. /root/.conda/pkgs/",
        "conda config --system --append default_channels "
        "https://mirror.nju.edu.cn/anaconda/pkgs/main",
        "conda config --system --append default_channels "
        "https://mirror.nju.edu.cn/anaconda/pkgs/r",
        "conda config --system --set channel_alias "
        "https://mirror.nju.edu.cn/anaconda/cloud",
        "export CONDA_REPODATA_FNS=repodata.json",
        "export PIP_INDEX_URL=https://pypi.antfin-inc.com/simple/",
        "export PIP_DEFAULT_TIMEOUT=120",
        "test -f /root/.conda/metadata/.swebench-full-index-nju-v1 && "
        "echo CONDA_METADATA_CACHE_HIT",
        "conda env create --use-index-cache --file /tmp/environment.yml",
        "rm /tmp/environment.yml",
    )
    if repo == "matplotlib/matplotlib":
        # Install the superset of OS packages and conda packages needed by
        # all matplotlib versions in the env image so that every instance
        # derived from it inherits them without re-installing.
        return commands + (
            "dnf --enablerepo=crb --setopt=max_parallel_downloads=10 "
            "--disablerepo='epel*' install -y qhull-devel freetype-devel "
            f"pkgconf {_MATPLOTLIB_TEXLIVE_PACKAGES}",
            "CONDA_REPODATA_FNS=current_repodata.json "
            "conda install -n testbed -y --override-channels "
            "--repodata-fn current_repodata.json --channel conda-forge "
            "imagemagick ffmpeg",
        )
    return commands


def _matplotlib_pre_install_commands(version: str) -> tuple[str, ...]:
    """Matplotlib instance-stage prerequisites that depend on the checkout.

    OS packages (qhull-devel, texlive, etc.) and conda packages
    (imagemagick, ffmpeg) are installed in the env image so that all
    instances inherit them without re-installing.  Only checkout-dependent
    setup remains here.
    """
    commands: list[str] = []
    if version in _MATPLOTLIB_WITH_QHULL:
        commands.extend(
            (
                "curl -fsSL --retry 3 -o /tmp/jquery-ui-1.12.1.zip "
                "https://codeload.github.com/jquery/jquery-ui/zip/refs/tags/1.12.1",
                "mkdir -p lib/matplotlib/backends/web_backend && "
                "/opt/miniconda3/bin/python -c \"from zipfile import ZipFile; "
                "ZipFile('/tmp/jquery-ui-1.12.1.zip').extractall("
                "'lib/matplotlib/backends/web_backend')\" && "
                "rm /tmp/jquery-ui-1.12.1.zip",
            )
        )
    if version in _MATPLOTLIB_WITH_QHULL:
        commands.extend(
            (
                "printf '[libs]\\nsystem_freetype = true\\nsystem_qhull = true\\n' "
                "> /tmp/mplsetup.cfg",
                "export MPLSETUPCFG=/tmp/mplsetup.cfg",
            )
        )
    return tuple(commands)


def _verified_python_instance_commands(
    instance: dict, specs: dict
) -> tuple[str, ...]:
    repo = instance["repo"]
    version = instance["version"]
    base_commit = instance["base_commit"]
    commands = [
        "export PIP_INDEX_URL=https://pypi.antfin-inc.com/simple/",
        "export PIP_DEFAULT_TIMEOUT=120",
        "git clone --no-checkout /repo-mirror /testbed",
        "cd /testbed",
        f"git reset --hard {base_commit}",
        "git remote remove origin",
        "git config --global user.email setup@swebench.config",
        "git config --global user.name SWE-bench",
    ]
    repo_install = MAP_REPO_TO_INSTALL_PY.get(repo)
    if repo_install:
        commands.append(repo_install)
    if repo == "matplotlib/matplotlib":
        commands.extend(_matplotlib_pre_install_commands(version))
    else:
        commands.extend(
            _ALMALINUX_PRE_INSTALL_COMMANDS.get(command, command)
            for command in specs.get("pre_install", ())
        )
    if repo == "astropy/astropy" and version in _ASTROPY_HELPERS:
        commands.extend(
            (
                "PATH=/opt/miniconda3/envs/testbed/bin:$PATH "
                "python -m pip install --no-build-isolation "
                f"astropy-helpers=={_ASTROPY_HELPERS[version]}",
                "sed -i '/^auto_use = True$/s/True/False/' setup.cfg",
            )
        )
    if specs.get("install"):
        install = specs["install"]
        if repo == "astropy/astropy" and version in _ASTROPY_HELPERS:
            install = install.replace(
                "python -m pip install ", "python -m pip install --no-build-isolation "
            )
        commands.append(
            "PATH=/opt/miniconda3/envs/testbed/bin:$PATH " + install
        )
    commands.append("git commit --allow-empty -am SWE-bench")
    return tuple(commands)


def _environment_file(instance_id: str) -> Path:
    repo_key, issue = instance_id.rsplit("-", 1)
    path = (
        Path(__file__).parents[1]
        / "resources"
        / "swebench-og"
        / repo_key
        / issue
        / "environment.yml"
    )
    if not path.is_file():
        raise FileNotFoundError(f"missing three-stage environment resource: {path}")
    return path


def make_environment_resource_specs(
    *,
    arca_base_image: str,
    namespace: str | None = None,
    tag: str = "latest",
    claude_version: str = "2.1.220",
    base_image_override: str | None = None,
) -> list[ThreeStageImageSpec]:
    """Plan the bundled official Python environment resources without instances."""
    resources_root = Path(__file__).parents[1] / "resources" / "swebench-og"
    environment_files = sorted(resources_root.glob("*/*/environment.yml"))
    if not environment_files:
        raise FileNotFoundError(f"no environment resources found in {resources_root}")
    specs: list[ThreeStageImageSpec] = []
    for environment_file in environment_files:
        repo_key = environment_file.parents[1].name
        issue = environment_file.parent.name
        repo = repo_key.replace("__", "/")
        specs.append(
            ThreeStageImageSpec(
                instance_id=f"{repo_key}-{issue}",
                repo=repo,
                arch="amd64",
                base_commands=PYTHON_BASE_COMMANDS,
                env_commands=_verified_python_env_commands(repo),
                instance_commands=(),
                arca_base_image=arca_base_image,
                claude_version=claude_version,
                environment_file=environment_file,
                namespace=namespace,
                tag=tag,
                base_image_override=base_image_override,
            )
        )
    return specs


def make_verified_three_stage_spec(
    instance: dict,
    *,
    arca_base_image: str,
    namespace: str | None = None,
    tag: str = "latest",
    instance_tag: str | None = None,
    claude_version: str = "2.1.220",
    base_image_override: str | None = None,
) -> ThreeStageImageSpec:
    repo = instance["repo"]
    version = instance.get("version")
    if repo not in MAP_REPO_VERSION_TO_SPECS_PY:
        raise ValueError(
            "three-stage ARCA currently supports Verified Python repositories; "
            f"unsupported repo: {repo}"
        )
    try:
        specs = MAP_REPO_VERSION_TO_SPECS_PY[repo][version]
    except KeyError as exc:
        raise ValueError(f"unsupported Verified Python version: {repo}@{version}") from exc
    return ThreeStageImageSpec(
        instance_id=instance["instance_id"],
        repo=repo,
        arch="amd64",
        base_commands=PYTHON_BASE_COMMANDS,
        env_commands=_verified_python_env_commands(repo),
        instance_commands=_verified_python_instance_commands(instance, specs),
        arca_base_image=arca_base_image,
        claude_version=claude_version,
        environment_file=_environment_file(instance["instance_id"]),
        namespace=namespace,
        tag=tag,
        instance_tag=instance_tag,
        base_image_override=base_image_override,
    )
