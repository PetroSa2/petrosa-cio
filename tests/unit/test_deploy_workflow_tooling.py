"""Regression tests for the post-petrosa_k8s#1110 GitOps deployment checkout.

petrosa_k8s#1110 moved agent tooling (including scripts/gitops-rebase-main.sh)
out of the petrosa_k8s repository and into the umbrella repository
(PetroSa2/petrosa). Every service's `deploy.yml`/`manual-deploy.yml` GitOps job
checks out a nested `petrosa_k8s` working copy and invokes
`./scripts/gitops-rebase-main.sh` from it — after #1110 that script no longer
exists there, so every GitOps push failed with
`./scripts/gitops-rebase-main.sh: No such file or directory` (exit 127),
silently stopping fixed images from ever reaching the cluster (see cio#232,
mirroring the same regression already root-caused for
petrosa-data-manager#338/#339).

These tests assert both workflow files check out the umbrella repository and
symlink its `scripts/` into the `petrosa_k8s` checkout *before* invoking the
rebase script, so this failure mode cannot silently return.
"""

from pathlib import Path

import pytest

WORKFLOW_FILES = (
    Path(__file__).parents[2] / ".github" / "workflows" / "deploy.yml",
    Path(__file__).parents[2] / ".github" / "workflows" / "manual-deploy.yml",
)


def test_gitops_workflows_link_umbrella_scripts_before_rebase():
    for workflow_path in WORKFLOW_FILES:
        workflow = workflow_path.read_text()
        checkout = workflow.index("repository: PetroSa2/petrosa\n")
        rebase = workflow.index("run: ./scripts/gitops-rebase-main.sh")

        assert checkout < rebase, (
            f"{workflow_path.name}: rebase runs before umbrella checkout"
        )
        assert "path: .agent-tooling" in workflow[checkout:rebase]
        assert "clean: false" in workflow[checkout:rebase]
        assert (
            "ln -sfn ../.agent-tooling/scripts petrosa_k8s/scripts"
            in workflow[checkout:rebase]
        )
        assert (
            "test -f petrosa_k8s/scripts/gitops-rebase-main.sh"
            in workflow[checkout:rebase]
        )


@pytest.mark.parametrize(
    ("workflow", "version_ref"),
    [
        ("deploy.yml", "${{ steps.version.outputs.version }}"),
        ("manual-deploy.yml", "${{ steps.bump_version.outputs.new_version }}"),
    ],
)
def test_every_image_push_is_followed_by_the_guard_step(
    workflow: str, version_ref: str
) -> None:
    """Every pushed image gets only a candidate tag, and the guard promotes the version tag (shared-workflows#39)."""
    import yaml

    root = next(
        p
        for p in Path(__file__).resolve().parents
        if (p / ".github" / "workflows" / workflow).exists()
    )
    deploy = yaml.safe_load((root / ".github" / "workflows" / workflow).read_text())
    assert deploy.get("concurrency", {}).get("cancel-in-progress") is not True
    pins = "PetroSa2/petrosa-shared-workflows/.github/actions/guard-image-tag@"
    pushes = 0
    for job in deploy["jobs"].values():
        steps = job.get("steps", [])
        for index, step in enumerate(steps):
            is_push = "docker/build-push-action" in step.get("uses", "")
            if not is_push or step["with"].get("push") is not True:
                continue
            pushes += 1
            tags = str(step["with"]["tags"])
            assert "candidate-${{ github.run_id }}-${{ github.run_attempt }}" in tags
            assert "steps.version.outputs.version" not in tags
            assert "steps.bump_version.outputs.new_version" not in tags
            assert "steps.meta.outputs.tags" not in tags
            assert ":latest" not in tags
            guard = steps[index + 1]
            assert guard["uses"].startswith(pins)
            assert len(guard["uses"].split("@")[1]) == 40
            assert guard["with"]["target-tag"] == version_ref
            assert guard["with"]["candidate-tag"].startswith("candidate-")
            assert "if" not in guard
            assert "continue-on-error" not in guard
            assert job["concurrency"]["cancel-in-progress"] is False
    assert pushes >= 1
