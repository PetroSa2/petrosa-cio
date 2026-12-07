"""The deploy workflow does not start for pushes that change only non-image paths (#461)."""

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"

# Mirrors `non_image_paths` in config/sensitive-paths.json of the umbrella repository
# (PetroSa2/petrosa). Change both together.
NON_IMAGE_PATHS = ["**/*.md", "docs/**", "tests/**", ".github/**"]
# The same set in GitHub's push path-filter spelling: `**.md` matches an .md file at any
# depth, including the repository root.
PATHS_IGNORE = ["**.md", "docs/**", "tests/**", ".github/**"]


def _deploy() -> dict[Any, Any]:
    data: dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return data


def _triggers() -> dict[str, Any]:
    # YAML 1.1 reads the key `on` as the boolean True
    triggers: dict[str, Any] = _deploy()[True]
    return triggers


def _gh_glob(pattern: str) -> "re.Pattern[str]":
    """GitHub path-filter globs: `*` stops at `/`, `**` does not; matched against the whole path."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out + r"\Z")


def _push_starts_workflow(changed: list[str]) -> bool:
    """A push starts the workflow unless every changed file matches an ignored path."""
    ignore = [_gh_glob(p) for p in _triggers()["push"]["paths-ignore"]]
    return any(not any(g.match(path) for g in ignore) for path in changed)


def test_push_ignores_exactly_the_pinned_non_image_paths() -> None:
    push = _triggers()["push"]
    assert push["branches"] == ["main"]
    assert push["paths-ignore"] == PATHS_IGNORE
    assert "paths" not in push
    assert [("**/*.md" if p == "**.md" else p) for p in PATHS_IGNORE] == NON_IMAGE_PATHS


def test_manual_dispatch_is_not_filtered_and_keeps_its_inputs() -> None:
    dispatch = _triggers()["workflow_dispatch"]
    assert set(dispatch["inputs"]) == {"version_bump", "reason"}
    assert "paths-ignore" not in dispatch and "paths" not in dispatch


def test_a_run_that_starts_still_releases_builds_and_deploys_everything() -> None:
    jobs = _deploy()["jobs"]
    assert set(jobs) == {
        "create-release",
        "build-and-push",
        "gitops-update",
        "notify",
        "cleanup",
    }
    assert "needs" not in jobs["create-release"] and "if" not in jobs["create-release"]
    assert jobs["build-and-push"]["needs"] == "create-release"
    assert "if" not in jobs["build-and-push"]
    assert jobs["gitops-update"]["if"] == (
        "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    )


def test_cancelling_concurrency_is_kept_and_depends_on_the_trigger_filter() -> None:
    """With cancel-in-progress a started run cancels the one in flight. A docs-only run that
    started and skipped its jobs would cancel a code deploy and ship nothing; the filter keeps
    such pushes from starting a run at all."""
    deploy = _deploy()
    assert deploy["concurrency"]["cancel-in-progress"] is True
    assert deploy["concurrency"]["group"] == "deploy-${{ github.ref }}"
    assert "paths-ignore" in _triggers()["push"]
    assert "detect-changes" not in deploy["jobs"]


def test_changed_file_table() -> None:
    starts = [
        ["cio/core/router.py"],
        ["cio/apps/nurse/enforcer.py"],
        ["cio/prompts/system.py"],
        ["cio/tests/test_x.py"],  # inside the COPY cio/ tree, so part of the image
        ["VERSION"],
        ["requirements.txt"],
        ["requirements-dev.txt"],
        ["uv.lock"],
        ["Dockerfile"],
        ["pyproject.toml"],
        ["Makefile"],
        ["README.markdown"],
        ["tests/test_x.py", "cio/core/router.py"],  # mixed push
        [".github/workflows/deploy.yml", "VERSION"],
    ]
    does_not_start = [
        ["README.md"],
        ["AGENTS.md"],
        ["docs/a/b.md"],
        ["docs/diagram.png"],
        ["tests/test_x.py"],
        ["tests/fixtures/x.json"],
        [".github/workflows/deploy.yml"],
        [
            "cio/docs/prompt-context-contract.md"
        ],  # an .md inside the image, ignored by policy
        ["README.md", "tests/test_x.py", ".github/workflows/ci-checks.yml"],
    ]
    for changed in starts:
        assert _push_starts_workflow(changed), changed
    for changed in does_not_start:
        assert not _push_starts_workflow(changed), changed


def test_every_dockerfile_copy_input_still_starts_the_workflow() -> None:
    sources = []
    for line in (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if (
            not parts
            or parts[0] != "COPY"
            or any(p.startswith("--from") for p in parts)
        ):
            continue
        args = [p for p in parts[1:] if not p.startswith("--")]
        sources.extend(args[:-1])
    assert {"pyproject.toml", "uv.lock", "VERSION", "cio/"} <= set(sources)
    for src in sources:
        probe = src + "x.py" if src.endswith("/") else src
        assert _push_starts_workflow([probe]), src
    for path in ("Dockerfile", "uv.lock", "pyproject.toml", "VERSION"):
        assert _push_starts_workflow([path]), path


def test_gh_glob_single_star_stops_at_slash() -> None:
    assert _gh_glob("*.md").match("README.md")
    assert not _gh_glob("*.md").match("docs/README.md")
