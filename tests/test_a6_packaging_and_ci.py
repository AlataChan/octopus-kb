"""A6 regression tests: packaged runtime resources, byte-identical mirrors, wheel contents, DOCX/PDF extra, CI."""

from __future__ import annotations

import importlib.resources as resources
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import yaml

from octopus_kb_compound import apply as apply_mod
from octopus_kb_compound import proposals as proposals_mod
from octopus_kb_compound import propose as propose_mod
from octopus_kb_compound.eval import tasks as eval_tasks_mod


REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = REPO_ROOT / "src" / "octopus_kb_compound"


def test_packaged_resources_exist_and_match_repo_mirrors():
    pkg = resources.files("octopus_kb_compound")
    mirrors = [
        (("_prompts", "propose.md"), REPO_ROOT / "prompts" / "propose.md"),
        (("_schemas", "llm", "proposal.json"), REPO_ROOT / "schemas" / "llm" / "proposal.json"),
        (("_schemas", "rules", "v1.json"), REPO_ROOT / "schemas" / "rules" / "v1.json"),
        (("_schemas", "eval", "tasks-v1.json"), REPO_ROOT / "schemas" / "eval" / "tasks-v1.json"),
        (("_schemas", "page-meta.json"), REPO_ROOT / "schemas" / "page-meta.json"),
    ]
    for pkg_parts, mirror_path in mirrors:
        resource = pkg.joinpath(*pkg_parts)
        assert resource.is_file(), f"missing packaged resource: {'/'.join(pkg_parts)}"
        assert resource.read_bytes() == mirror_path.read_bytes(), (
            f"packaged {'/'.join(pkg_parts)} diverged from {mirror_path.relative_to(REPO_ROOT)}"
        )

    builtins = pkg.joinpath("validators", "builtins.yaml")
    assert builtins.is_file()
    assert builtins.read_bytes() == (PKG_ROOT / "validators" / "builtins.yaml").read_bytes()


def test_resource_loaders_point_inside_package_not_repo_root():
    loaders = [
        propose_mod._prompt_path(),
        propose_mod._proposal_schema_path(),
        proposals_mod._schema_path(),
        apply_mod._builtins_rules_path(),
        eval_tasks_mod._schema_path(),
    ]
    for ref in loaders:
        resolved = Path(str(ref)).resolve()
        assert resolved.is_file(), f"loader target missing: {resolved}"
        assert resolved.is_relative_to(PKG_ROOT.resolve()), (
            f"resource loader must load from package data, not checkout root: {resolved}"
        )


def test_pyproject_declares_package_data_and_docx_pdf_ingest_extra():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ingest = data["project"]["optional-dependencies"]["ingest"]
    assert any(spec.startswith("markitdown[docx,pdf]>=0.1.5") for spec in ingest), ingest

    pkg_data = data["tool"]["setuptools"]["package-data"]
    root_patterns = set(pkg_data.get("octopus_kb_compound", []))
    assert "_prompts/*" in root_patterns
    assert "_schemas/*.json" in root_patterns
    assert "_schemas/*/*.json" in root_patterns
    assert "validators/*.yaml" in root_patterns or "*.yaml" in set(
        pkg_data.get("octopus_kb_compound.validators", [])
    )


def test_built_wheel_contains_all_runtime_resources(tmp_path):
    src_copy = tmp_path / "src_tree"
    src_copy.mkdir()
    shutil.copytree(
        REPO_ROOT / "src",
        src_copy / "src",
        ignore=shutil.ignore_patterns("*.egg-info", "__pycache__", "*.pyc"),
    )
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        candidate = REPO_ROOT / name
        if candidate.exists():
            shutil.copy2(candidate, src_copy / name)
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "--no-cache-dir",
            "-w",
            str(dist_dir),
            str(src_copy),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    wheels = list(dist_dir.glob("octopus_kb-*.whl"))
    assert len(wheels) == 1
    names = set(zipfile.ZipFile(wheels[0]).namelist())
    expected = {
        "octopus_kb_compound/_prompts/propose.md",
        "octopus_kb_compound/_schemas/llm/proposal.json",
        "octopus_kb_compound/_schemas/rules/v1.json",
        "octopus_kb_compound/_schemas/eval/tasks-v1.json",
        "octopus_kb_compound/_schemas/page-meta.json",
        "octopus_kb_compound/validators/builtins.yaml",
    }
    missing = expected - names
    assert not missing, f"wheel missing runtime resources: {sorted(missing)}"


def test_ci_workflow_covers_matrix_mcp_ruff_and_wheel_smoke():
    raw = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(raw)
    assert isinstance(workflow, dict)

    all_versions: set[str] = set()
    for job in workflow.get("jobs", {}).values():
        matrix = job.get("strategy", {}).get("matrix", {})
        for v in matrix.get("python-version", []):
            all_versions.add(str(v))
    assert {"3.11", "3.12", "3.13"}.issubset(all_versions), all_versions

    for needle in (
        ".[dev,ingest]",
        "pytest mcp/tests",
        "ruff check --select F",
        "setuptools>=68",
        'Path("vault").resolve()',
        "two.docx",
        "alt.docx",
        "one.pdf",
        "asset_count: 1",
        "images_dropped: 0",
        "images_dropped: unknown",
        "--help",
        "lint",
        "validate",
        "propose",
        "eval run",
        "ingest-file",
        "wheel",
    ):
        assert needle in raw, f"CI workflow missing {needle!r}"


def test_pyproject_declares_build_backend_in_dev_and_narrow_ruff_ignore():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    build_requires = set(data["build-system"]["requires"])
    dev_deps = set(data["project"]["optional-dependencies"]["dev"])
    assert build_requires.issubset(dev_deps), (
        f"dev extra must include declared build backend {sorted(build_requires)} for non-isolated builds"
    )
    ignores = data.get("tool", {}).get("ruff", {}).get("lint", {}).get("per-file-ignores", {})
    assert ignores.get("src/octopus_kb_compound/lineage.py") == ["F841"]
    assert (REPO_ROOT / "tests" / "fixtures" / "one.pdf").is_file()
    assert (REPO_ROOT / "tests" / "fixtures" / "two.docx").is_file()
    assert (REPO_ROOT / "tests" / "fixtures" / "alt.docx").is_file()


def test_changelog_documents_pptx_unsupported():
    text = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "markitdown[docx,pdf]" in text
    assert "PPTX" in text
