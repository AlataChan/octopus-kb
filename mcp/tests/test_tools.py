from __future__ import annotations

from pathlib import Path

from octopus_kb_mcp.tools import export_graph, export_wiki, ingest, retrieve_bundle


ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_VAULT = ROOT / "examples" / "expanded-vault"


def test_export_graph_returns_nodes_and_edges_json():
    graph = export_graph(EXAMPLE_VAULT)

    assert graph["nodes"]
    assert graph["edges"]
    assert set(graph["nodes"][0]) == {"id", "title", "type", "role", "layer", "aliases"}
    assert set(graph["edges"][0]) == {"source", "target", "relation_type"}


def test_retrieve_bundle_returns_resolved_capped_text():
    result = retrieve_bundle(EXAMPLE_VAULT, "RAG Operations", max_tokens=2000, max_text_chars=600)

    assert result["items"]
    first = result["items"][0]
    assert {"path", "title", "reason", "text", "tokenEstimate"}.issubset(first)
    assert first["text"].strip()
    assert len(first["text"]) <= 600
    assert first["tokenEstimate"] >= 1


def test_ingest_writes_raw_page(tmp_path):
    vault = tmp_path / "vault"
    result = ingest(vault, "# Source Title\n\nBody text", title="Source Title", tags=["demo"])

    written = vault / result["path"]
    assert result["path"].startswith("raw/")
    assert written.exists()
    assert "Source Title" in written.read_text(encoding="utf-8")


def test_ingest_extracts_h1_title_when_title_omitted(tmp_path):
    vault = tmp_path / "vault"
    result = ingest(vault, "# Extracted Heading\n\nBody text")

    assert result["path"] == "raw/extracted-heading.md"
    content = (vault / result["path"]).read_text(encoding="utf-8")
    assert 'title: "Extracted Heading"' in content or "title: Extracted Heading" in content


def test_export_wiki_mirrors_pages_and_rewrites_image_links(tmp_path):
    vault = tmp_path / "vault"
    (vault / "wiki" / "concepts").mkdir(parents=True)
    (vault / "raw" / "assets" / "demo").mkdir(parents=True)
    (vault / "raw" / "assets" / "demo" / "fig.png").write_bytes(b"png")
    (vault / ".octopus-kb").mkdir()
    (vault / ".octopus-kb" / "config.toml").write_text(
        'version = 1\n\n[export]\nasset_base_url = "https://cdn.example.com/kb"\n',
        encoding="utf-8",
    )
    (vault / "wiki" / "concepts" / "Demo.md").write_text(
        "# Demo\n\n![Fig](../../raw/assets/demo/fig.png)\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "exported"

    result = export_wiki(vault, out_dir)
    assert result["pages_exported"] == 1
    assert result["links_rewritten"] == 1
    assert not (out_dir / ".octopus-kb-export").exists()
    exported_text = (out_dir / "wiki" / "concepts" / "Demo.md").read_text(encoding="utf-8")
    assert "https://cdn.example.com/kb/raw/assets/demo/fig.png" in exported_text
