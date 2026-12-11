"""Deterministic tests asserting package.json is the single source of truth."""

import asyncio
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import lookout
from lookout.adapters.web.app import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent
SYNC_SCRIPT = REPO_ROOT / "scripts" / "sync_version.py"
MANAGED_FILES = (
    "ha-addon/config.yaml",
    "custom_components/lookout/manifest.json",
    "src/lookout/adapters/web/static/index.html",
    "src/lookout/adapters/web/static/setup.html",
    "Dockerfile",
    "ha-addon/Dockerfile",
)
_SEMVER = re.compile(r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)$")
QUOTED_HEALTH_VERSION = re.compile(r'"version"\s*:\s*"\d+\.\d+\.\d+"')
PINNED_IMAGE_TAG = re.compile(r"ghcr\.io/ajxcodes/lookout:v?\d+\.\d+\.\d+")
PINNED_SEMVER_COMPARISON = re.compile(r"""==\s*["']\d+\.\d+\.\d+["']""")


def _canonical() -> str:
    data = json.loads(Path("package.json").read_text(encoding="utf-8"))
    return str(data["version"])


def _semver_tuple(version: str) -> tuple[int, int, int]:
    match = _SEMVER.fullmatch(version)
    if match is None:
        raise ValueError(f"not a strict MAJOR.MINOR.PATCH version: {version!r}")
    return (int(match.group("major")), int(match.group("minor")), int(match.group("patch")))


def _latest_release_tag() -> tuple[int, int, int] | None:
    try:
        result = subprocess.run(
            ["git", "tag", "--list", "v*", "--sort=-v:refname"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        tag = line.strip()
        if not tag.startswith("v") or not _SEMVER.fullmatch(tag[1:]):
            continue
        return _semver_tuple(tag[1:])
    return None


def test_canonical_version_is_valid_semver_not_behind_latest_release() -> None:
    """TR-1: canonical version is strict SemVer and not behind the newest v* tag."""
    version = _canonical()
    assert _SEMVER.fullmatch(version), version
    latest = _latest_release_tag()
    if latest is None:
        pytest.skip("no reachable strict vX.Y.Z release tag; SemVer check only")
    assert _semver_tuple(version) >= latest, (version, latest)


def test_all_generated_consumers_match_package_json() -> None:
    """TR-11: every generated token equals the canonical version."""
    canonical = _canonical()

    addon_config = yaml.safe_load(Path("ha-addon/config.yaml").read_text(encoding="utf-8"))
    assert addon_config["version"] == canonical

    manifest = json.loads(
        Path("custom_components/lookout/manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["version"] == canonical

    html = Path("src/lookout/adapters/web/static/index.html").read_text(encoding="utf-8")
    tokens = re.findall(r"[?&]v=([^\"'<>\s]+)", html)
    assert tokens and set(tokens) == {canonical}

    for df_path in (Path("Dockerfile"), Path("ha-addon/Dockerfile")):
        text = df_path.read_text(encoding="utf-8")
        env_lines = re.findall(
            r'^ENV RELEASE_VERSION="\$\{RELEASE_VERSION:-([^"]*)\}"$', text, re.MULTILINE
        )
        assert env_lines == [canonical], df_path


def test_runtime_and_http_version_surfaces_match_package_json() -> None:
    """TR-12: runtime, FastAPI/OpenAPI and /health all report the canonical version."""
    canonical = _canonical()
    app = create_app(config_path=REPO_ROOT / "tests" / "does-not-exist-config.yaml")
    assert lookout.__version__ == canonical
    assert app.version == canonical
    assert app.openapi()["info"]["version"] == canonical

    health = next(route for route in app.routes if getattr(route, "path", None) == "/health")
    app.state.is_configured = True
    payload = asyncio.run(health.endpoint())
    assert payload == {
        "status": "ok",
        "configured": True,
        "version": canonical,
        "storage_root": str(Path("./data").resolve()),
    }


def test_setup_assets_are_versioned_and_drift_checked() -> None:
    """TR-23: setup.html carries exactly two canonical cache-buster tokens."""
    canonical = _canonical()
    html = Path("src/lookout/adapters/web/static/setup.html").read_text(encoding="utf-8")
    tokens = re.findall(r"[?&]v=([^\"'<>\s]+)", html)
    assert len(tokens) == 2 and set(tokens) == {canonical}

    script = SYNC_SCRIPT.read_text(encoding="utf-8")
    assert script.count('"src/lookout/adapters/web/static/setup.html"') == 1, (
        "setup.html must be a managed cache-buster target exactly once"
    )


def test_sync_script_check_detects_and_repairs_drift(tmp_path: Path) -> None:
    """TR-13: --check detects drift; --write repairs it and is byte-idempotent."""
    for relpath in ("package.json",) + MANAGED_FILES:
        destination = tmp_path / relpath
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((REPO_ROOT / relpath).read_bytes())

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SYNC_SCRIPT), *args, "--root", str(tmp_path)],
            capture_output=True,
            text=True,
            check=False,
        )

    assert run("--check").returncode == 0

    manifest_path = tmp_path / "custom_components/lookout/manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["version"] = "drift-sentinel"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    drift = run("--check")
    assert drift.returncode != 0
    assert "DRIFT" in drift.stdout and "custom_components/lookout/manifest.json" in drift.stdout

    assert run("--write").returncode == 0
    assert run("--check").returncode == 0

    before = {relpath: (tmp_path / relpath).read_bytes() for relpath in MANAGED_FILES}
    assert run("--write").returncode == 0
    after = {relpath: (tmp_path / relpath).read_bytes() for relpath in MANAGED_FILES}
    assert before == after


def test_ci_enforces_version_drift_guard_and_release_writeback() -> None:
    """TR-14: CI checks drift, reconciles generated files, and guards release tags."""
    workflow = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))

    quality_steps = workflow["jobs"]["quality"]["steps"]
    assert any(
        "python3 scripts/sync_version.py --check" in step.get("run", "") for step in quality_steps
    )

    auto_steps = workflow["jobs"]["auto-tag"]["steps"]
    assert any(
        str(step.get("with", {}).get("package-json", "")).lower() == "true" for step in auto_steps
    )
    assert any("scripts/sync_version.py --write" in step.get("run", "") for step in auto_steps)

    publish_steps = workflow["jobs"]["container-publish"]["steps"]
    assert any(
        "GITHUB_REF_NAME" in step.get("run", "")
        and "v$(jq -r .version package.json)" in step.get("run", "")
        for step in publish_steps
    )


def test_docs_and_tests_do_not_pin_release_version_literals() -> None:
    """TR-2: docs and this module derive the version instead of pinning a release."""
    canonical = _canonical()

    for relpath in ("docs/TESTING.md", "docs/HOME_ASSISTANT_CONTAINER.md"):
        text = (REPO_ROOT / relpath).read_text(encoding="utf-8")
        assert canonical not in text, relpath

    testing = (REPO_ROOT / "docs/TESTING.md").read_text(encoding="utf-8")
    assert QUOTED_HEALTH_VERSION.search(testing) is None, testing

    container = (REPO_ROOT / "docs/HOME_ASSISTANT_CONTAINER.md").read_text(encoding="utf-8")
    assert PINNED_IMAGE_TAG.search(container) is None, container

    source = Path(__file__).read_text(encoding="utf-8")
    assert PINNED_SEMVER_COMPARISON.search(source) is None, source
    assert canonical not in source
    assert re.search(r"\b\d+\.\d+\.\d+\b", source) is None


def test_ci_fetches_tags_for_release_invariant() -> None:
    """TR-3: the quality job fetches tags so the release invariant holds in CI."""
    workflow = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))

    quality_steps = workflow["jobs"]["quality"]["steps"]
    checkouts = [
        step for step in quality_steps if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert checkouts, quality_steps
    assert any(step.get("with", {}).get("fetch-tags") is True for step in checkouts), checkouts
