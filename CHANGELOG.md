# Changelog

## [0.7.0] - Unreleased

### Added

- **Unified PyYAML frontmatter codec & surgical alias edits (`yamlcodec.py`, T1):** Added `FrontmatterLoader` based on `yaml.BaseLoader` so every plain scalar remains a string with its raw spelling preserved (no implicit int/float/bool/null/timestamp coercion — preserving leading-zero IDs, `12:34`, `1.20`, `true`/`false`, `null`, and dates as strings matching v0.6), stripping a leading UTF-8 BOM consistently across `parse_document`, `validate-frontmatter`, and `profile.py`, preserving clip-chomped block scalar (`|`/`>`) semantics and `parse_document` empty-value `[]` compatibility, and rejecting duplicate or unhashable mapping keys. Migrated `frontmatter.py`, `profile.py` (fixing quoted and inline `exclude_globs` in `.octopus-kb.yml`, R14.5; invalid YAML profiles such as unquoted `*` globs exit `2` without traceback, naming the profile file and explaining to quote patterns starting with `*`), `adapters/obsidian/codec.py` (preserving unknown metadata keys regardless of value, including `None`/`null`), and `adapters/obsidian/store.py`. `add_alias` now performs a surgical span replacement on the `aliases` value node (or appends an `aliases:` block when absent in a block-style root mapping) instead of re-dumping frontmatter: every byte outside `aliases` — including comments elsewhere, quotes, CRLF, and scalar spellings — is preserved verbatim, while comments inside the replaced `aliases` span (detected via PyYAML scanner token gaps), anchors/aliases in the span, root flow mappings (`{...}`) with an absent `aliases` key (flow-root mappings with an existing `aliases` key are updated in place), scan/compose failures, or post-edit semantic mismatch safely refuse with `FrontmatterNotRoundTrippableError`.
- **Unified wikilink parser & path-first resolution (`links.py`, `lookup.py`, T2):** Added `WikiLink` and `parse_wikilinks` with Markdown fenced (`` ``` `` / `~~~`, including inside blockquotes) and inline code stripping across all consumers (`lint`, `suggest-links`, `neighbors`, `impact`, `retrieve`, `export`, `lookup`, and `store`). Targets are classified **before** stripping prefixes: any target containing `/`, starting with `./` or `/`, or ending in `.md` is an explicit path target, strips at most one leading `./` or `/`, and resolves strictly by exact, case-sensitive vault-relative path — trying as given and then with `.md` appended (exact filenames always beat extensionless forms; no title, alias, or case-fold fallback; fixing R11.1–4). One narrow exception allows verbatim `page.title` resolution strictly for active delivery-envelope revision part pages under `.octopus-kb/revisions/<rev>/<part>.md` when the target does not start with `./` or `/` and does not end in `.md`. `lookup` uses the exact same explicit-target resolver (`PageLinkIndex.resolve_explicit_matches`). Bare title/alias resolution applies only when unambiguous. `#heading`/`^block` fragments compute offsets on the original string (safe for casefold-expanding characters like `ß`) and resolve the page part only (with `[[#h]]`/`[[#^b]]` treated as same-page anchors). All embeds (asset and page embeds) are checked regardless of characters in target names (including apostrophes and quotes); missing or ambiguous-basename asset embeds report `BROKEN_LINK`. `normalize_page_name` preserves `+` and `#` so `C++`, `C#`, and `C` stay distinct without collision. `suggest-links` applies ASCII word boundaries only on ASCII word edges so aliases match inside running CJK text, and suppresses all overlapping occurrences longest-first (including repeated mentions, already-linked pages, and self-page mentions) before deduplicating pages.
- **Filename safety & `ingest-file` size/conversion limits (T3):** Generated ingest slugs and filenames (ingest titles and URL fallback slugs, with `fetch_url_as_markdown` carrying the full uncapped fallback slug to `generate_raw_page` so both CLI `ingest-url` and direct calls hash once) are capped at **120 UTF-8 bytes**, truncating on a character boundary and hashing the full source slug once (`-<sha256[:8]>`) after extension and collision suffix budgets are known while leaving short names unchanged. Proposal paths are never rewritten during `propose`, `validate`, or `apply`; preflight validates component length across every proposal path field (`source.path`, operation targets, and `source_span.path`) before rule deferral or inbox placement and refuses any component over **255 UTF-8 bytes** as `path_component_too_long:<path>`. `ingest-file` reads `ingest.max_file_bytes` from `.octopus-kb/config.toml` (default **64 MiB** / `67108864` bytes) and passes it directly into `convert_file_to_markdown`, refusing larger files before conversion with `ingest_file_too_large:<bytes>><limit>`. Converter exceptions (including `markitdown`'s own archive limits such as `ArchiveLimitExceeded`) are caught at the ingest boundary and reported as `ingest_conversion_failed:<ExcName>: <short message>` with exit `2` and no traceback while keeping the converter's internal limits intact.

### Fixed

- **Unified recovery apply-log consistency & superseding guard (v0.6.2 carry-overs, T4 / B1):**
  - Added a single shared log check (`txn._require_log_consistent`) called first in **every** recovery branch — pending rollback and terminal cleanup, both attempt-scoped `.octopus-kb/txn/<id>.a<N>/` and legacy bare `.octopus-kb/txn/<id>/` (and legacy `staging/<id>/`) layouts, across all statuses (`pending`, `applied`, `rolled_back`, `rolled_back_with_conflicts`) — before any page mutation, deletion, or quarantine, removing the earlier partial K4/N1 checks.
  - Every row in `.octopus-kb/apply-log.jsonl` matching `<id>` is validated regardless of row order or outcome using the shared byte-level reader (`apply_log_torn` on torn logs); any present `attempt` field that is not a positive integer (e.g., string, float, zero, negative, `null`, or boolean) refuses with `apply_log_invalid_attempt:<id>` (pointing to [docs/recovery.md](docs/recovery.md)) and leaves pages, txn tree, marker, and audit untouched. Rows without an `attempt` field and unrelated rows stay compatible.
  - For any `pending` audit of attempt `N` (scoped or legacy), recovery refuses without mutating the vault whenever a valid `applied` log row records attempt `M >= N` or a later closed audit attempt (`applied`, `rolled_back`, or `rolled_back_with_conflicts`) is already visible, reporting `txn_superseded:<id>@a<M>` for attempt-scoped layouts and keeping `legacy_txn_superseded:<id>@a<N>` for legacy layouts (all pointing to [docs/recovery.md](docs/recovery.md)). (Simultaneous `pending` + `applied` audits continue to refuse at history validation with `audit_history_conflict:<id>`.)

### Known limitations

- **Incomplete synced replicas without local later evidence:** Finish syncing all replicas before recovering an older or synced vault. While every recovery branch now validates matching `apply-log.jsonl` rows (`apply_log_invalid_attempt:<id>`) and refuses `pending` rollbacks contradicted by locally logged `applied` rows (`attempt >= N`) or visible later closed attempts (`txn_superseded:<id>@a<M>` / `legacy_txn_superseded:<id>@a<N>`), recovery still judges only the evidence present locally: if both later audits and the `apply-log.jsonl` entry are missing (`missing`, `empty`, or `lagging` log), an older `pending` audit can still roll that page back (displaced legacy bytes remain in `.octopus-kb/legacy-quarantine/<id>.<n>/new/`). See [docs/recovery.md](docs/recovery.md).

## [0.6.2] - 2026-12-16

### Fixed

- **Attempt-scoped transaction folders & legacy quarantine (V1):** Each apply attempt now stages under `.octopus-kb/txn/<id>.a<N>/`, matching its audit `audit/<id>.a<N>.json`, and records that attempt-scoped folder in `staging_path`. Cleanup and recovery of attempt `N` touch only `<id>.a<N>/` (keeping validated deletion for attempt-scoped folders), so an older attempt's cleanup can never touch a newer attempt's backup, and any `<id>.a<N>/` folder without a matching audit is refused as `orphan_transaction:<id>.a<N>` without deletion. Legacy v0.6.1 bare `.octopus-kb/txn/<id>/` folders use one shared ownership decision across apply, pending recovery, and terminal cleanup (`audit.resolve_legacy_txn_owner`) and are **never deleted automatically**: wherever terminal cleanup would delete a legacy bare `txn/<id>/` folder (in full or in part, including conflict cleanup), the whole folder is atomically renamed to `.octopus-kb/legacy-quarantine/<id>.<n>/` and both existing `txn/` and `legacy-quarantine/` directories are fsynced before clearing `cleanup_pending` (including on retries after an interrupted rename, keeping the marker on sync error); `legacy-quarantine/` is ignored by open-transaction scans and validated by `check_control_tree` (refusing symlinks, FIFOs/non-regular files, and hard-linked regular files, all pointing to [docs/recovery.md](docs/recovery.md)). Before mutating any page during a `pending` legacy bare-folder recovery, `apply-log.jsonl` is read with the shared byte-level reader; any `applied` record for the same proposal ID at the same or a later attempt refuses with `legacy_txn_superseded:<id>@a<N>` without changing pages, folder, or marker (torn logs still refuse with `apply_log_torn`). Before any restore or quarantine from a bare `txn/<id>/` folder, every surviving file present is hash-verified (`backup/` against `before_sha256` and `new/` against `after_sha256`): normal pending, `applied`, and `rolled_back` checks require the full set of recorded backups and staged files, whereas `rolled_back_with_conflicts` terminal cleanup requires the conflicting paths' backups plus at least one verified evidence file (`backup/` or `new/`), refusing with `legacy_txn_ownership_unproven:<id>` (and keeping both the folder and `cleanup_pending` marker) on any mismatch, missing hash, or missing required file. Legacy `rolled_back` terminal cleanup first checks live pages and refuses with `legacy_txn_ownership_unproven:<id>` if any modified page with a real change (`before_sha256 != after_sha256`, skipping no-op modified pages whose before and after hashes are equal) still matches `after_sha256`, or if any created page still exists with its recorded inode or `after_sha256`. A `pending` legacy bare transaction whose entire `txn/<id>/` folder is missing refuses with `legacy_txn_evidence_missing:<id>` without mutating any page (a terminal audit whose folder was already removed after completed cleanup still clears `cleanup_pending`). When recovery needs a missing backup while positive-numbered candidate directories exist under `.octopus-kb/legacy-quarantine/<id>.<n>`, the refusal lists only those positive-numbered candidate directories. Ambiguous bare folders refuse both apply and recovery with `legacy_txn_ambiguous:<id>` while independent numbered orphans `<id>.a<N>/` remain preserved separately. Two explicit legacy exceptions apply instead of `legacy_txn_ambiguous:<id>`: a completed `rolled_back_with_conflicts` audit (`cleanup_pending: false`) deliberately retains its conflicting backup under `.octopus-kb/txn/<id>/` without blocking unrelated work, and a bare `.octopus-kb/txn/<id>/` folder with no audit record at all reports `orphan_transaction:<id>`. All legacy, orphan, and quarantine refusal messages point to [docs/recovery.md](docs/recovery.md) for the manual recovery and `legacy-quarantine/` inspection procedure.
- **Single byte-level `apply-log.jsonl` reader (V2):** Both `txn._apply_log_has_record` and `lineage.record_apply` (under the allowed §9.4 exception) now share one byte-level reader (`resolver.read_apply_log`) requiring LF line endings (a lone CR or CRLF is torn), valid UTF-8, and one JSON object per line, raising `ValidateRuntimeError("apply_log_torn")` on any other content. The rejection-entry append path now refuses torn or invalid logs identically to the applied path, and I/O errors surface as `ValidateRuntimeError` (CLI exit `1`, no traceback).
- **Stray files under `txn/` (V3):** Regular files directly under `.octopus-kb/txn/` are no longer treated as transactions. Known OS metadata files (`.DS_Store`, `Thumbs.db`, `desktop.ini`, and AppleDouble `._*`) are ignored by open-transaction scanning and never deleted; any other non-directory entry (including special files such as FIFOs) refuses both discovery and locked apply/recovery walks with `unexpected_txn_entry:<name>` telling the user to remove it (never reported as an orphan ID and never deleted). Symlinks directly under `txn/` remain refused as `control_tree_unsafe`.
- **Pre-planted links in ingest and envelope writes (V4 / S3 / D10):** Ordinary ingest destinations under `raw/` (CLI `ingest-url`/`ingest-file`, MCP `kb_ingest`, and `generate_raw_page`) enforce explicit `vault=` ancestor-chain validation down to the leaf; when `vault=` is omitted, `generate_raw_page` accepts only a lexical `<vault>/raw/<file>` destination where `<vault>`, `<vault>/raw`, and either `<vault>/.octopus-kb/` or `<vault>/wiki/` are real directories verified with `lstat` (and not nested under another vault or `raw/`), refusing everything else with `ingest_vault_required` and an example `vault=` call. Ingest creates its short temp file (`.okb-<8 hex>.tmp`, supporting long legal titles) via `os.open(..., O_CREAT | O_EXCL | O_NOFOLLOW, 0o666)` so the kernel applies the process umask directly without mutating process-wide `os.umask`. Envelope writes under `.octopus-kb/revisions/`, `.octopus-kb/activations/`, `.octopus-kb/staging/`, and the `.octopus-kb/active/` pointer temporary file (`active/.<logical>.tmp`, created exclusively with `O_EXCL`/`O_NOFOLLOW`, under the narrow D10 §9.4 exception) reuse the existing resolver and transaction guards to refuse symlinked parents, symlinked leaves, and hard-linked leaves (`st_nlink > 1`).

### Known limitations

- **Finish syncing before recovering an upgraded or synced vault.** Recovery judges only the evidence present locally. If a committed retry's audit and its `apply-log.jsonl` entry have not yet arrived on a replica, an older `pending` legacy audit can still roll that page back. Records that arrive later do not restore the live text, although the committed bytes stay under `.octopus-kb/legacy-quarantine/<id>.<n>/new/`. See [docs/recovery.md](docs/recovery.md). Tracked for v0.7: refuse an older `pending` legacy audit whenever a later closed attempt is visible, and refuse matching `applied` log rows whose `attempt` field is not a positive integer.
- **Documented filesystem limitations (no planned fix):**
  - **No-hardlink `O_EXCL` create fallback race (B3):** On filesystems without hard links (the `O_EXCL` fallback path in `_exclusive_create_bytes`), a concurrent save racing the fallback's failed `fsync` can still be lost if it occurs before the post-write stability stamp is captured or within the same filesystem timestamp tick. Minimal mitigation retains the file intact as a conflict when unstable; no planned fix.
  - **Persistent sync failure barrier re-issue (B7):** After a persistent directory or file sync failure, a retry may not re-issue every durability barrier across all code paths. Minimal mitigation re-fsyncs operation-relevant barriers (vault root, `.octopus-kb/`, `rejections/`, `inbox/`, and `apply-log.jsonl` for applied cleanup) before dropping evidence; no planned fix.

## [0.6.1] - 2026-12-16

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
- **Credential-free endpoints, active-credential boundary & unified diagnostics (Tier B R2–R4):** `config.toml`, `OCTOPUS_KB_MODEL_POLICY`, and `ChatClient` reject endpoint URLs containing userinfo (`user:pass@`) or query parameter names matching the built-in sensitive name check: whole tokens split on `_`, `-`, `.`, and camelCase boundaries (case-insensitive) or compacted names matching `key`, `apikey`, `token`, `secret`, `sig`, `signature`, `auth`, `authorization`, `pass`, `passwd`, `password`, `pwd`, `cred`, `creds`, `credential`, `credentials`, `session`, or `cookie`, plus compacted names ending with `token`, `secret`, `password`, `passwd`, or `apikey` (for example, `api_key`, `accessToken`, `password`, `session_id`, `sessionId`, and `accesstoken` are rejected, while `author`, `design`, `api-version`, `keyword`, `monkey`, and single-word `sessionid` are accepted; this name-based check targets common credential parameter names rather than arbitrary query-credential detection). `/chat/completions` is appended to the parsed URL path while preserving query strings. `ChatClient` idempotently attaches one `logging.Filter` to `httpx` and `httpcore` loggers (without altering log levels) to sanitize URLs, active secrets, response reason phrases, and exception/stack fields (`exc_info` formatted once through scrubbing into `exc_text` with `exc_info` cleared, plus `exc_text` and `stack_info`). Active credentials in `secret_scope` (length ≥ 8; shorter known secrets are ignored for scrubbing) are masked in outbound prompts on every path (CLI, MCP, library, and direct `ChatClient` message copies), and one unified gate (`controls.assert_no_active_secret`) checks both raw text and recursively decoded JSON keys and string values on every selected live response, cache replay, and late store winner before writing anything, rejecting matches with `model_output_contains_credential` (persisting only SHA-256 and byte length, never copying a pre-existing blocked record to a new sink; late winners also undergo schema validation). Served model names are compared raw against the requested model and allowlist before display sanitising: omitted `model` keeps its fallback to the requested model, while explicit `null`, empty, non-string, or invalid names fail closed with `served_model_invalid` (no allowlist suggestion snippet), and `<invalid served model name>` is rejected in policies and profiles. Pydantic validation errors report field paths and error types only (`errors(include_input=False, include_url=False)`). Upstream error metadata captures SHA-256, byte length, and actual `Content-Type` from decoded response bytes (after HTTP content-encoding decompression) before JSON parsing, and schema rejection root pointers use the RFC 6901 empty string (`""`). Upstream and network diagnostics pass through `controls.safe_diag()` with `from None` exception chains; explicit `null` or non-string `text_f4` policy values and `text_f4` in `config.toml` are rejected at load.
- **Best-effort free-text redaction & span merge (Tier B R3):** Free-text secret masking is explicitly documented as best-effort and pattern-based; the security boundary is the fail-closed model allowlist plus exact active-credential scrub and reject. Bare auth-scheme detection requires the same line, value length ≥ 8, and a digit or punctuation, while `Authorization`/`Proxy-Authorization` header values are masked to end of line (including trailing-whitespace folded continuations) and scheme matching tries each candidate start. Enforce mode performs a single sorted merge across all secret, active-secret, and PII spans (fixing overlap loss and quadratic scaling), and PII matching handles sentence-final periods after dotted phone numbers plus full-width digits in email domains.
- **Declarative rule loading & inbox review parity (Tier B R2–R4):** `.octopus-kb/rules.yaml` rejects non-finite numeric values (`NaN`/`Inf`) and cyclic YAML aliases (identity-tracked walk) and translates YAML constructor errors to `ValidateInputError` (exit `2`). Missing, malformed, limit-exceeding (including JSON decoder `ValueError` integer-digit limits), or unreadable approval files and inbox stat I/O errors translate to `ValidateInputError` (exit `2`) or `ValidateRuntimeError` (exit `1`) across `validate`, `inbox --review`, and `inbox --accept` with no tracebacks. Plain (non-JSON) `inbox --review` prints the predicted `accept_preflight` outcome on its own line alongside the original rule history.
- **Small contract fixes (B5):** Add optional `authority` to the 4 CLI provenance JSON schemas (with packaged mirrors); fix `scripts/bootstrap_vault.py` to write valid PageMeta and create `wiki/INDEX.md`; route all page-taking CLI commands through `_resolve_page_in_vault` and report missing in-vault files as `not_found` distinct from `outside_root`; extract H1 titles in MCP `kb_ingest`; make `approvals._b64decode` strict.

### Known limitations

- **Threat model guarantee and boundaries:** `octopus-kb` enforces one open transaction per vault (`pending` or `cleanup_pending: true` blocks new applies with `vault_has_open_transaction:<id>`) and conservative recovery (any read error or doubt stops recovery and preserves evidence). Any conflict detected before a mutation is preserved and reported (`rolled_back_with_conflicts` with retained conflicting backups). In scope: crashes at any point, cooperating `octopus-kb` processes, vaults cloned or synced with pre-planted symlinks or hard links in writable control namespaces and `wiki/` targets (ingest and envelope write paths were hardened in v0.6.2 under D10), concurrent user edits in an editor (subject to R4 timestamp granularity below), case-insensitive filesystems (APFS), and I/O errors. Explicitly out of scope:
  - **(a) Hostile concurrent directory swaps:** A hostile local process racing directory swaps between our path check and our filesystem syscall (e.g. swapping a checked subdirectory under `wiki/` for a symlink to `raw/` immediately before `os.replace`, tracked as xfail `test_wiki_swap`); `openat`/dirfd directory pinning is not implemented.
  - **(b) Irreducible POSIX compare-then-mutate window:** A concurrent write landing in the irreducible window between our final comparison (SHA-256 content check plus `(st_size, st_mtime_ns, st_ctime_ns, st_dev, st_ino)` stability check, performed *after* temp file preparation and `fsync`) and the immediately following `os.replace` / `os.unlink` syscall (tracked as xfail `test_write_in_irreducible_replace_window_xfail`). POSIX has no compare-and-swap for regular files, and git and text editors share this window; every mutation prepares and fsyncs its temp file first.
  - **Filesystem timestamp granularity (R4):** In-place same-length overwrite detection during guarded reads (`guarded_replace`, `guarded_unlink`, and `prepare_ops` snapshots) relies on checking `(st_size, st_mtime_ns, st_ctime_ns, st_dev, st_ino)` before and after the read via both `fstat` and `lstat`. Detection therefore relies on filesystem timestamp granularity; an in-place same-length overwrite completing within the same timestamp tick cannot be distinguished by POSIX metadata alone.
- **Documented filesystem limitations (no planned fix):**
  - **No-hardlink `O_EXCL` create fallback race (B3):** On filesystems without hard links (the `O_EXCL` fallback path in `_exclusive_create_bytes`), a concurrent save racing the fallback's failed `fsync` can still be lost if it occurs before the post-write stability stamp is captured or within the same filesystem timestamp tick. Minimal v0.6.1 mitigation: the fallback error handler checks the R4 stability stamp before unlinking and leaves the file intact as a conflict when unstable; no planned fix.
  - **Persistent sync failure barrier re-issue (B7):** After a persistent directory or file sync failure, a retry may not re-issue every durability barrier across all code paths. Minimal v0.6.1 mitigation: retries and terminal cleanup re-fsync operation-relevant barriers (vault root, `.octopus-kb/`, `rejections/`, `inbox/`, and `apply-log.jsonl` for applied cleanup) before dropping evidence; no planned fix.
- **Documented limitations planned for v0.7:**
  - **Strict Base64 padding in approval decoding (`approvals._b64decode`):** Mixed standard/URL-safe alphabets and illegal characters are rejected, while missing/partial trailing `=` padding, surrounding whitespace, and noncanonical pad bits are still accepted. Planned for v0.7.
  - **Missing leaf under valid internal directory symlink (`contained_leaf`):** Ordinary missing leaves report `not_found`, while a missing leaf underneath a valid in-vault directory symlink currently reports `outside_root` solely because an ancestor is a symlink (no escape is permitted). Planned for v0.7.
  - **Long fractional seconds in ISO timestamps (`controls.scan_text`):** ISO timestamps with up to 9 fractional digits (nanoseconds) are preserved in `enforce` mode, while unusually long fractional-second runs (10+ digits) can still match numeric mobile/card PII patterns. Planned for v0.7.
  - **Endpoint query-value trailing-slash identity (`controls.Policy._entry`, `controls.interpretation_key`):** Policy allowlist matching and replay-key identity strip trailing `/` from the full endpoint string rather than normalizing only the URL path, so two endpoint URLs whose query values differ only by a trailing `/` (for example, `?region=zone` vs `?region=zone/`) collide in authorization and replay while the outbound request preserves the query string. Planned for v0.7.
  - **Single-word lowercase `sessionid` query parameter (`controls._is_sensitive_query_key`):** Separator-delimited (`session_id`) and camelCase (`sessionId`) forms are rejected, while the single lowercase word `sessionid` falls outside the explicit token and compact suffix list and is currently accepted. Planned for v0.7.
  - **Quoted bare auth-scheme values ending in a period (`controls._VAL_PAT`):** A quoted single-line bare `Bearer`/`Basic`/`Token` value of length ≥ 8 containing a digit and ending in a terminal period (`.`) is not matched because the bare-scheme pattern excludes a trailing period to avoid absorbing prose punctuation (explicit `Authorization`/`Proxy-Authorization` headers still mask it to end of line). Planned for v0.7.
  - **Upstream error metadata byte basis (C5):** Upstream error `byte_length` and `sha256` are measured on decoded response bytes (after HTTP content-encoding decompression such as gzip) before JSON parsing rather than raw compressed wire bytes. Planned for v0.7 if compressed wire-byte accounting is needed.
- **Scope and CLI contract notes (v0.6.1):**
  - **Best-effort free-text secret masking & known gaps:** Free-text note masking is best-effort and pattern-based; the protection boundary is the fail-closed model allowlist plus exact active-credential scrub and reject. Known free-text gaps include inline-code or split continuations (wrapped keys inside backticks or alphabetic continuations followed by prose), percent-encoded query parameter names in notes (endpoint URLs at config/policy/client load decode and reject them), short values (known secrets shorter than 8 characters are ignored for scrubbing, and bare scheme values shorter than 8 characters are not masked outside headers), and mixed-separator phone formats.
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
