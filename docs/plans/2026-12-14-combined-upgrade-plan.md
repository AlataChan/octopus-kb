# octopus-kb: Combined Upgrade Plan & Final Conclusion (v0.6.1 → v0.8)

Date: 2026-12-14 · Baseline: `main@6be89dc` plus uncommitted changes (`inbox.py`, `tests/test_inbox.py`, `README.md`, `docs/architecture.md`, `.gitignore`)
Status: **FINAL. Decisions D1–D7 signed off on 2026-12-14, D8 on 2026-12-15 (§7). The final pre-implementation review (F1–F14, §10) was integrated on 2026-12-15. Implementation has not started yet.**

## 0. Sources and how they were reconciled

| Source | Role |
|---|---|
| [Review A (Cla, Reviewer)](../reviews/2026-12-14-deep-review-claude.md) | First deep review: C1–C4, area findings, initial roadmap |
| [Review B (Gem, Reviewer)](../reviews/2026-12-14-deep-review-agy.md) | Independent review: R1–R14, critique of A's roadmap |
| [Verification V (Dex, Reviewer)](../reviews/2026-12-14-deep-review-codex-verification.md) | Adjudicated A and B with probes, and added M1–M5 |
| Final review F (Cla, Architect), §10 | Checked the Tier A fix designs against the code and ran 14 probes. It added F1–F14, which are integrated into §3 |
| [2026-11-09 second review](../reviews/2026-11-09-lightweight-wiki-preprocessing-second-review.md) | Product boundary: no OCR, no vectors, accuracy over "every file succeeds" |

**Reconciliation rules:**
1. Only findings that V marked CONFIRMED or PARTIAL are planned. Where a finding is PARTIAL, only the confirmed scope is fixed.
2. Wherever V refuted a claim, that claim is dropped (§6), even if it appeared in A or B.
3. Findings that V did not explicitly score are planned only if two reviews agree on them and the code was read ([C]). These come from A §3.3 and the A-area findings that B agreed with.
4. Product boundary ([AGENTS.md](../../AGENTS.md)): a lightweight LLM-Wiki/Obsidian preprocessor. No OCR, no embeddings or vector DB, no SQLite search cache.

Test baseline: 336 core tests plus 3 MCP tests passing (A, B and V each reproduced this).

---

## 1. Final conclusion

1. **The project is not safe to use on a real vault until v0.6.1 ships.** Three independent destructive paths were reproduced: C1 (proposal ID → `rmtree`), R1 (`create_page` overwrites existing files) and R3 (recovery deletes the vault). M1 adds a fourth: an inbox retry destroys the rollback copy. None of these needs a live LLM.
2. **The release order is safety → installability → content fidelity → retrieval.** No new features land before v0.6.1.
3. **The governance layer is frozen, not deleted.** V measured the impact (24% of tests are phase tests, and a broad simulation broke 16%). It also confirmed that pinned parser-contract fixtures exist. So there is no new multi-tenant or crypto scope, only targeted bug fixes. Whether to slim it later depends on D1.
4. **Images will not use Obsidian `![[...]]`, and relative links alone are not enough for Dify.** V showed that Dify only fetches http(s) image URLs. Images are stored locally with standard Markdown links, and delivery to Dify is handled at the import boundary (D2).
5. **Retrieval stays pure Python.** FTS5 trigram is rejected because it cannot match 2-character Chinese terms (verified with a probe).

---

## 2. Master finding register

**Status:** V = verification verdict. **Ver** = target release. Severity uses V's scale.

### 2.1 Destructive or data-loss findings (all go in v0.6.1 Tier A)

| ID | Finding | V | Sev | Ver |
|---|---|---|---|---|
| C1 | Unchecked proposal ID used in `rmtree` (`apply.py:150-152`). The ID also flows into audit, decision, lineage and inbox paths (C1.2). | CONFIRMED | Critical | 0.6.1-A |
| R3.1 | `recover_proposal` runs `rmtree(root / staging_path)`. An empty, `.` or omitted value deletes the vault (`apply.py:205-233`). | CONFIRMED | Critical | 0.6.1-A |
| R3.2 | Recovery copies or unlinks unvalidated `modified`/`created` ledger paths. | CONFIRMED | Critical | 0.6.1-A |
| R3.3 | A dry `validate` writes decision JSON outside the vault through the ID (`apply.py:293-320`). | CONFIRMED | High | 0.6.1-A |
| R1 | `create_page` overwrites existing `raw/`, `AGENTS.md`, `wiki/INDEX.md` and wiki pages (`store.py:117-120,139-167`). | CONFIRMED | Critical | 0.6.1-A |
| M1 | An inbox retry after an interrupted write replaces the only backup, and recovery then reports `rolled_back` while the edit is still on disk. | new (V) | Critical | 0.6.1-A |
| M2 | A legal 64-hex proposal ID equal to a logical document ID deletes staged envelope evidence, because both share `.octopus-kb/staging/`. | new (V) | High | 0.6.1-A |
| R5.1 | Propose deferrals (`deferred-*.json` stubs) land in the inbox, and `--accept` hard-rejects and deletes them. | CONFIRMED | High | 0.6.1-A |
| R5.2 | `accept_inbox` unlinks the item even when apply returns `approval_required`, `lineage_*` or `rejected_post_lint` (`inbox.py:75-84`). | CONFIRMED | High | 0.6.1-A |
| R6 | `propose_from_part` writes the caller's body outside the vault before rejecting it (`propose.py:256-274`). This is the library API. | CONFIRMED | High | 0.6.1-A |
| R12.4/12.7 | Parent-symlink escape. Apply rejects it, but a dry run passes. The adapter itself has no containment. | CONFIRMED | High | 0.6.1-A |
| C3 | `add_alias` re-renders frontmatter lossily: inline lists and unindented lists lose aliases, and tags become a string. | CONFIRMED | High | 0.6.1-A (guard), 0.7 (codec) |
| R4.1 | `add_alias` corrupts block-wrapped summaries (more than 72 characters, written by `render_frontmatter`). *Flat summaries written by `create_page` survive (R4.2 refuted).* | PARTIAL | High | 0.6.1-A (guard), 0.7 (codec) |
| A-dur | Apply has no per-vault lock, and `write_pending` has no `O_EXCL`. Concurrent applies can leave duplicate audit entries that brick the proposal. Staged pages are not fsynced before `os.replace`. (A §3.3, B agreed) | A+B [C] | High | 0.6.1-A |

### 2.2 Installability and evidence integrity (v0.6.1 Tier A)

| ID | Finding | V | Sev | Ver |
|---|---|---|---|---|
| C4 | The wheel lacks `builtins.yaml`, `prompts/propose.md` and the llm/rules/eval schemas, so an installed `propose`/`validate`/`eval` exits 1. | CONFIRMED | High | 0.6.1-A |
| M5 | The `[ingest]` extra (`markitdown>=0.1`) does not install `mammoth`, so DOCX conversion fails on a clean install. | new (V) | High | 0.6.1-A |
| CI | CI is editable-only, on Python 3.11 only. It runs no MCP tests and no wheel smoke test. (A, B, V C4.2) | CONFIRMED | High | 0.6.1-A |
| M3 | An ordinary (unledgered) raw source can change between propose and apply without detection, and the audit keeps the old SHA. | new (V) | High | 0.6.1-A |
| C2 | DOCX images are discarded (`![](data:image/png;base64...)`), and no source hash is recorded. | CONFIRMED | High | 0.6.1-A (detect & report), 0.7 (preserve) |

### 2.3 Correctness and workflow (v0.6.1 Tier B)

| ID | Finding | V | Sev | Ver |
|---|---|---|---|---|
| R9.1 | `.octopus-kb/rules.yaml` is documented but never loaded (`apply.py:102`, `inbox.py:95`). | CONFIRMED | High | 0.6.1-B |
| R12.1-3,5,6 | A dry `validate` passes proposals that fail on apply: missing alias target, inverted span, missing span file or lines, missing lineage, overlay lint. | CONFIRMED | Med–High | 0.6.1-B |
| R12.8 | A dry `validate` writes to `inbox/` and `rejections/`. | PARTIAL | Low | 0.6.1-B (D7) |
| R2.1 | The default model policy blocks every `config.toml` profile except local `qwen2.5:7b`. This includes the README's own default (`local-large`). | CONFIRMED | High | 0.6.1-B (D4) |
| R2.4 | Strict served-model equality fails after a charged send when the provider returns a dated snapshot name. | CONFIRMED | Medium | 0.6.1-B |
| R7.1 | `_GENERIC_PHONE_RE` masks ISO dates and timestamps across newlines in `enforce` mode, which is the default. | CONFIRMED | High | 0.6.1-B (D5) |
| R7.2 | `RunBudget` is rebuilt on every propose call, so the multi-call limits never bind. | CONFIRMED | Medium | 0.6.1-B (document scope) |
| M4 | Redaction makes two different edits collide on the same proposal identity (`ProposalCollisionError`). | new (V) | Medium | 0.6.1-B |
| A-llm | A non-JSON HTTP body raises `JSONDecodeError`, which `LLMError` does not catch. `content: null` becomes `"None"`. (A, B agreed) | A+B [C] | Medium | 0.6.1-B |
| R10.1 | Active-revision provenance `authority` violates 4 CLI JSON schemas. *Not "every" output (R10.2 refuted).* | CONFIRMED | Medium | 0.6.1-B |
| R13.1-2 | A freshly bootstrapped vault fails `lint`: `layer: system`, and no `wiki/INDEX.md` is created. | CONFIRMED | Medium | 0.6.1-B |
| R13.3,13.5 | Relative page arguments for `suggest-links` and `plan-maintenance` fail outside the vault working directory. A missing file is reported as `outside_root`. | PARTIAL/CONF | Low–Med | 0.6.1-B |
| R14.1 | MCP `kb_ingest` titles every untitled document `source`. | CONFIRMED | Medium | 0.6.1-B |
| Rel | No `__version__` or `--version`. The User-Agent hardcodes `0.6`. The CHANGELOG lacks Phase 1c/2a and multi-term entries. The uncommitted `inbox.py` fix needs to be committed. (A) | [C] | Low | 0.6.1-B |

### 2.4 Content fidelity (v0.7)

| ID | Finding | V | Ver |
|---|---|---|---|
| C3/R4 (full) | Replace the 5 hand-written YAML parsers and renderers with one PyYAML codec. It needs a custom loader because PyYAML coerces dates and `no`/`off` (V d.1/d.2 confirmed). | CONFIRMED | 0.7 |
| C2 (full) | Preserve DOCX images: decode `keep_data_uris=True` payloads to `raw/assets/`, keep placement, and handle one image referenced twice (V C2.3). | CONFIRMED | 0.7 |
| Links | Wikilinks: `#heading`, `^block` and `![[x.png]]` embeds are reported as BROKEN_LINK. Code blocks are stripped only in lint. `C++`/`C#`/`C` collide. (A, B agreed) | [C]/[P] | 0.7 |
| R11.1-3 | Title-keyed maps resolve explicit links to the wrong path. *R11.4 export/canonical-lint partial.* | CONFIRMED/PARTIAL | 0.7 |
| CJK | `suggest-links` boundary fails on Chinese text. Slugs have no byte cap, so names longer than 255 bytes fail on Linux ext4. (A, B) | [C]/[P] | 0.7 |
| R8.1-3,6 | The propose prompt lacks PageMeta constraints, sends the full raw title as a whole-string query, gives the model no summaries, and has no `created_at` format check. *R8.4 unverifiable, R8.5 partial.* | CONFIRMED | 0.7 |
| R10.3-4 | Revision part titles (`part-0`) collide across documents. Combined-path lint findings lose provenance. | CONFIRMED | 0.7 |
| R14.2-5 | MCP neighbors path normalisation, MCP propose `profile` type, eval drift counting non-applied audits, eval corpus path resolved against the working directory, `.octopus-kb.yml` quoted/inline globs. | CONFIRMED/PARTIAL | 0.7 |
| Migrate | Defaults (`lang: en`, `summary: ""`, `layer: wiki` for raw) fail lint. `exclude_globs` is ignored. (A, B) | [C] | 0.7 |
| R2.4b | Optional `served_model_match: prefix` policy field. | — | 0.7 |

### 2.5 Retrieval and eval honesty (v0.8)

| ID | Finding | Ver |
|---|---|---|
| R8.3 / A §3.2 | In legacy query mode, a single concept hit returns **all** raw sources (`retrieve.py:254-255`). | 0.8 |
| A §3.2 | No ranking. Comparison and timeline roles are never matched. The `chars/4` token estimate undercounts Chinese. | 0.8 |
| Eval | `retrieve-bundle` is never evaluated. The expected relationship results look circular. The grep baseline is a straw man. The three drift tasks are identical. | 0.8 |
| R14.4a | `eval/drift.py` counts `pending` and `rolled_back` audits. (Moved here if not done in 0.7.) | 0.8 |

### 2.6 Governance (frozen; targeted fixes only)

| ID | Finding | Ver |
|---|---|---|
| M2 | Separate the staging namespaces (fixed in 0.6.1-A). | 0.6.1-A |
| Gov-b64 | `_b64decode(validate=False)` drops URL-safe characters, so the fallback is dead code (A, B). | 0.6.1-B |
| Gov-perf | `_managed_by_inode` runs an `rglob` on unmanaged paths when managed directories exist. Short-circuit when `st_nlink < 2` (B, V nuance). | 0.7 |
| Gov-auth | A `publish` approval also authorises applying any proposal derived from that revision. Approvals never check `issued_at`. | Deferred after v0.8 (D1 = freeze). Documented as a known limitation in v0.6.1. |
| Gov-gc | No garbage collection or rollback for revisions and staging. A corrupt middle line in an activation log crashes `load_view`. `DURABILITY_LOG` grows without bound. | Deferred after v0.8 (D1 = freeze) |

---

## 3. v0.6.1 implementation plan

**Release goal:** no destructive writes, no silent data loss on supported operations, installable from a wheel.
**Method:** RED-first. Every item starts by turning the matching V probe from [V §6 replay files](../reviews/2026-12-14-deep-review-codex-verification.md), or the matching F probe from §10, into a failing pytest. Commits are atomic, one item each, and the full suite runs after each item. The committed pytest regressions are the release gate. The V replay scripts print observations for buggy code and are not pass/fail checks on fixed code.

### Step 0 — baseline (before any Tier A item)
- On `feature/v0.6.1-safety`, commit the pending `inbox.py` + `tests/test_inbox.py` fix (B6 previously listed this last, but A3 edits the same file). Also commit this plan and the four review documents, so the probes and the plan exist in any worktree.

### Tier A — must ship (blocks release) · estimate 3.5–4 days

**A1. ID and ledger path safety** (C1, C1.2, R3.1-3, M2, F1, F7)
- Add a single `safe_proposal_id(value) -> str` helper: `re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)`, otherwise `ValidateInputError("invalid_proposal_id")`. Use `fullmatch`, because `$` accepts a trailing newline. Put the helper in a leaf module (for example `proposals.py`) rather than `apply.py`, because `audit.py` and `lineage.py` cannot import `apply.py` without a cycle.
- Call it at the top of `validate_proposal_file`, `apply_proposal`, `recover_proposal`, `_write_decision`, inbox load/accept/reject, `write_lineage`/`assess_lineage` and `audit.*`, before schema evaluation.
- Add `pattern` to `id` in `schemas/llm/proposal.json`.
- Decision sink: if the ID is invalid, the rejection is written as `rejections/invalid-<sha256(file bytes)[:16]>.json`. It is never named after the ID.
- Move the apply transaction directory to `.octopus-kb/txn/<id>/`, separate from envelope `staging/` (M2). Recovery accepts the legacy `staging/<id>` only when the path equals exactly that string. Legacy cleanup removes only its `backup/` and `new/` children, never `staging/<id>` itself, because that directory may hold envelope evidence (M2).
- Recovery derives the transaction directory from the validated ID and ignores `staging_path` except for the legacy equality check. Every `modified`/`created` entry must pass `_write_boundary_error` and be contained under the vault and txn directory before any mutation.
- **Hash-guarded recovery (F1).** The pending ledger records, for each path, `before_sha256` (null for a create) and `after_sha256` (the staged content).
  - Recovery deletes a `created` path only if its current hash equals `after_sha256`.
  - Recovery restores a `modified` path only if its current hash equals `after_sha256` or `before_sha256`.
  - Any other state (a file someone else created, or edits made after the crash) is left untouched, and recovery reports `recovery_refused:<path>:changed_since_txn`. The transaction stays pending.
  - A legacy ledger without hashes recovers only with an explicit `--force-legacy`.
- **Unreadable audits fail closed (F7).** `audit.find_entry` raises `audit_unreadable:<file>` for a file it cannot parse, instead of skipping it. A torn pending audit must block apply and recovery, not make them report `nothing_to_recover`.
- **Acceptance:**
  - The V probes `../../decoy`, empty/`.`/omitted `staging_path`, crafted `modified`/`created`, `../../decision` in a dry run, and a 64-hex ID equal to a logical document ID all leave the canaries, vault and active bindings byte-identical.
  - The F1 probes (a user file created at a `created` path after the crash; a user edit to a `modified` file after the crash) are refused, and the user's bytes survive.
  - A torn audit JSON blocks recovery.

**A2. `create_page` never overwrites; write-area and symlink containment** (R1, R12.4, R12.7, D6, F5)
- Add a declarative primitive `op_target_exists: true`, with a hard-reject rule `safety.create_target_exists`.
- Duplicate create targets within one proposal are rejected. Targets are compared after NFC and case folding, because APFS is case-insensitive.
- The adapter `prepare_ops` refuses an existing destination for `CreatePageOp`.
  - Commit for creates uses `os.link(tmp, dest)` + unlink tmp instead of `os.replace`. The link fails if dest exists, which closes the race.
  - If the filesystem does not support hard links (`EPERM`/`ENOTSUP`/`EXDEV`), fall back to `os.open(dest, O_CREAT|O_EXCL)`, then write and fsync, under the apply lock.
  - A create that fails because dest exists is covered by F1 hash-guarded recovery, so the other writer's file is never deleted.
- Write area per D6: all v1 ops may target only `wiki/**`. `raw/` and `AGENTS.md` are never writable by proposals. The check uses the **resolved** path (realpath of the parent plus the leaf name), so an in-vault symlink such as `wiki/x -> ../raw` cannot reach `raw/`.
- **Containment for new files (F5).** `contained_leaf` requires an existing file and returns `outside_root` for every new page. For write destinations, add `contained_destination(root, rel)`: it resolves the deepest existing parent (strictly), requires that parent to be inside the root and inside `wiki/`, and requires that no path component between them is a symlink. `contained_leaf` stays for reads.
- **Acceptance:**
  - All four V R1 targets stay byte-identical on rejection.
  - Direct-adapter symlink canaries are untouched.
  - A `wiki/x -> ../raw` symlink target is rejected.
  - A normal new page under a new `wiki/` subdirectory is created.

**A3. Apply/inbox lifecycle, lock and durability** (M1, R5.1, R5.2, A-dur, D8, F2, F3, F4)
- `apply_proposal` itself checks the audit state before any txn cleanup. This covers every entry path, including the inbox.
  - A `pending` state raises `recover first`.
  - An `applied` state returns `already_applied`.
  - A `rolled_back` state starts a new attempt (D8).
- **Rolled-back retry (D8).**
  - Audit entries are per attempt: `audit/<id>.a<N>.json` with an `attempt` field. `find_entry` returns the highest attempt. Legacy `<timestamp>-<id>.json` entries are still found and count as attempt 1.
  - A new attempt is allowed only when the latest attempt is `rolled_back`. It runs the full preflight again (rules, lineage, A7 source check), so a retry can never bypass a check.
  - `validate_proposal_file` no longer raises `previously rolled back`. `record_apply` logs the attempt number.
- **Lock (F2).** Use a per-vault `flock` on `.octopus-kb/locks/apply.lock`, acquired **only in the public entry points**: CLI/MCP `validate --apply`, `apply_proposal`, `recover_proposal`, `accept_inbox`.
  - The work itself lives in unlocked internal functions (`_apply_locked`, `_recover_locked`). Public entry points never call each other.
  - This is required because `flock` on a second file descriptor in the same process blocks (probe F2), so `validate --apply → apply_proposal` would deadlock.
  - A test asserts that a nested call finishes with a timeout.
- **Audit write (F4).**
  - With the lock held, `write_pending` writes to a temp file, fsyncs it, then runs `os.link(tmp, audit/<id>.a<N>.json)`. `EEXIST` means a duplicate.
  - `O_EXCL` on the old `<timestamp>-<id>` name is not enough, because two applies in different seconds produce different names.
- **Durability order (F4).**
  1. Fsync the backup copies, the `txn/<id>/` directories and the `audit/` directory **before** the first target is changed.
  2. Fsync the staged files.
  3. After commit, fsync each target's directory.
- **Inbox retention (F3).**
  - The inbox unlinks only on `applied`/`already_applied`, or on a hard-reject verdict. A hard reject is terminal: the item moves to `rejections/` as it does today, which keeps `test_inbox_accept_still_blocked_by_hard_reject`. Other results leave the item in place with `last_attempt` metadata.
  - Add `last_attempt` to the annotation strip-list in `_load_inbox_proposal`. Without it, the next accept fails `schema.proposal_invalid` and deletes the item (probe F3).
- Propose deferrals are written to `.octopus-kb/deferred/` instead of `inbox/`. `inbox --list` shows legacy `deferred-*` stubs as `kind: deferred_request` and never applies them.
- **Acceptance:**
  - Replaying V's M1 failure injection restores the original bytes.
  - A retried accept without approval keeps the item, and a second retry still works (F3).
  - Two concurrent applies produce exactly one audit attempt.
  - A nested-entry test finishes.
  - After a rollback, `validate --apply` creates attempt 2 and applies.

**A4. `propose_from_part` containment** (R6)
- Require `^[0-9a-f]{64}$` for the claimed digest and `require_inside` before `mkdir`/`write_text`.
- **Acceptance:** the sibling canary, directories and transport stay untouched.

**A5. Frontmatter edit guard (hotfix level)** (C3, R4.1, F6)
- **Independent oracle (F6).** `add_alias` renders the candidate and parses both the original and candidate frontmatter with `yaml.load(..., Loader=yaml.BaseLoader)`. PyYAML is already a dependency, and `BaseLoader` keeps every scalar as a string, so dates and `no`/`off` are not coerced. The edit proceeds only if:
  - every key other than `aliases` is equal,
  - the new `aliases` equals the old aliases plus the new one, and
  - the body is unchanged.
  
  Otherwise it defers with `frontmatter_not_round_trippable`.
  
  Do **not** compare the hand-written parser with itself: probe F6 showed that this misses 4-space lists, blank lines inside `|` blocks, wrapped plain scalars, flow maps and trailing comments, and all five lose or change data.
- Also defer on full-line `#` comments (`BaseLoader` drops them silently) and on a BOM.
- If the original frontmatter is not valid YAML, defer.
- `_render_yaml_floor` emits multiline strings as `|` blocks.
- The full codec replacement is v0.7.
- **Acceptance:**
  - V's C3 page (inline aliases and tags) is deferred and unchanged on disk.
  - The five F6 constructs are deferred and unchanged.
  - A 130-character wrapped summary survives two alias edits with every non-alias key equal under `BaseLoader`. Byte equality is not required, because the floor renderer re-quotes scalars.

**A6. Packaging, DOCX dependency and CI** (C4, M5, CI)
- Move `prompts/propose.md` to `_prompts/`, and the llm/rules/eval schemas to `_schemas/`. Load them through `importlib.resources`.
- Add `validators/*.yaml`, `_prompts/*` and `_schemas/*` to package data. Repo mirrors stay byte-identical, enforced by a test, as already done for page-meta.
- Change `ingest` extra to `markitdown[docx,pdf]>=0.1.5` (only formats we document). PPTX then fails with a missing-dependency error (probe F8). The README and CHANGELOG must state that PPTX is unsupported.
- CI: build the wheel, install it into a clean venv, and run outside the checkout: `--help`, `lint`, `validate` on a fixture, `propose` with a stub transport, `eval run`, and `ingest-file` on a tiny DOCX. Add a Python 3.11/3.12/3.13 matrix, `pip install -e mcp && pytest mcp/tests`, and `ruff check --select F`.
- **Acceptance:** CI is green from an installed wheel, and the V C4/M5 probes pass.

**A7. Source integrity and image-loss reporting** (M3, C2 minimum, F8, F9)
- At apply time, an unledgered raw source must still match `proposal.source.sha256`.
  - A changed source is rejected with `source_changed`.
  - A missing source is rejected with `source_missing`.
  - This changes a contract. A simulation broke 8 existing tests whose fixtures use a nonexistent `raw/x.md` with `"a" * 64` (`test_apply` ×4, `test_inbox` ×2, `test_phase2a_lineage` ×2). Update them to hash a real file. The two lineage tests deliberately apply a "legacy" proposal with a missing source: keep their unledgered-authority assertion, and give them a real source file.
- `ingest-file` records `source_sha256` and the original filename.
  - **DOCX:** count truncated `data:image/...;base64...` placeholders and report `images_dropped: N` in the CLI output and frontmatter. Warn when N > 0.
  - **Other formats (F8):** report `images_dropped: unknown` with a warning. MarkItDown's PDF converter extracts text only: a PDF with one image gave 0 placeholders and no trace of the image (probe F8).
  - It never reports a clean success while images may be missing.
- **Acceptance:**
  - V's M3 probe is rejected, and a deleted source is rejected.
  - The one-image/two-placement DOCX reports `images_dropped: 2` with the source hash.
  - The one-image PDF reports `images_dropped: unknown`.

### Tier B — same release if Tier A lands on time · estimate 1.5–2 days

- **B1. Validate/apply parity** (R9.1, R12.1-3,5,6, R12.8/D7).
  - Extract a shared `preflight(proposal, vault)` that both `validate` and `apply` call. It covers the rule chain with user `rules.yaml`, target existence, span bounds and source existence, write boundary, lineage, and overlay lint (computed in memory).
  - A dry `validate` performs no writes (D7). Update the docs that describe the old side effects: `skills/kb-maintain/SKILL.md:30` and `docs/getting-started.md:85` (F12).
- **B2. Model policy usability** (R2.1, R2.4, D4). Per D4 (keep fail-closed):
  - The denial message names the profile, URL/model pair and `OCTOPUS_KB_MODEL_POLICY`, with a copy-paste snippet.
  - Fix the README example so its default is runnable, and document the policy file.
  - R2.4: the `served_model_mismatch` error reports the requested and served names and how to allowlist the served name. The optional `served_model_match` field stays in v0.7 (R2.4b) and is not part of v0.6.1 (F11). The served name is known only from the response, so it cannot be checked before the charge.
- **B3. Redaction** (R7.1, R7.2, M4, D5, F10).
  - Fix `_GENERIC_PHONE_RE` so it never crosses newlines and never matches `YYYY-MM-DD` dates or `HH:MM` times.
  - Secret patterns are always enforced. Extend them to the current key formats, which the `sk-[A-Za-z0-9]{16,}` pattern misses (probe F10): private keys, bearer tokens, `sk-`/`sk-proj-`/`sk-ant-` keys with `-`/`_`, `ghp_`/`github_pat_`, and `AKIA…`.
  - PII patterns follow D5. The pinned parser vectors in `tests/fixtures/phase1c/model_controls/policy.json` (observe keeps email, enforce masks email and `sk-`) must still pass.
  - Proposal identity includes the raw SHA, so masked collisions become distinct.
  - The new default policy and identity change the policy digest, and with it every proposal ID. Re-proposing an already-applied source gives a new ID, so A2's create-exists rule blocks duplicate pages, but `append_log` can repeat once. Record this in the CHANGELOG.
  - Document `RunBudget` as a per-request size bound.
- **B4. LLM client** (A-llm). Wrap `JSONDecodeError` and HTML 5xx bodies as a retryable `LLMError`. Treat `content: null` as an empty-response error.
- **B5. Small contract fixes.**
  - Add optional `authority` to the four CLI provenance schemas (R10.1).
  - `bootstrap_vault.py` writes valid PageMeta and creates `wiki/INDEX.md` (R13.1-2).
  - All page-taking commands use `_resolve_page_in_vault`, and `contained_leaf` reports a missing file separately from `outside_root` (R13.3,13.5).
  - MCP `kb_ingest` extracts the H1 title (R14.1).
  - Make `_b64decode` strict (Gov-b64).
- **B6. Release hygiene.**
  - The pending `inbox.py` fix is already committed in Step 0.
  - Add `__version__` via `importlib.metadata` and `--version`, and derive the User-Agent from it.
  - Update the CHANGELOG: Phase 1c/2a, multi-term, 0.6.1, and every contract change (D7, D8 attempt-numbered audits, A7 `source_missing`, B3 ID change, PPTX unsupported).
  - Document Gov-auth as a known limitation in the README and CHANGELOG (F13).
  - Bump the version to 0.6.1.

### v0.6.1 exit criteria
- Every Tier A acceptance check passes as a committed regression test. The existing 336 + 3 tests still pass, apart from tests updated for the contract changes listed in the CHANGELOG. The 8 A7 fixture tests are known in advance; any other updated test must be named in the item's commit message.
- The installed-wheel CI job is green.
- Scratch-vault end-to-end: ingest DOCX → propose (stub) → validate → apply → add_alias → recover. No canary changes; image loss is reported.

---

## 4. v0.7: Content fidelity (estimate 4–5 days)

1. **One PyYAML frontmatter codec.**
   - A custom `SafeLoader` keeps timestamps and YAML-1.1 `yes`/`no`/`on`/`off` as strings, and strips the BOM.
   - `safe_dump(allow_unicode=True, sort_keys=False)` preserves key order and unknown keys.
   - It replaces `frontmatter.py`, `store.py`, `codec.py` and `profile.py`, which fixes the R14.5 globs.
   - The A5 guard is retired once round-trip tests cover inline lists, unindented lists, folded/literal blocks, comments, dates and booleans.
2. **DOCX image preservation (no OCR, no VLM).**
   - Convert with `keep_data_uris=True` and decode the payloads to `raw/assets/<doc-slug>/<sha12>.<ext>`.
   - Deduplicate reused images by hash while keeping every placement.
   - Rewrite references to **standard relative Markdown** `![alt](assets/...)`.
   - Record `asset_count` and unresolved or unsupported media (EMF/WMF) as warnings rather than failures.
   - With `--keep-original`, copy the original binary to `raw/originals/` (D3). The hash and filename are always recorded.
   - D2(a): add an optional `asset_base_url` setting in `.octopus-kb/config.toml`. When it is set, `export` writes a Dify-ready copy of `wiki/` with relative image links rewritten to `<asset_base_url>/<asset path>`. The vault itself always keeps relative links. When it is unset, only alt text and captions reach Dify. Verify one image end-to-end on your Dify deployment before documenting this as supported. (+0.5 d)
3. **Unified link parser.** Split `#heading`, `^block` and `|alias`. Treat embeds as asset references checked against the files on disk. Strip code everywhere. Index by path rather than title (R11). Make the boundaries CJK-safe in `suggest-links`.
4. **Filename safety.** Cap UTF-8 slugs at 120 bytes, with a hash suffix when truncated. Add a configurable `ingest-file` size limit.
5. **Propose quality** (R8).
   - The model returns only `{operations: [...]}`, and all bookkeeping is stamped locally.
   - The prompt carries the PageMeta enums and the summary rule.
   - The model gets a compact catalog of existing pages (path, title, role, aliases, one-line summary) instead of a whole-title retrieval query.
   - Add a `created_at` format check.
   - Add a propose input-size limit that defers with a clear reason.
6. **Remaining fixes.** R10.3-4 (qualified part titles, combined-path provenance), R14.2-4, migrate defaults and `exclude_globs`, Gov-perf `st_nlink` short-circuit.
**Execution note (Cla, Architect · 2026-12-16).** v0.7 ships in two batches.
- **Batch 1 (text correctness):** items 1, 3 and 4, plus two v0.6.2 carry-overs from the final review: refuse an older `pending` legacy audit when a later closed attempt is visible, and refuse matching `applied` log rows whose `attempt` is not a positive integer.
- **Batch 1 accepted** (Dex, Reviewer: 7.75 at round 3, 678b506). Page frontmatter scalars stay strings, as in v0.6.2. Alias edits replace only the `aliases` span. Apply never rewrites proposal paths.
- **Batch 2:** item 2 (DOCX images, `--keep-original`, and a new `export-wiki` command that applies `asset_base_url`), plus the batch 1 review carry-overs.
- **Batch 2 accepted** (Dex, Reviewer: 8.25 after an extra narrow round, ab85bea) and merged to `main` with batch 1 as e35447a on 2026-12-18.
- **Batch 3:** items 5 and 6, Gov-perf and the batch 2 follow-ups. Detailed plan: [2026-12-19-v0.7-batch-3.md](2026-12-19-v0.7-batch-3.md). Three departures from this document, approved by the user on 2026-12-19: stored part titles stay unqualified, because `lineage.py` rebuilds those bytes; R2.4b (`served_model_match`) is dropped; and large inputs get a warning instead of a size limit.
- **Batch 3 accepted** (Dex, Reviewer: 8.75 after an extra round for migration, 89dc05d) and merged to `main` on 2026-12-19. 0.7.0 is not released yet.
- **Correction to item 1:** PyYAML drops comments, so frontmatter that contains comments keeps refusing rewrites (the A5 guard stays for that case). The guard is retired only for the shapes the codec round-trips.

7. **Optional, not committed:** a deterministic heading-based `split-raw` for long documents (proposed in B). It ships only if a real large-document sample shows that A5's input limit makes the daily workflow unusable. This matches the 2026-11-09 guidance on long-document splitting (4–6 days, its own phase).

## 5. v0.8: Retrieval and eval honesty (estimate 2 days)

1. Return only raw sources that match directly or are linked from matched pages, and fix the `title_match`/`body_match` labels.
2. Match every wiki role, including comparison, timeline and note.
3. Add pure-Python tier ranking (exact title/alias > title substring > summary > headings > body) and query expansion through the alias index.
4. Use a CJK-aware token estimate (about 1 token per CJK character, about 0.25 per ASCII character). Return summaries or snippets within the budget.
5. Eval:
   - Add `retrieve-bundle` tasks (Chinese multi-term all/any, zero-hit, noise from a large set of raw sources).
   - Write expected results independently of `neighbors`.
   - Make the grep baseline search titles and aliases.
   - Give each drift task its own fixture.
   - `drift.py` counts only applied audits.
6. **No FTS5, no embeddings, no SQLite cache.**

---

## 6. Dropped or corrected claims (will NOT be planned as stated)

| Claim | Source | Why dropped |
|---|---|---|
| Rewrite DOCX images to Obsidian `![[...]]` | A | Dify's image pattern ignores it (V a.1). Use standard Markdown instead. |
| Standard relative image links are enough for Dify | B | Dify only fetches http(s) URLs with a network location (V a.2 refuted). Delivery needs D2. |
| SQLite FTS5 trigram cache | A | Cannot `MATCH` 2-character Chinese terms (V b.1). Also outside the product boundary. |
| "Removing governance breaks 21 modules / about 40% of tests" | B | The actual figures are 24 modules, 81/336 = 24.1%. Broad simulation: 16.1% (V c.1-c.2 refuted). The *conclusion* (freeze, don't delete) is kept for other reasons. |
| `create_page` is an "unrestricted" overwrite primitive | B | Hidden areas and duplicate canonical keys are already rejected (V R1.3 refuted). The overwrite itself is confirmed. |
| Every custom profile *name* is blocked, and the policy variable is undocumented | B | The rule matches on the URL/model pair, not the name, and the README mentions the variable (V R2.2-2.3 refuted). |
| Every generated summary over 72 characters is corrupted | B | Only block-wrapped summaries are. Flat `create_page` summaries survive (V R4.2 refuted). |
| A traversal ID by itself reaches the decision writer | B | The schema rejects it. Empty operations were needed in the probe (V R3.4 refuted). The sink is still unsafe, so A1 fixes it. |
| Every CLI output referencing an active page breaks its schema | B | `impacted-pages` and absent-key lookups validate (V R10.2 refuted). |
| The MCP `validate` wrapper lacks `--approval` | A | The MCP server and tool forward the approval. Only `mcp/octopus_kb_mcp/cli.py` lacks it (V e.1 refuted). |
| The README still says 200 tests | A | Already fixed in the working tree. The historical row is fine (V f.1 refuted). |
| A Luhn check fixes redaction | A | The date masking comes from the phone regex, so a Luhn check doesn't help (V, B R7). |
| Slim governance by about 1.2–1.6k lines (Option A) | A | Postponed. Freeze now and revisit after D1, measured against a real patch (V c.3 unverifiable). |

## 7. Decisions (signed off 2026-12-14; the recommended option was chosen for all seven)

**Resolved:** D1 freeze · D2 local images plus optional `asset_base_url` export rewrite · D3 `--keep-original` opt-in, hash and filename always recorded · D4 keep the fail-closed allowlist, fix docs and messages · D5 secrets always masked, PII logged only on loopback and masked on remote endpoints · D6 proposals write only to `wiki/**` · D7 a dry `validate` writes nothing · D8 (2026-12-15) a rolled-back proposal can be retried as a new numbered attempt · D9 (2026-12-15) one open transaction per vault, conservative recovery · D10 (2026-12-16) v0.6.2 safety release before v0.7, with a narrow envelope link-refusal exception.

| # | Decision | Options | Recommendation (chosen) |
|---|---|---|---|
| D1 | Is a hosted or multi-tenant MCP deployment planned within about 6 months? | Yes → schedule Gov-auth/Gov-gc hardening · No → keep frozen and revisit slimming after v0.8 | **No / freeze** unless you know of a consumer |
| D2 | How do images reach Dify? | (a) optional `asset_base_url` that `export` uses to rewrite relative links to absolute URLs you host · (b) images stay local and only alt text and captions reach Dify · (c) upload to Dify via API (out of scope now) | **(a) optional, default (b)**. Verify on your Dify deployment before claiming support. |
| D3 | Keep original binaries in the vault? | `--keep-original` copies to `raw/originals/` (off by default) · always copy · never (hash and filename only) | **Opt-in flag**, with hash and filename always recorded |
| D4 | Default model policy | Keep fail-closed allowlist and fix docs and messages · auto-allow loopback profiles from `config.toml` · auto-allow every `config.toml` profile | **Keep fail-closed**. It is the data-egress boundary (V §2.2). |
| D5 | PII redaction default | Secrets always enforced; PII `observe` on loopback, `enforce` on remote · `enforce` everywhere (current) · `observe` everywhere | **Secrets always; PII observe on loopback, enforce on remote** |
| D6 | Where may proposal ops write? | `wiki/**` only · anything except `.octopus-kb/.git/.venv`, `raw/` and `AGENTS.md` · current behaviour | **`wiki/**` only** |
| D7 | Side effects of a dry `validate` | Pure, with no inbox or rejection writes · current (writes decisions) | **Pure.** Decisions are recorded only with `--apply`. Contract change goes in the CHANGELOG. |
| D8 | Can a rolled-back proposal be applied again? | New numbered attempt after full re-preflight · permanently blocked (current). Proposal IDs are content-addressed, so re-proposing an unchanged source gives the same blocked ID. | **New attempt** (chosen 2026-12-15). See A3. |
| D9 | Concurrency and recovery model for v0.6.1 | per-race patching · one open transaction per vault with conservative recovery | **One open transaction per vault; recovery stops and keeps evidence on any doubt** (chosen 2026-12-15 after three FAIL reviews). B3/B7/S3 documented as known limitations for v0.6.2. |
| D10 | When to address the v0.6.1 deferred safety items, and whether envelope write paths may refuse pre-planted links | fold into v0.7 · leave documented · **v0.6.2 first** · keep envelope frozen | **v0.6.2 first, before v0.7** (chosen 2026-12-16): attempt-scoped transaction folders, one apply-log reader, distinct reporting of stray files under `txn/`, and link refusal for ingest and envelope writes. A narrow §9.4 exception lets `envelope.py` refuse links and hard links on its write paths only (`revisions/`, `activations/`, `staging/` and the `active/` pointer temporary file). B3 and B7 stay documented as filesystem limits. |

## 8. Effort and sequencing summary

```mermaid
flowchart LR
  A["v0.6.1 Tier A: safety + install (3-3.5 d)"] --> B["v0.6.1 Tier B: parity, policy, redaction (1.5-2 d)"]
  B --> C["v0.7 content fidelity (4-5 d)"]
  C --> D["v0.8 retrieval + eval honesty (2 d)"]
  G["Governance: frozen; D1 decides later hardening"] -.-> C
```

Total: about 11.5–13.5 engineer-days across all three releases (including the +0.5 d for D2(a) and +0.5 d for the F1–F14 Tier A changes). v0.6.1 alone is 5–6 days. Estimates assume an engineer familiar with Python, working with AI assistance, as in the 2026-11-09 review. Re-estimate if D2(a) or `split-raw` is pulled in.

## 9. Execution protocol (once decisions are signed off)
1. ~~Mark this document FINAL with the decisions filled in.~~ Done 2026-12-14.
2. Implement one item at a time: RED test from the V probe → fix → full suite → atomic commit. Update `.memory/active_context.md` after each item.
3. After Tier A, an independent verifier (Dex, Reviewer) replays all V §6 probes and the §10 F probes against the branch before Tier B starts.
4. Do not change governance modules beyond the items listed in §2.6 and these named exceptions (F14):
   - `lineage.py`: ID check (A1) and attempt-aware `record_apply` (A3)
   - `controls.py`: phone regex, secret patterns and default policy (B3)
   - `approvals.py`: strict `_b64decode` (Gov-b64)
   - `envelope.py`: link and hard-link refusal on its write paths only, namely `revisions/`, `activations/`, `staging/` and the `active/` pointer's temporary file (D10, v0.6.2)
   - `lineage.py`: the Gov-perf `st_nlink < 2` short-circuit in `_managed_by_inode` (§2.6, v0.7)
   
   Pinned contract digests (`tests/fixtures/phase1c/DIGESTS.json`, phase2a verification vectors) must not change.

## 10. Final pre-implementation review (Cla, Architect · 2026-12-15)

The review checked the Tier A fix designs against the code at `main@6be89dc` plus the working tree. Probes ran on a scratch copy with throwaway vaults. The baseline was 336 passed. Every finding below is integrated into §3.

| ID | Finding | Evidence | Integrated in |
|---|---|---|---|
| F1 | Recovery deletes a `created` path that the transaction never wrote. A2's link-fails-if-exists makes this reachable: the other writer's file is deleted. Recovery also overwrites edits made after a crash. | [P] Simulated create failure plus user file: `rolled_back`, user page gone. Post-crash `LOG.md` note: lost. | A1 hash-guarded recovery |
| F2 | A per-vault `flock` taken in both `validate --apply` and `apply_proposal` deadlocks, because a second fd in the same process blocks. | [P] `LOCK_NB` on a second fd: `EAGAIN` | A3 lock |
| F3 | `last_attempt` metadata in an inbox item fails `schema.proposal_invalid` on the next accept, and the item is deleted. | [P] `rejected blocked_by_hard_reject`, item gone | A3 inbox retention |
| F4 | `O_EXCL` on `<timestamp>-<id>.json` does not prevent duplicates. Backups and the `audit/` directory are not fsynced before the first page is changed. | [C] `audit.py:61–78`, `apply.py:163–167` | A3 audit write, durability order |
| F5 | `contained_leaf` raises `outside_root` for a file that does not exist yet, which is every create. A lexical `wiki/**` check is bypassed by in-vault symlinks. | [P] `contained_leaf(v, 'wiki/brand-new.md')` raised `outside_root` | A2 `contained_destination` |
| F6 | The parse→render→parse guard compares the lossy parser with itself. | [P] All 5 lossy constructs passed it. `BaseLoader` caught all 5 | A5 oracle |
| F7 | `audit.find_entry` skips unparsable files, so a torn pending audit makes recovery report `nothing_to_recover`. | [P] | A1 |
| F8 | PDF images are dropped without a placeholder. PPTX is not installed by the new extra. | [P] scratch venv with `markitdown[docx,pdf]` 0.1.10: PDF 0 placeholders, image gone; PPTX `MissingDependencyException` | A6, A7 |
| F9 | The A7 source check breaks 8 existing tests whose fixtures use a missing source. | [P] simulation: 8 failed, 328 passed. A D6 + create-exists simulation broke none | A7 |
| F10 | The secret patterns miss `sk-proj-`, `sk-ant-`, `ghp_` and `AKIA` keys. | [P] `scan_text(..., "enforce")` left all four unmasked | B3 |
| F11 | `served_model_match` was scheduled in both B2 and v0.7, and "check before charging" is impossible. | [C] §2.4 R2.4b vs B2 | B2 |
| F12 | D7 makes two docs wrong. | [C] `skills/kb-maintain/SKILL.md:30`, `docs/getting-started.md:85` | B1 |
| F13 | The Gov-auth "known limitation" had no task. A rolled-back proposal was permanently unappliable (D8). | [C] §2.6, `apply.py:99–100` | B6, A3 |
| F14 | §9.4 freezes governance modules that A1, A3, B3 and Gov-b64 must edit. B6 committed `inbox.py` after A3 edits it. | [C] | §9.4, Step 0 |
