# Docker Setup Guide

## Introduction

SWE-bench uses a Docker-based evaluation harness to ensure consistent, reproducible results across different platforms. This containerized approach eliminates environment discrepancies and provides isolated environments for each evaluation task.

## Prerequisites

Before setting up Docker for SWE-bench, ensure you have:

- Docker installed on your system ([Docker installation guide](https://docs.docker.com/engine/install/))
- For Linux users, follow the [post-installation steps](https://docs.docker.com/engine/install/linux-postinstall/)
- Sufficient disk space (at least 120GB free)
- Adequate system resources (16GB+ RAM recommended)

## Docker Installation

### macOS

1. Download and install Docker Desktop for Mac from the [official website](https://www.docker.com/products/docker-desktop)
2. Increase resource allocation in Docker Desktop settings:
   - Open Docker Desktop preferences
   - Go to Resources > Advanced
   - Allocate at least 8 CPUs and 16GB RAM
   - Set disk image size to at least 120GB

### Linux

1. Install Docker using your distribution's package manager or follow the [official guide](https://docs.docker.com/engine/install/)
2. Add your user to the docker group to run Docker without sudo:
   ```bash
   sudo groupadd docker
   sudo usermod -aG docker $USER
   newgrp docker  # Apply changes without logging out
   ```

### Windows

1. Install Docker Desktop for Windows from the [official website](https://www.docker.com/products/docker-desktop)
2. Ensure WSL 2 is installed and configured
3. Increase resource allocation in Docker Desktop settings:
   - Open Docker Desktop settings
   - Go to Resources > Advanced
   - Allocate at least 8 CPUs and 16GB RAM
   - Set disk image size to at least 120GB

## Testing Your Docker Installation

Verify your Docker installation with these commands:

```bash
# Check Docker version
docker --version

# Run a simple test container
docker run hello-world

# Check available disk space
docker system df
```

## Docker Resource Management

### Understanding SWE-bench's Docker Usage

The SWE-bench evaluation harness builds Docker images in three layers:

1. **Base image**: Common dependencies for all evaluations
2. **Environment images**: Python environments for different configurations (~60 images)
3. **Instance images**: Specific dependencies for each evaluation task

These images require significant disk space, so it's important to understand how to manage them.

### Building an ARCA Base Image

The ARCA `base` stage starts from the raw AlmaLinux image and adds the shared
runtime components used by later stages: Claude Code, Miniconda, and the common
system packages. The builder deduplicates the base stage, so one base image is
produced even though the bundled environment resources are used to derive the
specifications.

The Claude binary must be a standalone executable with the expected version, not
an npm launcher. The Miniconda installer must also be a local regular file. Set
`MINICONDA_INSTALLER` to the actual installer path on the build host before
running the command:

```bash
cd /personal/muchen/github/SWE-bench

export MINICONDA_INSTALLER=/path/to/Miniconda3-py311_23.11.0-2-Linux-x86_64.sh

python -m swebench.image_builder.prepare_images \
    --max_workers 1 \
    --force_rebuild true \
    --namespace asr.antgroup-inc.cn/arcaslimeagentrl \
    --tag latest \
    --dry_run false \
    --dockerfile_repo /personal/muchen/github/SWE-bench \
    --arca_base_image asr.antgroup-inc.cn/arca-default/linux_almalinux:1.0.0 \
    --stage base \
    --claude_binary /home/admin/model-csi/docker-data/base-assets/claude-2.1.220 \
    --miniconda_installer "$MINICONDA_INSTALLER"
```

The resulting image is expected to use the `sweb.base.python.amd64.<digest>:latest`
naming scheme, for example:

```text
asr.antgroup-inc.cn/arcaslimeagentrl/sweb.base.python.amd64.0e26acbfecbc:latest
```

The base build writes its context and log under
`logs/image_builder/three-stage/base/`. Before starting a rebuild, verify that
both input files exist and that the Claude binary reports the expected version.

### Building an ARCA Environment Image

The ARCA `env` stage must reuse an already-built base image. It first builds a shared
Conda metadata prewarm image and then builds the environment images from the
`environment.yml` resources bundled under `swebench/resources/swebench-og`.

The raw ARCA image is still passed through `--arca_base_image` because it is part of
the image specification. The actual parent for the `env` stage is selected by
`--base_image_override`; omitting it is an error.

Use the following command after the base image has been built and is available to
Docker Buildx:

```bash
cd /personal/muchen/github/SWE-bench

python -m swebench.image_builder.prepare_images \
    --max_workers 8 \
    --force_rebuild false \
    --namespace asr.antgroup-inc.cn/arcaslimeagentrl \
    --tag latest \
    --dry_run false \
    --dockerfile_repo /personal/muchen/github/SWE-bench \
    --arca_base_image asr.antgroup-inc.cn/arca-default/linux_almalinux:1.0.0 \
    --stage env \
    --base_image_override asr.antgroup-inc.cn/arcaslimeagentrl/sweb.base.python.amd64.0e26acbfecbc:latest
```

The command builds the shared metadata image first, followed by the missing
environment images. Build contexts and logs are written under
`logs/image_builder/three-stage/`, including the prewarm log at
`conda-metadata-prewarm-<digest>/build.log` and per-environment `build.log` files.

To inspect the generated plan without starting Docker builds, change
`--dry_run false` to `--dry_run true`. A dry run still requires the same
`--base_image_override`, because the parent image determines the environment image
names and the metadata prewarm image name.

The stage dispatch is implemented in `swebench/image_builder/prepare_images.py`;
the dependency ordering, metadata prewarm, and per-stage Buildx invocations are
implemented in `swebench/image_builder/three_stage.py`.

### Rebuilding an ARCA Instance Image

The `instance` stage does not build base or environment images. It requires an
existing base image (through `--base_image_override`), the corresponding env
image to be available to Docker Buildx, and a bare Git repository mirror for the
target repository. To rebuild the `sympy__sympy-24661` instance image on the
AIStudio workflow, run:

```bash
cd /personal/muchen/github/SWE-bench

python -m swebench.image_builder.prepare_images \
    --dataset_name /personal/muchen/code_agent_data/SWE-bench_Verified/data/test-00000-of-00001.parquet \
    --split test \
    --instance_ids sympy__sympy-24661 \
    --max_workers 1 \
    --force_rebuild true \
    --namespace asr.antgroup-inc.cn/arcaslimeagentrl \
    --tag latest \
    --instance_tag latest \
    --dry_run false \
    --dockerfile_repo /personal/muchen/github/SWE-bench \
    --arca_base_image asr.antgroup-inc.cn/arca-default/linux_almalinux:1.0.0 \
    --stage instance \
    --repo_mirror_root /home/admin/model-csi/docker-data/git-cache \
    --base_image_override asr.antgroup-inc.cn/arcaslimeagentrl/sweb.base.python.amd64.0e26acbfecbc:latest
```

The rebuilt image is loaded with the tag:

```text
asr.antgroup-inc.cn/arcaslimeagentrl/sweb.instance:sympy__sympy-24661-claude-code-2.1.220-latest
```

To build all 500 Verified instance images with the batch runner:

```bash
cd /personal/muchen/github/SWE-bench

python scripts/build_instance_batch.py \
    --dataset /personal/muchen/code_agent_data/SWE-bench_Verified/data/test-00000-of-00001.parquet \
    --start 0 \
    --count 500 \
    --workers 16 \
    --build-root /tmp/swebench-instance-batch-500-20260817 \
    --git-cache /home/admin/model-csi/docker-data/git-cache \
    --namespace asr.antgroup-inc.cn/arcaslimeagentrl \
    --instance-tag v1 \
    --arca-base-image asr.antgroup-inc.cn/arca-default/linux_almalinux:1.0.0 \
    --base-image-override asr.antgroup-inc.cn/arcaslimeagentrl/sweb.base.python.amd64.0e26acbfecbc:latest \
    --push
```

The batch runner writes `status.jsonl`, per-instance `build.log` files, `summary.json`, and `batch.exit` under `--build-root`. With `--push`, it pushes successfully built images to the registry using the same `v1` tags and retries failed pushes. Without `--push`, it only builds and loads images locally.

### Resource Management Commands

Useful commands for managing Docker resources:

```bash
# View Docker disk usage
docker system df

# Remove all stopped containers
docker container prune

# Remove dangling images (untagged)
docker image prune

# Remove all unused Docker objects (containers, images, networks, volumes)
docker system prune
```

## Cache Level Configuration

SWE-bench provides different caching options to balance speed vs. storage:

| Cache Level | Description | Storage Impact | Performance |
|-------------|-------------|----------------|------------|
| `none` | No image caching | Minimal (~120GB during run) | Slowest |
| `base` | Cache only base image | Minimal (~120GB during run) | Slow |
| `env` (default) | Cache base and environment images | Moderate (~100GB) | Moderate |
| `instance` | Cache all images | High (~2,000GB) | Fastest |

Set the cache level when running the evaluation:

```bash
python -m swebench.harness.run_evaluation \
    --predictions_path <path_to_predictions> \
    --cache_level env \
    --clean True
```

For most users, the default `env` setting provides a good balance between evaluation speed and disk usage.

## Performance Optimization

### Setting the Right Number of Workers

The optimal number of workers depends on your system resources:

- Use fewer than `min(0.75 * os.cpu_count(), 24)` workers
- For an 8-core machine, 6 workers is typically appropriate
- For a 16-core machine, 12 workers is typically appropriate

```bash
python -m swebench.harness.run_evaluation \
    --predictions_path <path_to_predictions> \
    --max_workers 8
```

Increasing worker count beyond your system's capabilities can actually slow down evaluation due to resource contention.

## Troubleshooting Docker Issues

### Common Problems and Solutions

1. **Insufficient disk space**:
   - Free up disk space or increase Docker Desktop's disk image size
   - Use `--cache_level=env` or `--cache_level=base` to reduce storage needs

2. **Docker build failures**:
   - Check network connectivity
   - Inspect build logs in `logs/build_images`

3. **Permission issues**:
   - Ensure your user is in the docker group (Linux)
   - Run with elevated privileges if necessary

4. **Slow evaluation times**:
   - Reduce the number of parallel workers
   - Check CPU and memory usage during evaluation
   - Consider using a more powerful machine

5. **Network-related issues**:
   - Check Docker network settings:
     ```bash
     docker network ls
     docker network inspect bridge
     ```

## Cleaning Up After Evaluation

To reclaim disk space after running evaluations:

```bash
# Remove all unused Docker resources
docker system prune -a

# Or for more control, remove specific resources
docker container prune  # Remove all stopped containers
docker image prune      # Remove unused images
```

You can also set `--clean=True` when running the evaluation to automatically clean up instance-specific resources. 
