from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from octopus_kb_compound.apply import (
    ValidateInputError,
    ValidateRuntimeError,
    recover_proposal,
    validate_proposal_file,
)
from octopus_kb_compound.active import UNLEDGERED
from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound import __version__, ingest
from octopus_kb_compound.config import ConfigError, load_config
from octopus_kb_compound.domain_index import (
    DomainSchemaError,
    build_domain_index,
    escape_domain_text,
    lint_domain_pages,
    load_domain_schema,
)
from octopus_kb_compound.envelope import ingest_envelope
from octopus_kb_compound.export import export_graph_artifacts, export_wiki_pages
from octopus_kb_compound.frontmatter import (
    FrontmatterError,
    has_frontmatter_delimiter,
    parse_document,
)
from octopus_kb_compound.graph_query import (
    GraphQueryError,
    resolve_entity,
    step_tree,
    traverse_graph,
)
from octopus_kb_compound.impact import find_impacted_pages
from octopus_kb_compound.ingest import OptionalDependencyMissing
from octopus_kb_compound.inbox import (
    accept_inbox,
    list_inbox,
    reject_inbox,
    review_inbox,
)
from octopus_kb_compound.links import suggest_links
from octopus_kb_compound.lint import lint_pages
from octopus_kb_compound.lookup import lookup_term
from octopus_kb_compound.migrate import (
    MigrationConflictError,
    inspect_vault_for_migration,
    normalize_vault,
    render_migration_report,
)
from octopus_kb_compound.neighbors import compute_neighbors
from octopus_kb_compound.planner import plan_maintenance, render_plan
from octopus_kb_compound.profile import ProfileError, load_vault_profile
from octopus_kb_compound.proposals import ProposalCollisionError
from octopus_kb_compound.propose import (
    ProposeInputError,
    ProposeRuntimeError,
    propose_from_raw,
)
import octopus_kb_compound.retrieve as retrieve_mod
from octopus_kb_compound.resolver import (
    VaultRootError,
    configured_vaults,
    contained_leaf,
    require_inside,
    resolve_vault,
)
from octopus_kb_compound.retrieve import build_retrieval_bundle
from octopus_kb_compound.schema import validate_frontmatter
from octopus_kb_compound.summary import render_summary, summarize_vault
from octopus_kb_compound.vault import load_page


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="octopus-kb", description="Utilities for Obsidian-backed LLM knowledge bases.")
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    lint_parser = subparsers.add_parser("lint", help="Lint a vault for broken links and metadata gaps.")
    lint_parser.add_argument("vault", type=Path)
    lint_parser.add_argument("--json", action="store_true")
    lint_parser.add_argument(
        "--domain-only",
        action="store_true",
        help="Emit only domain-schema findings (requires .octopus-kb/domain-schema.yaml).",
    )
    lint_parser.add_argument(
        "--fail-on",
        choices=("any", "error"),
        default="any",
        help="Exit non-zero on any finding (default) or only errors (core findings count as errors).",
    )

    suggest_parser = subparsers.add_parser("suggest-links", help="Suggest wikilinks for a page using a vault index.")
    suggest_parser.add_argument("page", type=Path)
    suggest_parser.add_argument("--vault", required=True, type=Path)

    ingest_parser = subparsers.add_parser("ingest-url", help="Fetch a public URL and write it into raw/ as a markdown source.")
    ingest_parser.add_argument("url")
    ingest_parser.add_argument("--vault", required=True, type=Path)
    ingest_parser.add_argument("--tags", default="")
    ingest_parser.add_argument("--lang", default=None)

    envelope_parser = subparsers.add_parser(
        "ingest-envelope",
        help="Stage a delivery envelope and activate it when the revision is complete.",
    )
    envelope_parser.add_argument("--vault-id", required=True)
    envelope_parser.add_argument("--manifest", required=True, type=Path)
    envelope_parser.add_argument("--parts", required=True, type=Path)
    envelope_parser.add_argument("--approval", type=Path)
    envelope_parser.add_argument("--attestation", type=Path)

    ingest_file_parser = subparsers.add_parser("ingest-file", help="Convert a local file and write it into raw/ as a markdown source.")
    ingest_file_parser.add_argument("path", type=Path)
    ingest_file_parser.add_argument("--vault", required=True, type=Path)
    ingest_file_parser.add_argument("--tags", default="")
    ingest_file_parser.add_argument("--lang", default=None)
    ingest_file_parser.add_argument(
        "--keep-original",
        action="store_true",
        help="Copy the original binary into raw/originals/<final-stem>.<ext>.",
    )

    summary_parser = subparsers.add_parser("vault-summary", help="Summarize vault structure, entries, and lint findings.")
    summary_parser.add_argument("vault", type=Path)

    impact_parser = subparsers.add_parser("impacted-pages", help="Report pages likely impacted by a page change.")
    impact_parser.add_argument("page", type=Path)
    impact_parser.add_argument("--vault", required=True, type=Path)
    impact_parser.add_argument("--json", action="store_true")

    plan_parser = subparsers.add_parser("plan-maintenance", help="Plan deterministic wiki maintenance for a changed page.")
    plan_parser.add_argument("page", type=Path)
    plan_parser.add_argument("--vault", required=True, type=Path)

    inspect_parser = subparsers.add_parser("inspect-vault", help="Inspect an existing vault before migration.")
    inspect_parser.add_argument("vault", type=Path)

    normalize_parser = subparsers.add_parser("normalize-vault", help="Normalize vault frontmatter into staging by default.")
    normalize_parser.add_argument("vault", type=Path)
    normalize_parser.add_argument("--apply", action="store_true")
    normalize_parser.add_argument("--in-place", action="store_true")
    normalize_parser.add_argument("--lang", default=None, help="Override detected frontmatter language (e.g. zh, en).")

    export_parser = subparsers.add_parser("export-graph", help="Export graph-aware JSON artifacts for retrieval systems.")
    export_parser.add_argument("vault", type=Path)
    export_parser.add_argument("--out", required=True, type=Path)

    export_wiki_parser = subparsers.add_parser(
        "export-wiki",
        help="Export a copy of wiki/**.md, optionally rewriting image links and materializing domain context.",
    )
    export_wiki_parser.add_argument("--vault", required=True, type=Path)
    export_wiki_parser.add_argument("--out", required=True, type=Path)
    export_wiki_parser.add_argument(
        "--materialize",
        choices=("none", "header"),
        default=None,
        help="Materialize validated domain context in exported copies (CLI overrides [export] materialize).",
    )

    validate_frontmatter_parser = subparsers.add_parser(
        "validate-frontmatter",
        help="Validate frontmatter blocks against the PageMeta schema.",
    )
    validate_frontmatter_parser.add_argument("path", type=Path)
    validate_frontmatter_parser.add_argument("--json", action="store_true")

    lookup_parser = subparsers.add_parser("lookup", help="Resolve a term to a canonical page or alias collision.")
    lookup_parser.add_argument("term")
    lookup_parser.add_argument("--vault", required=True, type=Path)
    lookup_parser.add_argument("--json", action="store_true")

    retrieve_parser = subparsers.add_parser(
        "retrieve-bundle",
        help="Build an ordered retrieval evidence bundle for a query.",
    )
    retrieve_parser.add_argument("query", nargs="?", help="Legacy whole-string query (mutually exclusive with --term).")
    retrieve_parser.add_argument("--term", dest="terms", action="append", help="Repeat for each term or phrase; no automatic splitting.")
    retrieve_parser.add_argument("--match", choices=("all", "any"), help="Combine --term conditions (default: all).")
    retrieve_parser.add_argument("--vault", required=True, type=Path)
    retrieve_parser.add_argument("--max-tokens", type=int, default=0)
    retrieve_parser.add_argument("--json", action="store_true")

    neighbors_parser = subparsers.add_parser("neighbors", help="Report graph neighbors for a page.")
    neighbors_parser.add_argument("page", type=Path)
    neighbors_parser.add_argument("--vault", required=True, type=Path)
    neighbors_parser.add_argument("--json", action="store_true")

    graph_parser = subparsers.add_parser("graph", help="Run deterministic queries over the typed domain graph.")
    graph_subparsers = graph_parser.add_subparsers(dest="graph_command", required=True)
    graph_resolve_parser = graph_subparsers.add_parser(
        "resolve",
        help="Resolve an entity by ID, title, or alias with optional scope/variant filtering and 1-hop expansion.",
    )
    graph_resolve_parser.add_argument("query")
    graph_resolve_parser.add_argument("--vault", required=True, type=Path)
    graph_resolve_parser.add_argument("--scope", default=None)
    graph_resolve_parser.add_argument("--variant", default=None)
    graph_resolve_parser.add_argument("--json", action="store_true")
    graph_traverse_parser = graph_subparsers.add_parser(
        "traverse",
        help="Traverse deduplicated typed relations via bounded BFS with deterministic cycle counting.",
    )
    graph_traverse_parser.add_argument("start")
    graph_traverse_parser.add_argument("--vault", required=True, type=Path)
    graph_traverse_parser.add_argument("--max-hops", type=int, default=2)
    graph_traverse_parser.add_argument(
        "--relation-type",
        dest="relation_types",
        action="append",
        default=None,
        help="Repeatable filter for declared relation types (union).",
    )
    graph_traverse_parser.add_argument(
        "--direction",
        choices=("out", "in", "both"),
        default="out",
    )
    graph_traverse_parser.add_argument("--json", action="store_true")
    graph_step_tree_parser = graph_subparsers.add_parser(
        "step-tree",
        help="Prune a fault-tree table by mutually exclusive scope, ruled-out rows/causes, and confirmed causes.",
    )
    graph_step_tree_parser.add_argument("tree")
    graph_step_tree_parser.add_argument("--vault", required=True, type=Path)
    graph_step_tree_parser.add_argument("--scope", default=None)
    graph_step_tree_parser.add_argument(
        "--ruled-out",
        dest="ruled_out",
        action="append",
        default=None,
        help="Repeatable row id or whole cause cell to exclude.",
    )
    graph_step_tree_parser.add_argument(
        "--confirmed",
        dest="confirmed",
        action="append",
        default=None,
        help="Repeatable whole cause cell that surviving rows must contain.",
    )
    graph_step_tree_parser.add_argument("--json", action="store_true")

    propose_parser = subparsers.add_parser("propose", help="Ask an LLM to propose safe KB changes from a raw source.")
    propose_parser.add_argument("raw_file", type=Path)
    propose_parser.add_argument("--vault", required=True, type=Path)
    propose_parser.add_argument("--profile")
    propose_parser.add_argument("--json", action="store_true")

    validate_parser = subparsers.add_parser("validate", help="Validate and optionally apply a proposal.")
    validate_parser.add_argument("proposal", type=Path)
    validate_parser.add_argument("--vault", required=True, type=Path)
    validate_parser.add_argument("--apply", action="store_true")
    validate_parser.add_argument("--approval", type=Path)
    validate_parser.add_argument("--json", action="store_true")

    recover_parser = subparsers.add_parser(
        "recover",
        help="Recover a proposal apply interrupted mid-commit.",
        usage="octopus-kb recover [-h] --vault VAULT [--force-legacy] -- proposal_id",
    )
    recover_parser.add_argument(
        "proposal_id",
        help="Proposal ID to recover (pass after `--` if it starts with `-`).",
    )
    recover_parser.add_argument("--vault", required=True, type=Path)
    recover_parser.add_argument(
        "--force-legacy",
        action="store_true",
        help="Allow recovering a legacy pending audit entry without file hashes.",
    )

    inbox_parser = subparsers.add_parser("inbox", help="List, review, accept, or reject deferred proposals.")
    inbox_parser.add_argument("--vault", required=True, type=Path)
    inbox_parser.add_argument(
        "--list",
        action="store_true",
        help="List deferred proposals (read-only exception: exits 0 even when an open transaction exists and includes an open_transaction field).",
    )
    inbox_parser.add_argument("--review")
    inbox_parser.add_argument("--accept", action="store_true")
    inbox_parser.add_argument("--approval", type=Path)
    inbox_parser.add_argument("--reject", action="store_true")
    inbox_parser.add_argument("--reason", default="")
    inbox_parser.add_argument("--json", action="store_true")

    eval_parser = subparsers.add_parser("eval", help="Run or report deterministic eval suites.")
    eval_subparsers = eval_parser.add_subparsers(dest="eval_command", required=True)
    eval_run_parser = eval_subparsers.add_parser("run", help="Run an eval task suite.")
    eval_run_parser.add_argument("--tasks", required=True, type=Path)
    eval_run_parser.add_argument("--out", required=True, type=Path)
    eval_run_parser.add_argument("--json", action="store_true")
    eval_report_parser = eval_subparsers.add_parser("report", help="Render a summary for a prior eval run.")
    eval_report_parser.add_argument("--run", required=True, type=Path)
    eval_report_parser.add_argument("--format", choices=["markdown"], default="markdown")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except VaultRootError as exc:
        print(exc.reason, file=sys.stderr)
        return 2
    except ProfileError as exc:
        print(str(exc), file=sys.stderr)
        return 2


def _main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "vault", None) is not None:
        args.vault = resolve_vault(args.vault)

    if args.command == "lint":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc
        try:
            domain_schema = load_domain_schema(args.vault)
        except DomainSchemaError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.domain_only and domain_schema is None:
            print(
                "domain_schema_missing: --domain-only requires .octopus-kb/domain-schema.yaml",
                file=sys.stderr,
            )
            return 2
        profile = load_vault_profile(args.vault)
        store = ObsidianStore(args.vault, profile)
        view = store.view()
        core_findings = (
            []
            if args.domain_only
            else lint_pages(
                view.pages,
                vault_root=args.vault,
                provenance_by_path=view.provenance,
            )
        )
        domain_findings = (
            lint_domain_pages(view.pages, build_domain_index(view.pages, domain_schema))
            if domain_schema is not None
            else []
        )
        findings = core_findings + domain_findings
        if args.json:
            rows = []
            for finding in findings:
                row = _lint_finding_to_dict(finding)
                _attach_lint_provenance(row, finding, store)
                rows.append(row)
            print(json.dumps({"findings": rows}, ensure_ascii=False))
        else:
            for finding in core_findings:
                print(f"{finding.code}\t{finding.path}\t{finding.message}")
            for finding in domain_findings:
                print(
                    f"{finding.code}\t{escape_domain_text(finding.path)}\t"
                    f"{escape_domain_text(finding.message)}"
                )
        if args.fail_on == "error":
            return 1 if any(f.severity != "warning" for f in findings) else 0
        return 1 if findings else 0

    if args.command == "suggest-links":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc
        page_rel = _resolve_page_in_vault(args.page, args.vault)
        if page_rel is None:
            return 2
        profile = load_vault_profile(args.vault)
        pages = ObsidianStore(args.vault, profile).list_page_records()
        target_page = load_page(args.vault / page_rel, root=args.vault)
        suggestions = suggest_links(
            target_page.body,
            pages,
            current_title=target_page.title,
            current_path=target_page.path,
        )
        for suggestion in suggestions:
            print(f"{suggestion.target_title}\t{suggestion.anchor_text}\t{suggestion.reason}")
        return 0

    if args.command == "ingest-url":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc

        try:
            body, metadata = ingest.fetch_url_as_markdown(args.url)
            output_path = ingest.generate_raw_page(
                body,
                metadata,
                args.vault / "raw",
                lang=args.lang,
                tags=_parse_tags(args.tags),
                vault=args.vault,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 2

        print(output_path)
        return 0

    if args.command == "ingest-file":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc
        rc = _validate_page_file(args.path)
        if rc is not None:
            return rc
        if configured_vaults() is not None:
            require_inside(args.vault, args.path)

        try:
            config = load_config(args.vault)
            result = ingest.ingest_file(
                args.path,
                args.vault,
                lang=args.lang,
                tags=_parse_tags(args.tags),
                max_file_bytes=config.ingest.max_file_bytes,
                max_image_bytes=config.ingest.max_image_bytes,
                max_total_image_bytes=config.ingest.max_total_image_bytes,
                keep_original=args.keep_original,
            )
        except OptionalDependencyMissing as exc:
            print(str(exc), file=sys.stderr)
            return 1
        except (ConfigError, OSError, RuntimeError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 2

        print(result.path)
        if result.source_sha256:
            print(f"source_sha256: {result.source_sha256}")
        if result.asset_count is not None:
            print(f"asset_count: {result.asset_count}")
        if result.images_unsupported > 0:
            print(f"images_unsupported: {result.images_unsupported}")
        if result.images_dropped is not None:
            print(f"images_dropped: {result.images_dropped}")
        if result.original_path is not None:
            print(f"original_path: {result.original_path}")
        for warning in result.warnings:
            print(warning, file=sys.stderr)
        return 0

    if args.command == "ingest-envelope":
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        parts = json.loads(args.parts.read_text(encoding="utf-8"))
        approval = json.loads(args.approval.read_text(encoding="utf-8")) if args.approval else None
        attestation = json.loads(args.attestation.read_text(encoding="utf-8")) if args.attestation else None
        try:
            result = ingest_envelope(args.vault_id, manifest, parts, approval, attestation)
        except ValidateInputError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0

    if args.command == "vault-summary":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc

        print(render_summary(summarize_vault(args.vault)))
        return 0

    if args.command == "impacted-pages":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc
        page = _resolve_page_in_vault(args.page, args.vault)
        if page is None:
            return 2

        impacted = find_impacted_pages(page, args.vault)
        if args.json:
            print(
                json.dumps(
                    {
                        "page": page,
                        "impacted": impacted,
                        "next": [
                            f'octopus-kb lookup "{page}" --vault "{args.vault}" --json',
                            f'octopus-kb neighbors "{page}" --vault "{args.vault}" --json',
                        ],
                    },
                    ensure_ascii=False,
                )
            )
        else:
            for path in impacted:
                print(path)
        return 0

    if args.command == "plan-maintenance":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc
        page_rel = _resolve_page_in_vault(args.page, args.vault)
        if page_rel is None:
            return 2

        print(render_plan(plan_maintenance(page_rel, args.vault)))
        return 0

    if args.command == "inspect-vault":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc
        report = inspect_vault_for_migration(args.vault)
        print(render_migration_report(report))
        return 2 if (report.parse_failures or report.inspection_failures) else 0

    if args.command == "normalize-vault":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc
        try:
            report = normalize_vault(
                args.vault,
                apply=args.apply,
                in_place=args.in_place,
                lang=args.lang,
            )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except (OSError, MigrationConflictError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(render_migration_report(report))
        return 2 if (report.parse_failures or report.inspection_failures) else 0

    if args.command == "export-graph":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc
        if args.out.exists() and not args.out.is_dir():
            print(f"Out path is not a directory: {args.out}", file=sys.stderr)
            return 2
        try:
            export_graph_artifacts(args.vault, args.out)
        except DomainSchemaError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except OSError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(args.out)
        return 0

    if args.command == "export-wiki":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc
        try:
            config = load_config(args.vault)
            effective_materialize = (
                args.materialize
                if args.materialize is not None
                else config.export.materialize
            )
            result = export_wiki_pages(
                args.vault,
                args.out,
                asset_base_url=config.export.asset_base_url,
                materialize=effective_materialize,
            )
        except (ConfigError, DomainSchemaError, ValidateInputError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except (ValidateRuntimeError, OSError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(result.out_dir)
        print(f"pages_exported: {result.pages_exported}")
        print(f"links_rewritten: {result.links_rewritten}")
        if result.note:
            print(f"note: {result.note}")
        for warning in result.warnings:
            print(warning, file=sys.stderr)
        return 0

    if args.command == "validate-frontmatter":
        try:
            findings = _collect_frontmatter_findings(args.path)
        except OSError as exc:
            print(str(exc), file=sys.stderr)
            return 2

        if args.json:
            print(json.dumps({"findings": findings}, ensure_ascii=False))
        else:
            for finding in findings:
                print(
                    f"{finding['code']}\t{finding['path']}\t"
                    f"{finding['field']}\t{finding['message']}"
                )
        return 1 if findings else 0

    if args.command == "lookup":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc

        result = lookup_term(args.term, args.vault)
        if args.json:
            print(json.dumps(result.to_dict(), ensure_ascii=False))
        else:
            _print_lookup_result(result.to_dict())
        return 0

    if args.command == "retrieve-bundle":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc

        try:
            bundle = build_retrieval_bundle(
                args.vault, args.query, terms=args.terms, match=args.match,
                max_tokens=args.max_tokens,
            )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        try:
            retrieve_mod._touch_marker(args.vault)
        except OSError as exc:
            print(f"warning: could not touch retrieve-bundle marker: {exc}", file=sys.stderr)
        data = bundle.to_dict()
        if args.json:
            print(json.dumps(data, ensure_ascii=False))
        else:
            _print_retrieval_bundle(data)
        return 0

    if args.command == "neighbors":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc
        page_rel_path = _resolve_page_in_vault(args.page, args.vault)
        if page_rel_path is None:
            return 2

        try:
            result = compute_neighbors(page_rel_path, args.vault)
        except DomainSchemaError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        data = result.to_dict()
        if args.json:
            print(json.dumps(data, ensure_ascii=False))
        else:
            _print_neighbors_result(data)
        return 0

    if args.command == "graph":
        rc = _validate_vault_dir(args.vault)
        if rc is not None:
            return rc
        if args.graph_command == "resolve":
            try:
                qres = resolve_entity(
                    args.vault,
                    args.query,
                    scope=args.scope,
                    variant=args.variant,
                )
            except (DomainSchemaError, GraphQueryError) as exc:
                print(str(exc), file=sys.stderr)
                return 2
            if args.json:
                print(
                    json.dumps(
                        qres.payload,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                )
            else:
                _print_graph_resolve_result(qres.payload)
            return qres.exit_code
        if args.graph_command == "traverse":
            try:
                qres = traverse_graph(
                    args.vault,
                    args.start,
                    max_hops=args.max_hops,
                    relation_types=args.relation_types,
                    direction=args.direction,
                )
            except (DomainSchemaError, GraphQueryError) as exc:
                print(str(exc), file=sys.stderr)
                return 2
            if args.json:
                print(
                    json.dumps(
                        qres.payload,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                )
            else:
                _print_graph_traverse_result(qres.payload)
            return qres.exit_code
        if args.graph_command == "step-tree":
            try:
                qres = step_tree(
                    args.vault,
                    args.tree,
                    scope=args.scope,
                    ruled_out=args.ruled_out,
                    confirmed=args.confirmed,
                )
            except (DomainSchemaError, GraphQueryError) as exc:
                print(str(exc), file=sys.stderr)
                return 2
            if args.json:
                print(
                    json.dumps(
                        qres.payload,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                )
            else:
                _print_graph_step_tree_result(qres.payload)
            return qres.exit_code

    if args.command == "propose":
        try:
            result = propose_from_raw(
                args.raw_file,
                args.vault,
                profile_name=args.profile,
            ).to_dict()
        except (ProposeInputError, ValidateInputError, VaultRootError) as exc:
            print(" ".join(str(exc).splitlines()), file=sys.stderr)
            return 2
        except (ProposeRuntimeError, ProposalCollisionError, ValidateRuntimeError) as exc:
            print(" ".join(str(exc).splitlines()), file=sys.stderr)
            return 1

        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(f"proposal_id: {result['proposal_id']}")
            print(f"path: {result['path']}")
            print(f"operations: {result['operations']}")
        return 0

    if args.command == "validate":
        try:
            result = validate_proposal_file(
                args.proposal,
                args.vault,
                apply=args.apply,
                approval=_load_approval(args.approval),
            ).to_dict()
        except ValidateInputError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except ValidateRuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1

        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            _print_apply_result(result)
        return _apply_result_exit_code(result)

    if args.command == "recover":
        try:
            result = recover_proposal(
                args.proposal_id,
                args.vault,
                force_legacy=args.force_legacy,
            ).to_dict()
        except ValidateInputError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except ValidateRuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        _print_apply_result(result)
        return _apply_result_exit_code(result)

    if args.command == "inbox":
        try:
            if args.list:
                result = list_inbox(args.vault)
            elif args.review and args.accept:
                result = accept_inbox(args.vault, args.review, approval=_load_approval(args.approval)).to_dict()
            elif args.review and args.reject:
                if not args.reason:
                    print("--reason is required with --reject", file=sys.stderr)
                    return 2
                result = reject_inbox(args.vault, args.review, args.reason)
            elif args.review:
                result = review_inbox(args.vault, args.review, approval=_load_approval(args.approval))
            else:
                print("Use --list or --review <id>", file=sys.stderr)
                return 2
        except ValidateInputError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except ValidateRuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1

        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            _print_inbox_result(result)
        if args.review and (args.accept or not args.reject):
            return _apply_result_exit_code(result)
        return 0

    if args.command == "eval":
        if args.eval_command == "run":
            if not args.tasks.exists() or not args.tasks.is_file():
                print(f"Tasks file does not exist: {args.tasks}", file=sys.stderr)
                return 2
            try:
                from octopus_kb_compound.eval.runner import run_suite

                result = run_suite(args.tasks, args.out)
            except Exception as exc:
                print(str(exc), file=sys.stderr)
                return 1
            payload = {
                "summary_path": str(result["summary_path"]),
                "task_count": len(result["task_jsons"]),
                "out_dir": str(args.out),
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False))
            else:
                print(f"summary: {payload['summary_path']}")
                print(f"tasks: {payload['task_count']}")
            return 0

        if args.eval_command == "report":
            if not args.run.exists():
                print(f"Run directory does not exist: {args.run}", file=sys.stderr)
                return 2
            if not args.run.is_dir():
                print(f"Run path is not a directory: {args.run}", file=sys.stderr)
                return 2
            try:
                summary_path = _render_eval_report(args.run)
            except Exception as exc:
                print(str(exc), file=sys.stderr)
                return 1
            print(f"summary: {summary_path}")
            return 0

    parser.error("Unknown command")
    return 2


def _validate_vault_dir(vault: Path) -> int | None:
    if not vault.exists():
        print(f"Vault does not exist: {vault}", file=sys.stderr)
        return 2
    if not vault.is_dir():
        print(f"Vault is not a directory: {vault}", file=sys.stderr)
        return 2
    return None


def _validate_page_file(page: Path) -> int | None:
    if not page.exists():
        print(f"Page does not exist: {page}", file=sys.stderr)
        return 2
    if not page.is_file():
        print(f"Page is not a file: {page}", file=sys.stderr)
        return 2
    return None


def _lint_finding_to_dict(finding) -> dict[str, object]:
    row: dict[str, object] = {
        "code": finding.code,
        "path": finding.path,
        "message": finding.message,
    }
    if finding.severity is not None:
        row["severity"] = finding.severity
    return row


def _attach_lint_provenance(row: dict[str, object], finding, store: ObsidianStore) -> None:
    if finding.paths:
        per_path = {path: store.provenance_for(path) for path in finding.paths}
        first_prov = per_path[finding.paths[0]]
        if all(prov == first_prov for prov in per_path.values()):
            row["provenance"] = first_prov
        else:
            row["provenance"] = dict(UNLEDGERED)
            row["provenance_by_path"] = per_path
        return
    row["provenance"] = store.provenance_for(finding.path)


def _relative_path_for_output(path: Path, root: Path) -> str:
    resolved_root = root.resolve()
    resolved_path = path.resolve() if path.is_absolute() else (root / path).resolve()
    try:
        return resolved_path.relative_to(resolved_root).as_posix()
    except ValueError:
        return path.as_posix()


def _resolve_page_in_vault(page: Path, vault: Path) -> str | None:
    vault_root = vault.resolve()
    candidate = page if page.is_absolute() else vault / page
    try:
        page_path = contained_leaf(vault_root, candidate)
    except VaultRootError as exc:
        if exc.reason == "not_found":
            print(f"not_found: Page does not exist: {page}", file=sys.stderr)
        else:
            print(exc.reason, file=sys.stderr)
        return None
    if not page_path.is_file():
        print(f"Page is not a file: {page}", file=sys.stderr)
        return None
    return page_path.relative_to(vault_root).as_posix()


def _parse_tags(raw_tags: str) -> list[str]:
    return [tag.strip() for tag in raw_tags.split(",") if tag.strip()]


def _print_lookup_result(result: dict) -> None:
    canonical = result["canonical"]
    if canonical is not None:
        print(f"canonical\t{canonical['path']}")
    for alias in result["aliases"]:
        print(f"alias\t{alias['text']}\t{alias['resolves_to']}")
    for collision in result["collisions"]:
        print(f"collision\t{collision}")
    for command in result["next"]:
        print(f"next\t{command}")


def _print_retrieval_bundle(result: dict) -> None:
    bundle = result["bundle"]
    for path in bundle["schema"]:
        print(f"schema\t{path}")
    for path in bundle["index"]:
        print(f"index\t{path}")
    for section in ("concepts", "entities", "raw_sources"):
        for page in bundle[section]:
            print(f"{section}\t{page['path']}\t{page['reason']}")
    for warning in result["warnings"]:
        print(f"warning\t{warning['code']}\t{warning['message']}")
    print(f"token_estimate\t{result['token_estimate']}")
    for command in result["next"]:
        print(f"next\t{command}")


def _print_neighbors_result(result: dict) -> None:
    print(f"page\t{result['page']}")
    if result["canonical_identity"] is not None:
        print(f"canonical_identity\t{result['canonical_identity']}")
    for alias in result["aliases"]:
        print(f"alias\t{alias}")
    for inbound in result["inbound"]:
        if inbound["via"] == "relation":
            print(
                f"inbound\t{escape_domain_text(inbound['path'])}\t"
                f"relation:{inbound['relation_type']}\t{inbound['count']}"
            )
        else:
            print(f"inbound\t{inbound['path']}\t{inbound['via']}\t{inbound['count']}")
    for outbound in result["outbound"]:
        if outbound["via"] == "relation":
            print(
                f"outbound\t{escape_domain_text(outbound['path'])}\t"
                f"relation:{outbound['relation_type']}"
            )
        else:
            print(f"outbound\t{outbound['path']}\t{outbound['via']}")
    for command in result["next"]:
        print(f"next\t{command}")


def _print_graph_resolve_result(result: dict) -> None:
    status = result["status"]
    matched = result["matched"]
    if status == "matched" and matched is not None:
        print(
            f"matched\t{escape_domain_text(matched['path'])}\t"
            f"{escape_domain_text(matched['entity_id'])}\t"
            f"{escape_domain_text(matched['entity_type'])}\t"
            f"{escape_domain_text(matched['title'])}"
        )
        expanded = matched["expanded"]
        for item in expanded["items"]:
            parts = [
                "expanded",
                escape_domain_text(item["relation_type"]),
                escape_domain_text(item["path"]),
                escape_domain_text(item["entity_id"]),
            ]
            for opt in ("condition", "via_cause", "note"):
                if opt in item:
                    parts.append(f"{opt}={escape_domain_text(item[opt])}")
            print("\t".join(parts))
        if expanded["truncated"]:
            print(f"expanded_truncated\t{len(expanded['items'])}\t{expanded['total']}")
    elif status == "ambiguous":
        amb = result["ambiguous"]
        reason = result.get("ambiguous_reason") or "multiple_matches"
        print(f"ambiguous\t{escape_domain_text(reason)}\t{amb['total']}")
        for item in amb["items"]:
            et = item["entity_type"] or ""
            print(
                f"candidate\t{escape_domain_text(item['path'])}\t"
                f"{escape_domain_text(item['entity_id'])}\t"
                f"{escape_domain_text(et)}\t"
                f"{escape_domain_text(item['title'])}"
            )
        if amb["truncated"]:
            print(f"ambiguous_truncated\t{len(amb['items'])}\t{amb['total']}")
    else:
        print(f"not_found\t{escape_domain_text(result['query'])}")

    excl = result["excluded_by_scope"]
    counts = result["excluded_counts"]
    if excl["total"] > 0:
        print(
            "excluded_counts\t"
            f"scope_invalid={counts['scope_invalid']}\t"
            f"scope_mismatch={counts['scope_mismatch']}\t"
            f"variant_mismatch={counts['variant_mismatch']}"
        )
        for item in excl["items"]:
            print(
                f"excluded\t{escape_domain_text(item['path'])}\t"
                f"{escape_domain_text(item['reason'])}"
            )
        if excl["truncated"]:
            print(f"excluded_truncated\t{len(excl['items'])}\t{excl['total']}")


def _print_graph_traverse_result(result: dict) -> None:
    status = result["status"]
    if status == "ok":
        start_node = result["start_node"]
        print(
            f"start\t{escape_domain_text(start_node['path'])}\t"
            f"{escape_domain_text(start_node['entity_id'])}\t"
            f"{escape_domain_text(start_node['entity_type'])}\t"
            f"{escape_domain_text(start_node['title'])}"
        )
        print(f"cycles_detected\t{result['cycles_detected']}")
        nodes = result["nodes"]
        for node in nodes["items"]:
            print(
                f"node\t{node['hop']}\t{escape_domain_text(node['path'])}\t"
                f"{escape_domain_text(node['entity_id'])}\t"
                f"{escape_domain_text(node['entity_type'])}\t"
                f"{escape_domain_text(node['title'])}"
            )
        if nodes["truncated"]:
            print(f"nodes_truncated\t{len(nodes['items'])}\t{nodes['total']}")
        edges = result["edges"]
        for edge in edges["items"]:
            parts = [
                "edge",
                str(edge["hop"]),
                escape_domain_text(edge["source"]),
                escape_domain_text(edge["target"]),
                escape_domain_text(edge["relation_type"]),
            ]
            for opt in ("condition", "via_cause", "note"):
                if opt in edge:
                    parts.append(f"{opt}={escape_domain_text(edge[opt])}")
            print("\t".join(parts))
        if edges["truncated"]:
            print(f"edges_truncated\t{len(edges['items'])}\t{edges['total']}")
    elif status == "ambiguous":
        amb = result["ambiguous"]
        reason = result.get("ambiguous_reason") or "multiple_matches"
        print(f"ambiguous\t{escape_domain_text(reason)}\t{amb['total']}")
        for item in amb["items"]:
            et = item["entity_type"] or ""
            print(
                f"candidate\t{escape_domain_text(item['path'])}\t"
                f"{escape_domain_text(item['entity_id'])}\t"
                f"{escape_domain_text(et)}\t"
                f"{escape_domain_text(item['title'])}"
            )
        if amb["truncated"]:
            print(f"ambiguous_truncated\t{len(amb['items'])}\t{amb['total']}")
    else:
        print(f"not_found\t{escape_domain_text(result['start'])}")


def _print_graph_step_tree_result(result: dict) -> None:
    status = result["status"]
    if status == "ok":
        print(
            f"tree\t{escape_domain_text(result['tree_path'] or '')}\t"
            f"{escape_domain_text(result['entity_id'] or '')}\t"
            f"remaining_paths={result['remaining_paths']}"
        )
        for group in result["groups"]:
            stds = group["standards"]
            std_text = ", ".join(escape_domain_text(s) for s in stds["items"])
            line = f"group\t{escape_domain_text(group['cause'])}\t{group['count']}\t{std_text}"
            if stds["truncated"]:
                line += f"\ttruncated={len(stds['items'])}/{stds['total']}"
            print(line)
        rows = result["rows"]
        for row in rows["items"]:
            cause_str = " > ".join(escape_domain_text(c) for c in row["cause_path"])
            parts = [
                "row",
                escape_domain_text(row["id"]),
                cause_str,
                escape_domain_text(row["standard"]),
            ]
            for opt in ("condition", "scope"):
                if opt in row:
                    parts.append(f"{opt}={escape_domain_text(row[opt])}")
            print("\t".join(parts))
        if rows["truncated"]:
            print(f"rows_truncated\t{len(rows['items'])}\t{rows['total']}")
    elif status == "ambiguous":
        amb = result["ambiguous"]
        reason = result.get("ambiguous_reason") or "multiple_matches"
        print(f"ambiguous\t{escape_domain_text(reason)}\t{amb['total']}")
        for item in amb["items"]:
            et = item["entity_type"] or ""
            print(
                f"candidate\t{escape_domain_text(item['path'])}\t"
                f"{escape_domain_text(item['entity_id'])}\t"
                f"{escape_domain_text(et)}\t"
                f"{escape_domain_text(item['title'])}"
            )
        if amb["truncated"]:
            print(f"ambiguous_truncated\t{len(amb['items'])}\t{amb['total']}")
    else:
        print(f"not_found\t{escape_domain_text(result['tree'])}")


def _load_approval(path: Path | None) -> dict | None:
    if path is None:
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as exc:
        raise ValidateInputError(f"Approval file does not exist: {path}") from exc
    except OSError as exc:
        raise ValidateRuntimeError(f"Cannot read approval file {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ValidateInputError(f"Invalid approval JSON: {exc}") from exc
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValidateInputError(f"Invalid approval JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValidateInputError("Invalid approval JSON: expected JSON object")
    return data


_UNRESOLVED_RESULT_STATUSES = frozenset(
    {"pending", "recovery_refused", "rolled_back_with_conflicts"}
)


def _apply_result_exit_code(result: dict) -> int:
    if result.get("open_transaction") is not None:
        return 2
    if (
        result.get("cleanup_pending")
        or result.get("status") in _UNRESOLVED_RESULT_STATUSES
    ):
        return 1
    return 0


def _print_open_transaction(open_txn: dict) -> None:
    pending = str(bool(open_txn.get("cleanup_pending"))).lower()
    print(
        f"open_transaction\t{open_txn['proposal_id']}\t{open_txn['status']}\t"
        f"cleanup_pending={pending}"
    )


def _print_apply_result(result: dict) -> None:
    print(f"status\t{result['status']}")
    if "verdict" in result:
        print(f"verdict\t{result['verdict']}")
    if "audit_path" in result:
        print(f"audit\t{result['audit_path']}")
    if "message" in result:
        print(f"message\t{result['message']}")
    if result.get("cleanup_pending"):
        print("cleanup_pending\ttrue")
    if result.get("open_transaction") is not None:
        _print_open_transaction(result["open_transaction"])
    for conflict in result.get("conflicts", []):
        print(f"conflict\t{conflict['path']}\t{conflict['reason']}")
    for rule in result.get("rule_results", []):
        print(f"rule\t{rule['rule_id']}\t{rule['verdict']}\t{rule['reason']}")


def _print_inbox_result(result: dict) -> None:
    if "deferred" in result:
        for item in result["deferred"]:
            print(
                f"deferred\t{item['id']}\t{item.get('created_at') or ''}\t"
                f"{item.get('reason') or ''}\t{item.get('operations') or 0}"
            )
        if result.get("open_transaction") is not None:
            _print_open_transaction(result["open_transaction"])
        print(f"count\t{result['count']}")
        return
    if "current_verdict" in result:
        print(f"proposal\t{result['proposal_id']}")
        print(f"verdict\t{result['current_verdict']}")
        if "status" in result:
            print(f"status\t{result['status']}")
        preflight_info = result.get("preflight")
        if isinstance(preflight_info, dict) and preflight_info.get("status"):
            print(f"accept_preflight\t{preflight_info['status']}")
        if result.get("message"):
            print(f"message\t{result['message']}")
        if result.get("open_transaction") is not None:
            _print_open_transaction(result["open_transaction"])
        for rule in result.get("rule_results", []):
            print(f"rule\t{rule['rule_id']}\t{rule['verdict']}\t{rule['reason']}")
        return
    _print_apply_result(result)


def _render_eval_report(run_dir: Path) -> Path:
    task_files = sorted(
        path
        for path in run_dir.glob("*.json")
        if not path.name.endswith(".metrics.json")
    )
    rows: list[dict] = []
    for task_file in task_files:
        data = json.loads(task_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            continue
        rows.append(data)

    lines = [
        "# Eval Summary",
        "",
        "Tasks file: <unknown>",
        "Corpus: <unknown>",
        f"Total tasks: {len(rows)}",
        "",
        "| task_id | type | grep_score | octopus_score |",
        "|---|---|---|---|",
    ]
    for row in sorted(rows, key=lambda item: str(item.get("task_id", ""))):
        scores = {
            result.get("path_name"): float(result.get("deterministic_score", 0.0))
            for result in row.get("results", [])
            if isinstance(result, dict)
        }
        lines.append(
            f"| {row.get('task_id', '')} | {row.get('task_type', '')} | "
            f"{scores.get('grep', 0.0):.2f} | {scores.get('octopus-kb', 0.0):.2f} |"
        )

    summary_path = run_dir / "summary.md"
    summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary_path


def _collect_frontmatter_findings(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        raise OSError(f"Path does not exist: {path}")
    if path.is_file():
        return _validate_frontmatter_file(path, str(path))
    if not path.is_dir():
        raise OSError(f"Path is not a file or directory: {path}")

    findings: list[dict[str, str]] = []
    for md_path in sorted(path.rglob("*.md")):
        rel = md_path.relative_to(path)
        if any(part.startswith(".") for part in rel.parts):
            continue
        findings.extend(_validate_frontmatter_file(md_path, rel.as_posix()))
    return findings


def _validate_frontmatter_file(path: Path, display_path: str) -> list[dict[str, str]]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    if not has_frontmatter_delimiter(raw):
        return []
    try:
        frontmatter, _ = parse_document(raw, strict=True)
    except FrontmatterError as exc:
        return [
            {
                "code": "PARSE_FAILURE",
                "path": display_path,
                "field": "",
                "message": str(exc),
            }
        ]

    return [
        {
            "code": finding.code,
            "path": display_path,
            "field": finding.field,
            "message": finding.message,
        }
        for finding in validate_frontmatter(frontmatter)
    ]


if __name__ == "__main__":
    raise SystemExit(main())
