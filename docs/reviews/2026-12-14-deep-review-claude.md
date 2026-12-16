# octopus-kb: Deep Review & Upgrade Recommendation

> [!WARNING]
> **Superseded roadmap. Errata added 2026-12-14 after independent review and verification.** The upgrade plan to follow is [2026-12-14-combined-upgrade-plan.md](../plans/2026-12-14-combined-upgrade-plan.md), not §4 of this document.
>
> Corrections from the [Codex verification](2026-12-14-deep-review-codex-verification.md):
> - C1–C4 are all CONFIRMED.
> - **Refuted:** "the MCP `validate` wrapper has no `--approval`". The MCP server and tool forward the approval; only `mcp/octopus_kb_mcp/cli.py` lacks the flag.
> - **Refuted:** "the README says 200 tests". This was already fixed in the working tree.
> - **Dropped:** rewriting images to Obsidian `![[...]]`, because Dify ignores that syntax. Images will use standard Markdown links, with delivery to Dify handled at the import boundary.
> - **Dropped:** the FTS5 trigram cache, because it cannot match 2-character Chinese terms.
> - **Dropped:** a Luhn check as the redaction fix. The date masking comes from the phone regex.
> - **Postponed:** governance Option A (slimming). The governance layer is frozen pending decision D1.
> - **Missed by this review:** R1 (`create_page` overwrites existing files), R3 (recovery `rmtree`), R5 (the inbox deletes items on failed applies), M1 (an inbox retry destroys the rollback copy), M2 (shared staging namespace), M3 (raw source changes are undetected), M5 (the ingest extra lacks DOCX support), and others. See the combined plan's §2.

Date: 2026-12-14 · Baseline: `main@6be89dc` + uncommitted `inbox.py` change · Reviewer: read-only (no product source modified)

**How this was checked.** The full suite passes (`336 passed`, plus `3 passed` in `mcp/tests`). I built a wheel from the repo. All core, governance and tooling modules were read by me or by three parallel area reviewers. Every finding labelled **[P]** was reproduced with a live probe in a scratch directory. **[C]** means confirmed by reading the code. **[I]** means inferred, not proven.

---

## 1. Verdict

The project's engineering discipline is unusually high: RED-first plans, audit-first commit, declarative-only rules, and locally computed provenance. That discipline went into the wrong places, though:

- **The parts that touch your actual content are weak.** Ingest, the frontmatter parser, wikilink parsing and retrieval have silent data loss and correctness bugs. These are the parts your workflow depends on: large Word files with images → wiki → Dify.
- **The parts that defend a threat model you haven't built are heavy.** Multi-tenant envelopes, Ed25519 approval/attestation, and inode lineage add up to about 2.6k lines (~37% of the package). The MCP service they protect is not deployed.
- **One path-traversal bug can delete arbitrary directories,** including the vault itself.

**Recommendation: make the next releases about content fidelity, not new features.** Order of work:
1. Safety hotfix.
2. Ingest/frontmatter fidelity.
3. Retrieval honesty.
4. Decide explicitly whether to freeze or slim the governance layer.

---

## 2. Critical findings (fix first)

| # | Finding | Evidence | Impact |
|---|---|---|---|
| C1 | **Proposal `id` is used unsanitised as a path, and apply runs `rmtree` on it.** | [apply.py:150-152](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/apply.py#L150-L152). The schema only requires `minLength: 1`. **[P]** `validate --apply` on a proposal with `id: "../../decoy"` returned `applied` and **deleted the sibling directory `vault/decoy/`**. With `id: "../.."` the target becomes the vault root. The same id also goes into audit, decision, lineage and inbox paths ([inbox.py:106](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/inbox.py#L106)). | Data destruction from any hand-edited, inbox-edited or MCP-supplied proposal. |
| C2 | **DOCX embedded images are discarded at ingest.** | MarkItDown's default `keep_data_uris=False` ([_markdownify.py:107](file:///opt/homebrew/lib/python3.13/site-packages/markitdown/converters/_markdownify.py#L107)). **[P]** A probe DOCX became `![](data:image/png;base64...)`, so the image bytes are lost. [ingest.py:78](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/ingest.py#L78) does not keep the original file or record a source hash either. | Directly breaks your main workflow, and nothing reports that images were dropped. |
| C3 | **`add_alias` silently destroys existing frontmatter.** | The hand-written parser ([frontmatter.py:110-168](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/frontmatter.py#L110-L168)) is followed by a full re-render ([store.py:127-134](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/adapters/obsidian/store.py#L127-L134)). **[P]** On a page with `aliases: [检索增强生成, Retrieval-Augmented Generation]` and `tags: [ai, rag]`, after `add_alias` → `aliases: ["RAG Ops"]` (both originals lost) and `tags: "[ai, rag]"` (now a string). | Silent knowledge loss on a "safe", auto-applied op. |
| C4 | **A wheel install is broken.** | **[P]** The built wheel contains only `_schemas/*.json`. Missing: `builtins.yaml`, `prompts/propose.md`, `schemas/llm/proposal.json`, `schemas/rules/v1.json`, `schemas/eval/tasks-v1.json`. They are loaded through `parents[2]` repo paths ([propose.py:599-604](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/propose.py#L599-L604)). It works locally only because the install is editable. | `propose`, `validate` and `eval` fail outside a source checkout. CI can't see this. |

---

## 3. High-value findings by area

### 3.1 Content fidelity (ingest, frontmatter, links)
- **Frontmatter parser** **[P]**:
  - A file starting with a BOM is treated as having no frontmatter.
  - Inline lists become strings.
  - Unindented `- a` lists become `[]`.
  - `>` and `|-` become the literal values `">"` and `"|-"`.
  - Comments are parsed as keys.
  - PyYAML is **already a hard dependency** but isn't used here.
  - There are four separate YAML renderers or parsers (frontmatter.py, store.py, codec.py, profile.py).
- **Wikilinks** **[P]**:
  - `[[RAG#Eval]]` is captured as `RAG#Eval`, so lint reports a broken link.
  - `![[arch.png]]` is treated as a page link, so **every image embed is reported as `BROKEN_LINK`**.
  - `normalize_page_name` makes `C++`, `C#` and `C` collide **[C]** ([links.py:15](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/links.py#L15)).
- **CJK** **[C]**:
  - `suggest-links` uses `(?<!\w)` boundaries, and CJK characters count as `\w`, so `大模型` is never found inside running Chinese text.
  - Slugs have no byte cap, so a long Chinese heading can exceed the 255-byte filename limit **[I]**.
- **Ingest**: `ingest-file` has no size cap. `propose` puts the whole file into the prompt. Writes are not atomic **[C]**.
- **Migrate** **[C]**:
  - It defaults to `lang: en` and `summary: ""`, so every migrated wiki page then fails schema lint.
  - It ignores `exclude_globs`.

### 3.2 Retrieval
- **If any concept matches, *all* raw sources are returned** as "backlink" evidence ([retrieve.py:254-255](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/retrieve.py#L254-L255)) **[C]**. On a large vault this floods both the agent and the `propose` context.
- There is no scoring. Matching is substring/equality and results are sorted by path. Comparison and timeline pages are never matched directly.
- `propose` receives paths and titles, not summaries, as its "existing context" **[C]**.
- The token estimate is `chars/4` ([retrieve.py:316](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/retrieve.py#L316)), which undercounts Chinese by roughly 3–4× **[I]**.

### 3.3 Governance and durability layer
- **Durability is backwards** **[C]**:
  - The internal envelope ledger fsyncs every step.
  - The wiki pages users see are staged with plain `write_text` and then `os.replace`d with no fsync.
  - Apply takes no lock, and `write_pending` checks and then writes without O_EXCL. Two concurrent applies can leave a proposal permanently stuck with "multiple audit entries".
- **Redaction corrupts content** **[C]** ([controls.py:32-49](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/controls.py#L32-L49)):
  - The default is `text_f4: enforce`, even for localhost Ollama.
  - Any run of 13–19 digits is replaced with `[REDACTED_CARD]`, and any 11-digit number starting with `1` is treated as a phone number.
  - Order numbers, IDs and timestamps disappear from what the LLM sees, while `raw_sha` still describes the unredacted text.
- **LLM client** **[C]**:
  - A non-JSON response body raises `JSONDecodeError`, which isn't an `LLMError`, so propose doesn't catch it.
  - `content: null` becomes the string `"None"`.
  - Any mismatch in the served model name is a hard failure, after the budget has already been charged.
- **Approvals** **[C]**:
  - A `publish` approval also authorises applying *any* proposal derived from that revision.
  - `_b64decode(validate=False)` silently drops URL-safe characters, so the urlsafe fallback is dead code ([approvals.py:433-439](file:///Users/apple/Documents/2.1_AI_Journey/Cursor_projects/octopus-kb/src/octopus_kb_compound/approvals.py#L433-L439)).
  - `propose_from_part` writes the caller's body to `part-propose/<claimed>.md` *before* it rejects a path that escapes the vault. This is a library API only.
- **Proportionality**:
  - envelope + lineage + approvals + controls + active + resolver + audit is about 2.6k lines.
  - It defends a multi-tenant MCP service that doesn't exist yet.
  - Ed25519 verification is duplicated three times. There are about six atomic-write helpers.
  - `apply-log.jsonl` is written but never read. Test fault hooks (`FAULT`, `DURABILITY_LOG`) live in production modules.
  - Every unmanaged apply triggers an `rglob` of the managed trees.

### 3.4 Tooling, CI and quality
- **CI**:
  - Python 3.11 only, editable install only.
  - No ruff, type checking or coverage.
  - `mcp/tests` never runs.
  - No wheel smoke test, which would have caught C4.
- **Eval harness**:
  - It never evaluates `retrieve-bundle`, the core feature.
  - The expected relationship results look like they were derived from `neighbors` output, which makes them circular.
  - The grep baseline hardcodes `[]` for drift.
  - The three drift tasks are identical.
  - So the "1.00 vs 0" result is a regression snapshot, not evidence of better retrieval.
- **MCP gaps**:
  - No `--term`/`--match`, `lint`, `impacted-pages` or `inbox`.
  - The `validate` wrapper has no `--approval`.
- **Docs drift**:
  - The README says "0.6.0 · 200 tests"; there are actually 336.
  - The CHANGELOG has no entries for Phase 1c/2a or multi-term retrieval.
  - There is no `--version` flag, and the User-Agent hardcodes `0.6`.
- **What's good**: the CLI JSON schema contracts, the injected-transport LLM tests, the torn-log and symlink durability tests, and that skill commands match the real CLI flags.

---

## 4. Upgrade roadmap

```mermaid
flowchart LR
  A["v0.6.1 Safety hotfix (~1 day)"] --> B["v0.7 Content fidelity (~3-4 days)"]
  B --> C["v0.8 Retrieval honesty (~2-3 days)"]
  B --> D{"Governance decision"}
  D -->|"No multi-tenant service planned"| E["Slim: opt-in, cut ~1.2-1.6k LOC"]
  D -->|"Service is real"| F["Harden: bind approvals, GC, locks"]
```

### v0.6.1: Safety and packaging hotfix (about 1 day)
1. **Validate proposal ids** with `^[A-Za-z0-9_-]{1,128}$` in `proposal.json`, in `validate_proposal_file`, in the inbox, and before every path join. Add a regression test using the C1 probe.
2. **Package the resources.** Move the prompt and the llm/rules/eval schemas into `_schemas/` and `_prompts/`, load them with `importlib.resources`, and add `validators/*.yaml` to package-data. Keep repo mirrors with the byte-identity tests you already have.
3. **CI**: build the wheel → install into a clean venv → run `--help`, `lint` and `validate` on a fixture outside the repo. Add a 3.11–3.13 matrix, ruff, and `pytest mcp/tests`.
4. **Apply lock**: a per-vault `flock` plus `O_EXCL` creation of the pending audit entry.
5. Commit the pending `inbox.py` annotation-strip fix, add `__version__`/`--version`, and bring the README and CHANGELOG up to date.

### v0.7: Content fidelity (about 3–4 days, highest value for your workflow)
1. **Switch frontmatter to `yaml.safe_load`/`safe_dump`.**
   - Strip the BOM and keep unknown keys and key order.
   - Load dates as strings.
   - Refuse `add_alias` when parse→render isn't lossless; use defer rather than corrupt.
   - Collapse the four renderers into one.
2. **Preserve DOCX assets (no OCR, no VLM).**
   - Call MarkItDown with `keep_data_uris=True`, or read `word/media/*` from the zip.
   - Write the images to `raw/assets/<doc-slug>/<sha8>.<ext>` and rewrite the references to `![[...]]`.
   - Record `asset_count`, `source_sha256` and the original filename in the frontmatter, and optionally copy the original into `raw/originals/`.
   - **Fail or warn if image counts don't match** instead of reporting success.
3. **One wikilink parser.**
   - Split `#heading`, `^block` and `|alias`.
   - Treat `![[x.png]]` as an asset reference checked against real files.
   - Skip fenced code everywhere, not only in lint.
4. **CJK-safe slugs and size limits.** Cap filenames at about 120 bytes with a hash suffix. Add a configurable `ingest-file` size limit and a `propose` input limit that defers with a clear reason.
5. **Redaction defaults.** Use `observe` for loopback endpoints and a Luhn check for card numbers. Record redaction counts in the proposal.
6. **Fix migrate defaults.** Infer `layer` from the path, honour `--lang`, honour `exclude_globs`.

### v0.8: Retrieval honesty (about 2–3 days, still no vectors)
1. Remove the "all raw sources when any concept matches" behaviour. Return only raw sources that matched or that are linked from matched pages.
2. Add field-weighted scoring: title/alias > summary > headings > body. Expand queries through the alias index. Use CJK character-bigram overlap. Match every wiki role.
3. Return summaries or snippets within a CJK-aware token estimate, and give `propose` summaries instead of bare paths.
4. Optional: stdlib `sqlite3` FTS5 with the `trigram` tokenizer as a disposable cache under `.octopus-kb/`. It needs no new dependency and is not vector infrastructure.
5. Rebuild the eval around retrieval: Chinese phrase tasks, `--term all/any`, zero-hit cases, and independently written expected sets. Until then, call the current harness a "regression snapshot".

### Governance decision (needs your call)
- **Option A, slim (recommended if no hosted MCP service is planned within about 6 months).**
  - Make governance opt-in and skip inode lineage scanning when `OCTOPUS_KB_VAULTS` is unset.
  - Remove the attestation path, `apply-log`, the duplicate verifiers (validate against the shipped JSON schema instead) and the test globals.
  - Unify the atomic-write helpers into one durable module that also fsyncs the user-visible pages.
  - Expected saving: about 1.2–1.6k lines **[I]**.
- **Option B, harden.** Bind apply approvals to a proposal digest (`action: apply`), add GC and rollback for revisions and staging, handle a corrupt middle line in an activation log, and fix the strictness of `_b64decode`.

---

## 5. What not to do
Consistent with the project's stated boundaries:
- No OCR, embeddings or vector database.
- No LangChain.
- No `update_body` op until the frontmatter round trip is lossless.
- Don't add a second adapter (Notion or Logseq) yet. The CKR `KnowledgeStore` protocol has one implementation and isn't used as a type anywhere, so leave it as is until a real second endpoint exists.

## 6. Open questions for you
1. Is a hosted or multi-tenant MCP deployment actually planned? This decides Option A vs B.
2. Should original binaries (DOCX/PDF) be copied into the vault (`raw/originals/`)? Or is the upstream store the source of truth, so only extracted assets and hashes are kept?
3. Do your real vaults use inline YAML lists (`[a, b]`)? If so, C3 is hitting you today. Run `lint` on a copy before the next `add_alias` apply.
