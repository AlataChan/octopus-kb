from pathlib import Path

import json

import jsonschema
import pytest

from octopus_kb_compound.retrieve import build_retrieval_bundle


def _seed_vault(root: Path) -> None:
    (root / "wiki" / "concepts").mkdir(parents=True)
    (root / "wiki" / "entities").mkdir(parents=True)
    (root / "raw").mkdir(parents=True)
    (root / "AGENTS.md").write_text("# Schema\n", encoding="utf-8")
    (root / "wiki" / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    (root / "wiki" / "LOG.md").write_text("# Log\n", encoding="utf-8")
    (root / "wiki" / "concepts" / "RAG Operations.md").write_text(
        '---\ntitle: "RAG Operations"\ntype: concept\nlang: en\n'
        'role: concept\nlayer: wiki\nsource_of_truth: canonical\n'
        'tags: []\nsummary: "Ops wrapper."\n'
        'related_entities:\n  - "Vector Store"\n---\n',
        encoding="utf-8",
    )
    (root / "wiki" / "entities" / "Vector Store.md").write_text(
        '---\ntitle: "Vector Store"\ntype: entity\nlang: en\nrole: entity\n'
        'layer: wiki\nsource_of_truth: canonical\ntags: []\n'
        'summary: "An ANN index."\n---\n',
        encoding="utf-8",
    )
    (root / "raw" / "rag-source.md").write_text(
        '---\ntitle: "RAG Source"\ntype: raw_source\nlang: en\n'
        'role: raw_source\nlayer: source\ntags: []\n---\n'
        'See [[RAG Operations]].\n',
        encoding="utf-8",
    )


def test_build_retrieval_bundle_prefers_concepts_then_raw():
    repo_root = Path(__file__).resolve().parents[1]

    bundle = build_retrieval_bundle(repo_root / "examples" / "minimal-vault", "RAG")

    assert bundle.schema == "AGENTS.md"
    assert bundle.index == "wiki/INDEX.md"
    assert bundle.concepts == ["wiki/concepts/RAG and Knowledge Augmentation.md"]
    assert bundle.entities == ["wiki/entities/Chunking.md", "wiki/entities/Vector Store.md"]
    assert bundle.raw_sources == ["raw/example-source.md"]
    assert bundle.ordered_pages[:2] == ["AGENTS.md", "wiki/INDEX.md"]


def test_cli_retrieve_bundle_orders_evidence_by_contract(tmp_path):
    import io
    import json
    import sys

    vault = tmp_path / "vault"
    _seed_vault(vault)

    from octopus_kb_compound.cli import main

    buf = io.StringIO()
    original = sys.stdout
    sys.stdout = buf
    try:
        rc = main(["retrieve-bundle", "rag operations", "--vault", str(vault), "--json"])
    finally:
        sys.stdout = original

    assert rc == 0
    data = json.loads(buf.getvalue())
    assert data["bundle"]["schema"] == ["AGENTS.md"]
    assert data["bundle"]["index"] == ["wiki/INDEX.md"]
    concept_paths = [c["path"] for c in data["bundle"]["concepts"]]
    assert "wiki/concepts/RAG Operations.md" in concept_paths
    assert data["token_estimate"] > 0
    assert any("impacted-pages" in hint for hint in data["next"])


def test_cli_retrieve_bundle_warns_when_index_missing(tmp_path):
    import io
    import json
    import sys

    vault = tmp_path / "vault"
    _seed_vault(vault)
    (vault / "wiki" / "INDEX.md").unlink()

    from octopus_kb_compound.cli import main

    buf = io.StringIO()
    original = sys.stdout
    sys.stdout = buf
    try:
        main(["retrieve-bundle", "rag", "--vault", str(vault), "--json"])
    finally:
        sys.stdout = original

    data = json.loads(buf.getvalue())
    warning_codes = [w["code"] for w in data["warnings"]]
    assert "NO_INDEX" in warning_codes


def test_cli_retrieve_bundle_trims_drops_raw_sources_first(tmp_path):
    import io
    import json
    import sys

    vault = tmp_path / "vault"
    _seed_vault(vault)

    from octopus_kb_compound.cli import main

    buf = io.StringIO()
    original = sys.stdout
    sys.stdout = buf
    try:
        main(["retrieve-bundle", "rag", "--vault", str(vault), "--json"])
    finally:
        sys.stdout = original
    full = json.loads(buf.getvalue())
    assert full["bundle"]["raw_sources"], "baseline must contain raw_sources"

    buf = io.StringIO()
    original = sys.stdout
    sys.stdout = buf
    try:
        main(
            [
                "retrieve-bundle",
                "rag",
                "--vault",
                str(vault),
                "--max-tokens",
                "50",
                "--json",
            ]
        )
    finally:
        sys.stdout = original
    trimmed = json.loads(buf.getvalue())
    assert trimmed["bundle"]["raw_sources"] == []
    assert trimmed["bundle"]["concepts"] == full["bundle"]["concepts"]
    assert trimmed["token_estimate"] < full["token_estimate"]


def test_cli_retrieve_bundle_trims_entities_after_raw_sources(tmp_path):
    import io
    import json
    import sys

    vault = tmp_path / "vault"
    _seed_vault(vault)
    for raw in (vault / "raw").glob("*.md"):
        raw.unlink()

    from octopus_kb_compound.cli import main

    buf = io.StringIO()
    original = sys.stdout
    sys.stdout = buf
    try:
        main(["retrieve-bundle", "rag", "--vault", str(vault), "--json"])
    finally:
        sys.stdout = original
    full = json.loads(buf.getvalue())
    assert full["bundle"]["entities"], "baseline must contain entities"
    assert full["bundle"]["raw_sources"] == []

    buf = io.StringIO()
    original = sys.stdout
    sys.stdout = buf
    try:
        main(
            [
                "retrieve-bundle",
                "rag",
                "--vault",
                str(vault),
                "--max-tokens",
                "20",
                "--json",
            ]
        )
    finally:
        sys.stdout = original
    trimmed = json.loads(buf.getvalue())
    assert trimmed["bundle"]["entities"] == []
    assert trimmed["bundle"]["concepts"] == full["bundle"]["concepts"]


def test_retrieve_bundle_output_matches_schema(tmp_path):
    import io
    import json
    import sys

    import jsonschema

    vault = tmp_path / "vault"
    _seed_vault(vault)

    schema_path = (
        Path(__file__).resolve().parent.parent
        / "schemas"
        / "cli"
        / "retrieve-bundle.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    from octopus_kb_compound.cli import main

    buf = io.StringIO()
    original = sys.stdout
    sys.stdout = buf
    try:
        main(["retrieve-bundle", "rag operations", "--vault", str(vault), "--json"])
    finally:
        sys.stdout = original

    jsonschema.validate(json.loads(buf.getvalue()), schema)


def test_retrieve_bundle_touches_marker_file(tmp_path):
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "AGENTS.md").write_text("# Schema\n", encoding="utf-8")
    (vault / "wiki" / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    (vault / "wiki" / "LOG.md").write_text("# Log\n", encoding="utf-8")

    from octopus_kb_compound.cli import main

    rc = main(["retrieve-bundle", "anything", "--vault", str(vault), "--json"])
    assert rc == 0
    marker = vault / ".octopus-kb" / ".retrieve-bundle-marker"
    assert marker.exists()


def test_retrieve_bundle_still_succeeds_when_marker_write_fails(tmp_path, monkeypatch, capsys):
    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "AGENTS.md").write_text("# Schema\n", encoding="utf-8")
    (vault / "wiki" / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    (vault / "wiki" / "LOG.md").write_text("# Log\n", encoding="utf-8")

    import octopus_kb_compound.retrieve as retrieve_mod

    def always_fail(_path):
        raise OSError("permission denied")

    monkeypatch.setattr(retrieve_mod, "_touch_marker", always_fail)

    from octopus_kb_compound.cli import main

    rc = main(["retrieve-bundle", "x", "--vault", str(vault), "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "marker" in captured.err.lower() or "warning" in captured.err.lower()


# Explicit terms are query conditions; legacy query strings remain whole.


@pytest.fixture
def term_vault(tmp_path):
    _seed_vault(tmp_path)
    for path, title, body, role, extra in [
        ("wiki/concepts/a.md", "组合", "生态位与环境。工程另起一句。", "concept", ""),
        ("wiki/concepts/b.md", "生态位", "工程方法", "concept", ""),
        ("wiki/concepts/c.md", "单项", "生态位", "concept", ""),
        ("wiki/concepts/d.md", "单项二", "工程", "concept", ""),
        ("wiki/concepts/e.md", "无关", "天气", "concept", ""),
        ("wiki/concepts/f.md", "短语", "vector store supports 召回", "concept", "aliases:\n  - 向量库\n"),
        ("raw/both.md", "材料", "生态位与环境。工程另起一句。", "raw_source", ""),
        ("raw/only.md", "材料二", "生态位", "raw_source", ""),
        ("raw/noise.md", "生态位 工程", "无关", "raw_source", ""),
    ]:
        (tmp_path / path).write_text(f"---\ntitle: {title}\nrole: {role}\n{extra}---\n{body}\n")
    return tmp_path


def _retrieval_schema():
    return json.loads((Path(__file__).resolve().parents[1] / "schemas/cli/retrieve-bundle.json").read_text())


def test_term_all_matches_across_fields_without_changing_legacy(term_vault):
    assert build_retrieval_bundle(term_vault, "生态位 工程").concepts == []
    bundle = build_retrieval_bundle(term_vault, terms=["生态位", "工程"])
    assert bundle.concepts == ["wiki/concepts/a.md", "wiki/concepts/b.md"]
    assert bundle.raw_sources == ["raw/both.md"]
    data = bundle.to_dict()
    assert data["terms"] == ["生态位", "工程"] and data["match"] == "all"
    assert data["query"] == "生态位 工程"
    assert {p["reason"] for p in data["bundle"]["concepts"] + data["bundle"]["raw_sources"]} == {"term_match"}
    assert len(bundle.ordered_pages) == len(set(bundle.ordered_pages))
    jsonschema.validate(data, _retrieval_schema())
    old = build_retrieval_bundle(term_vault, "RAG Operations").to_dict()
    assert "terms" not in old and "match" not in old
    assert old["bundle"]["concepts"][0]["reason"] == "title_match"


def test_term_any_ranks_coverage_then_path(term_vault):
    # Single-term paths deliberately precede double-term paths.
    (term_vault / "wiki/concepts/c.md").rename(term_vault / "wiki/concepts/0single.md")
    (term_vault / "raw/only.md").rename(term_vault / "raw/0single.md")
    bundle = build_retrieval_bundle(term_vault, terms=["生态位", "工程", "生态位"], match="any")
    assert bundle.concepts == [f"wiki/concepts/{x}.md" for x in ("a", "b", "0single", "d")]
    assert bundle.raw_sources == ["raw/both.md", "raw/0single.md"]
    assert bundle.to_dict()["terms"] == ["生态位", "工程"]


def test_term_phrase_alias_and_no_automatic_chinese_split(term_vault):
    (term_vault / "wiki/concepts/decoy.md").write_text("---\ntitle: 干扰页\nrole: concept\n---\nvector appears here, store separately; 召回")
    assert build_retrieval_bundle(term_vault, terms=["vector store", "召回"]).concepts == ["wiki/concepts/f.md"]
    assert build_retrieval_bundle(term_vault, terms=["向量库", "召回"]).concepts == ["wiki/concepts/f.md"]
    assert build_retrieval_bundle(term_vault, terms=["生态位工程"]).concepts == []
    # Do not collapse distinct body phrases with the same normalized name.
    assert build_retrieval_bundle(term_vault, terms=["vector store", "vector-store"]).concepts == []


def test_term_raw_without_concepts_and_navigation_only(term_vault):
    (term_vault / "raw/unique.md").write_text("---\ntitle: 独有\nrole: raw_source\n---\n独有词与细节")
    bundle = build_retrieval_bundle(term_vault, terms=["独有词", "细节"])
    assert bundle.concepts == [] and bundle.raw_sources == ["raw/unique.md"]
    empty = build_retrieval_bundle(term_vault, terms=["查无此词"])
    assert empty.ordered_pages == ["AGENTS.md", "wiki/INDEX.md"]
    jsonschema.validate(empty.to_dict(), _retrieval_schema())


def test_term_budget_keeps_concepts_and_metadata(term_vault):
    full = build_retrieval_bundle(term_vault, terms=["RAG"])
    assert full.entities
    trimmed = build_retrieval_bundle(term_vault, terms=["RAG"], max_tokens=1)
    assert trimmed.raw_sources == [] and trimmed.entities == []
    assert trimmed.concepts == full.concepts and trimmed.token_estimate > 1
    assert trimmed.to_dict()["terms"] == ["RAG"]
    jsonschema.validate(trimmed.to_dict(), _retrieval_schema())


@pytest.mark.parametrize("kwargs", [
    {}, {"query": "x", "terms": ["y"]}, {"terms": []},
    {"terms": [" "]}, {"terms": ["---"]},
    {"match": "all"}, {"query": "x", "match": "any"},
    {"terms": ["x"], "match": "bad"}, {"terms": "xyz"},
    {"terms": [None]},
])
def test_python_rejects_invalid_term_requests(term_vault, kwargs):
    with pytest.raises(ValueError):
        build_retrieval_bundle(term_vault, **kwargs)


@pytest.mark.parametrize("args", [
    [], ["x", "--term", "y"], ["--term", " "], ["--term", "---"],
    ["--match", "all"], ["x", "--match", "any"],
])
def test_cli_rejects_invalid_term_requests(term_vault, args, capsys):
    from octopus_kb_compound.cli import main
    try:
        rc = main(["retrieve-bundle", *args, "--vault", str(term_vault), "--json"])
    except SystemExit as exc:
        rc = exc.code
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.err and not captured.out
    assert not (term_vault / ".octopus-kb/.retrieve-bundle-marker").exists()


def test_cli_terms_real_entrypoint(term_vault, capsys):
    from octopus_kb_compound.cli import main
    assert main(["retrieve-bundle", "--term", "生态位", "--term", "工程", "--vault", str(term_vault), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [p["path"] for p in data["bundle"]["concepts"]] == ["wiki/concepts/a.md", "wiki/concepts/b.md"]
    jsonschema.validate(data, _retrieval_schema())
    assert (term_vault / ".octopus-kb/.retrieve-bundle-marker").exists()


def test_term_schema_requires_paired_metadata(term_vault):
    data = build_retrieval_bundle(term_vault, terms=["生态位"]).to_dict()
    for field in ("terms", "match"):
        broken = {k: v for k, v in data.items() if k != field}
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(broken, _retrieval_schema())


def test_legacy_title_alias_and_body_semantics(term_vault):
    assert build_retrieval_bundle(term_vault, "向量库").concepts == ["wiki/concepts/f.md"]
    assert build_retrieval_bundle(term_vault, "vector store").concepts == ["wiki/concepts/f.md"]
    assert build_retrieval_bundle(term_vault, "vector  store").concepts == []
    path = term_vault / "wiki/concepts/title.md"
    path.write_text("---\ntitle: 生态位构建\nrole: concept\n---\n独立内容")
    assert build_retrieval_bundle(term_vault, "生态位 构建").concepts == ["wiki/concepts/title.md"]


def test_term_whitespace_deduplication_and_no_silent_any(term_vault):
    bundle = build_retrieval_bundle(term_vault, terms=[" 生态位 ", "生态位", "不存在"])
    assert bundle.to_dict()["terms"] == ["生态位", "不存在"]
    assert bundle.concepts == [] and bundle.raw_sources == []


def test_recipe_commands_run_against_real_vault(term_vault, capsys):
    import shlex
    from octopus_kb_compound.cli import main
    recipe = (Path(__file__).resolve().parents[1] / "skills/kb/recipes/kb-retrieve.md").read_text()
    commands = [shlex.split(line)[1:] for line in recipe.splitlines() if line.startswith("octopus-kb retrieve-bundle ")]
    assert len(commands) == 2
    for args in commands:
        args[args.index("--vault") + 1] = str(term_vault)
        assert main(args) == 0
        data = json.loads(capsys.readouterr().out)
        assert [item["path"] for item in data["bundle"]["concepts"]] == ["wiki/concepts/RAG Operations.md"]
        jsonschema.validate(data, _retrieval_schema())


def test_cli_module_process_terms(term_vault):
    import os
    import subprocess
    import sys
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    result = subprocess.run(
        [sys.executable, "-m", "octopus_kb_compound.cli", "retrieve-bundle",
         "--term", "生态位", "--term", "工程", "--match", "any",
         "--vault", str(term_vault), "--json"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert result.stderr == ""
    data = json.loads(result.stdout)
    assert data["match"] == "any"
    assert len(data["bundle"]["concepts"]) == 4
    jsonschema.validate(data, _retrieval_schema())
