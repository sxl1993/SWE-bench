import docker
import os
import re
import resource
import subprocess
import tempfile

from argparse import ArgumentParser
from contextlib import contextmanager
from pathlib import Path

from swebench.image_builder.image_spec import get_image_specs_from_dataset
from swebench.image_builder.docker_build import build_instance_images
from swebench.image_builder.docker_utils import list_images
from swebench.harness.utils import load_swebench_dataset, str2bool, optional_str
from swebench.image_builder.arca import transform_dockerfile

DOCKERFILES_SUBDIR = Path("src") / "dockerfiles"
STAGE_SEQUENCES = {
    "base": ("base",),
    "env": ("env",),
    "instance": ("instance",),
    "all": ("base", "env", "instance"),
}


def resolve_build_stages(stage: str) -> tuple[str, ...]:
    """Resolve one supported stage mode to the builder's ordered stages."""
    try:
        return STAGE_SEQUENCES[stage]
    except KeyError as error:
        choices = ", ".join(STAGE_SEQUENCES)
        raise ValueError(f"--stage must be one of: {choices}") from error


def load_dockerfiles_from_dir(dockerfiles_dir: Path) -> dict[str, str]:
    """
    Load Dockerfiles from a flat directory.

    Expects structure: dockerfiles_dir/<instance_id>.Dockerfile

        Args:
        dockerfiles_dir: Path to directory containing <instance_id>.Dockerfile files.
    Returns:
        Dict mapping instance_id to Dockerfile content.
    """
    dockerfiles = {}
    if not dockerfiles_dir.exists():
        raise FileNotFoundError(f"Dockerfiles directory not found: {dockerfiles_dir}")
    for dockerfile_path in dockerfiles_dir.glob("*.Dockerfile"):
        instance_id = dockerfile_path.name.removesuffix(".Dockerfile")
        dockerfiles[instance_id] = dockerfile_path.read_text()
    return dockerfiles


def _is_github_ref(dockerfile_repo: str) -> bool:
    """Check if the dockerfile_repo is a GitHub reference (not a local path)."""
    if re.match(r"^https?://github\.com/", dockerfile_repo):
        return True
    if re.match(r"^[\w.-]+/[\w.-]+$", dockerfile_repo) and not Path(dockerfile_repo).is_dir():
        return True
    return False


def _github_ref_to_urls(dockerfile_repo: str) -> list[str]:
    """Convert a GitHub reference to clone URLs (SSH first, then HTTPS fallback)."""
    if re.match(r"^https?://github\.com/", dockerfile_repo):
        # Extract owner/repo from URL
        match = re.match(r"^https?://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/?$", dockerfile_repo)
        if not match:
            return [dockerfile_repo.rstrip("/") + ".git"]
        owner_repo = match.group(1)
    else:
        owner_repo = dockerfile_repo
    return [
        f"git@github.com:{owner_repo}.git",
        f"https://github.com/{owner_repo}.git",
    ]


@contextmanager
def resolve_dockerfile_repo(dockerfile_repo: str):
    """
    Resolve a dockerfile repo reference to a local path.

    Accepts:
        - A local directory path (used directly)
        - A GitHub repo in "owner/repo" format
        - A GitHub URL like "https://github.com/owner/repo"

    Yields the local Path to the repo root.
    """
    if not _is_github_ref(dockerfile_repo):
        repo_path = Path(dockerfile_repo)
        if not repo_path.is_dir():
            raise FileNotFoundError(f"Local dockerfile repo not found: {dockerfile_repo}")
        yield repo_path
        return

    clone_urls = _github_ref_to_urls(dockerfile_repo)
    with tempfile.TemporaryDirectory() as tmpdir:
        for i, clone_url in enumerate(clone_urls):
            print(f"Cloning dockerfile repo from {clone_url}...")
            result = subprocess.run(
                ["git", "clone", "--depth", "1", clone_url, tmpdir],
                capture_output=True,
                text=True,
            )
            if result.returncode == 0:
                break
            if i < len(clone_urls) - 1:
                print(f"Clone failed, trying next URL...")
            else:
                raise RuntimeError(
                    f"Failed to clone dockerfile repo. Last error:\n{result.stderr}"
                )
        yield Path(tmpdir)


def filter_image_specs(
    image_specs: list,
    client: docker.DockerClient,
    force_rebuild: bool,
):
    """
    Filter the dataset to only include instances that need to be built.
    """
    existing_images = list_images(client)
    data_to_build = []

    for spec in image_specs:
        if force_rebuild:
            data_to_build.append(spec)
        elif spec.name not in existing_images:
            data_to_build.append(spec)

    return data_to_build


def _list_local_image_names() -> set[str]:
    """List local tags without the Docker SDK's blocking image enumeration."""
    result = subprocess.run(
        ["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"],
        check=True,
        capture_output=True,
        text=True,
    )
    return set(result.stdout.splitlines())


def main(
    dataset_name,
    split,
    instance_ids,
    max_workers,
    force_rebuild,
    open_file_limit,
    namespace,
    tag,
    instance_tag,
    dry_run,
    dockerfile_repo,
    arca_base_image,
    stage=None,
    claude_binary=None,
    miniconda_installer=None,
    ca_cert=None,
    repo_mirror_root=None,
    base_image_override=None,
):
    """
    Build Docker images for the specified instances.

    Args:
        dataset_name (str): Name of the HuggingFace dataset.
        split (str): Dataset split to use.
        instance_ids (list): List of instance IDs to build.
        max_workers (int): Number of workers for parallel processing.
        force_rebuild (bool): Whether to force rebuild all images.
        open_file_limit (int): Open file limit.
        namespace (str): Docker registry namespace.
        tag (str): Docker image tag.
        dry_run (bool): If True, create docker files and build contexts but don't build images.
        dockerfile_repo (str): Dockerfile repo reference — a local path, GitHub "owner/repo", or GitHub URL.
        base_image_override (str): Explicit parent image used to derive env and instance image names.
    """
    # Set open file limit
    resource.setrlimit(resource.RLIMIT_NOFILE, (open_file_limit, open_file_limit))
    if stage is not None:
        stages = resolve_build_stages(stage)
        if not arca_base_image:
            raise ValueError("--stage requires --arca-base-image")
        if "base" in stages and not miniconda_installer:
            raise ValueError("base stage requires --miniconda-installer")
        if "base" in stages and not claude_binary:
            raise ValueError("base stage requires --claude-binary")
        if stage == "env" and not base_image_override:
            raise ValueError(
                "env stage requires --base_image_override pointing to a built base image"
            )
        from swebench.image_builder.arca import three_stage_gateway_hosts
        from swebench.image_builder.constants import IMAGE_BUILDER_LOG_DIR
        from swebench.image_builder.three_stage import build_three_stage_images
        from swebench.image_builder.three_stage_specs import (
            make_verified_three_stage_spec,
        )
        from dataclasses import replace

        parent_image_override = base_image_override
        if stage == "instance" and parent_image_override is None:
            parent_image_override = arca_base_image

        if stage in {"base", "env"}:
            from swebench.image_builder.three_stage_specs import (
                make_environment_resource_specs,
            )

            specs = make_environment_resource_specs(
                arca_base_image=arca_base_image,
                namespace=namespace,
                tag=tag,
                base_image_override=parent_image_override,
            )
        else:
            dataset = load_swebench_dataset(
                dataset_name, split, instance_ids=instance_ids
            )
            specs = [
                make_verified_three_stage_spec(
                    instance,
                    arca_base_image=arca_base_image,
                    namespace=namespace,
                    tag=tag,
                    instance_tag=instance_tag,
                    base_image_override=parent_image_override,
                )
                for instance in dataset
            ]
        existing_images = set() if force_rebuild else _list_local_image_names()
        if ca_cert:
            specs = [replace(spec, ca_cert=Path(ca_cert)) for spec in specs]
        mirror_root = Path(repo_mirror_root) if repo_mirror_root else None
        builds = build_three_stage_images(
            specs,
            build_root=IMAGE_BUILDER_LOG_DIR / "three-stage",
            claude_binary=Path(claude_binary or "/nonexistent/claude"),
            miniconda_installer=Path(miniconda_installer or "/nonexistent/miniconda.sh"),
            existing_images=existing_images,
            extra_hosts=three_stage_gateway_hosts(
                tuple(
                    host
                    for host in os.environ.get(
                        "SWEBENCH_BUILDX_ADD_HOSTS", ""
                    ).split(",")
                    if host
                )
            ),
            stages=stages,
            dry_run=dry_run,
            nocache=force_rebuild,
            ca_cert=Path(ca_cert) if ca_cert else None,
            repo_mirror_root=mirror_root,
            max_workers=max_workers,
        )
        print(
            f"Prepared {len(builds)} three-stage image build(s): "
            + ", ".join(build.stage for build in builds)
        )
        return 0

    client = docker.from_env(timeout=600)

    # Load pre-generated dockerfiles
    with resolve_dockerfile_repo(dockerfile_repo) as repo_path:
        dockerfiles_dir = repo_path / DOCKERFILES_SUBDIR
        dockerfiles = load_dockerfiles_from_dir(dockerfiles_dir)
    if arca_base_image:
        dockerfiles = {
            instance_id: transform_dockerfile(dockerfile, arca_base_image=arca_base_image)
            for instance_id, dockerfile in dockerfiles.items()
        }

    # Load dataset and create image specs
    dataset = load_swebench_dataset(dataset_name, split, instance_ids=instance_ids)
    image_specs = get_image_specs_from_dataset(dataset, dockerfiles, namespace, tag)
    image_specs = filter_image_specs(image_specs, client, force_rebuild)

    if len(image_specs) == 0:
        print("All images exist. Nothing left to build.")
        return 0

    if dry_run:
        print(
            f"DRY RUN MODE: Creating build contexts for {len(image_specs)} images (no actual builds will be performed)"
        )

    # Build images for remaining instances
    successful, failed = build_instance_images(
        client=client,
        image_specs=image_specs,
        force_rebuild=force_rebuild,
        max_workers=max_workers,
        dry_run=dry_run,
    )
    if dry_run:
        print(f"Successfully created build contexts for {len(successful)} images")
        if len(failed) > 0:
            print(f"Failed to create build contexts for {len(failed)} images")
    else:
        print(f"Successfully built {len(successful)} images")
        if len(failed) > 0:
            print(f"Failed to build {len(failed)} images")


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument(
        "--dataset_name",
        type=str,
        default="SWE-bench/SWE-bench_Verified",
        help="Name of the dataset to use",
    )
    parser.add_argument("--split", type=str, default="test", help="Split to use")
    parser.add_argument(
        "--instance_ids",
        nargs="+",
        type=str,
        help="Instance IDs to run (space separated)",
    )
    parser.add_argument(
        "--max_workers", type=int, default=4, help="Max workers for parallel processing"
    )
    parser.add_argument(
        "--force_rebuild", type=str2bool, default=False, help="Force rebuild images"
    )
    parser.add_argument(
        "--open_file_limit", type=int, default=8192, help="Open file limit"
    )
    parser.add_argument(
        "--namespace",
        type=optional_str,
        default=None,
        help="Image namespace; base images use namespace/image:tag (default: None)",
    )
    parser.add_argument(
        "--tag", type=str, default="latest", help="Tag to use for the images"
    )
    parser.add_argument(
        "--dry_run",
        type=str2bool,
        default=False,
        help="Create docker files and build contexts but don't build images",
    )
    parser.add_argument(
        "--dockerfile_repo",
        type=str,
        required=True,
        help="Dockerfile repo: local path, GitHub 'owner/repo', or 'https://github.com/owner/repo'",
    )
    parser.add_argument(
        "--arca_base_image",
        type=optional_str,
        default=None,
        help="Transform supported Ubuntu Dockerfiles to this ARCA AlmaLinux base image",
    )
    parser.add_argument("--instance_tag", type=optional_str, default=None)
    parser.add_argument("--stage", choices=tuple(STAGE_SEQUENCES), default=None)
    parser.add_argument("--claude_binary", type=optional_str, default=None)
    parser.add_argument("--miniconda_installer", type=optional_str, default=None)
    parser.add_argument("--ca_cert", type=optional_str, default=None)
    parser.add_argument("--repo_mirror_root", type=optional_str, default=None)
    parser.add_argument(
        "--base_image_override",
        type=optional_str,
        default=None,
        help="Explicit parent image for derived environment and instance images",
    )
    args = parser.parse_args()
    main(**vars(args))
