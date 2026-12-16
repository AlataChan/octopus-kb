# Changelog

## [0.6.1] - Unreleased

### Added

- **Phase 1c (`phase1c-kb`, 2026-10-03):** Tenant-root vault resolver (`OCTOPUS_KB_VAULTS`), delivery envelope staging and CAS revision activation (`ingest-envelope`), active-revision pinned reads with provenance, fail-closed `OCTOPUS_KB_MODEL_POLICY` allowlist + byte-bounded request budgeting + replayable `InterpretationStore`, content-addressed proposal IDs, and stdio MCP wrapper (`octopus_kb_mcp`).
- **Phase 2a (`phase2a-kb`, 2026-10-05):** Verifier attestation support for envelope publication, parser-managed source identity detection, and lineage-gated proposal apply with `apply-log.jsonl` recording.
- **Multi-term retrieval (2026-11-23):** Explicit `--term` / `--match all|any` multi-term retrieval mode in `retrieve-bundle` and `build_retrieval_bundle`, with paired `terms`/`match` output metadata and skill guidance.
- Expose `octopus_kb_compound.__version__` via `importlib.metadata`, add `octopus-kb --version`, and derive HTTP `User-Agent` headers from `__version__`.

### Changed

- Rename the public project and distribution name to `octopus-kb` while keeping the Python import namespace unchanged.
- Ship `validators/builtins.yaml`, `_prompts/propose.md`, and `_schemas/{llm,rules,eval,cli}/*.json` as package data loaded via `importlib.resources`.
- Change the `[ingest]` optional dependency to `markitdown[docx,pdf]>=0.1.5` so DOCX and PDF conversion work on clean wheel installs. PPTX is unsupported (converting a `.pptx` fails with a missing-dependency error).
- **Pure read-only dry `validate` & shared preflight (B1 / D7):** Dry `validate` (without `--apply`) now runs the same shared `preflight(proposal, vault)` pipeline as `apply` (rules including `.octopus-kb/rules.yaml`, write boundary, `add_alias`/`append_log` target existence, `source_span` bounds and source existence, lineage/unledgered source checks, and in-memory overlay lint) and performs zero filesystem writes (no `inbox/`, `rejections/`, `audit/`, or `locks/`). Decisions are recorded only with `--apply`.
- **Vault-local `.octopus-kb/rules.yaml` loaded (B1 / R9.1):** Optional `.octopus-kb/rules.yaml` user rules are now loaded and enforced alongside built-in rules across `validate`, `validate --apply`, `apply_proposal`, `inbox --review`, and `inbox --accept`.
- **Attempt-numbered audits & rolled-back retries (A3 / D8):** Audit entries now use attempt-numbered filenames (`audit/<id>.a<N>.json` with an `attempt` field; legacy `<timestamp>-<id>.json` records count as attempt 1). A `rolled_back` proposal can be retried as a new numbered attempt after re-running the full preflight.
- **Unledgered source integrity & image-loss reporting (A7 / M3 / C2):** Preflight and apply require unledgered primary raw sources to exist inside the vault and match `proposal.source.sha256` (rejecting with `source_missing` or `source_changed`). `ingest-file` records `source_sha256`, `original_format`, and `images_dropped` (exact placeholder count for DOCX; `unknown` with warning for PDF and other formats).
- **Model redaction default & proposal ID change (B3 / D5 / M4):** Secret patterns (private keys, Bearer tokens, `sk-`/`sk-proj-`/`sk-ant-`, `ghp_`/`github_pat_`, and `AKIA...`) are now always enforced; PII redaction defaults to `observe` (log only) on loopback endpoints (`http://localhost:11434/v1`, `127.0.0.1`, `[::1]`) and `enforce` (mask) on remote endpoints, and proposal identity now includes the raw source SHA-256 (`source_sha256`). Because the default policy digest and identity inputs changed, proposal IDs change compared to earlier versions: re-proposing an already-applied source produces a new proposal ID (`create_page` duplicates are blocked by `safety.create_target_exists`, but `append_log` entries can repeat once). `RunBudget` is documented as a per-request bound rebuilt on each `propose` call.
- **Model policy & LLM client diagnostics (B2 / B4 / Tier B R2):** Fail-closed policy denial and `served_model_mismatch` errors report the profile, URL/model pair (plus requested vs served names), and a copy-paste `OCTOPUS_KB_MODEL_POLICY` JSON snippet. Non-JSON/HTML 5xx LLM responses wrap as retryable `LLMNetworkError`, non-5xx non-JSON responses wrap as non-retryable `LLMError`, and `content: null` raises an empty-response `LLMError`.
- **Credential-free endpoints & unified diagnostic boundary (Tier B R2):** `config.toml`, `OCTOPUS_KB_MODEL_POLICY`, and `ChatClient` reject endpoint URLs containing userinfo (`user:pass@`) or credential query parameters (`key`, `token`, `secret`, `sig`, `auth`, `pass`, `cred`, case-insensitive) at load so credentials never reach HTTP client logs; pass API keys via `api_key_env`. `controls.scrub()` removes active process/header secrets alongside single-pass original-span secret/PII redaction (preserving ordinary technical prose and supporting full-width/dotted PII). Upstream and network diagnostics pass through `controls.safe_diag()` with `from None` exception chains; invalid served model names normalize to `<invalid served model name>`; upstream response bodies are never persisted to `deferred/` or `rejections/` (metadata keeps only status code, content-type, byte length, SHA-256, and JSON Pointer error paths). Explicit `null` or non-string `text_f4` policy values and `text_f4` in `config.toml` are rejected at load.
- **Declarative rule loading & inbox review parity (Tier B R2):** `.octopus-kb/rules.yaml` rejects non-finite numeric values (`NaN`/`Inf`) and translates YAML constructor errors to `ValidateInputError` (exit `2`). `inbox --review` shares the read-only audit check (open-transaction and already-applied state), forwards `--approval`, guards vault read I/O errors (exit `1`), and predicts `inbox --accept`.
- **Small contract fixes (B5):** Add optional `authority` to the 4 CLI provenance JSON schemas (with packaged mirrors); fix `scripts/bootstrap_vault.py` to write valid PageMeta and create `wiki/INDEX.md`; route all page-taking CLI commands through `_resolve_page_in_vault` and report missing in-vault files as `not_found` distinct from `outside_root`; extract H1 titles in MCP `kb_ingest`; make `approvals._b64decode` strict.

### Known limitations

- **Threat model guarantee and boundaries:** `octopus-kb` enforces one open transaction per vault (`pending` or `cleanup_pending: true` blocks new applies with `vault_has_open_transaction:<id>`) and conservative recovery (any read error or doubt stops recovery and preserves evidence). Any conflict detected before a mutation is preserved and reported (`rolled_back_with_conflicts` with retained conflicting backups). In scope: crashes at any point, cooperating `octopus-kb` processes, vaults cloned or synced with pre-planted symlinks or hard links in writable control namespaces and `wiki/` targets (see S3 below for ingest and frozen envelope exceptions), concurrent user edits in an editor (subject to R4 timestamp granularity below), case-insensitive filesystems (APFS), and I/O errors. Explicitly out of scope:
  - **(a) Hostile concurrent directory swaps:** A hostile local process racing directory swaps between our path check and our filesystem syscall (e.g. swapping a checked subdirectory under `wiki/` for a symlink to `raw/` immediately before `os.replace`, tracked as xfail `test_wiki_swap`); `openat`/dirfd directory pinning is not implemented.
  - **(b) Irreducible POSIX compare-then-mutate window:** A concurrent write landing in the irreducible window between our final comparison (SHA-256 content check plus `(st_size, st_mtime_ns, st_ctime_ns, st_dev, st_ino)` stability check, performed *after* temp file preparation and `fsync`) and the immediately following `os.replace` / `os.unlink` syscall (tracked as xfail `test_write_in_irreducible_replace_window_xfail`). POSIX has no compare-and-swap for regular files, and git and text editors share this window; every mutation prepares and fsyncs its temp file first.
  - **Filesystem timestamp granularity (R4):** In-place same-length overwrite detection during guarded reads (`guarded_replace`, `guarded_unlink`, and `prepare_ops` snapshots) relies on checking `(st_size, st_mtime_ns, st_ctime_ns, st_dev, st_ino)` before and after the read via both `fstat` and `lstat`. Detection therefore relies on filesystem timestamp granularity; an in-place same-length overwrite completing within the same timestamp tick cannot be distinguished by POSIX metadata alone.
- **Documented limitations planned for v0.6.2:**
  - **No-hardlink `O_EXCL` create fallback race (B3):** On filesystems without hard links (the `O_EXCL` fallback path in `_exclusive_create_bytes`), a concurrent save racing the fallback's failed `fsync` can still be lost if it occurs before the post-write stability stamp is captured or within the same filesystem timestamp tick. Minimal v0.6.1 mitigation: the fallback error handler checks the R4 stability stamp before unlinking and leaves the file intact as a conflict when unstable.
  - **Persistent sync failure barrier re-issue (B7):** After a persistent directory or file sync failure, a retry may not re-issue every durability barrier across all code paths. Minimal v0.6.1 mitigation: retries and terminal cleanup re-fsync operation-relevant barriers (vault root, `.octopus-kb/`, `rejections/`, `inbox/`, and `apply-log.jsonl` for applied cleanup) before dropping evidence.
  - **Pre-planted links in ingest and frozen envelope paths (S3, pre-existing on `main`):** Ordinary ingest destinations (`raw/`) and frozen envelope writes (`revisions/`, `activations/`, `staging/`) follow pre-planted links. Addressing frozen envelope paths requires a §9.4 governance freeze decision; tracked for v0.6.2.
  - **Out-of-order sync across retries (shared `txn/<id>`):** In a vault copy where sync delivers files out of order, an older cleanup record can remove a newer attempt's backup, and the page then stays but must be rolled back manually. Planned for v0.6.2 (attempt-scoped transaction directories).
  - **Apply-log reader disagreement on lone CR or malformed rejection lines:** The two `apply-log.jsonl` readers (`txn._apply_log_has_record` and `lineage.record_apply`) disagree on a lone carriage-return line ending or malformed/non-object lines when appending rejection entries. Planned for v0.6.2.
  - **Unexpected metadata files under `txn/`:** Regular metadata files such as `.DS_Store` directly under `.octopus-kb/txn/` are conservatively reported as an orphan transaction rather than distinguished as unexpected non-transaction files. Planned for v0.6.2.
- **Documented limitations planned for v0.7:**
  - **Strict Base64 padding in approval decoding (`approvals._b64decode`):** Mixed standard/URL-safe alphabets and illegal characters are rejected, while missing/partial trailing `=` padding, surrounding whitespace, and noncanonical pad bits are still accepted. Planned for v0.7.
  - **Missing leaf under valid internal directory symlink (`contained_leaf`):** Ordinary missing leaves report `not_found`, while a missing leaf underneath a valid in-vault directory symlink currently reports `outside_root` solely because an ancestor is a symlink (no escape is permitted). Planned for v0.7.
  - **Long fractional seconds in ISO timestamps (`controls.scan_text`):** ISO timestamps with up to 9 fractional digits (nanoseconds) are preserved in `enforce` mode, while unusually long fractional-second runs (10+ digits) can still match numeric mobile/card PII patterns. Planned for v0.7.
- **Scope and CLI contract notes (v0.6.1):**
  - **`inbox --list` read-only exception:** `octopus-kb inbox --list` deliberately exits `0` even when an open transaction exists and includes an `open_transaction` field; mutating and dry-run proposal gates (`validate`, `validate --apply`, `inbox --review`, and `inbox --accept`) all exit `2` on an open transaction.
  - **Draft generation during an open transaction:** `octopus-kb propose` remains allowed while a transaction is open because it writes no `wiki/` page.
  - **Direct adapter calls:** `ObsidianStore.apply_ops` is internal to the transaction layer (`txn.py`); direct callers are outside the D9 single-open-transaction and crash-recovery guarantee.
  - **Pre-release branch vaults:** Vaults touched by earlier pre-release builds of the v0.6.1 branch are not supported for cross-build upgrade recovery.
- **Governance approval scope and timestamp bounds (Gov-auth, frozen per D1 / F13):** A signed `publish` approval used to activate a revision also authorizes applying proposals derived from that revision (approval action/scope is not separated between publication and apply), and approval verification checks `expires_at` without validating `issued_at`. Deferred until after v0.8 under the §9.4 governance freeze.

## [0.6.0] - 2026-04-18

### Added

- Add committed reference corpus for the eval harness.
- Add eval task suite format and loader.
- Add grep and octopus-kb eval path runners.
- Add deterministic eval scoring and suite runner.
- Add `eval run` and `eval report` CLI commands.
- Add v1 deterministic benchmark artifacts and report.

## [0.5.0] - 2026-04-18

### Added

- Add minimal OpenAI-compatible LLM client and config loader.
- Add proposal schema and atomic append-only storage.
- Add declarative YAML validator chain for proposal rule gates.
- Add `propose` CLI command with one-shot non-JSON retry and provenance override.
- Add `validate`/`recover` CLI commands with audit-first staged proposal apply.
- Add `inbox` CLI command for human exception handling and override audit metadata.
- Add end-to-end propose-to-audit integration coverage.

## [0.4.0] - 2026-04-18

### Added

- Add `lookup` CLI command with decision-level JSON output.
- Add `retrieve-bundle` CLI command with ordered evidence JSON output.
- Add `neighbors` CLI command with graph context JSON output.
- Add `--json` output for `lint` for agent consumers.
- Add `--json` output and schema for `impacted-pages`.
- Add `kb` skill with SOP and slash recipes.
- Add Claude Code PreToolUse hook with deterministic retrieve-bundle marker guard.

### Fixed

- Accept vault-relative page paths in `impacted-pages`.

## [0.3.0] - 2026-04-18

### Added

- Add PageMeta JSON Schema as a shared validation floor and ship it as package data.
- Add runtime frontmatter schema validation helpers.
- Emit frontmatter schema findings from `lint_pages`.
- Add `validate-frontmatter` CLI command for strict frontmatter schema checks.

## [0.2.1] - 2026-04-17

### Fixed

- fix: gate canonical identity for raw sources; add wiki path-stem fallback.
- fix: quote user/content-derived frontmatter scalars and list items.
- fix: dedupe graph export alias nodes, emit related entity edges, and roll back failed artifact commits.
- fix: stage in-place vault migration writes with rollback tracking for modified and created files.
- fix: report malformed frontmatter as a migration parse failure.
- fix: align CLI exit codes with the plan contract and centralize path validation.

### Added

- Roadmap implementation execution plan and CLI baseline regression guard.
- Structured page metadata helpers for concept, entity, comparison, timeline, and changelog pages.
- Lint checks for duplicate canonical pages, unresolved frontmatter aliases, and canonical alias collisions.
- `vault-summary` CLI command for deterministic vault counts, entry presence, and lint finding summaries.
- `impacted-pages` CLI command for deterministic maintenance impact discovery.
- Version bump to `0.2.0` for the expanded public CLI and metadata/lint contract.
- Deterministic retrieval bundle helpers for schema, index, concept, entity, and raw-source traversal.
- Non-mutating maintenance planner and `plan-maintenance` CLI command for follow-up actions.
- Vault migration inspection and staged frontmatter normalization commands with conservative safety defaults.
- Graph export artifacts and `export-graph` CLI command for nodes, edges, manifests, and aliases.
- Expanded example vault and operator documentation for team workflows.

## v0.1.0 - 2026-04-05

First public release of `octopus-kb-compound`.

### Added

- `kb-retrieve` skill for schema-first, evidence-backed retrieval
- `kb-maintain` skill for ingest, metadata, links, and lint workflows
- Obsidian graph prompt pack with canonical linking policy
- Deterministic Python helpers for frontmatter, links, linting, vault scanning, and profile loading
- `octopus-kb` CLI with `lint` and `suggest-links`
- Minimal example vault with schema, index, log, concept, entity, and raw source pages
- Production-vault bootstrap script and production profile documentation
- GitHub Actions CI for pytest and CLI smoke checks

### Changed

- Link resolution now understands aliases, file stems, and relative path-style wikilinks
- Lint ignores folder-like targets and code-block pseudo links
- Vault scanning supports root profile excludes via `.octopus-kb.yml`

### Fixed

- CRLF frontmatter parsing
- Single-quoted frontmatter values
- Backslash escaping in rendered YAML
- Whitespace-only summaries emitting invalid YAML
- CLI handling for missing vault/page paths
