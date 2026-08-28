import pytest


pytest.importorskip("docker")

from swebench.image_builder.three_stage_specs import (  # noqa: E402
    make_environment_resource_specs,
    make_verified_three_stage_spec,
)


_BUILT_BASE_IMAGE = (
    "asr.antgroup-inc.cn/arcaslimeagentrl/"
    "sweb.base.python.amd64.0e26acbfecbc:latest"
)
_ASTROPY_12907 = {
    "instance_id": "astropy__astropy-12907",
    "repo": "astropy/astropy",
    "version": "4.3",
    "base_commit": "d16bfe05a744909de4b27f5875fe0d4ed41ce607",
}


def test_instance_reuses_explicit_environment_parent_image():
    arca_base_image = "asr.antgroup-inc.cn/arca-default/linux_almalinux:1.0.0"

    instance_spec = make_verified_three_stage_spec(
        _ASTROPY_12907,
        arca_base_image=arca_base_image,
        namespace="asr.antgroup-inc.cn/arcaslimeagentrl",
        base_image_override=_BUILT_BASE_IMAGE,
    )
    environment_spec = next(
        spec
        for spec in make_environment_resource_specs(
            arca_base_image=arca_base_image,
            namespace="asr.antgroup-inc.cn/arcaslimeagentrl",
            base_image_override=_BUILT_BASE_IMAGE,
        )
        if spec.instance_id == _ASTROPY_12907["instance_id"]
    )

    assert instance_spec.env_parent_image_key == _BUILT_BASE_IMAGE
    assert (
        instance_spec.conda_metadata_image_key
        == "sweb.conda.metadata.prewarm.bad4dbe7d8e8:latest"
    )
    assert instance_spec.env_image_key == environment_spec.env_image_key
    assert (
        instance_spec.env_image_key
        == "asr.antgroup-inc.cn/arcaslimeagentrl/"
        "sweb.env.astropy_astropy.amd64.2d2e71071be842becfe8d9:latest"
    )
    assert (
        instance_spec.instance_image_key
        == "asr.antgroup-inc.cn/arcaslimeagentrl/"
        "sweb.instance:astropy__astropy-12907-claude-code-2.1.220-latest"
    )
    assert instance_spec.instance_dockerfile.startswith(
        "FROM --platform=linux/amd64 " + instance_spec.env_image_key + "\n"
    )
    assert "USER root\nRUN " in instance_spec.instance_dockerfile
    assert instance_spec.instance_dockerfile.endswith("WORKDIR /testbed\nUSER admin\n")


def test_instance_stage_defaults_to_the_supplied_built_base(monkeypatch):
    from swebench.image_builder import prepare_images
    from swebench.image_builder import three_stage

    captured = {}

    monkeypatch.setattr(
        prepare_images, "load_swebench_dataset", lambda *args, **kwargs: [_ASTROPY_12907]
    )
    monkeypatch.setattr(prepare_images, "_list_local_image_names", lambda: set())

    def capture_build(specs, **kwargs):
        captured["spec"] = specs[0]
        return []

    monkeypatch.setattr(three_stage, "build_three_stage_images", capture_build)

    prepare_images.main(
        dataset_name="unused",
        split="test",
        instance_ids=None,
        max_workers=1,
        force_rebuild=False,
        open_file_limit=8192,
        namespace="asr.antgroup-inc.cn/arcaslimeagentrl",
        tag="latest",
        instance_tag=None,
        dry_run=True,
        dockerfile_repo="unused",
        arca_base_image=_BUILT_BASE_IMAGE,
        stage="instance",
    )

    assert captured["spec"].env_parent_image_key == _BUILT_BASE_IMAGE
    assert captured["spec"].env_image_key.endswith(".2d2e71071be842becfe8d9:latest")


def test_env_stage_requires_a_built_base_image():
    from swebench.image_builder import prepare_images

    with pytest.raises(ValueError, match="env stage requires --base_image_override"):
        prepare_images.main(
            dataset_name="unused",
            split="test",
            instance_ids=None,
            max_workers=1,
            force_rebuild=False,
            open_file_limit=8192,
            namespace="asr.antgroup-inc.cn/arcaslimeagentrl",
            tag="latest",
            instance_tag=None,
            dry_run=True,
            dockerfile_repo="unused",
            arca_base_image="asr.antgroup-inc.cn/arca-default/linux_almalinux:1.0.0",
            stage="env",
        )


def test_env_stage_uses_the_explicit_built_base(monkeypatch):
    from swebench.image_builder import prepare_images
    from swebench.image_builder import three_stage

    captured = {}
    monkeypatch.setattr(prepare_images, "_list_local_image_names", lambda: set())

    def capture_build(specs, **kwargs):
        captured["spec"] = specs[0]
        return []

    monkeypatch.setattr(three_stage, "build_three_stage_images", capture_build)

    prepare_images.main(
        dataset_name="unused",
        split="test",
        instance_ids=None,
        max_workers=1,
        force_rebuild=False,
        open_file_limit=8192,
        namespace="asr.antgroup-inc.cn/arcaslimeagentrl",
        tag="latest",
        instance_tag=None,
        dry_run=True,
        dockerfile_repo="unused",
        arca_base_image="asr.antgroup-inc.cn/arca-default/linux_almalinux:1.0.0",
        stage="env",
        base_image_override=_BUILT_BASE_IMAGE,
    )

    assert captured["spec"].env_parent_image_key == _BUILT_BASE_IMAGE
