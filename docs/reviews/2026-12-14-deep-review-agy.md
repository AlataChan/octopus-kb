# octopus-kb: Independent Deep Review & Second Opinion

Date: 2026-12-14 · Baseline: `main@6be89dc` + working-tree changes (`inbox.py`, `tests/test_inbox.py`, `README.md`, `docs/architecture.md`, `.gitignore`) · Reviewer: Antigravity (independent read-only audit; isolated `mktemp -d` probes outside repo)

**Verification labels:** **[P]** reproduced via isolated probe outside the repo · **[C]** verified directly in source code · **[I]** inference.
**Test baseline:** `336 passed` in `tests/` (`4.72s`) + `3 passed` in `mcp/tests/` (`0.38s`, not wired into `pyproject.toml` or CI).

---

## 1. Verdict

The existing review ([2026-12-14-deep-review-claude.md](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/docs/reviews/2026-12-14-deep-review-claude.md)) got the macro diagnosis right—content fidelity and packaging are neglected relative to cryptographic envelope governance—and its four headline bugs (`C1`–`C4`) are real. However, an independent line-by-line audit of all ~8.3k lines across `src/`, `mcp/`, `skills/`, `schemas/`, `prompts/`, and `scripts/` uncovered **14 additional findings (`R1`–`R14`, including 3 critical and 6 high-severity bugs)** that the existing review missed, plus several **incorrect or risky recommendations** in its proposed fixes and roadmap:

1. **The existing review missed two showstoppers in the core v1 loop:**
   - **`create_page` is actually an unrestricted file-overwrite primitive (`R1`, critical [P]):** It silently clobbers existing `raw/*.md` "immutable" evidence, `AGENTS.md`, `wiki/INDEX.md`, and existing `wiki/*.md` pages whenever the proposed `title` differs from existing canonical keys.
   - **`octopus-kb propose` is hard-blocked for every custom `config.toml` profile (`R2`, critical [P]):** `_DEFAULT_POLICY` only allowlists `http://localhost:11434/v1` + `qwen2.5:7b-instruct`. Every other profile—including all three examples in `README.md` (`qwen2.5:32b-instruct`, `deepseek-chat`, `claude-haiku-4-5`)—immediately aborts with `ProposeDeferred("policy_denied")` unless an undocumented `OCTOPUS_KB_MODEL_POLICY` JSON env var is crafted.
2. **Several findings in the existing review are narrower than reality:**
   - `C1` path-traversal destruction is not limited to `apply_proposal`: `recover_proposal` runs `shutil.rmtree(root / entry.get("staging_path", ""))` (**`R3` [P]**, wiping the entire vault when `staging_path` is empty), and dry-run `validate` (without `--apply`) still writes outside `rejections/` via `_write_decision` before schema failure stops execution.
   - `C3` (`add_alias` frontmatter corruption) does **not** only affect user vaults with inline `[a, b]` YAML lists: `store.py:_render_yaml_floor` lacks multiline string serialization, so `add_alias` corrupts **every `octopus-kb`-generated page whose `summary` exceeds 72 characters** (`R4` **[P]**).
   - Default PII redaction (`controls.py`) does not just redact 11–19 digit IDs; `_GENERIC_PHONE_RE` matches across spaces, hyphens, and newlines (`\s`), turning adjacent ISO dates (`2026-04-18\n2026-04-19`) and timestamps (`2026-12-14 14:30`) into `[REDACTED_PHONE]` (`R7` **[P]**).
3. **Three recommendations in the existing review's roadmap will hurt your `DOCX -> wiki -> Dify` workflow if implemented as written:**
   - **Do NOT rewrite extracted DOCX images to Obsidian `![[...]]` syntax** (Claude v0.7.2): downstream **Dify** only parses standard Markdown `![alt](path)` links, whereas Obsidian renders both. Use standard relative Markdown image links.
   - **Do NOT add an `sqlite3` FTS5 `trigram` cache** (Claude v0.8.4): FTS5 `trigram` cannot index 2-character Chinese terms (`检索`, `向量`, `图谱`, `召回`), adds cache-invalidation state under `.octopus-kb/`, and duplicates retrieval infrastructure that belongs to downstream Dify.
   - **Do NOT rip out 1.2–1.6k lines of Phase 1c/2a governance code blindly** (Claude Governance Option A): 21 contract/golden test suites enforce an upstream `octopus-parser` envelope contract. Freeze and bypass it in single-vault CLI mode (~50 lines) instead of a destructive 1.5k-LOC teardown.

---

## 2. New Findings (`R1`–`R14`)

### `R1` — `create_page` silently overwrites existing files, including `raw/*.md` evidence and `wiki/` pages
- **Severity:** `critical` · **Evidence:** **[P]** · **Locations:** [store.py:117-120](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/adapters/obsidian/store.py#L117-L120), [store.py:141-146](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/adapters/obsidian/store.py#L141-L146), [declarative.py:33](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/validators/declarative.py#L33), [declarative.py:160-173](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/validators/declarative.py#L160-L173), [builtins.yaml:48-55](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/validators/builtins.yaml#L48-L55)
- **Mechanism:** The documentation and the existing review assume v1 operations (`create_page`, `add_alias`, `append_log`) are strictly additive (`update_body` deferred). In actual code, **no validator checks whether `create_page.path` already exists on disk**:
  - `FORBIDDEN_ROOTS` is only `{".octopus-kb", ".git", ".venv"}`—`raw/` is unprotected.
  - `conflict.canonical_overlap` only checks `normalize_page_name(canonical_name or title) in vault.canonical_keys`. Because `raw_source` pages (without `source_of_truth: canonical`), `AGENTS.md` (`layer` unset/`system`), and any existing `wiki/*.md` page when the LLM proposes a slightly different `title` do not collide in `canonical_keys`, validation returns `pass`.
  - `ObsidianStore.prepare_ops` unconditionally assigns `content_by_path[storage.locator]`, classifies pre-existing files as `modified`, and overwrites them on disk.
- **Fix:** Add an explicit `target_path_exists` check for `create_page` in `builtins.yaml`/`declarative.py` (hard `reject`), enforce `!destination.exists()` inside `CreatePageOp` preparation, and add `"raw"` ( plus `"AGENTS.md"`) to write-protected proposal targets.

### `R2` — `_DEFAULT_POLICY` blocks every `.octopus-kb/config.toml` LLM profile except `localhost:11434` + `qwen2.5:7b-instruct`
- **Severity:** `critical` · **Evidence:** **[P]** · **Locations:** [controls.py:43-58](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/controls.py#L43-L58), [controls.py:155-180](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/controls.py#L155-L180), [propose.py:363-373](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/propose.py#L363-L373), [README.md:150-177](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/README.md#L150-L177)
- **Mechanism:** When `OCTOPUS_KB_MODEL_POLICY` is unset (normal single-user CLI usage), `load_policy()` loads `_DEFAULT_POLICY`, which allowlists a single `(base_url, model)` pair: `("http://localhost:11434/v1", "qwen2.5:7b-instruct")`. `Policy.apply` fails closed (`endpoint_not_allowlisted`) for any other `(base_url, model)`. Configuring `.octopus-kb/config.toml` with `qwen2.5:32b-instruct`, DeepSeek, DashScope, or OpenAI immediately aborts `octopus-kb propose` with `ProposeDeferred("policy_denied")` before any HTTP request is made. Even if a user discovers `OCTOPUS_KB_MODEL_POLICY` in source code and allowlists e.g. `gpt-4o-mini`, [propose.py:447](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/propose.py#L447) then fails after the API call with `served_model_mismatch` whenever the provider returns a dated snapshot ID (`gpt-4o-mini-2024-07-18`).
- **Fix:** When `OCTOPUS_KB_MODEL_POLICY` is unset, synthesize default byte-bounded accounting (`text_f4: "observe"` for loopback, configurable per profile) for all profiles declared in `.octopus-kb/config.toml`. Record `served_model` in audit/interpretation metadata without failing when `response.model` is a provider snapshot prefix/alias of the requested model (unless strict pinning is explicitly enabled in policy).

### `R3` — `recover_proposal` runs `rmtree` on unvalidated `staging_path` (empty string deletes the entire vault), and dry-run `validate` writes via unsanitized `proposal["id"]`
- **Severity:** `critical` · **Evidence:** **[P]** · **Locations:** [apply.py:105-110](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/apply.py#L105-L110), [apply.py:221-231](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/apply.py#L221-L231), [apply.py:304-320](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/apply.py#L304-L320)
- **Mechanism:** Extending `C1`, two distinct code paths bypass schema-level `proposal.id` fixes:
  1. In `recover_proposal` ([apply.py:221](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/apply.py#L221)), `staging = root / entry.get("staging_path", "")` followed by `shutil.rmtree(staging, ignore_errors=True)` at line 231 does not check that `staging_path` is non-empty and confined inside `root / ".octopus-kb" / "staging"`. An audit entry with `"staging_path": ""` (or `"."`) resolves `staging == root` and **deletes the entire vault directory**. `modified` and `created` paths in `entry` are also unvalidated before `copy2`/`unlink`.
  2. In `validate_proposal_file` ([apply.py:103-110](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/apply.py#L103-L110)), even when `apply=False` (dry-run) and even if `proposal.json` rejects `id: "../../evil"` via `schema.proposal_invalid`, line 106 immediately calls `_write_decision(root, "rejections", proposal, ...)`, which writes `decision_dir / f"{proposal.get('id')}.json"`—creating/overwriting arbitrary `.json` files outside `rejections/` (and outside the vault).
- **Fix:** Validate `proposal_id` against `^[A-Za-z0-9_-]{1,128}$` **at entry** to `validate_proposal_file`, `apply_proposal`, `recover_proposal`, `_write_decision`, `inbox._load_inbox_proposal`, and `lineage.write_lineage`/`assess_lineage`—before any schema evaluation or rejection write. In `recover_proposal`, require `staging.resolve()` to be a strict child of `(root / ".octopus-kb" / "staging").resolve()`, and validate every `created`/`modified` entry with `_write_boundary_error`.

### `R4` — `add_alias` corrupts `octopus-kb`'s own generated wiki pages whenever `summary` > 72 characters
- **Severity:** `high` · **Evidence:** **[P]** · **Locations:** [store.py:181-195](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/adapters/obsidian/store.py#L181-L195) vs [frontmatter.py:75-80](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/frontmatter.py#L75-L80), [codec.py:113-117](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/adapters/obsidian/codec.py#L113-L117)
- **Mechanism:** The existing review (`C3`, Open Question #3) framed `add_alias` corruption around whether user vaults contain inline YAML lists (`[a, b]`). In fact, `frontmatter.render_frontmatter` wraps every `summary` longer than 72 characters into a YAML block scalar (`summary: |\n  line1\n  line2`). When `parse_document` reads that page back, `frontmatter["summary"]` contains `\n`. Unlike `codec.py:113`, `store.py:_render_yaml_floor` (used exclusively by `AddAliasOp`) has **no multiline branch** and writes `summary: "line1\nline2"` with a raw unescaped newline inside double quotes. On the next `parse_document` read, `_strip_value('"line1')` fails matching quotes, permanently truncating `summary` to `'"line1'` (with a leading quote) and dropping subsequent lines (or parsing them as bogus keys if they contain `:`).
- **Fix:** Replace all hand-rolled frontmatter parsers/renderers with a single `PyYAML`-backed frontmatter module (see Section 4 for `SafeLoader` date/boolean caveats).

### `R5` — `.octopus-kb/inbox/` lifecycle destroys both `propose`-deferred items and failed `--accept` items
- **Severity:** `high` · **Evidence:** **[P]** · **Locations:** [propose.py:512-535](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/propose.py#L512-L535), [inbox.py:57-84](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/inbox.py#L57-L84)
- **Mechanism:** Two distinct inbox bugs lose deferred work:
  1. **Mixed record types in `.octopus-kb/inbox/`:** `propose.py:_defer` (triggered by `oversized_prompt`, `budget_exhausted`, or `policy_denied`) writes a stub (`operations: []`, `measured_size`, `source.kind: "propose"`, no `produced_by`) into `.octopus-kb/inbox/deferred-<hex>.json`. `inbox --review` evaluates it as a proposal, fails `schema.proposal_invalid`, and `inbox --accept` moves it to `rejections/` as `blocked_by_hard_reject` and deletes it.
  2. **Unconditional `unlink` on failed apply:** In `accept_inbox` ([inbox.py:75-83](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/inbox.py#L75-L83)), `inbox_path.unlink(missing_ok=True)` runs unconditionally after `apply_proposal(...)`, even when `result.status != "applied"` (e.g., `approval_required` when the user forgot `--approval`, `lineage_stale`, or `rejected_post_lint`). The deferred proposal is deleted from the inbox and cannot be retried with `--approval`.
- **Fix:** Store deferred *prompts* separately from deferred *proposals* (or distinguish `"kind": "deferred_propose"` in `inbox`), and only `unlink` `inbox_path` in `accept_inbox` when `result.status in {"applied", "already_applied"}`.

### `R6` — `propose_from_part` writes arbitrary `.md` files outside the vault before validating containment
- **Severity:** `high` · **Evidence:** **[P]** · **Locations:** [propose.py:256-274](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/propose.py#L256-L274), [lineage.py:392-418](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/lineage.py#L392-L418)
- **Mechanism:** When `part["part_digest"]` contains path traversal (e.g., `"../../../escaped_part"`), `trusted_part_binding` calls `managed_source`, which returns `None` for out-of-vault paths instead of raising. `propose_from_part` then executes `source.parent.mkdir(parents=True, exist_ok=True)` and `source.write_text(str(part.get("body") or ""))` at lines 265–267 **before** line 272 checks `if managed_source(root, source) is None: raise ProposeInputError("unmanaged_part")`, leaving the attacker-controlled `.md` file written outside the vault. (Mentioned in passing at line 81 of the existing review without severity; it is a direct arbitrary-write bug in a public Python API.)
- **Fix:** Validate `claimed` against `^[0-9a-f]{64}$` and call `require_inside(root, source)` *before* `mkdir` or `write_text`.

### `R7` — Default PII redaction (`_GENERIC_PHONE_RE`) mangles ISO dates/timestamps across newlines, and `RunBudget` never persists across `propose` calls
- **Severity:** `high` · **Evidence:** **[P]** · **Locations:** [controls.py:34](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/controls.py#L34), [controls.py:437-449](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/controls.py#L437-L449), [propose.py:289](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/propose.py#L289)
- **Mechanism:**
  1. `_GENERIC_PHONE_RE = re.compile(r"(?<!\w)\d(?:[\s-]?\d){9,}(?!\w)")` runs in `enforce` mode by default on the entire rendered `propose` prompt. Because `\s` matches `\n` and spaces while `-` matches date separators, adjacent ISO dates (`"2026-04-18\n2026-04-19"`) and date-times (`"2026-12-14 14:30"`) contain ≥10 digits separated by single `[\s-]` characters and are silently replaced with `[REDACTED_PHONE]` (`"Updated: [REDACTED_PHONE]:30"`). Adding a Luhn check for bank cards (Claude v0.7.5) will **not** fix this.
  2. `budget = load_budget()` in [propose.py:289](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/propose.py#L289) creates a fresh in-memory `RunBudget(used=Reservation(0,0,0,0))` on every `propose_from_raw` call. Multi-call limits (`calls: 32`, `output_tokens: 200_000`) reset on every invocation and only bound retries within a single call.
- **Fix:** Default `text_f4` to `"observe"` unless explicitly configured; replace `_GENERIC_PHONE_RE` so `\n` and `YYYY-MM-DD` date patterns never match; either scope `RunBudget` honestly as a per-request size check or pass/persist a session budget object.

### `R8` — `propose` prompt omits `PageMeta` schema constraints and queries `retrieve-bundle` with the raw document's full title
- **Severity:** `high` · **Evidence:** **[C]** · **Locations:** [prompts/propose.md:1-17](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/prompts/propose.md#L1-L17), [propose.py:136-149](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/propose.py#L136-L149), [schemas/llm/proposal.json:77](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/schemas/llm/proposal.json#L77)
- **Mechanism:** Even when LLM calls succeed, the prompt architecture sets the model up to fail validation:
  1. `schemas/llm/proposal.json:77` defines `create_page.frontmatter` simply as `{"type": "object"}`, and `prompts/propose.md` never mentions `_schemas/page-meta.json` (`required: ["title", "type", "lang", "role"]`, valid enums, or `layer: "wiki"` requiring `summary` `minLength: 1`). Models frequently emit frontmatter that passes `schema.proposal_invalid` and immediately fails `schema.page_meta_invalid`.
  2. `propose.py:140` builds `existing_bundle` via `build_retrieval_bundle(root, raw_title)`. Because legacy `query` mode is a contiguous whole-string match, a new document's full title (e.g. `"2026Q4知识库架构方案V3"`) almost never matches existing concepts—giving the LLM **zero** existing concept/entity pages or aliases (causing `conflict.canonical_overlap` or `BROKEN_LINK` post-lint rejections), OR if 1 concept happens to match, `retrieve.py:254` dumps **every** `raw_source` path in the vault into `existing_bundle`.
  3. `_stamp_proposal` ([propose.py:223-245](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/propose.py#L223-L245)) overwrites `id`, `source`, `produced_by`, and `status`, yet `proposal.json` forces the LLM to waste output tokens hallucinating dummy values (including a 64-hex `source.sha256` and `created_at`, which `_stamp_proposal` forgets to stamp). Also, `proposals.py:29` omits `format_checker`, so invalid `created_at` strings pass schema validation anyway.
- **Fix:** Give the LLM an LLM-facing schema containing only `operations` (stamp `id`, `created_at`, `source`, `produced_by`, `status` locally), inline `PageMeta` constraints into `propose.md`, and pass a compact catalog of existing canonical pages (`path`, `title`, `role`, `aliases`, 1-line `summary`) instead of `build_retrieval_bundle(root, raw_title)`.

### `R9` — `.octopus-kb/rules.yaml` user rules and `.octopus-kb.yml` `schema`/`index` settings are dead code in production
- **Severity:** `high` · **Evidence:** **[C]** · **Locations:** [apply.py:102](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/apply.py#L102), [inbox.py:95](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/inbox.py#L95), [profile.py:18-22](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/profile.py#L18-L22), [retrieve.py:69-70](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/retrieve.py#L69-L70), [summary.py:64-65](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/summary.py#L64-L65)
- **Mechanism:**
  1. [README.md:185](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/README.md#L185) and [README.md:240](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/README.md#L240) advertise user-extensible rules in `.octopus-kb/rules.yaml`, and `load_rules(builtin_path, user_rules_path=None)` supports them—but both `apply.py:102` and `inbox.py:95` call `load_rules(_builtins_rules_path())` without passing `user_rules_path`. `.octopus-kb/rules.yaml` is silently ignored everywhere.
  2. `.octopus-kb.yml` parses `schema:` and `index:` into `VaultProfile.schema` and `VaultProfile.index` (and `scripts/bootstrap_vault.py:74-75` writes them), but neither field is ever read anywhere in `src/`; `retrieve.py` and `summary.py` hardcode `"AGENTS.md"` and `"wiki/INDEX.md"`.
- **Fix:** Pass `user_rules_path = root / ".octopus-kb" / "rules.yaml"` (when `is_file()` and `contained_leaf`) in `apply.py` and `inbox.py`; wire `profile.schema` and `profile.index` as fallbacks in `retrieve.py` and `summary.py`.

### `R10` — Active envelope revisions violate all four CLI JSON schemas and collide across documents in `lint`/`lookup`
- **Severity:** `medium` · **Evidence:** **[P]** · **Locations:** [active.py:68-74](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/active.py#L68-L74), [schemas/cli/lint.json:19-29](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/schemas/cli/lint.json#L19-L29), [schemas/cli/lookup.json:42-52](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/schemas/cli/lookup.json#L42-L52), [schemas/cli/neighbors.json:46-56](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/schemas/cli/neighbors.json#L46-L56), [schemas/cli/retrieve-bundle.json:77-87](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/schemas/cli/retrieve-bundle.json#L77-L87), [envelope.py:438-449](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/envelope.py#L438-L449), [cli.py:198](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/cli.py#L198)
- **Mechanism:**
  1. Phase 2a added `"authority": activation_authority(record)` to active revision provenance in `active.py:73`, while all four CLI schemas enforce `"additionalProperties": false` on `provenance` with only `ledger_status`, `revision_id`, `logical_document_id`, and `access_label`. Any CLI `--json` output referencing an active revision page fails its own CLI JSON schema.
  2. `envelope.py:440-449` sets `title = str(part["part_id"])`, `lang = "en"`, and `source_of_truth = "canonical"` on every rendered revision part. Because `part_id` is only unique per manifest (e.g., `"part-0"`), activating two documents in the same vault triggers `DUPLICATE_CANONICAL_PAGE` across `.octopus-kb/revisions/<rev>/0000.md` and fails `octopus-kb lint`.
  3. For multi-page lint findings (`DUPLICATE_CANONICAL_PAGE`, `ALIAS_COLLISION`), `finding.path` is `"pathA,pathB"`, so `store.provenance_for(finding.path)` in `cli.py:198` misses the provenance map and falsely reports `ledger_status: "unledgered"`.
- **Fix:** Add optional `authority` to `provenance` in `schemas/cli/*.json`; set `source_of_truth="supporting"` (not `"canonical"`) or qualify revision part titles with `logical_document_id[:12]/part_id` in `revision_page_text`; handle multi-path findings in `cli.py`.

### `R11` — Duplicate `page.title` across distinct files hides collisions in `find_alias_collisions` and silently drops pages across 5 modules
- **Severity:** `medium` · **Evidence:** **[P]** · **Locations:** [links.py:105-115](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/links.py#L105-L115), [neighbors.py:47](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/neighbors.py#L47), [impact.py:18](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/impact.py#L18), [retrieve.py:65](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/retrieve.py#L65), [export.py:102](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/export.py#L102), [ckr/lint.py:31](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/ckr/lint.py#L31)
- **Mechanism:** `_collect_alias_targets` ([links.py:113-114](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/links.py#L113-L114)) buckets targets by `page.title` (`if page.title not in titles: titles.append(page.title)`). When two pages at different paths share the same title (e.g. `wiki/a/overview.md` and `wiki/b/overview.md`, or a `raw/` doc and a `wiki/` page both titled `"RAG"`), `len(titles)` remains `1`, so `find_alias_collisions` returns `{}` and `build_alias_index` marks the key unambiguous. Five modules then build `by_title = {page.title: page for page in pages}`, silently overwriting earlier pages with whichever path sorted last.
- **Fix:** Index alias targets and graph resolution by `page.path` (vault-relative locator), never by `page.title`.

### `R12` — `validate` dry-run passes proposals that crash or fail on `--apply`, and `ObsidianStore` write ops skip `contained_leaf`
- **Severity:** `medium` · **Evidence:** **[C]** · **Locations:** [apply.py:102-176](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/apply.py#L102-L176), [store.py:103-171](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/adapters/obsidian/store.py#L103-L171), [schemas/llm/proposal.json:52-61](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/schemas/llm/proposal.json#L52-L61)
- **Mechanism:** Running `octopus-kb validate <proposal> --vault <v>` (without `--apply`) checks only the YAML rule chain (yet still mutates `.octopus-kb/inbox/` and `.octopus-kb/rejections/`). It skips:
  - existence of `add_alias.target_page` (crashes `--apply` with `FileNotFoundError` -> `ValidateRuntimeError` at `store.py:126` after creating `.octopus-kb/staging/<id>/`, leaking the staging dir);
  - `SourceSpan` `end_line >= start_line` (allowed by `proposal.json`, crashes `operations_from_proposal` during `--apply`); and neither dry-run nor `--apply` checks that `source_span.path` or `start_line..end_line` exist in the source document;
  - `_write_boundary_error` (symlinked parent directories), `assess_lineage`, and `_introduces_severe_lint` (intra-proposal broken links / duplicate canonical pages).
  Furthermore, `ObsidianStore.prepare_ops` and `apply_ops` read/write `self.root / rel_path` directly without `require_inside` or `contained_leaf`, so callers using the `KnowledgeStore` adapter directly have no symlink protection.
- **Fix:** Run target-existence, `SourceSpan`, boundary, lineage, and overlay-lint checks during `validate` as well as `--apply`; add `--dry-run` / pure validation that does not write `inbox/` or `rejections/`; enforce `require_inside` + parent-symlink checks inside `ObsidianStore.prepare_ops`/`apply_ops`.

### `R13` — `bootstrap_vault.py` fails `lint` immediately, CLI `suggest-links`/`plan-maintenance` break outside vault CWD, and `contained_leaf` misreports missing files as `outside_root`
- **Severity:** `medium` · **Evidence:** **[P]** · **Locations:** [scripts/bootstrap_vault.py:53](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/scripts/bootstrap_vault.py#L53), [cli.py:210-216](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/cli.py#L210-L216), [cli.py:318-326](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/cli.py#L318-L326), [resolver.py:157-159](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/resolver.py#L157-L159)
- **Mechanism:**
  1. `scripts/bootstrap_vault.py:53` generates `AGENTS.md` with `layer: system` (not in `page-meta.json`'s `["wiki", "source", "archive"]`) and never creates `wiki/INDEX.md`, so `octopus-kb lint` fails with `SCHEMA_INVALID_FIELD` on a freshly bootstrapped vault.
  2. Unlike `neighbors` and `impacted-pages` (which call `_resolve_page_in_vault`), `suggest-links` and `plan-maintenance` call `_validate_page_file(args.page)` against `Path.cwd()` instead of `args.vault`, failing with `Page does not exist` whenever invoked from outside the vault directory; `plan-maintenance` also omits `require_inside`.
  3. `contained_leaf` calls `Path(candidate).resolve(strict=True)` and catches `OSError` (which includes `FileNotFoundError`), raising `VaultRootError("outside_root")`. Passing a non-existent page path to `plan_maintenance` or `ObsidianStore.read_page` reports a false security boundary violation (`outside_root`) instead of file-not-found.
- **Fix:** Update `bootstrap_vault.py` to valid `PageMeta` (`layer: wiki` or omit `layer`, plus generate `wiki/INDEX.md`); use `_resolve_page_in_vault` consistently across all page-taking CLI subcommands; catch `FileNotFoundError` separately from escaping symlinks in `contained_leaf`.

### `R14` — Concrete defects in MCP tools, `eval/drift.py`, `.octopus-kb.yml` parsing, and `kb-grep-guard.sh`
- **Severity:** `low`–`medium` · **Evidence:** **[P]** · **Locations:** [mcp/octopus_kb_mcp/tools.py:87](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/mcp/octopus_kb_mcp/tools.py#L87), [mcp/octopus_kb_mcp/tools.py:105-120](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/mcp/octopus_kb_mcp/tools.py#L105-L120), [eval/drift.py:21-45](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/eval/drift.py#L21-L45), [eval/tasks.py:50](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/eval/tasks.py#L50), [profile.py:38](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/profile.py#L38), [examples/hooks/kb-grep-guard.sh:15-22](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/examples/hooks/kb-grep-guard.sh#L15-L22)
- **Mechanism:**
  - **MCP `kb_ingest` title clobber (`tools.py:87`) [P]:** Passes `{"title": title or "source"}` to `generate_raw_page`, short-circuiting `_extract_title(body)` whenever `title` is omitted; every untitled document becomes `title: "source"` (`raw/source.md`, `raw/source-2.md`, ...).
  - **MCP `kb_neighbors` path mismatch (`tools.py:108`) [C]:** Passes unnormalized `page` (`./wiki/foo.md` or absolute path) to `compute_neighbors`, failing exact `page.path == path` lookup.
  - **MCP `kb_propose` broken `profile` schema (`server.py:49`, `tools.py:118`) [C]:** Advertises `profile: dict | None` and unconditionally raises `ValueError("profile injection is handled by the caller in M2")` if supplied, instead of `profile_name: str | None`.
  - **Eval drift false positives (`eval/drift.py:21-45`) [P]:** Reads every `.octopus-kb/audit/*.json` without checking `entry.get("status") == "applied"`, marking `rolled_back` proposals as stale pages; `eval/tasks.py:50` also resolves `corpus` against `CWD` instead of `tasks.yaml`.
  - **`.octopus-kb.yml` parser (`profile.py:38,54`) [C]:** Does not call `_strip_scalar` on list items (so `  - "docs/**"` retains literal quotes and never matches `fnmatch`) and silently drops inline `exclude_globs: [...]`.
  - **PreToolUse grep guard (`kb-grep-guard.sh:15-22`) [C]:** `.retrieve-bundle-marker` never expires once touched, `case "$target" in wiki/*|raw/*)` misses absolute paths and whole-repo greps passed by Claude Code, and `kb_retrieve_bundle` in MCP never touches the marker.

---

## 3. Point-by-Point Assessment of the Existing Review

Assessment of [docs/reviews/2026-12-14-deep-review-claude.md](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/docs/reviews/2026-12-14-deep-review-claude.md):

| Section / Claim | Verdict | Code Evidence & Critique |
|---|---|---|
| **C1:** Proposal `id` unsanitized -> `rmtree` in `apply.py:150-152` | **AGREE** *(scope understated)* | Confirmed at [apply.py:150-152](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/apply.py#L150-L152), [inbox.py:106](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/inbox.py#L106), [lineage.py:265](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/lineage.py#L265). **Missed:** dry-run `validate` also writes via `proposal.get("id")` in `_write_decision` ([apply.py:306](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/apply.py#L306)) *even when schema validation rejects the id*, `reject_inbox` unlinks traversed `.json` files ([inbox.py:90](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/inbox.py#L90)), and `recover_proposal` runs `rmtree` on unvalidated `staging_path` (`R3`). |
| **C2:** DOCX embedded images lost via `MarkItDown().convert()` default `keep_data_uris=False` | **AGREE** *(fix needs correction)* | Confirmed at [ingest.py:78](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/ingest.py#L78) (**[P]**: outputs literal `![](data:image/png;base64...)`). **Fix correction:** `MarkItDown().convert(path, keep_data_uris=True)` preserves inline positional placement (**[P]**), whereas raw `word/media/*` zip listing loses paragraph placement. Also, **do not** rewrite links to Obsidian `![[...]]` (breaks downstream Dify) and **do not** hard-fail on `word/media/*` count mismatch (Word headers/footers/duplicate refs/EMF previews routinely differ; emit a warning instead). |
| **C3:** `add_alias` silently destroys existing frontmatter (`[a, b]` inline lists) | **AGREE** *(scope understated)* | Confirmed at [frontmatter.py:110-168](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/frontmatter.py#L110-L168) and [store.py:127-134](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/adapters/obsidian/store.py#L127-L134). **Understated:** Claude's Open Question #3 implies you are only affected today if your vaults use `[a, b]` inline lists. False—`store.py:_render_yaml_floor` also corrupts every `octopus-kb`-generated page with a >72-char wrapped `summary` (`R4` **[P]**) and wipes 0-indented `- item` lists. |
| **C4:** Wheel install missing `builtins.yaml`, `prompts/`, and `schemas/` | **AGREE** | Confirmed at [pyproject.toml:34-35](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/pyproject.toml#L34-L35), [proposals.py:19](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/proposals.py#L19), [propose.py:599-604](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/propose.py#L599-L604), [declarative.py:253](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/validators/declarative.py#L253), [apply.py:331](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/apply.py#L331), [eval/tasks.py:76](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/eval/tasks.py#L76). **[P]** Built wheel contains only the 4 JSON files under `_schemas/`. |
| **3.1 Frontmatter parser:** BOM, inline lists, `- a` lists, `>`/`|-`, comments as keys, PyYAML unused, 4 renderers/parsers | **PARTIAL** *(minor nuance on comments)* | Confirmed at [frontmatter.py:86-168](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/frontmatter.py#L86-L168), [profile.py:26-58](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/profile.py#L26-L58), [codec.py:100-125](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/adapters/obsidian/codec.py#L100-L125), [store.py:181-201](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/adapters/obsidian/store.py#L181-L201) (5 custom parse/render functions across 4 modules while `pyyaml>=6.0` is in [pyproject.toml:20](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/pyproject.toml#L20)). Precision note: comment lines *without* `:` are skipped by `if ":" not in line: continue` (`frontmatter.py:135`); comments containing `:` (`# TODO: x`) become keys and inline trailing comments (`role: note # x`) pollute values. |
| **3.1 Wikilinks:** `[[RAG#Eval]]` & `![[arch.png]]` -> `BROKEN_LINK`; `C++`/`C#`/`C` collide | **AGREE** | Confirmed at [links.py:10-16](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/links.py#L10-L16) and [lint_obsidian.py:18-27](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/adapters/obsidian/lint_obsidian.py#L18-L27). Also causes false `ORPHAN_PAGE` on concepts linked only via `[[Concept#Heading]]`, and code-block stripping in `lint_obsidian.py:36` is missing from `neighbors`, `impact`, `retrieve`, and `export`. |
| **3.1 CJK:** `suggest-links` `(?<!\w)` fails on Chinese; slugs have no byte cap | **PARTIAL** *(OS filesystem nuance)* | `suggest-links` confirmed at [links.py:65](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/links.py#L65). Slug limit at [ingest.py:144-157](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/ingest.py#L144-L157) (**[P]**): on Linux `ext4`/Docker (`NAME_MAX = 255` UTF-8 bytes), ≥85 Chinese chars + `.md` (>255 bytes) fails with `ENAMETOOLONG`; on macOS APFS (`255` UTF-16 code units), 100 Chinese chars (303 bytes) succeeds and ≥253 Chinese chars fails with `[Errno 63] File name too long`. A vault created on macOS can therefore fail to sync/clone onto Linux! |
| **3.1 Ingest & Migrate:** No `ingest-file` size cap, non-atomic raw write; `migrate` defaults to `lang: en`, `summary: ""`, ignores `exclude_globs` | **AGREE** | Confirmed at [ingest.py:78](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/ingest.py#L78), [ingest.py:120](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/ingest.py#L120), [migrate.py:39-41](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/migrate.py#L39-L41), [migrate.py:205-221](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/migrate.py#L205-L221). Note `migrate.py` also skips `contained_leaf` symlink checks. |
| **3.2 Retrieval:** All raw sources returned when any concept matches; no scoring; `comparison`/`timeline` ignored; `propose` gets paths/titles only; `chars/4` undercounts CJK 3–4× | **PARTIAL** *(legacy vs `--term` nuance)* | Confirmed at [retrieve.py:79-97](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/retrieve.py#L79-L97), [retrieve.py:252-257](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/retrieve.py#L252-L257), [retrieve.py:310-316](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/retrieve.py#L310-L316). Nuance: returning all raw sources happens in legacy positional `query` mode (`terms is None`, used by `propose.py:140` and MCP `kb_retrieve_bundle`), **not** in `--term` mode (`retrieve.py:86`). Also, when `concepts` is empty in legacy mode, `retrieve.py:95` mislabels body substring hits as `"title_match"`. CJK undercount math (`len(str)//4` = 0.25 tok/char vs ~0.65–1.1 actual tok/char = ~2.6–4× undercount) is sound. |
| **3.3 Governance — Durability & Locking:** Envelope fsyncs while wiki pages use plain `write_text` + `os.replace`; no apply lock; duplicate audit entries | **AGREE** | Confirmed: although `store.py:216` (`_atomic_write_text`) calls `os.fsync`, [apply.py:170](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/apply.py#L170) stages with `staged_target.write_text` and [apply.py:191](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/apply.py#L191) passes `staged_dir=new_dir` into [store.py:164-165](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/adapters/obsidian/store.py#L164-L165), bypassing `_atomic_write_text` without fsync! Concurrent `write_pending` calls across second boundaries create two `{timestamp}-{id}.json` files, permanently bricking `audit.find_entry` ([audit.py:38-39](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/audit.py#L38-L39)). |
| **3.3 Governance — Redaction, LLM client, Approvals, Proportionality** | **PARTIAL** *(several understatements + 1 `rglob` nuance)* | • Redaction ([controls.py:31-41](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/controls.py#L31-L41)): **AGREE**, plus missed `_GENERIC_PHONE_RE` mangling ISO dates (`R7`).<br>• LLM client ([llm.py:58](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/llm.py#L58), [llm.py:154](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/llm.py#L154), [propose.py:447](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/propose.py#L447)): **AGREE** (`response.json()` on HTML 502/503 raises `JSONDecodeError`, bypassing retry loop and `LLMError` catch; `content: null` becomes `"None"`).<br>• Approvals ([lineage.py:591-605](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/lineage.py#L591-L605), [approvals.py:433-439](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/approvals.py#L433-L439)): **AGREE** (`publish` approval acts as blanket bearer token for any proposal on that revision; `b64decode(validate=False)` makes `urlsafe_b64decode` dead code; also `_parse_time` inside `attestation_matches_activation` at `approvals.py:328-331` misreports bad timestamps as `"bad_signature"`).<br>• `propose_from_part`: **AGREE** (`R6` **[P]**, severity understated).<br>• Unmanaged apply `rglob` ([lineage.py:175-186](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/lineage.py#L175-L186)): **PARTIAL** — `_managed_by_inode` only runs `rglob("*")` if `.octopus-kb/part-propose` or `.octopus-kb/revisions` directories actually exist (`if not directory.is_dir(): continue`), though adding `if identity.st_nlink < 2: return None` eliminates it completely. |
| **3.4 CI & Eval harness** | **AGREE** | Confirmed in [.github/workflows/ci.yml:12-22](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/.github/workflows/ci.yml#L12-L22), [eval/tasks.yaml:28-84](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/eval/tasks.yaml#L28-L84), [eval/paths.py:29-50](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/eval/paths.py#L29-L50). `drift-001`..`003` are byte-identical tasks; `rel-001`..`003` make `grep` search for file paths `"wiki/concepts/RAG Operations.md"` instead of wikilink titles `"RAG Operations"`, guaranteeing `0.00` for `grep`; `retrieve-bundle` is never tested. |
| **3.4 MCP gaps:** *"The `validate` wrapper has no `--approval`."* | **DISAGREE / PARTIAL** | Factually inaccurate for the MCP server and Python tool wrapper: `kb_validate` in [mcp/octopus_kb_mcp/server.py:54-60](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/mcp/octopus_kb_mcp/server.py#L54-L60) and `validate()` in [mcp/octopus_kb_mcp/tools.py:125-135](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/mcp/octopus_kb_mcp/tools.py#L125-L135) **both accept `approval: dict | None = None`**. Only the auxiliary debug CLI [mcp/octopus_kb_mcp/cli.py:37-40](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/mcp/octopus_kb_mcp/cli.py#L37-L40) omits `--approval` (and the main CLI `octopus-kb validate` has `--approval` at [cli.py:143](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/cli.py#L143)). Missing `lint`, `impacted-pages`, `inbox`, `ingest-file`, `recover`, and `--term`/`--match` in MCP is **AGREE**. |
| **3.4 Docs drift:** *"The README says '0.6.0 · 200 tests'; there are actually 336."* | **PARTIAL** *(stale against working tree; missed major README lies)* | In the working-tree diff ([README.md:11](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/README.md#L11), [README.md:37](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/README.md#L37)), the top badge and install comment were already edited to remove `200` (leaving `200` only in the historical 0.6.0 row of the Release History table at line 267). Meanwhile, the review missed 4 substantive README falsehoods: broken logo `octopus-praser-icon-1024.png` (line 4), non-functional `config.toml` profiles blocked by `_DEFAULT_POLICY` (`R2`), unwired `.octopus-kb/rules.yaml` (`R9`), and stale claim at line 307 that `validate --apply` / `inbox --accept` are never gated by approvals. |
| **3.4 "What's good":** *"the CLI JSON schema contracts"* | **PARTIAL** | True for `unledgered` pages only; breaks with `Additional properties are not allowed ('authority' was unexpected)` on all 4 CLI schemas as soon as an envelope revision is active (`R10` **[P]**). |

---

## 4. Roadmap Critique & Recommended Upgrade Order

### Critique of the Existing Roadmap

1. **Critical omissions in v0.6.1:** The existing v0.6.1 hotfix patches `C1` and `C4` but leaves **`R1` (`create_page` overwriting `raw/` and `wiki/` files)**, **`R2` (`_DEFAULT_POLICY` blocking every `config.toml` profile)**, **`R3` (`recover_proposal` `rmtree(root)` + pre-schema `_write_decision` traversal)**, and **`R5` (`inbox --accept` deleting proposals on `approval_required`)** unaddressed. Without `R1` and `R2`, `propose` still cannot run on any configured model and `apply` can still clobber `raw/` sources.
2. **Three technical traps in v0.7:**
   - **PyYAML YAML-1.1 type coercion:** Switching frontmatter to plain `yaml.safe_load` without a custom `SafeLoader` turns unquoted ISO dates (`2026-04-18`) into `datetime.date` objects (failing `page-meta.json` `{"type": "string"}`) and turns YAML 1.1 booleans like `lang: no` (Norwegian) or `status: off` into `bool`! Subclass `yaml.SafeLoader` to load `timestamp` and bare YAML-1.1 `yes/no/on/off` tokens cleanly, and use `yaml.safe_dump(..., allow_unicode=True, sort_keys=False)`.
   - **Downstream Dify image compatibility (`AGENTS.md` constraint):** Rewriting DOCX images to Obsidian `![[...]]` breaks Dify's Markdown parser when `wiki/` pages carry image references into Dify. Extract inline data URIs via `MarkItDown().convert(path, keep_data_uris=True)` to `raw/assets/<doc-slug>/<sha12>.<ext>` and emit **standard relative Markdown links** (`![alt](assets/<doc-slug>/<sha12>.<ext>)`), which render in both Obsidian and Dify. Warn—do not hard-fail—when `word/media/*` archive entry counts differ from inline Markdown image counts.
   - **Large-document workflow gap:** Simply adding a `propose` input size cap that defers to `.octopus-kb/inbox/` leaves large Word files dead-ended (especially with `R5`). Provide a lightweight, deterministic heading-based Markdown splitter (`octopus-kb split-raw` or `--section` range on `propose`) that preserves extracted image links without introducing embeddings or OCR.
3. **Over-engineering & boundary drift in v0.8 (`sqlite3` FTS5 `trigram`):**
   - Adding an `sqlite3` FTS5 `trigram` cache under `.octopus-kb/` is **over-engineered for this product's role** and **technically ill-suited for Chinese**: SQLite's `trigram` tokenizer requires ≥3-character search substrings to use the index, so 2-character Chinese terms (`向量`, `检索`, `图谱`, `分块`) fall back to full table scans anyway, while introducing cache staleness across git/Obsidian edits. Because `octopus-kb -> wiki/ -> Dify` is a **serial** pipeline where Dify owns production search/recall, in-memory pure-Python retrieval over a vault takes milliseconds and needs no SQLite index.
4. **Governance Option A ("cut ~1.2–1.6k LOC") risks breaking upstream contract tests:**
   - Twenty-one `test_phase1c_*` / `test_phase2a_*` test modules enforce golden digests and schemas shared with an upstream `octopus-parser` / Alata pipeline. Deleting `attestation` and `lineage` saves lines on paper but breaks ~40% of the test suite and severs that contract. **Freeze and bypass** in single-vault CLI mode instead.

### Recommended Upgrade Order

```mermaid
flowchart LR
  P1["v0.6.1 Safety, Packaging & Policy Unblock (~1.5-2 days)"] --> P2["v0.7 Content, DOCX Asset & Propose Fidelity (~4-5 days)"]
  P2 --> P3["v0.8 Lightweight Retrieval & Eval Honesty (~1.5-2 days)"]
  P1 --> G["Governance: Freeze & Bypass in Single-Vault Mode (~0.5 day)"]
```

#### Phase 1 — `v0.6.1`: Safety, Packaging & Unblock `propose` (~1.5–2 days)
1. **Path & write-boundary hardening (`C1`, `R1`, `R3`, `R6`):**
   - Enforce `^[A-Za-z0-9_-]{1,128}$` on `proposal_id` at the top of `validate_proposal_file`, `apply_proposal`, `recover_proposal`, `_write_decision`, `inbox`, and `lineage` *before* schema checks or rejection writes.
   - Guard `recover_proposal` so `staging_path` must resolve strictly inside `.octopus-kb/staging/` and validate `created`/`modified` paths.
   - Reject `create_page` when the target path already exists on disk, protect `raw/` and `AGENTS.md` from proposal writes, and validate `part_digest` hex format in `propose_from_part` before writing files.
   - Add a per-vault `.octopus-kb/locks/apply.lock` (`flock`), `O_EXCL` pending-audit creation, and `fsync` on staged wiki files before `os.replace`.
2. **Unblock `config.toml` & real LLM providers (`R2`, `R7`, LLM client):**
   - When `OCTOPUS_KB_MODEL_POLICY` is unset, allow any profile configured in `.octopus-kb/config.toml` with default `text_f4 = "observe"` (and fix `_GENERIC_PHONE_RE` so ISO dates/newlines are never matched when `enforce` is opted into).
   - Relax `served_model_mismatch` to allow provider snapshot suffixes (e.g. `gpt-4o-mini-*`) when strict policy pinning is unset, and catch non-JSON HTTP 4xx/5xx bodies (`JSONDecodeError`) inside `llm._default_transport` so 502/503/429 retry properly.
3. **Fix Inbox & wire `.octopus-kb/rules.yaml` (`R5`, `R9`):**
   - Commit the `inbox.py` annotation-strip change; only `unlink` inbox items when `apply_proposal` returns `applied`/`already_applied`; separate deferred `propose` stubs from deferred proposals; pass `.octopus-kb/rules.yaml` into `load_rules`.
4. **Package data & CI (`C4`, `R10`, `R13`, `R14`):**
   - Package `builtins.yaml`, `prompts/propose.md`, and `schemas/{llm,rules,eval}/*.json` inside `octopus_kb_compound` via `importlib.resources`; add wheel-install smoke test (in an isolated temp dir outside the checkout), Python 3.11–3.13 matrix, and `pytest mcp/tests` to CI.
   - Fix `schemas/cli/*.json` `provenance.authority`, `bootstrap_vault.py` (`layer: wiki` + `wiki/INDEX.md`), CLI `_resolve_page_in_vault` consistency, and MCP `kb_ingest` title extraction.

#### Phase 2 — `v0.7`: Content, DOCX Asset & Propose Fidelity (~4–5 days)
1. **Single PyYAML frontmatter & profile codec (`C3`, `R4`, `R14`):**
   - Replace all 5 custom YAML parsers/renderers (`frontmatter.py`, `store.py`, `codec.py`, `profile.py`) with one lossless `SafeLoader`/`SafeDumper` wrapper (UTF-8 BOM strip, ISO dates kept as strings, YAML-1.1 boolean keys/values preserved, unknown frontmatter keys preserved).
2. **DOCX image extraction for Obsidian + Dify (`C2`):**
   - Convert via `MarkItDown().convert(path, keep_data_uris=True)`, decode inline `data:image/*;base64,...` payloads to `raw/assets/<doc-slug>/<sha12>.<ext>`, and rewrite inline tags to **standard relative Markdown** `![alt](assets/<doc-slug>/<sha12>.<ext>)` (never leave raw base64 in `raw/*.md`, and avoid proprietary `![[...]]` so downstream Dify import preserves image links).
   - Record `source_sha256` and `asset_count` in frontmatter; emit a structured warning if `word/media/*` contains unreferenced/unsupported media (e.g. EMF/WMF).
   - Cap UTF-8 slug filenames at ≤120 bytes (plus short hash suffix when truncated) so vaults remain portable between macOS APFS and Linux `ext4`/Docker.
3. **Unified wikilink/embed parser & CJK `suggest-links`:**
   - Strip `#heading` / `#^block` anchors before target lookup, distinguish `![[asset.png]]` / `![](assets/...)` file embeds (verify file existence on disk instead of `BROKEN_LINK` page lookup), strip fenced/inline code blocks across all graph modules, index pages by `page.path` rather than `page.title` (`R11`), and drop ASCII `\w` word-boundary requirements for CJK terms in `suggest_links`.
4. **Make `propose` effective on real & large documents (`R8`):**
   - Simplify the LLM output schema to `{"operations": [...]}` (stamping envelope fields locally), include `PageMeta` enum/summary rules and a compact vault page/alias catalog in `prompts/propose.md`, and add deterministic Markdown heading-based splitting (`split-raw` / `--max-chars`) so large Word conversions can be proposed section-by-section without prompt overflow.

#### Phase 3 — `v0.8`: Lightweight Retrieval & Eval Honesty (~1.5–2 days, zero SQLite/vectors)
1. **Honest `retrieve-bundle`:**
   - Remove the `if concepts: return all raw_pages` bug in `retrieve.py:254`; return only raw sources linked via wikilinks, proposal audit `source.path`, or direct query match, and fix `"title_match"` vs `"body_match"` reason labels.
   - Include `comparison`, `timeline`, and `note` roles alongside `concept` and `entity`.
   - Add pure-Python tier ranking (`exact title/alias` > `title substring` > `summary` > `headings` > `body`) and a CJK-aware character/token heuristic (~1.0 token per CJK char, ~0.25 per ASCII char). **No SQLite FTS5 cache, no embeddings.**
2. **Honest `eval` suite:**
   - Fix `eval/drift.py` to count only `status == "applied"` audit records (`R14`), add `retrieve-bundle` tasks (Chinese multi-term `--term`, zero-hit, large-vault raw-source noise check), fix the `rel-*` grep baseline to grep titles/aliases rather than file paths, and replace the three duplicate `drift-001..003` tasks.

#### Governance Track — Freeze & Bypass (~0.5 day, alongside `v0.6.1`)
- Keep existing Phase 1c/2a envelope modules intact so the 21 contract test suites stay green, **freeze** new multi-tenant/cryptographic scope until a real service consumer exists, short-circuit `_managed_by_inode` when `st_nlink < 2` or `.octopus-kb/revisions` is absent, and fix cross-document `part_id` canonical collisions in `envelope.py:440-449` (`R10`).

---

## 5. Probes Run (Commands & Outputs)

All write probes ran strictly inside auto-cleaned `mktemp -d` directories under `/tmp` outside the repository; `git status -s` was verified unchanged afterward.

### Probe A — Test Suites (`tests/` and `mcp/tests/`)
```sh
.venv/bin/python -m pytest -q
.venv/bin/python -m pytest -q mcp/tests -o cache_dir=/tmp/pytest_cache_octopus_review
```
Output:
```text
336 passed in 4.72s
3 passed in 0.38s
```

### Probe B — `R1` (`create_page` overwrites `raw/` & `wiki/`), `R2` + `R5a` (`_DEFAULT_POLICY` blocks `config.toml` & `inbox` destroys deferred stub), `R4` (`add_alias` corrupts >72-char `summary`), `R3` (dry-run traversal write & `recover_proposal` empty `staging_path` deletes vault), `R7` (`scan_text` mangles ISO dates)
Command (executed in `/tmp/octopus-kb-agy-probe.*` with `trap 'rm -rf "$TMP_DIR"' EXIT`):
```sh
.venv/bin/python -c '
# Full script creates isolated temp vaults v1..v5 under tempfile.TemporaryDirectory():
# 1. v1: validate_proposal_file(p1_path, v1, apply=True) with create_page on existing raw/evidence.md & wiki/concepts/rag.md
# 2. v2: config.toml with qwen2.5:32b-instruct on localhost:11434 -> propose_from_raw -> review_inbox -> accept_inbox
# 3. v3: make_concept_meta(..., summary=<130-char string>) -> render_frontmatter -> AddAliasOp -> parse_document
# 4. v5a: validate_proposal_file(..., apply=False) with {"id": "../escaped_dry_run", "operations": []}
# 5. v5b: recover_proposal("p1", v5b) with pending audit {"staging_path": ""}
# 6. controls.scan_text("Changelog:\n2026-04-18\n2026-04-19\nUpdated: 2026-12-14 14:30", "enforce")
'
```
Output:
```text
=== PROBE 1: R1 create_page overwrites existing raw/ and wiki/ files ===
ApplyResult: {'status': 'applied', 'verdict': 'pass', 'audit_path': '.octopus-kb/audit/20261214130840-p_overwrite.json'}
raw/evidence.md contains ORIGINAL?: False CLOBBERED?: True
wiki/concepts/rag.md contains CLOBBERED?: True

=== PROBE 2 & 4a: R2 _DEFAULT_POLICY blocks config.toml profiles + R4a inbox destroys deferred propose item ===
ProposeDeferred: policy_denied .octopus-kb/inbox/deferred-8a9bebe09e7644f4.json
review_inbox on deferred propose item: {'proposal_id': 'deferred-8a9bebe09e7644f4', 'current_verdict': 'reject', 'rule_results': [{'rule_id': 'schema.proposal_invalid', 'verdict': 'reject', 'reason': 'proposal JSON schema invalid'}]}
accept_inbox on deferred propose item: {'status': 'rejected', 'verdict': 'reject', 'rule_results': [{'rule_id': 'schema.proposal_invalid', 'verdict': 'reject', 'reason': 'proposal JSON schema invalid'}], 'message': 'blocked_by_hard_reject'}
still in inbox?: False

=== PROBE 3: R3 add_alias corrupts octopus-kb native multiline summary (>72 chars) ===
Summary len before: 130 after: 73
Summary after repr: '"This is an octopus-kb generated concept summary that exceeds seventy-two'
Raw frontmatter on disk after add_alias:
summary: "This is an octopus-kb generated concept summary that exceeds seventy-two
characters so render_frontmatter wraps it into two lines."

=== PROBE 5: R5a dry-run validate traversal write + R5b recover_proposal empty staging_path rmtrees vault ===
Dry-run status: rejected Escaped file created outside rejections/?: True
recover_proposal raised after rmtree: FileNotFoundError [Errno 2] No such file or directory: '.../vault_b/.octopus-kb/audit/20261214000000-p1.json'
wiki/precious.md still exists?: False vault_b still exists?: False

=== PROBE 7: R10 scan_text enforce mangles ISO dates & timestamps ===
Hits: 2 Redacted:
Changelog:
[REDACTED_PHONE]
Updated: [REDACTED_PHONE]:30
Range: 2026-01-01 - 2026-12-31
```

### Probe C — `R10` (Active revisions break all 4 CLI JSON schemas & cross-doc `part_id` fails `lint`) and `R5b` (`accept_inbox` deletes proposal when `--approval` is omitted)
Command (executed inside `tempfile.TemporaryDirectory()`):
```sh
.venv/bin/python -c '
# Activates 2 valid Ed25519-approved envelopes (docs/a.docx, docs/b.docx) both using part_id="part-0",
# runs cli_main(["lint", ...]) and validates lint/lookup/neighbors/retrieve-bundle JSON against schemas/cli/*.json,
# then defers a managed proposal to inbox and calls accept_inbox(..., approval=None).
'
```
Output:
```text
Activate doc 0: {'status': 'activated', 'revision_id': 'c49576d4c85ad649347940e072c74c8c81e1ab0ac24d5bfbed8af9922fd23de9'}
Activate doc 1: {'status': 'activated', 'revision_id': 'd07ddd2e7f980d91b5453627a39c2d52070d75434c738ef32ee76aba827de68c'}
Lint rc: 1 codes: ['DUPLICATE_CANONICAL_PAGE']
Before accept_inbox without approval, inbox exists?: True
accept_inbox without approval result: {'status': 'rejected', 'message': 'approval_required'}
After failed accept_inbox, inbox still exists?: False

Schema lint errors: 1 Additional properties are not allowed ('authority' was unexpected)
Schema lookup errors: 1 {'path': '.octopus-kb/revisions/.../0000.md', ... 'authority': {'kind': 'approval', 'approval_id': 'a1'}} is not valid under any of the given schemas
Schema neighbors errors: 1 Additional properties are not allowed ('authority' was unexpected)
Schema retrieve-bundle errors: 1 Additional properties are not allowed ('authority' was unexpected)
```

### Probe D — `R6`, `R11`, `R13`, `R14`, `C2`, `C4` (Bootstrap lint failure, `suggest-links` CWD failure, `outside_root` on missing file, `propose_from_part` out-of-vault write, MCP `ingest` title bug, `eval/drift` rolled-back false positive, duplicate title collision miss, APFS vs `ext4` CJK slug length, isolated wheel contents, and synthetic DOCX `MarkItDown` `keep_data_uris=True`)
Command (executed inside `tempfile.TemporaryDirectory()`, building wheel from a temp copy of `src/` + `pyproject.toml`):
```sh
.venv/bin/python -c '
# Runs scripts/bootstrap_vault.py -> cli lint; cli suggest-links from parent CWD;
# plan_maintenance on missing file; propose_from_part with part_digest="../../../escaped_part";
# octopus_kb_mcp.tools.ingest without title; eval.drift.compute_stale_pages on rolled_back audit;
# find_alias_collisions on two pages with title="Overview"; CJK 100-char & 260-char titles;
# pip wheel --no-deps --no-build-isolation on temp copy; MarkItDown().convert(sample.docx, keep_data_uris=False/True).
'
```
Output:
```text
bootstrap_vault lint rc: 1 stdout: SCHEMA_INVALID_FIELD	AGENTS.md	layer: 'system' is not one of ['wiki', 'source', 'archive']
suggest-links from outside vault CWD rc: 2 stderr: Page does not exist: wiki/LOG.md
plan_maintenance missing file raised VaultRootError: outside_root
propose_from_part raised: unmanaged_part Escaped file outside vault exists?: True content: WRITTEN_OUTSIDE_VAULT
MCP ingest untitled path: raw/source.md title line: title: "source"
compute_stale_pages on rolled_back entry: ['wiki/never_applied.md']
find_alias_collisions on duplicate titles: {}
build_alias_index on duplicate titles: {'overview': 'Overview', 'overviewmd': 'Overview', 'wikiaoverview': 'Overview', 'wikiaoverviewmd': 'Overview', 'wikiboverview': 'Overview', 'wikiboverviewmd': 'Overview'}
100 CJK chars UTF-8 byte length of filename: 303 (>255 Linux ext4 limit, succeeds on macOS APFS)
260 CJK chars on macOS APFS OSError: 63 File name too long
Non-py data files shipped in wheel: ['octopus_kb_compound/_schemas/delivery-envelope.schema.json', 'octopus_kb_compound/_schemas/page-meta.json', 'octopus_kb_compound/_schemas/revision-manifest.schema.json', 'octopus_kb_compound/_schemas/verification-attestation.schema.json']
MarkItDown default: 'Architecture section\n\n![](data:image/png;base64...)'
MarkItDown keep_data_uris=True: 'Architecture section\n\n![](data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
```
