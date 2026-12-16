# octopus-kb review verification · 14 December 2026

**Recommendation [I]** Hold v0.6.1 until the destructive write and recovery paths are contained. A valid, ordinary `create_page` can overwrite evidence. A malformed pending audit can erase the vault. A second inbox acceptance after an interrupted write can invalidate the only rollback copy. None of these outcomes requires a live LLM.

**Scope [C]** [Review A](2026-12-14-deep-review-claude.md) lines 29–32 and [Review B](2026-12-14-deep-review-agy.md) lines 30–127, plus the six requested disputes. A and B followed by line numbers refer to these two reports. The target was `main@6be89dc` with the existing tracked changes to `.gitignore`, `README.md`, `docs/architecture.md`, `src/octopus_kb_compound/inbox.py` and `tests/test_inbox.py`. No fixes were applied.

**Evidence** [P] denotes an observed result, [C] a source or document reading, and [I] an interpretation or recommendation. Unless rooted at the repository, paths start in `src/octopus_kb_compound/`. In the tables, `store.py` and `codec.py` are under `adapters/obsidian/`, `MCP/` means `mcp/octopus_kb_mcp/`, `proposal.json` means `schemas/llm/proposal.json` and `PageMeta` means `_schemas/page-meta.json`. [P] The working-tree copy passed **336 core tests and 3 separate MCP tests**, with no skips. All writable experiments used fresh directories outside the checkout. Model traffic went to injected transports. The Dify check used pinned public code and a local predicate test. No user vault, provider or deployed Dify instance was exercised.

## 1. Summary of the claims

### Findings by review ID

Across 18 IDs, **14 CONFIRMED, 0 REFUTED, 4 PARTIAL, 0 UNVERIFIABLE**. All four A findings reproduced. The four qualified B findings are R4, R8, R11 and R14. The next tables separately score the assertions and scope checks, including disputes a–f. Their tally is **58 CONFIRMED, 11 REFUTED, 10 PARTIAL, 3 UNVERIFIABLE** across 82 assertions. The two tallies overlap.

Severity [I] reflects impact on this workflow. Critical means a credible destructive write or loss of recovery data, High means silent data loss, loss of evidence or a blocked core function, Medium means incorrect output or broken workflow with a workaround, and Low means a limited integration or diagnostic issue. A dash means no demonstrated defect on that assertion.

| ID | Verdict | Severity | Finding and deciding evidence |
|---|---|---|---|
| C1 | CONFIRMED | Critical | Unchecked file-supplied proposal ID controls recursive staging cleanup. [P] A decoy vanished. [C] `apply.py:86–91,150–155`. |
| C2 | CONFIRMED | High | DOCX image bytes disappear from the generated raw page. [P] Two placeholders, no binary copy. [C] `ingest.py:68–87,98–120`. |
| C3 | CONFIRMED | High | `add_alias` damages pre-existing YAML. [P] Lost two aliases and changed the tags type. [C] `frontmatter.py:127–153`, `store.py:122–134`. |
| C4 | CONFIRMED | High | Installed wheel lacks runtime resources. [P] Three commands failed outside the checkout. [C] `pyproject.toml:34–35`. |
| R1 | CONFIRMED | Critical | `create_page` replaced four existing targets, including raw evidence and wiki pages. [P] `pass → applied`. [C] `store.py:117–120,139–167`. |
| R2 | CONFIRMED | High | Default policy blocks every different URL/model pair, including the README default. [P] Zero sends for denied calls. [C] `controls.py:43–58,147–186`. |
| R3 | CONFIRMED | Critical | [P] Recovery removed fresh vaults. Dry validation overwrote JSON outside the vault. [C] `apply.py:105–112,221–232,304–319`. |
| R4 | PARTIAL | High | Multiline summaries are damaged. [P] A flat 130-character `create_page` summary survived. [C] `frontmatter.py:74–81`, `codec.py:113–118`. |
| R5 | CONFIRMED | High | [P] Both deferred request stubs and failed, returned apply results disappear from the inbox. [C] `inbox.py:57–84`. |
| R6 | CONFIRMED | High | [P] Python part API overwrote a sibling Markdown canary before raising. [C] `propose.py:256–274`. |
| R7 | CONFIRMED | High | [P] Adjacent dates were masked in the sent prompt. Call budgets reset across proposals. [C] `controls.py:34,193–211,437–448`. |
| R8 | PARTIAL | High | [P] PageMeta omissions and poor title context reproduced. Requiring model-generated bookkeeping at runtime did not. [C] `propose.py:125–149,173–184`. |
| R9 | CONFIRMED | High | [P] A valid custom rejection rule was ignored. Configured entry paths were unused. [C] `apply.py:102`, `inbox.py:95`, `retrieve.py:69–70`. |
| R10 | CONFIRMED | Medium | [P] Active provenance failed four contracts, reused part names collided and combined paths lost provenance. [C] `active.py:68–82`, `envelope.py:438–449`, `cli.py:194–199`. |
| R11 | PARTIAL | Medium | [P] Five title maps lost disambiguation. Export kept all nodes and canonical lint still reported both paths. [C] `links.py:105–115`, `ckr/lint.py:30–50`. |
| R12 | CONFIRMED | High | [P] Validation passed operations that errored or were rejected on apply. Direct adapter writes followed a parent symlink. [C] `apply.py:102–114,128–175`, `store.py:103–167`. |
| R13 | CONFIRMED | Medium | [P] Bootstrap lint, relative page arguments and missing-file diagnostics all failed as described. [C] `scripts/bootstrap_vault.py:53`, `cli.py:210–216,318–325`, `resolver.py:155–162`. |
| R14 | PARTIAL | Medium | [P] All six areas have reproducible defects. Empty profile objects are a counterexample to the unconditional error. [C] `MCP/tools.py:76–122`, `eval/drift.py:21–45`, `profile.py:36–54`, `examples/hooks/kb-grep-guard.sh:7–22`. |

### Individual assertions and scope checks for A and B

| ID | Verdict | Severity | Assertion, source [C] and observed result [P] |
|---|---|---|---|
| C1.1 | CONFIRMED | Critical | `proposal.json:9` accepts separators. `apply.py:150–152` deletes a path derived from the ID. An otherwise valid proposal removed `vault/decoy`. A root-equivalent call was intercepted before deletion. |
| C1.2 | CONFIRMED | High | `audit.py:77–78`, `lineage.py:265,288`, `apply.py:306` and `inbox.py:87–90,104–116,129` interpolate IDs. Inbox rejection read and unlinked a synthetic sibling JSON file. The timestamp prefix changes audit path behavior. |
| C1.3 | PARTIAL | High | Entry points matter. `MCP/tools.py:125–134` accepts an in-vault file path. `propose.py:173–183,223–244` replaces the model ID and `proposals.py:34–39,55–57` checks separators on save. The mock ID became a safe 64-character ID. `proposals.py:98–101` loads file IDs unchanged. |
| C2.1 | CONFIRMED | High | `ingest.py:68–80` and installed MarkItDown 0.1.5 `converters/_markdownify.py:106–110`. One embedded PNG referenced twice became two literal `![](data:image/png;base64...)` strings, with no warning. |
| C2.2 | CONFIRMED | High | `ingest.py:81–87,100–120`. Metadata included filename and conversion time, with no original hash or source copy. The external DOCX stayed intact. |
| C2.3 | CONFIRMED | Medium | B’s placement control worked on this file. Supplying `keep_data_uris=True` to the converter at `ingest.py:78` returned the original payload twice in order despite just one `word/media/` entry. |
| C3.1 | CONFIRMED | High | `frontmatter.py:127–153` parses inline lists as strings. `store.py:127–134,181–201` replaced two aliases with just `RAG Ops` and serialized `[ai, rag]` as a string. Two unindented block aliases also disappeared. |
| C4.1 | CONFIRMED | High | `pyproject.toml:34–35`, `propose.py:599–604`, `proposals.py:18–29`, `apply.py:330–331`, `validators/declarative.py:229–233,252–255`, `eval/tasks.py:64–76`. The only non-code package resources were four JSON files under `_schemas/`. |
| C4.2 | CONFIRMED | High | `.github/workflows/ci.yml:14–18` exercises editable source. Installed `propose`, `validate` and `eval run` each exited 1. Help and lint both exited 0. |
| R1.1 | CONFIRMED | Critical | `validators/builtins.yaml:48–78`, `validators/declarative.py:160–173`, `canonical.py:19–45`. The identity check admitted four new titles targeting existing `raw/evidence.md`, `wiki/existing.md`, `AGENTS.md` and `wiki/INDEX.md`. |
| R1.2 | CONFIRMED | Critical | `store.py:117–120,139–167`, `apply.py:159–195`. All four contained replacement content, the audit listed four modifications, and the backup directory was gone. |
| R1.3 | REFUTED | — | B’s literal “unrestricted” description. `validators/declarative.py:33,176–187` and `apply.py:269–285` constrain operation targets. A hidden control area and a duplicate canonical key each triggered rejection. |
| R2.1 | CONFIRMED | High | `README.md:151–177`, `config.py:48–111`, `controls.py:43–58,170–186`. The selected 32B default, DeepSeek and Claude all deferred before transport. The fourth example, local 7B, passed. |
| R2.2 | REFUTED | — | Every custom **profile name** is blocked. `propose.py:476–480`, `controls.py:170–180`. A renamed 7B profile with custom timeout and a trailing slash sent once. The same model at `127.0.0.1` was denied. |
| R2.3 | REFUTED | — | The policy variable is undocumented. `README.md:301` names it and `docs/phase1c-batch-d-build-report.md:26–28` describes the document and default pair. A JSON override enabled the tested pair. |
| R2.4 | CONFIRMED | Medium | `llm.py:148–155`, `propose.py:446–449`. A nonempty differing served-model suffix raised `served_model_mismatch` after one charged mock send. An exact return succeeded. No claim about a specific provider’s live response. |
| R3.1 | CONFIRMED | Critical | `apply.py:205–233`. Empty, dot and omitted `staging_path` each removed a fresh vault with a pending audit. Marking the rollback then raised `FileNotFoundError`. |
| R3.2 | CONFIRMED | Critical | `apply.py:222–230`. A crafted `modified` path copied backup bytes over a sibling canary and `created` unlinked a different sibling. Both lived inside the temporary test directory. |
| R3.3 | CONFIRMED | High | `apply.py:102–112,293–320`. Without `--apply`, a rejection replaced existing JSON at the vault root and, with one further parent, outside it. A deferral did too. The destination parent must exist. |
| R3.4 | REFUTED | — | The current schema rejects a traversal ID by itself. `proposal.json:9,31–34` accepted the ID alone. Empty operations forced the schema rejection that reached the writer. |
| R4.1 | CONFIRMED | High | `frontmatter.py:74–81,117–125,162–168`, `store.py:181–201`. Wrapped 73- and 130-character summaries were misread on reparse. The 72-character control survived. |
| R4.2 | REFUTED | — | Every generated summary over 72 characters corrupts. `codec.py:65–67,100–125` emits a single line for a flat string. A 130-character page created through the actual proposal path survived `add_alias` unchanged. |
| R5.1 | CONFIRMED | High | `propose.py:512–535`, `inbox.py:41–73,104–139`, `proposal.json:6–34`. Review of a policy-deferred request hit `schema.proposal_invalid`. Acceptance removed it and wrote `blocked_by_hard_reject`. |
| R5.2 | CONFIRMED | High | `inbox.py:75–84`, `apply.py:128–146,172–175`. Returned `approval_required`, `lineage_missing`, `lineage_stale` and `rejected_post_lint` outcomes all removed the entry. Immediate retry by ID failed. |
| R5.3 | PARTIAL | Medium | Permanent loss or deletion on every failure. `inbox.py:75–84,129–139`. A raised exception left the inbox intact. Rejections and separate originals survived returned failures. Revalidating the source proposal allowed a later approved acceptance. |
| R6.1 | CONFIRMED | High | `propose.py:247–274`, `lineage.py:56–83,149–159,392–418`. A nonempty, non-digest value selected an unchecked Markdown destination. The sibling changed from `before` to `after` despite `ProposeInputError: unmanaged_part`. This was the Python part API. |
| R7.1 | CONFIRMED | High | `controls.py:31–35,43–50,155–168,437–448`, `propose.py:476–487`. Adjacent ISO dates became one phone marker. A timestamp became `[REDACTED_PHONE]:30`. The captured request had both markers. A spaced date range survived. |
| R7.2 | CONFIRMED | Medium | `controls.py:88–137,193–203`, `propose.py:289–307,416–449`. A one-call budget allowed two independent requests in one process. An invalid-JSON retry within one request was deferred after one send. |
| R8.1 | CONFIRMED | High | `prompts/propose.md:1–17`, `proposal.json:62–81`, `PageMeta:6–16,33–39`, `validators/builtins.yaml:56–62`. Title-only frontmatter passed proposal validation and failed `schema.page_meta_invalid`. |
| R8.2 | CONFIRMED | Medium | `propose.py:125–149`, `retrieve.py:197–229`. The complete raw title or stem goes to legacy query mode. `2026Q4知识库架构方案V3` missed `知识库`. Normalized title substrings, exact aliases and case-folded body substrings can match. |
| R8.3 | CONFIRMED | Medium | `retrieve.py:79–98,252–257,292–298`. A concept hit included all three raw-source paths, even unrelated ones. Context items had no summaries or other raw bodies. `--term` uses a different branch. |
| R8.4 | UNVERIFIABLE | — | “Frequently” invalid model metadata, “almost never” matching and the claimed downstream rejection rate have no representative corpus or live-model sample. `propose.py:140–149` permits the demonstrated cases. |
| R8.5 | PARTIAL | Low | `proposal.json:6–29` asks for bookkeeping. `propose.py:173–183,223–244` fills ID, source, producer and status before validation. A mock response containing only `created_at` and `operations` succeeded. |
| R8.6 | CONFIRMED | Medium | `proposal.json:6–10`, `proposals.py:26–31`. Missing `created_at` failed, while `not-a-date` was stored unchanged. The validator has no format checker. |
| R9.1 | CONFIRMED | High | `README.md:185,240`, `validators/declarative.py:72–76`, `apply.py:102`, `inbox.py:95`. Directly loading the custom rule rejected one op. Production validation applied it. Inbox review deferred on confidence and acceptance applied it. |
| R9.2 | CONFIRMED | Medium | `profile.py:11–23`, `retrieve.py:69–70,185–194`, `summary.py:60–67`. Role-free `start.md` and `home.md` were parsed as configured schema/index and both went unselected. The readers honor roles or conventional paths. |
| R10.1 | CONFIRMED | Medium | `active.py:68–82` and `schemas/cli/` files `lint.json:19–29`, `lookup.json:42–52`, `neighbors.json:46–56` and `retrieve-bundle.json:77–87`. One error per active-provenance output, zero after removing only `authority` in memory. |
| R10.2 | REFUTED | — | Every JSON result referencing an active page fails. `impacted-pages` on that active page validated. An absent-key lookup did too. `schemas/cli/impacted-pages.json:1–15` is a fifth schema without this provenance object. |
| R10.3 | CONFIRMED | Medium | `envelope.py:182–191,438–449` assigns the part ID as canonical English-language raw title. Two signed documents with `part-0` both activated. `ckr/lint.py:44–50` reported a duplicate and `lookup.py:58–68` returned two collisions, no canonical result. |
| R10.4 | CONFIRMED | Medium | `ckr/lint.py:35–50`, `cli.py:194–199`, `store.py:48–49`. Both combined duplicate and alias paths reported `unledgered`. An individual finding on the same revision reported `consistent_unverified`. |
| R11.1 | CONFIRMED | Medium | `links.py:19–41,105–115`. Distinct paths with title `Overview` produced `{}` for alias collisions and a single `overview → Overview` index entry. |
| R11.2 | CONFIRMED | Medium | `neighbors.py:47,116–124` and `impact.py:18,40–55`. An explicit link to `wiki/a/overview` resolved to `wiki/b/overview.md` for both neighbors and impact. |
| R11.3 | CONFIRMED | Medium | `retrieve.py:65,240–249` and `export.py:73–111`. Related entities and exported edges also selected B for that link to A. |
| R11.4 | PARTIAL | Medium | `ckr/lint.py:30–50`. A third page with alias `Overview` made the alias error list B and the third path only. Canonical duplication still listed A and B. All three original graph nodes survived and lookup was ambiguous. |
| R12.1 | CONFIRMED | Medium | `apply.py:102–114,148–159,201–202`, `store.py:122–126`. Missing alias target passed validation and raised `ValidateRuntimeError` on apply, leaving staging behind. |
| R12.2 | CONFIRMED | Medium | `proposal.json:52–61`, `ckr/operations.py:123–155,205–209`, `ckr/models.py:65–70`. Span 2→1 passed, then raised `ValueError` before staging. |
| R12.3 | CONFIRMED | High | `ckr/models.py:57–70`, `lineage.py:279–326`. A missing ordinary span file and lines 80–90 of a one-line file both applied. Managed hash checks do not validate line bounds. |
| R12.4 | CONFIRMED | High | `apply.py:128–146,269–285`. A parent symlink to a sibling passed validation and returned `rejected_write_boundary` on apply. |
| R12.5 | CONFIRMED | High | `apply.py:128–141`, `lineage.py:287–326`. High-confidence managed proposals passed before missing lineage or approval blocked apply. |
| R12.6 | CONFIRMED | Medium | `apply.py:172–175,243–247`. A new broken link and two new canonical duplicates passed, then returned `rejected_post_lint`. |
| R12.7 | CONFIRMED | High | `adapters/obsidian/paths.py:13–18`, `store.py:103–114,153–167`. Direct preparation read the sibling canary through the parent symlink and direct commit appended to it. |
| R12.8 | PARTIAL | Low | “Only the YAML rule chain” omits path, ID and prior-audit checks at `apply.py:79–102`. A pending entry stopped validation. Rejection and deferral persisted even without apply at `apply.py:105–112`. |
| R13.1 | CONFIRMED | Medium | `scripts/bootstrap_vault.py:29–35,45–54`, `PageMeta:13`. Fresh lint exited 1 with `SCHEMA_INVALID_FIELD` on `AGENTS.md` for `layer: system`. |
| R13.2 | CONFIRMED | Low | `scripts/bootstrap_vault.py:29–35,73–77`. Bootstrap named `wiki/INDEX.md` but did not create it. The missing index contributed no error to that lint result. |
| R13.3 | PARTIAL | Medium | `cli.py:210–216,318–325,573–580,600–612`. From outside, both relative page arguments failed with exit 2. Absolute in-vault paths worked. Neighbors and impacted pages accepted the relative paths. |
| R13.4 | PARTIAL | Low | `cli.py:317–325` omits an explicit check. `planner.py:17–24`, `vault.py:12–15` and `resolver.py:148–162` still refused a real external canary with `outside_root`. |
| R13.5 | CONFIRMED | Low | `resolver.py:155–162`, `store.py:56–60,87–98`. Both planner and store reported `outside_root` for missing leaves because strict-resolution `OSError` is caught broadly. |
| R14.1 | CONFIRMED | Medium | `MCP/tools.py:76–92`, `ingest.py:100–101`. Two different H1s became `raw/source.md` and `raw/source-2.md`, both titled `source`. |
| R14.2 | CONFIRMED | Low | `MCP/tools.py:105–108`, `neighbors.py:39–47,63–67`. Plain relative path worked. A leading `./` or an absolute in-vault path failed. |
| R14.3 | PARTIAL | Medium | `MCP/server.py:48–50`, `MCP/tools.py:115–122`. The SDK advertised object or null. A nonempty profile raised the M2 error. `{}` and `None` reached the proposer with no selection. |
| R14.4a | CONFIRMED | Medium | `eval/drift.py:21–46`. With a different source digest, `pending` and `rolled_back` entries contributed stale pages just like `applied`. |
| R14.4b | CONFIRMED | Low | `eval/tasks.py:49–52`, `eval/runner.py:30–36`. The relative corpus existed beside the suite but failed resolution from another working directory. `eval/tasks.yaml:1–2` currently expects the repo root. |
| R14.5a | CONFIRMED | Medium | `profile.py:36–40`, `vault.py:56–58`. Quoted block-list `"docs/**"` retained quotes and allowed `docs/one.md` through. An unquoted block-list control excluded it. |
| R14.5b | CONFIRMED | Medium | `profile.py:47–54,75–78`. An inline exclusion list became `[]` and allowed the same document through. |
| R14.6a | CONFIRMED | Low | `examples/hooks/kb-grep-guard.sh:7–22`. A marker timestamped at Unix second 1 still silenced the warning. |
| R14.6b | CONFIRMED | Low | `examples/hooks/kb-grep-guard.sh:11–22`. Relative `wiki/…` and `raw/…` warned. Absolute, dot, bare `wiki` and empty targets were silent. Every probe exited 0. |
| R14.6c | CONFIRMED | Low | `cli.py:405–408`, `retrieve.py:179–182`, `MCP/tools.py:36–74`. CLI retrieval created the marker. MCP retrieval did not. |

### Disputed assertions

| ID | Verdict | Severity | Assertion and deciding evidence |
|---|---|---|---|
| a.1 | PARTIAL | High | B says an Obsidian embed breaks Dify. [C] Dify `index_processor_base.py:281–286`. [P] The isolated syntax produced no candidate. No evidence shows a parser crash or a failed text import. |
| a.2 | REFUTED | High | A standard relative image path suffices. [C] Dify `index_processor_base.py:185–240`. [P] Relative paths were recognized but failed URL eligibility. See section 3a below. |
| b.1 | CONFIRMED | Medium | [P] SQLite 3.50.4 FTS5 trigram `MATCH` returned no two-character hits even on an exact two-character row. [C] `A:153`, `B:165` and SQLite section 4.3.4 below. |
| b.2 | PARTIAL | Medium | B’s full-scan fallback applies to short `LIKE` and `GLOB` substrings. [P] The SQL trace showed no such fallback for `MATCH`. |
| c.1 | REFUTED | — | [P] `B:167` says 21 modules. Collection found 22 Phase 1c and two Phase 2a modules, with 81 of 336 core tests. |
| c.2 | REFUTED | — | The phase group accounts for roughly 40% of cases. [P] It accounts for 24.1% of core cases. [C] `pyproject.toml:30–32`. |
| c.3 | UNVERIFIABLE | — | Exactly how many tests an unimplemented Option A breaks. [C] `A:157–162`. [P] Two explicit simulations failed 9 and 54 cases. Neither measures a finished migration. |
| c.4 | CONFIRMED | High | Pinned parser compatibility material exists. [C] `tests/test_phase1c_contracts.py:1–19`, `tests/fixtures/phase2a/verification/README.md:7–10`. [P] The digest tests passed. |
| c.5 | UNVERIFIABLE | — | The named live parser or Alata deployment would be severed. [C] `docs/phase1c-batch-d-build-report.md:3–5,58–66` records locally copied contracts. No live consumer test establishes that conclusion. |
| d.1 | CONFIRMED | Medium | [P] PyYAML 6.0.3 loaded an unquoted date as `datetime.date`. [C] `PageMeta:23` requires a string. |
| d.2 | CONFIRMED | Medium | [P] Unquoted `no` and `off` both became `False`. Quoting preserves strings. [C] `PageMeta:11,15` still excludes status `off`. |
| e.1 | REFUTED | — | A’s broad MCP wrapper reading. [C] `MCP/server.py:53–60`, `MCP/tools.py:125–134`. [P] A registered tool call forwarded the approval object to the validator. |
| e.2 | CONFIRMED | Low | B’s distinction. [C] `MCP/cli.py:37–41,81–82` lacks the flag while core `cli.py:139–144,458–465` has it. [P] The auxiliary CLI rejected the flag with exit 2. The main CLI loaded the test file and forwarded its object. |
| f.1 | REFUTED | — | A’s present-tense badge/install claim. [P] The working tree no longer contains the 200-test claim at `README.md:11,37`. |
| f.2 | CONFIRMED | Low | B’s reading. [P] `README.md:267` retains the historical count. The same file at HEAD had the old badge and install comment at lines 11 and 34. |

## 2. Evidence that changes severity, scope or the proposed fix

### 2.1 Destructive writes and recovery

**C1 and R3.** [C] `apply.py:79–91` confines the input filename and requires a nonempty ID. `_write_boundary_error` at lines 269–285 checks operation targets. Neither check protects the path computed from the ID. [P] With the staging parent present, `../../decoy` selected the synthetic vault’s decoy directory. The call returned `applied` after deleting that directory. The root-equivalent case was intercepted at `shutil.rmtree`, so the probe establishes the selected root and makes no claim that this particular apply would finish. A malicious-looking model ID alone was replaced before save. A file supplied to validate, including via MCP, crosses a different boundary.

[P] Recovery was independently destructive with a **normal ID**. The pending audit’s stage field supplied the cleanup target. Empty, omitted and dot each selected the root and removed it in separate disposable fixtures. [C] Recovery requires an existing `pending` record. Applied, rolled-back and absent records return earlier at `apply.py:209–219`. A separate fixture verified that the backup source and restore destination both need containment. [I] Derive the owned transaction directory from a checked ID, verify ownership and all ledger paths before mutation, and preserve ambiguous states for inspection. Checking for any child of the staging root still permits the collision in section 4.

[P] For decision writes, `../../decision` reaches the **vault root** from `.octopus-kb/rejections`. A third parent reaches a sibling. [C] Evaluation has already run when the writer is called. Its result gates apply, yet the ID still names the rejection or defer file. A schema-only ID fix leaves an unsafe rejection sink. The writer emits a structured JSON document with a fixed extension, subject to directory existence and filesystem permissions.

**R1.** [P] The four replacements used one ordinary ID, legal source spans and confidence 0.95. No traversal or inbox override was involved. [C] The rule asks whether the proposed canonical name or title exists anywhere. Raw pages ordinarily do not contribute keys, and a fresh key says nothing about the occupancy of the requested destination. The adapter classifies an already occupied destination as modified and `os.replace` commits it. `README.md:237` calls raw evidence immutable. [I] Enforce operation-specific destinations, reject repeated create targets in one proposal and use a commit operation that cannot replace an existing destination. An early existence check alone leaves a race.

**R6.** [C] `trusted_part_binding` returns `None` for both an unbound part and an unmanaged location. The caller treats this as permission to write the supplied body. The later `managed_source` check cannot undo that write. [P] A synthetic sibling Markdown file had already changed when the exception reached the caller. [I] Check digest syntax, trusted binding when required, and directory containment before either directory creation or file I/O. No direct exposure of `propose_from_part` through the ordinary MCP raw-propose wrapper was established.

### 2.2 R2 traced from TOML to the policy decision

1. [C] `cli.py:133–137,436–448` forwards `--profile` as `profile_name`. `propose.py:125–134` loads configuration. `config.py:63–111` checks `.octopus-kb/config.toml`, root `config.toml` and then `OCTOPUS_KB_CONFIG`. Without a config, `config.py:10–11,66–75` selects local 7B.
2. [C] `config.py:48–60` chooses the requested name or TOML default and resolves credentials from the named environment variable. `config.py:25–32` supplies client kwargs. The prompt and legacy retrieval bundle are built locally at `propose.py:136–149`. `propose.py:151–162` constructs the client and separately passes `profile.base_url` and `profile.model`.
3. [C] `_request_proposal_json` loads the budget and policy at `propose.py:289–307`. `controls.py:183–203` reads the independent `OCTOPUS_KB_MODEL_POLICY` document. Missing or blank selects `_DEFAULT_POLICY`. Its only entry, at `controls.py:43–58`, pairs `http://localhost:11434/v1` with `qwen2.5:7b-instruct` and uses `text_f4 = enforce`. `_controlled_send → _bind_request → Policy.apply` at `propose.py:363–375,466–482` supplies endpoint, model and texts, omitting `endpoint_name`.
4. [C] `controls.py:147–180` strips trailing URL slashes and compares the remaining URL and model exactly. A miss yields `policy_denied / endpoint_not_allowlisted`. A matched entry without `accounting.byte_bounded = true` gives `accounting_unavailable`. [P] Both occurred before any new send. `_defer` at `propose.py:512–535` writes an inbox record and raises `ProposeDeferred`. The CLI catches its base class at `cli.py:446–448` and exits 1. The first denial precedes cache lookup, reservation and HTTP.
5. [P] With an explicit matching policy, a simulated `gpt-4o-mini-2024-07-18` response for `gpt-4o-mini` failed **after** one send and one charge. [C] `llm.py:148–155` defaults an absent or empty model to the requested model. `propose.py:446–449` compares the nonempty response strictly. This is intentional behavior under `tests/test_phase1c_r4_served_model.py:14–30`.

| Profile under the shipped default policy | CLI exit | Transport calls [P] |
|---|---:|---:|
| README default and explicit `local-large`, `qwen2.5:32b-instruct` | 1 each | 0 each |
| `cloud-cheap` (`deepseek-chat`) and `cloud-strong` (`claude-haiku-4-5`) | 1 each | 0 each |
| Additional OpenAI and DashScope pairs | 1 each | 0 each |
| `local-small`, `qwen2.5:7b-instruct` | 0 | 1 |
| Renamed local 7B with trailing slash and timeout 9 | 0 | 1 |
| Same 7B at `127.0.0.1` | 1 | 0 |

[I] High severity reflects a broken documented configuration path with a working local alternative. The default explicitly limits where vault data can be sent. Give the example a working default and explain the separate allowlist, accounting and served-model requirements. Automatically trusting repository-controlled TOML would weaken that boundary.

### 2.3 Inbox outcomes and the limits of a dry pass

[P] A `policy_denied` record listed normally. After stripping known annotations, its empty operations, missing producer and incompatible source still failed the proposal schema. The rejection retained a nested copy without the original reason. This working-tree inbox change at `inbox.py:109–116` solves annotated proposals only. [C] All three deferral reasons use the same constructor at `propose.py:419–430,512–535`.

[P] A real signed test revision supplied a valid lineage file. Withheld approval caused a returned rejection and an empty inbox. Passing approval on the immediate retry produced `ValidateInputError`. Revalidating the original restored the inbox entry, and accepting with the test approval then applied. [C] `tests/test_phase2a_lineage.py:205–219` manually rewrites the entry between attempts, masking that lifecycle problem. A returned post-lint rejection also removed the entry. A raised missing-file exception did not. [I] Retaining the item on failure must be paired with a pending-audit guard before another attempt.

[P] A dry `pass` means the proposal cleared the preliminary rules. It never establishes that typed operations can be built, the source span exists, lineage permits the write, or the overlaid vault passes lint. The direct adapter symlink test used a synthetic sibling and bypassed the service guard deliberately. The normal apply path rejected that same escaping parent.

### 2.4 C2–C4, R4, R7 and R8

- **DOCX.** [P] MarkItDown 0.1.5 in the project environment and 0.1.10 with its DOCX extra both produced the same two placeholders through the real CLI. Both retained the payloads under the explicit data-URI control. The figure placement test used the sequence Before → image → Middle → image → After. [I] One media item can be reused several times. Count and flag unresolved references, and preserve position before converting image payloads into local assets. The experiment cannot establish converter coverage of all Word drawing types.
- **Frontmatter.** [C] `render_frontmatter` writes every nonempty summary as a literal block, wrapping at 72. The parser joins its lines with newline characters. `_render_yaml_floor` quotes the entire value without escaping those newlines. [P] A 130-character two-line value reparsed as an opening quote and the first 72 characters. Its distinctive suffix was still on disk after the first edit. A second alias edit erased even those remaining bytes. The alternate `create_page` renderer supplies the counterexample to the universal claim.
- **Wheel.** [P] An installed wheel could run help and lint. Prompt lookup failed in `propose`, rule lookup failed in `validate`, and the eval schema failed in `eval run`. [C] Archive inspection also showed the proposal and rule schemas absent. These later missing files were masked by earlier failures. Editable CI has no installed-artifact smoke test.
- **Redaction.** [C] The generic phone expression accepts single whitespace characters, including newlines, or hyphens between digits. It runs before the card expression at `controls.py:437–448`. [P] The raw hash remained correct while the model saw damaged dates. [I] A card checksum would not repair this path. Keep secret protection and fix date recognition. Distinguish the per-proposal budget from any desired batch limit.
- **Prompt.** [P] Querying `知识库` or its alias `KB` found the test concept and all raw-source paths. The long title missed the concept entirely. [C] A normalized full query can occur within a concept title, but a shorter concept name inside a longer query does not trigger the reverse comparison. [I] Separate the model response schema from the stored proposal and give the model PageMeta requirements. No population error rate can be inferred from the mock transport.

## 3. Disputes adjudicated

### a. Dify and relative image links

**[I] Neither proposed local syntax alone delivers an image to Dify.** A proposes Obsidian embeds (`A:136–140`). B promises relative Markdown links work downstream (`B:162`). [C] Dify’s [local-upload documentation](https://docs.dify.ai/en/cloud/use-dify/knowledge/create-knowledge/import-text-data/readme) distinguishes embedded Word/Excel images from Markdown images fetched at accessible URLs. Here Dify receives curated Markdown after the DOCX conversion stage.

[C] At Dify commit `7af655c` the [Markdown extractor](https://github.com/langgenius/dify/blob/7af655cbf1b7e9fe39092a82cb74f5a50c2b305c/api/core/rag/extractor/markdown_extractor.py#L23-L31) leaves image removal off by default. The [paragraph indexing path](https://github.com/langgenius/dify/blob/7af655cbf1b7e9fe39092a82cb74f5a50c2b305c/api/core/rag/index_processor/processor/paragraph_index_processor.py#L110-L129) inspects metadata-bearing chunks. Its [image pattern](https://github.com/langgenius/dify/blob/7af655cbf1b7e9fe39092a82cb74f5a50c2b305c/api/core/rag/index_processor/index_processor_base.py#L281-L286) recognizes standard Markdown. The [attachment resolver](https://github.com/langgenius/dify/blob/7af655cbf1b7e9fe39092a82cb74f5a50c2b305c/api/core/rag/index_processor/index_processor_base.py#L185-L249) handles Dify file-preview and tool references specially. Its ordinary download branch requires a current user, HTTP(S) and a network location.

[P] Replaying only the pattern and ordinary URL predicate gave the following results. Eligibility does not establish successful download, indexing or retrieval.

| Isolated text | Image candidates | Eligible ordinary URLs |
|---|---:|---:|
| `![[assets/a.png]]` | 0 | 0 |
| `![a](assets/a.png)` | 1 | 0 |
| `![a](../raw/assets/a.png)` | 1 | 0 |
| `![a](https://example.org/a.png)` | 1 | 1 |

[I] Keep stable references, captions and originals locally. Resolve paths from the final wiki page, then map permitted assets to an approved upload or accessible URL at the import boundary. Do not publish private images implicitly. Verify one representative attachment on the actual deployment before promising end-to-end support. Custom Dify pipelines and the user’s deployment remain unverified.

### b. Two-character Chinese search

[P] On Python’s SQLite 3.50.4, even a row containing exactly `检索` gave zero `MATCH` hits for that term. `检索增` matched row 1. `LIKE '%检索%'` and `GLOB '*检索*'` returned rows 1 and 3. The trace showed a rowid range scan for the two short patterns and a point lookup for the three-character LIKE. [C] The [SQLite FTS5 trigram documentation](https://www.sqlite.org/fts5.html#the_trigram_tokenizer) distinguishes short full-text queries from substring patterns lacking three consecutive non-wildcard characters. [I] B identifies a real limitation. A’s optional cache would need another path for two-character terms. This experiment establishes no universal performance advantage for either approach.

### c. Governance, test counts and parser compatibility

[P] Counted distinct collected pytest node IDs and source modules, then traced calls in the unchanged copied suite. The overlap is measured with set unions.

| Population or controlled run | Modules | Cases | Share of 336 core cases |
|---|---:|---:|---:|
| Core baseline | 68 | 336 | 100% |
| `test_phase1c_*` | 22 | 55 | 16.4% |
| `test_phase2a_*` | 2 | 26 | 7.7% |
| Either filename prefix | 24 | 81 | 24.1% |
| Public lineage calls | 14 | 50 | 14.9% |
| Attestation verifier or activation match | 2 | 6 | 1.8% |
| Union of those two call sets | 15 | 54 | 16.1% |
| Non-null managed-source result or either attestation call | 7 | 27 | 8.0% |
| Narrow simulation failures | 2 | 9 | 2.7% |
| Broad simulation failures | 15 | 54 | 16.1% |

[P] The phase files represent 35.3% of modules. Counting a further three MCP cases in one module makes the phase share 81/339, or 23.9% of cases. The two simulations changed callables only in their test processes after collection. Both made `verify_attestation` and `attestation_matches_activation` unavailable. The narrow run also disabled `record_apply` and skipped inode scanning when `OCTOPUS_KB_VAULTS` was absent. It failed five lineage and four attestation tests. The broad run made all public functions defined by `lineage.py` unavailable. Its failing node IDs exactly matched the 54 traced callers. Ordinary paths call these functions too.

[I] Neither simulation deletes imports, redesigns entry points or implements every part of `A:157–162`. A proposes selective opt-in and cuts, whereas `B:167` projects the loss of whole subsystems. The measured effects depend on the edit. A projected 40% breakage is unsupported. A literal module deletion can also abort collection, which is different from counting assertion failures.

[C] `tests/test_phase1c_contracts.py:1–19` checks seven pinned files in `tests/fixtures/phase1c/DIGESTS.json:2–8`. They cover approvals, model controls, envelope and manifest schemas. `tests/test_phase1c_controls.py:31–60` and `tests/test_phase1c_approvals.py:31–59` exercise shared vectors. `tests/fixtures/phase2a/verification/README.md:7–10` documents the reverse direction for verification vectors authored here and copied by the parser. `tests/test_phase2a_attestation.py:90–105` checks those digests. `docs/phase1c-batch-d-build-report.md:3–5,58–66` distinguishes copied fixtures from local S0 response snapshots and states that the parser is not imported. [I] This is real compatibility evidence. It does not prove every phase file is a shared contract test, identify a production dependency, or justify bypassing managed-source checks. Preserve the pinned contracts through the hotfix and quantify any later scope change against an actual patch.

### d. PyYAML coercion

[P] With PyYAML 6.0.3, `published: 2026-04-18` became a date, and `lang: no` and `status: off` became boolean false. Injecting these into otherwise valid metadata produced three field errors. Quoting all three left only the status error. [C] `_schemas/page-meta.json:11,15,23` permits the string `no` as a language and requires a string date, but `off` is outside the status enum. [I] A safe loader needs explicit scalar-type expectations and round-trip tests before replacing the current parser.

### e. MCP approval

[P] MCP SDK 1.30.0 advertised `approval` as object or null. A call through the registered `kb_validate` tool reached the validator spy with `apply=True` and the exact test approval. This verifies transport and forwarding. Signed approval behavior was exercised independently in R5. [C] `MCP/server.py:53–60` and `MCP/tools.py:125–134` both carry approval. The auxiliary module `MCP/cli.py:37–41,81–82` alone rejected `--approval`. [P] The package CLI at `cli.py:139–144,458–465` accepted the flag, loaded the JSON and forwarded its object. B’s interface distinction is correct.

### f. README count

[P] `git show HEAD:README.md` still has 200 at lines 11 and 34. The reviewed working copy at lines 11 and 37 shows version and Python information and a generic test instruction. The 200 in the release-history row at line 267 is historical. B is correct on the target tree.

## 4. Material issues missed by both reviews

These five are new, probe-confirmed observations. They are excluded from the review-claim counts.

| ID | Severity [I] | Evidence |
|---|---|---|
| M1 | Critical | **An inbox retry can destroy the rollback copy.** [C] `inbox.py:57–84` bypasses `apply.py:91–100`. Staging is cleared at `apply.py:150–152` before `audit.py:57–58` checks for an existing entry. [P] Injecting failure at `audit.mark_applied` after the real write left a pending audit. Direct recovery restored the log. Retrying acceptance first replaced the original backup, failed with “audit entry already exists”, then recovery reported `rolled_back` with the edit still present. |
| M2 | High | **A legal ID can delete staged envelope evidence.** [C] `apply.py:150–155` and `envelope.py:234–236` share a namespace required by `lineage.py:350–359,523–546`. [P] An ordinary log proposal with ID equal to a signed document’s 64-hex logical ID passed and applied. The active page remained, its staged part disappeared and `resolve_source` changed from a binding to `None`. A separator ban alone misses this case. |
| M3 | High | **Ordinary raw evidence can change after proposal creation.** [C] `lineage.py:287–314` returns early for unledgered inputs. `apply.py:182–188` records the supplied source. [P] After replacing the ordinary source bytes, validation and apply succeeded and the audit retained the old SHA-256. Managed inputs have additional checks. |
| M4 | Medium | **Redaction can make a legitimate edit collide with a previous proposal.** [C] `propose.py:173–183,213,375–385,483–497`, `controls.py:226–249` and `proposals.py:88–95`. [P] Two different 13-digit order values at the same path masked to the same text. The second proposal hit `ProposalCollisionError` with zero additional sends. Changing to an unmasked value produced a new send and saved normally. |
| M5 | High | **The advertised ingest extra alone did not install DOCX support.** [C] `pyproject.toml:23–25`, `ingest.py:68–79` and installed MarkItDown 0.1.10 `converters/_docx_converter.py:13–21,76–85`. [P] A fresh wheel plus `[ingest]` lacked `mammoth`. DOCX conversion exited 1 with `MissingDependencyException`. Adding `markitdown[docx]==0.1.10` made the same input exit 0, exposing C2 independently. |

## 5. Recommended v0.6.1 fix order

[I] Ordered by irreversible damage first, then evidence integrity and operational reach. Each acceptance check follows a reproduced failure.

| Rank | Confirmed basis | Fix and acceptance check |
|---:|---|---|
| 1 | C1, R3, M2 | Constrain IDs at every file boundary, separate transaction and envelope staging, and validate every ledger source, destination and owned cleanup directory before any mutation. Malformed IDs and ledgers must leave all canaries and active bindings intact. |
| 2 | R1, R12.4, R12.7 | Enforce operation-specific write areas and symlink containment in the service and adapter. Make create refuse existing or duplicate destinations through commit. All four original files must remain byte-identical on rejection. |
| 3 | M1, R5 | Check existing audit state before any staging cleanup on every entry path. Separate deferred requests from proposals and retain retryable failures. Re-run the interrupted-write control and confirm actual byte restoration. |
| 4 | R6 | Validate part digest and resolved parent before writes. The rejected part must leave the sibling, directories and transport untouched. |
| 5 | R9.1, R12.1–6, M3 | Use the same rule set and preflight for validation and apply. Check ordinary source hash, span bounds, targets, lineage and overlay lint. Report missing approval explicitly. Recheck mutable inputs at commit. |
| 6 | C3, R4.1 | Stop lossy metadata rewrites. Preserve existing aliases, tags and full summaries across two alias edits, or refuse edits that cannot be round-tripped safely. Include the coercion controls in section 3d. |
| 7 | C4, M5 | Package runtime resources with package-relative access, supply DOCX dependencies and smoke-test a clean installed wheel outside the checkout. Cover propose with a stubbed transport, validate, eval and ingest. |
| 8 | C2 | Preserve source identity, image bytes and placements or clearly report unresolved assets. Verify the one-image/two-placement document before claiming DOCX fidelity. |
| 9 | R2.1, R2.4 | Align default configuration, policy examples and denial messages. Test approved exact pairs and explicit served-model handling. Maintain the independent permission decision. |
| 10 | R7, M4 | Protect ISO dates without disabling secret filtering, distinguish raw revisions in proposal identity, and document budget scope. Test two masked edits, two calls and one retry. |

## 6. Probe commands and outputs

### Recorded results

[P] Python 3.13.3 through `.venv/bin/python` on macOS. Tracked working-tree diff SHA-256 from `git diff --binary HEAD` was `1635b8d8c5a41f76f83702f0ff2ce2badc30ac4e86248190821cafc7661d4ee8`. The source snapshot copied tracked files from disk, including the uncommitted inbox and test changes. Review documents were read separately. The two installation checks ran in fresh environments without checkout imports. The MCP SDK probe used the copied sources. All publication signatures used the repository’s test-only fixtures.

The following excerpts group the observed outputs by finding, with paths and long messages shortened. In the R3 loop, `None` denotes an omitted field. Section 1 records the remaining per-case results.

```text
tests                       336 passed, 0 skipped
mcp/tests                     3 passed, 0 skipped
narrow simulation             9 failed, 327 passed
broad simulation             54 failed, 282 passed
C1 decoy applied decoy exists False
C1 root intercepted True
C1 supplied model id ../../decoy stamped 64 True True
C2 DOCX media ['word/media/image1.png']    control payloads 2
C3 zero indent ['First', 'Second'] ['pass', 'applied'] ['RAG Ops']
C4 --help 0    lint 0    propose 1    validate 1    eval 1
R1 ['pass', 'applied'] replaced ['raw/evidence.md', 'wiki/existing.md', 'AGENTS.md', 'wiki/INDEX.md']
R2 default local-large     policy_denied endpoint_not_allowlisted    sends 0
R2 served served_model_mismatch 1 1
R3 stage '' FileNotFoundError vault exists False
R3 stage '.' FileNotFoundError vault exists False
R3 stage None FileNotFoundError vault exists False
R3 paths rolled_back created still exists False modified backup
R3 dry 1 rejected rejected schema.proposal_invalid id alone errors []
R3 deferred deferred deferred
R4 rewrite 0 ['pass', 'applied'] suffix on disk True suffix parsed False
R4 rewrite 1 ['pass', 'applied'] suffix on disk False suffix parsed False
R5a accept blocked_by_hard_reject inbox False
R5b approval rejected approval_required inbox present False original True rejection True retry ValidateInputError
R5b regenerated and reaccepted applied
R6 ProposeInputError: unmanaged_part sibling md after
R7 transmitted 2 raw hash matches True
R7 budget ids differ True per-call usage [1, 1] sends 2
R7 retry ProposeDeferred: budget_exhausted sends 1
R8 missing created_at ProposeRuntimeError: proposal schema invalid
R9 direct reject actual validate ['pass', 'applied']
R10 schema errors (lint, lookup, neighbors, retrieve-bundle, impacted-pages) 1 1 1 1 0
R10 lookup ambiguous True 2 canonical None
R11 alias {} Overview lookup ambiguous True
R12 range ['pass', 'applied'] staging False
R12 adapter read before True wrote sibling True
R13 missing VaultRootError: outside_root VaultRootError: outside_root
R14d ['wiki/applied.md', 'wiki/pending.md', 'wiki/rolled_back.md']
R14f marker after MCP False
b 检索 [('ft match ?', []), ('t like ?', [1, 3]), ('t glob ?', [1, 3])]
b 检索增 [('ft match ?', [1]), ('t like ?', [1]), ('t glob ?', [1])]
d [('published', 'date', '2026-04-18'), ('lang', 'bool', 'False'), ('status', 'bool', 'False')]
e downstream kwargs {'apply': True, 'approval': {'test': 'yes'}}
e CLI 2 octopus-kb-mcp: error: unrecognized arguments: --approval dummy
e main CLI 0 forwarded {'apply': True, 'approval': {'example': 'forwarded'}}
M1 control recover rolled_back log restored True
M1 retry   recover rolled_back log restored False
M2 extra collision ['pass', 'applied'] staged False active True resolves False
M3 extra changed raw ['pass', 'applied'] old digest in audit True
M4 masked ('order [REDACTED_CARD]', 1) ProposalCollisionError 0
M5 before rc 1   MissingDependencyException    after rc 0    Embedded payloads 2
```

### Reproduction

The following optional replay keeps all writable state under fresh directories in `/tmp`. Use Bash from the repository root at the reviewed revision, with the report at its delivered path. The source probes use this workspace’s Python environment, including `python-docx` and the DOCX-capable MarkItDown installation. The installation block uses `uv` and package-index access or an already populated temporary cache. The final rerun reused downloaded wheels. Review the embedded fixtures before running. The commands extract the 13 labeled Python blocks below into scratch space. The synthetic recovery cases intentionally destroy their own disposable directories. **Never redirect a case at an existing vault.** No script writes to the checkout.

<details>
<summary>Commands for the source copy, baseline tests and probes</summary>

```bash
set -eu
REPO=$(pwd -P)
PY="$REPO/.venv/bin/python"
REPORT="$REPO/docs/reviews/2026-12-14-deep-review-codex-verification.md"
V=$(mktemp -d /tmp/octopus-kb-check.XXXXXXXX)
V=$(cd "$V" && pwd -P)
TREE="$V/tree"
export REPO PY REPORT V TREE PYTHONDONTWRITEBYTECODE=1 GIT_OPTIONAL_LOCKS=0
export TMPDIR="$V/tmp" XDG_CACHE_HOME="$V/cache" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
mkdir "$TREE" "$TMPDIR" "$XDG_CACHE_HOME"
unset OCTOPUS_KB_MODEL_POLICY OCTOPUS_KB_VAULTS OCTOPUS_KB_CONFIG PYTHONPATH
git rev-parse --short HEAD
git diff --binary HEAD | shasum -a 256
git show HEAD:README.md | grep -n '200'
grep -n '200' README.md
cd "$V"
"$PY" -B -c '
import os, re, shutil, subprocess
from pathlib import Path
root, out, tree, report = (Path(os.environ[k]) for k in ("REPO","V","TREE","REPORT"))
for name in subprocess.check_output(["git","-C",str(root),"ls-files","-z"]).split(b"\0"):
    if not name: continue
    rel = os.fsdecode(name)
    dest = tree / rel
    dest.parent.mkdir(exist_ok=True, parents=True)
    shutil.copy2(root / rel, dest)
blocks = re.findall(r"^\x60{3}python\n# replay file (\w+\.py)\n(.*?)^\x60{3}$", report.read_text(), re.M|re.S)
assert len(blocks) == 13
for name, code in blocks:
    (out / name).write_text(code)
'
export PYTHONPATH="$TREE/src:$TREE/mcp:$TREE"
cd "$TREE"
"$PY" -B -m pytest -p no:cacheprovider -q tests
"$PY" -B -m pytest -p no:cacheprovider -q mcp/tests
for mode in trace narrow broad; do
  "$PY" -B "$V/footprint.py" "$mode" > "$V/$mode.log"
  tail -3 "$V/$mode.log"
done
for group in paths retry model controls2 content trigram validation managed graph; do
  D=$(mktemp -d "$V/case.XXXXXXXX")
  (cd "$D" && TMPDIR="$D" "$PY" -B "$V/$group.py") > "$V/$group.out"
  cat "$V/$group.out"
  if [ "$group" = content ]; then cp "$D/sample.docx" "$V/sample.docx"; fi
done
printf 'Scratch directory %s\n' "$V"
```

</details>

<details>
<summary>Commands for isolated wheel, MCP SDK and DOCX installs in the same shell</summary>

```bash
export UV_CACHE_DIR="$V/uv-cache" UV_PYTHON_DOWNLOADS=never PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
PKG=$(mktemp -d "$V/wheel.XXXXXXXX")
(
  cd "$PKG"
  unset PYTHONPATH
  mkdir src-copy
  cp -R "$TREE/src" "$TREE/pyproject.toml" "$TREE/README.md" "$TREE/LICENSE" src-copy/
  "$PY" -B -m pip wheel --no-cache-dir --no-deps --no-index --no-build-isolation -w dist ./src-copy
  "$PY" -B -m venv --without-pip isolated
  uv pip install --python "$PKG/isolated/bin/python" dist/*.whl
  "$PKG/isolated/bin/python" -I -B "$V/wheel.py"
  uv pip install --python "$PKG/isolated/bin/python" 'mcp==1.30.0'
)
D=$(mktemp -d "$V/sdk.XXXXXXXX")
(cd "$D" && TMPDIR="$D" "$PKG/isolated/bin/python" -B "$V/mcpcheck.py")
D=$(mktemp -d "$V/ingest.XXXXXXXX")
(
  cd "$D"
  unset PYTHONPATH
  whl=$(find "$PKG/dist" -name '*.whl' -print -quit)
  "$PY" -B -m venv --without-pip isolated
  uv pip install --python "$D/isolated/bin/python" "octopus-kb[ingest] @ file://$whl" 'markitdown==0.1.10'
  cp "$V/sample.docx" sample.docx
  mkdir vault
  isolated/bin/octopus-kb ingest-file sample.docx --vault vault > first.log 2>&1 || grep MissingDependencyException first.log
  uv pip install --python "$D/isolated/bin/python" 'markitdown[docx]==0.1.10'
  isolated/bin/octopus-kb ingest-file sample.docx --vault vault
  grep 'base64' vault/raw/sample.md
  isolated/bin/python -I -B -c 'from markitdown import MarkItDown
import zipfile, base64
png = zipfile.ZipFile("sample.docx").read("word/media/image1.png")
text = MarkItDown().convert("sample.docx",keep_data_uris=True).text_content
print("Embedded payloads", text.count(base64.b64encode(png).decode()))'
)
cd "$REPO"
```

</details>

<details>
<summary>Probe helpers and guarded file operations · C1, R1, R3, R6, M1, M3</summary>

```python
# replay file common.py
import os, sys, json, hashlib, contextlib, io, shutil
from pathlib import Path
from unittest.mock import patch
from copy import deepcopy
ROOT = Path.cwd().resolve()
TREE = Path(os.environ['TREE']).resolve()
sandbox=Path(__file__).resolve().parent
if (TREE != sandbox/'tree' or ROOT.parent != sandbox or not ROOT.name.startswith('case.')
    or not sandbox.name.startswith('octopus-kb-check.') or sandbox.parent != Path('/tmp').resolve()
    or any(ROOT.iterdir())):
    raise RuntimeError('use an empty temporary case from the replay setup')
for k in list(os.environ):
    if k.startswith('OCTOPUS_KB_') or k in ('ANTHROPIC_API_KEY','DEEPSEEK_API_KEY'):
        del os.environ[k]
import octopus_kb_compound as kb
assert Path(kb.__file__).resolve().is_relative_to(TREE)
from tests.test_apply import _append_log_proposal as base, _seed
from octopus_kb_compound.apply import validate_proposal_file as validate, recover_proposal
from octopus_kb_compound.inbox import accept_inbox, reject_inbox, review_inbox, list_inbox
from octopus_kb_compound.propose import propose_from_raw, propose_from_part
from octopus_kb_compound.proposals import validate_proposal_dict
from octopus_kb_compound.frontmatter import parse_document, render_frontmatter
from octopus_kb_compound.page_types import make_concept_meta
from octopus_kb_compound.cli import main
from octopus_kb_compound.adapters.obsidian.store import ObsidianStore
from octopus_kb_compound.ckr.operations import operations_from_proposal
def new(name):
    v=_seed(ROOT/name)
    (v/'raw').mkdir()
    (v/'raw/x.md').write_text('actual source\n')
    return v
def put(p,value):
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text(value if isinstance(value,str) else json.dumps(value))
    return p
def get(p): return json.loads(p.read_text())
def prop(v,ops=None,id='p'):
    q=base(id)
    q['source']['sha256']=hashlib.sha256((v/'raw/x.md').read_bytes()).hexdigest()
    if ops is not None: q['operations']=ops
    return put(v/'input.json',q)
def meta(title):
    return dict(title=title,type='concept',lang='en',role='concept',layer='wiki',summary='Summary')
def create(name,title='New',body='Written',confidence=.95):
    return dict(op='create_page',path=name,frontmatter=meta(title),body=body,rationale='evidence',confidence=confidence,source_span=dict(path='raw/x.md',start_line=1,end_line=1))
def alias(name): return dict(op='add_alias',target_page=name,alias='RAG Ops',rationale='evidence',confidence=.95)
def cli(*args,fn=main):
    out,err=io.StringIO(),io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try: rc=fn(list(map(str,args)))
        except SystemExit as exc: rc=exc.code
    return rc,out.getvalue().strip(),err.getvalue().strip()
def attempt(f):
    try: return f()
    except Exception as e: return f'{type(e).__name__}: {e}'.replace(str(ROOT),'$D')
def pair(p,v):
    return [attempt(lambda:validate(p,v,apply=b).status) for b in [False,True]]
def safe_rmtree(target,*args,**kwargs):
    resolved=Path(target).resolve()
    if not resolved.is_relative_to(ROOT) or resolved==ROOT:
        raise RuntimeError('refusing cleanup outside the temporary case')
    return original_rm(target,*args,**kwargs)
original_rm=shutil.rmtree
shutil.rmtree=safe_rmtree
```

```python
# replay file paths.py
from common import *
from tests.test_apply import _pending_audit_entry
for index,ident in enumerate(['../../decoy','../..']):
    v=new('c1'+str(index))
    target=v/('.octopus-kb/staging/'+ident)
    (v/'.octopus-kb/staging').mkdir(parents=True)
    (v/'decoy').mkdir()
    put(v/'decoy/canary','ok')
    p=prop(v,id=ident)
    assert target.resolve() in [v,v/'decoy']
    if index==0:
        r=validate(p,v,apply=True)
        print('C1 decoy',r.status,'decoy exists',(v/'decoy').exists(),'audit',r.audit_path,'schema',validate_proposal_dict(get(p)))
    else:
        class Intercept(Exception): pass
        with patch('shutil.rmtree',side_effect=Intercept) as spy:
            try: validate(p,v,apply=True)
            except Intercept: pass
        print('C1 root intercepted',Path(spy.call_args.args[0]).resolve()==v)
v=new('r1')
names=['raw/evidence.md','wiki/existing.md','AGENTS.md','wiki/INDEX.md']
put(v/names[0],'---\ntitle: Evidence\ntype: raw_source\nlang: en\nrole: raw_source\nlayer: source\n---\nORIGINAL')
put(v/names[1],render_frontmatter(make_concept_meta('Old',summary='Original'))+'\nORIGINAL')
p=prop(v,[create(n,'New'+str(i)) for i,n in enumerate(names)])
print('R1',pair(p,v),'replaced',[n for n in names if 'Written' in (v/n).read_text()])
aud=get(next((v/'.octopus-kb/audit').glob('*.json')))
print('R1 audit modified',aud['modified'],'backup remains',(v/aud['staging_path']).exists())
for n,title in [('wiki/other.md','New1'),('.git/config','Other'),('raw/again.md','Different')]:
    p=prop(v,[create(n,title)],id='control'+title)
    print('R1 control',n,validate(p,v).to_dict())
for i,stage in enumerate(['','.',None]):
    v=new('r3'+str(i))
    e=_pending_audit_entry('a',[],[])
    if stage is None: e.pop('staging_path')
    else: e['staging_path']=stage
    audit=put(v/'.octopus-kb/audit/a.json',e)
    r=attempt(lambda:recover_proposal('a',v).status)
    print('R3 stage',repr(stage),r.split(':')[0],'vault exists',v.exists())
v=new('r3-ledger')
e=_pending_audit_entry('a',['../modified.txt'],['../created.txt'])
stage=v/e['staging_path']
(stage/'backup').mkdir(parents=True)
put(stage/'modified.txt','backup')
put(v.parent/'created.txt','canary')
put(v.parent/'modified.txt','original')
put(v/'.octopus-kb/audit/a.json',e)
print('R3 paths',recover_proposal('a',v).status,'created still exists',(v.parent/'created.txt').exists(),'modified',(v.parent/'modified.txt').read_text())
for i,level in enumerate(['../../decision','../../../decision']):
    v=new('r3b'+str(i))
    p=prop(v,[],level)
    dest=(v if i==0 else v.parent)/'decision.json'
    put(dest,'old')
    r=validate(p,v)
    print('R3 dry',i,r.status, get(dest)['decision_status'],r.rule_results[0]['rule_id'],'id alone errors',validate_proposal_dict(base(level)))
v=new('inbox')
(v/'.octopus-kb/inbox').mkdir(parents=True)
out=put(v.parent/'candidate.json',base('candidate'))
print('C1 inbox',reject_inbox(v,'../../../candidate','test')['status'],'outside exists',out.exists())
v=new('r6')
t=put(v.parent/'part.md','before')
print('R6',attempt(lambda:propose_from_part({'body':'after','part_digest':'../../../part'},v)),'sibling md',t.read_text())
v=new('stale')
p=prop(v)
put(v/'raw/x.md','completely changed')
print('extra changed raw',pair(p,v),'old digest in audit',get(next((v/'.octopus-kb/audit').glob('*.json')))['source']['sha256']==get(p)['source']['sha256'])
```

```python
# replay file retry.py
from common import *
for retry in [False, True]:
    v=new('pending'+str(retry))
    p=prop(v)
    q=get(p)
    q['operations'][0]['confidence']=.5
    put(p,q)
    assert validate(p,v).status=='deferred'
    log=v/q['operations'][0]['path']
    old=log.read_bytes()
    with patch('octopus_kb_compound.audit.mark_applied',side_effect=OSError("injected post-write failure")):
        err=attempt(lambda:accept_inbox(v,'p'))
    audit=next((v/'.octopus-kb/audit').glob('*.json'))
    bak=v/get(audit)['staging_path']/'backup'/q['operations'][0]['path']
    print('pending',retry,err,get(audit)['status'],'inbox',list_inbox(v)['count'],'log changed',log.read_bytes()!=old,'backup original',bak.read_bytes()==old)
    print('validate again',attempt(lambda:validate(p,v,apply=True)))
    if retry:
        print('accept again',attempt(lambda:accept_inbox(v,'p')),'backup original',bak.read_bytes()==old)
    print('recover',recover_proposal('p',v).status,'log restored',log.read_bytes()==old,'log ends',log.read_text().splitlines()[-1])
```

</details>

<details>
<summary>Profile, redaction, prompts and metadata controls · R2, R5, R7, R8, M4</summary>

```python
# replay file model.py
from common import *
from octopus_kb_compound import controls, llm, propose as mod
from octopus_kb_compound.controls import Policy
from octopus_kb_compound.retrieve import build_retrieval_bundle
from octopus_kb_compound.config import load_config
seen, sent, budgets = [], [], []
def trace(self, **kw):
    d=real_apply(self,**kw)
    seen.append((kw['endpoint'],kw['model'],kw.get('endpoint_name'),d.disposition,d.reason))
    return d
def send(method,url,headers,body,timeout):
    sent.append(body)
    return 200,{'choices':[{'message':{'content':json.dumps(output)}}],'model':served or body['model']}
def load_one():
    b=controls.load_budget()
    budgets.append(b)
    return b
real_apply=Policy.apply
Policy.apply=trace
llm._default_transport=lambda:send
mod.load_budget=load_one
served=None
output=base()
readme='\n'.join((TREE/'README.md').read_text().splitlines()[150:174])+'\n'
v=new('profiles')
cfg=put(v/'.octopus-kb/config.toml',readme+'''
[llm.profiles.same]
base_url = "http://localhost:11434/v1/"
model = "qwen2.5:7b-instruct"
timeout = 9
[llm.profiles.alt]
base_url = "http://127.0.0.1:11434/v1"
model = "qwen2.5:7b-instruct"
''')
print('R2 default',load_config(v).default_profile)
for i,name in enumerate([None,'local-large','cloud-cheap','cloud-strong','local-small','same','alt']):
    before=len(sent)
    src=put(v/f'raw/r{i}.md','sample')
    rc,out,err=cli('propose',src,'--vault',v,'--json',*(['--profile',name] if name else []))
    print(name, seen[-1], 'rc',rc,err or 'ok','sends',len(sent)-before)
ids=list_inbox(v)['deferred']
d=ids[0]['id']
row=get(v/'.octopus-kb/inbox'/f'{d}.json')
print('R5a',len(ids),'records',row['reason'],row['source']['kind'],row['operations'],'produced_by' in row,review_inbox(v,d)['rule_results'][0]['rule_id'])
print('R5a accept',accept_inbox(v,d).message,'inbox',(v/'.octopus-kb/inbox'/f'{d}.json').exists(),'record keys',sorted(get(v/'.octopus-kb/rejections'/f'{d}.json')['proposal']))
p=deepcopy(controls._DEFAULT_POLICY)
p['endpoints'][0].update(base_url='https://api.deepseek.com/v1',model='deepseek-chat')
os.environ['OCTOPUS_KB_MODEL_POLICY']=json.dumps(p)
for served in ('deepseek-chat-snapshot','deepseek-chat'):
    before=len(sent)
    rc,out,err=cli('propose','raw/x.md','--vault',v,'--profile','cloud-cheap','--json')
    print('R2 override',served,rc,err or 'ok','sends',len(sent)-before,'used calls',budgets[-1].used.calls)
served=None
p=deepcopy(controls._DEFAULT_POLICY)
p['budget'].update(calls=1,output_tokens=4000)
os.environ['OCTOPUS_KB_MODEL_POLICY']=json.dumps(p)
v=new('budget')
before=len(sent)
dates='Changelog:\n2026-04-18\n2026-04-19\nUpdated: 2026-12-14 14:30\nRange: 2026-01-01 - 2026-12-31'
print('R7',controls.scan_text(dates,'enforce'))
for i in range(2):
    src=put(v/f'raw/p{i}.md',dates)
    res=propose_from_raw(src,v)
    print('R7 transmitted',sent[-1]['messages'][0]['content'].count('[REDACTED_PHONE]'),'raw hash matches',get(v/res.path)['source']['sha256']==hashlib.sha256(src.read_bytes()).hexdigest())
print('R7 budget ids differ',budgets[-2] is not budgets[-1],'per-call usage',[b.used.calls for b in budgets[-2:]],'sends',len(sent)-before)
before=len(sent)
def invalid(*args):
    sent.append({})
    return 200,{'choices':[{'message':{'content':'oops'}}]}
llm._default_transport=lambda:invalid
print('R7 retry',attempt(lambda:propose_from_raw(v/'raw/x.md',v)),'sends',len(sent)-before)
os.environ.pop('OCTOPUS_KB_MODEL_POLICY')
llm._default_transport=lambda:send
v=new('prompt')
for n in ['ignored','different']:
    put(v/f'raw/{n}.md',f'---\ntitle: {n}\nrole: raw_source\ntype: raw_source\nlang: en\n---\nunrelated')
put(v/'wiki/k.md',render_frontmatter(make_concept_meta('知识库',summary='UNIQUE SUMMARY',aliases=['KB']))+'\ntext')
output=dict(created_at='not-a-date',operations=[create('wiki/new.md')])
output['operations'][0]['frontmatter']={'title':'Only'}
for i,title in enumerate(['2026Q4知识库架构方案V3','知识库','KB']):
    src=put(v/'raw/x.md',f'---\ntitle: "{title}"\nrole: raw_source\ntype: raw_source\nlang: en\n---\nbody')
    res=propose_from_raw(src,v)
    prompt=sent[-1]['messages'][0]['content']
    b=build_retrieval_bundle(v,title)
    q=get(v/res.path)
    print('R8',title,'concepts',b.concepts,'raw',b.raw_sources,'other raw in prompt','raw/ignored.md' in prompt,'summary in prompt','UNIQUE SUMMARY' in prompt,'PageMeta','PageMeta' in prompt)
    if i==0:
        print('R8 returned',list(output),'saved',sorted(q),'date',q['created_at'],'schema',validate_proposal_dict(q),'verdict',validate(v/res.path,v).rule_results)
output={'operations':base()['operations']}
print('R8 missing created_at',attempt(lambda:propose_from_raw(put(v/'raw/newer.md','different'),v)))
v=new('redact')
output=base()
for digits in ['1234567890123','9876543210987']:
    before=len(sent)
    src=put(v/'raw/x.md','order '+digits)
    r=attempt(lambda:propose_from_raw(src,v))
    print('extra redaction cache',r.split(':')[0] if isinstance(r,str) else 'saved','sends',len(sent)-before)
```

```python
# replay file controls2.py
from common import *
from octopus_kb_compound import controls, llm, propose as mod
from octopus_kb_compound.controls import Policy
from octopus_kb_compound.retrieve import build_retrieval_bundle
from octopus_kb_compound.config import load_config
seen, sent, budgets = [], [], []
def trace(self, **kw):
    d=real_apply(self,**kw)
    seen.append((kw['endpoint'],kw['model'],kw.get('endpoint_name'),d.disposition,d.reason))
    return d
def send(method,url,headers,body,timeout):
    sent.append(body)
    return 200,{'choices':[{'message':{'content':json.dumps(output)}}],'model':served or body['model']}
def load_one():
    b=controls.load_budget()
    budgets.append(b)
    return b
real_apply=Policy.apply
Policy.apply=trace
llm._default_transport=lambda:send
mod.load_budget=load_one
served=None
output=base()

import yaml
v=new('extra')
put(v/'.octopus-kb/config.toml','''
version = 1
[llm]
default_profile = "gpt"
[llm.profiles.gpt]
base_url = "https://api.openai.com/v1"
model = "gpt-4o-mini"
[llm.profiles.dash]
base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"
model = "qwen-plus"
''')
for name in ['gpt','dash']:
    print('R2 default',name,cli('propose','raw/x.md','--vault',v,'--profile',name)[2],len(sent))
p=deepcopy(controls._DEFAULT_POLICY)
p['endpoints'][0].update(base_url='https://api.openai.com/v1',model='gpt-4o-mini')
os.environ['OCTOPUS_KB_MODEL_POLICY']=json.dumps(p)
served='gpt-4o-mini-2024-07-18'
print('R2 served',cli('propose','raw/x.md','--vault',v)[2],len(sent),budgets[-1].used.calls)
p['endpoints'][0].pop('accounting')
os.environ['OCTOPUS_KB_MODEL_POLICY']=json.dumps(p)
print('R2 no accounting',cli('propose','raw/x.md','--vault',v)[2],len(sent))
os.environ.pop('OCTOPUS_KB_MODEL_POLICY')
v=new('normal')
output=base('../../decoy')
served=None
result=propose_from_raw('raw/x.md',v)
print('C1 supplied model id',output['id'],'stamped',len(result.proposal_id),result.proposal_id.isalnum(),result.proposal_id!=output['id'])
v=new('zero')
a=put(v/'wiki/k.md','---\ntitle: RAG\ntype: concept\nlang: en\nrole: concept\nlayer: wiki\nsummary: RAG\naliases:\n- First\n- Second\n---\ntext\n')
print('C3 zero indent',yaml.safe_load(a.read_text().split('---')[1])['aliases'],pair(prop(v,[alias('wiki/k.md')]),v),yaml.safe_load(a.read_text().split('---')[1])['aliases'])
v=new('block')
a=put(v/'wiki/k.md',render_frontmatter(make_concept_meta('RAG',summary='x'*72+'Z'*58))+'\ntext\n')
for num in range(2):
    op=alias('wiki/k.md')
    op['alias']+=str(num)
    print('R4 rewrite',num,pair(prop(v,[op],id='change'+str(num)),v),'suffix on disk','Z'*58 in a.read_text(),'suffix parsed','Z'*58 in parse_document(a.read_text())[0]['summary'])
v=new('deferred')
q=base('../../../defer')
q['operations'][0]['confidence']=.5
dest=put(v.parent/'defer.json','before')
print('R3 deferred',validate(put(v/'p.json',q),v).status,get(dest)['decision_status'])
v=new('masked')
output=base()
for text in ['order 1234567890123','order 9876543210987','order 42']:
    before=len(sent)
    result=attempt(lambda:propose_from_raw(put(v/'raw/x.md',text),v))
    print('masked',controls.scan_text(text,'enforce'),result.split(':')[0] if isinstance(result,str) else 'saved',len(sent)-before)
```

</details>

<details>
<summary>DOCX, YAML, SQLite and Dify predicates · C2, C3, R4, disputes a, b and d</summary>

```python
# replay file content.py
from common import *
import yaml, sqlite3, base64, zipfile, re, importlib.metadata
from urllib.parse import urlparse
from docx import Document
from markitdown import MarkItDown
from octopus_kb_compound.schema import validate_frontmatter
from octopus_kb_compound import ingest
png=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')
doc=Document()
doc.add_heading('Sample',1)
doc.add_paragraph('Before')
doc.add_picture(io.BytesIO(png))
doc.add_paragraph('Middle')
doc.add_picture(io.BytesIO(png))
doc.add_paragraph('After')
doc.save('sample.docx')
print('DOCX media',[x for x in zipfile.ZipFile('sample.docx').namelist() if x.startswith('word/media/')])
src=ROOT/'sample.docx'
before=src.read_bytes()
v=new('docx')
rc,out,err=cli('ingest-file',src,'--vault',v)
print('C2',importlib.metadata.version('markitdown'),rc,err)
page=Path(out)
fm,rest=parse_document(page.read_text())
print('C2 body',repr(rest),'meta',sorted(fm),'original intact',before==src.read_bytes(),'vault binaries',[x.suffix for x in v.rglob('*') if x.is_file() and x.suffix!='.md'])
full=MarkItDown().convert(str(src),keep_data_uris=True).text_content
print('C2 control payloads',full.count(base64.b64encode(png).decode()),'positions',[full.index('Before'),full.index('data:'),full.index('Middle'),full.rindex('data:'),full.index('After')])
v=new('alias')
a=put(v/'wiki/k.md','---\ntitle: RAG\ntype: concept\nlang: en\nrole: concept\nlayer: wiki\nsummary: RAG\naliases: [检索增强生成, Retrieval-Augmented Generation]\ntags: [ai, rag]\n---\ntext\n')
def data(p): return yaml.safe_load(p.read_text().split('---')[1])
print('C3 before',data(a))
print('C3',pair(prop(v,[alias('wiki/k.md')]),v),'after',data(a))
for i,n in enumerate([72,73,130,130]):
    v=new('r4'+str(i))
    summary='x'*n
    a=v/'wiki/k.md'
    if i==3:
        op=create('wiki/k.md')
        op['frontmatter']['summary']=summary
        assert validate(prop(v,[op],id='create'),v,apply=True).status=='applied'
    else:
        put(a,render_frontmatter(make_concept_meta('RAG',summary=summary))+'\ntext\n')
    before=parse_document(a.read_text())[0]['summary']
    res=validate(prop(v,[alias('wiki/k.md')]),v,apply=True)
    after=parse_document(a.read_text())[0]['summary']
    print('R4',n,'create' if i==3 else 'render',res.status,'before lines',len(before.splitlines()),'after first char',repr(after[0]),'len',len(after),'same',before==after,'suffix bytes on disk',('x'*58+'"') in a.read_text())
print('d PyYAML',yaml.__version__)
for s in ['published: 2026-04-18\nlang: no\nstatus: off','published: "2026-04-18"\nlang: "no"\nstatus: "off"']:
    obj=yaml.safe_load(s)
    print('d',[(k,type(v).__name__,str(v)) for k,v in obj.items()],'invalid fields',sorted({x.field for x in validate_frontmatter({**meta('Page'),**obj})}))
db=sqlite3.connect(':memory:')
db.execute("create virtual table ft using fts5(t, tokenize='trigram')")
db.executemany('insert into ft values (?)',[('向量检索增强',),('知识图谱',),('检索',)])
print('b SQLite',sqlite3.sqlite_version)
for q in ('检索','检索增','向量','图谱','知识图'):
    print('b',q,[(op,[r[0] for r in db.execute('select rowid from ft where '+op,(arg,))]) for op,arg in [('ft match ?',q),('t like ?','%'+q+'%'),('t glob ?','*'+q+'*')]])
db.execute("create virtual table terms using fts5vocab(ft,'row')")
print('b vocabulary',db.execute("select term from terms order by term").fetchall())
for q in ('![[assets/a.png]]','![a](assets/a.png)','![a](../raw/assets/a.png)','![a](https://example.org/a.png)'):
    candidates=re.findall(r"!\[.*?\]\((.*?)\)",q)
    print('a local predicate',q, len(candidates),[x for x in candidates if urlparse(x).scheme in {'http','https'} and urlparse(x).netloc])
```

```python
# replay file trigram.py
from common import *
import sqlite3
db=sqlite3.connect(':memory:')
db.execute("CREATE VIRTUAL TABLE ft USING fts5(t,tokenize='trigram')")
db.executemany('INSERT INTO ft VALUES (?)',[('向量检索增强',),('知识图谱',),('检索',)])
for pred,q in [('ft MATCH ?','检索'),('t LIKE ?','%检索%'),('t GLOB ?','*检索*'),('t LIKE ?','%检索增%')]:
    trace=[]
    db.set_trace_callback(trace.append)
    result=db.execute('SELECT rowid FROM ft WHERE '+pred,(q,)).fetchall()
    db.set_trace_callback(None)
    print(pred,q,result, [x for x in trace if 'ft_content' in x])
```

</details>

<details>
<summary>Validation, signed fixtures and graph checks · R5, R9–R14, M2</summary>

```python
# replay file validation.py
from common import *
from octopus_kb_compound.validators.declarative import load_rules,evaluate_chain
from octopus_kb_compound.apply import _builtins_rules_path,_build_vault_state
from octopus_kb_compound.summary import summarize_vault
from octopus_kb_compound.retrieve import build_retrieval_bundle
from octopus_kb_compound.profile import load_vault_profile
from octopus_kb_compound.planner import plan_maintenance
from octopus_kb_compound.ckr.models import StorageRef
from scripts.bootstrap_vault import main as bootstrap
v=new('rules')
p=prop(v)
custom=put(v/'.octopus-kb/rules.yaml',"""version: 1
rules:
  - id: local.stop
    applies_to: [append_log]
    check:
      op_count:
        gt: 0
    verdict: reject
    reason_template: "local rejection"
""")
rules=load_rules(_builtins_rules_path(),custom)
print('R9 direct',evaluate_chain(get(p),_build_vault_state(v),rules).final,'actual validate',pair(p,v))
q=base('review')
q['operations'][0]['confidence']=.5
print('R9 actual defer/review/accept',validate(put(p,q),v).status,review_inbox(v,'review')['current_verdict'],accept_inbox(v,'review').status)
v=ROOT/'profile'
put(v/'docs/one.md','Only content')
put(v/'start.md','Start')
put(v/'home.md','Home')
for excl in ['\n  - "docs/**"',' ["docs/**"]','\n  - docs/**']:
    put(v/'.octopus-kb.yml','schema: start.md\nindex: home.md\nexclude_globs:'+excl+'\n')
    profile=load_vault_profile(v)
    print('R14 profile',profile.exclude_globs,'docs visible','docs/one.md' in [x.path for x in ObsidianStore(v).list_page_records()])
b=build_retrieval_bundle(v,'foo')
print('R9 profile',profile.schema,profile.index,'selected',b.schema,b.index,'summary',summarize_vault(v).entries)
for i,flag in enumerate(['alias','order','absent','range','link','canonical','escape','whitespace']):
    v=new('dry'+str(i))
    op=create('wiki/a.md')
    if flag=='alias': op=alias('wiki/missing.md')
    if flag=='order': op['source_span'].update(start_line=2,end_line=1)
    if flag=='absent': op['source_span']['path']='raw/absent.md'
    if flag=='range': op['source_span'].update(start_line=80,end_line=90)
    if flag=='link': op['body']='[[Unresolved]]'
    if flag=='escape':
        (v.parent/'sibling').mkdir()
        (v/'alias').symlink_to(v.parent/'sibling',target_is_directory=True)
        op['path']='alias/target.md'
    if flag=='whitespace':
        op=alias('wiki/LOG.md')
        op['alias']='   '
    p=prop(v,[op,create('wiki/b.md')] if flag=='canonical' else [op])
    print('R12',flag,pair(p,v),'staging',(v/'.octopus-kb/staging/p').exists())
    if flag=='escape':
        put(v.parent/'sibling/target.md','before')
        store=ObsidianStore(v)
        ops=operations_from_proposal(dict(operations=[dict(base()['operations'][0],path=op['path'])]))
        prep=store.prepare_ops(ops)
        store.apply_ops(ops,prepared=prep)
        print('R12 adapter read before',prep.content_by_path[op['path']].startswith('before'),'wrote sibling','hello' in (v.parent/'sibling/target.md').read_text())
for i,op in enumerate([create('wiki/no.md',body='[[Missing]]',confidence=.5),dict(alias('wiki/missing.md'),confidence=.5)]):
    v=new('accept'+str(i))
    p=prop(v,[op])
    assert validate(p,v).status=='deferred'
    r=attempt(lambda:accept_inbox(v,'p').status)
    print('R5b',r.split(':')[0],'inbox',(v/'.octopus-kb/inbox/p.json').exists(),'rejection',(v/'.octopus-kb/rejections/p.json').exists())
v=ROOT/'bootstrap'
assert bootstrap([str(v)])==0
print('R13 lint',cli('lint',v),'index',(v/'wiki/INDEX.md').exists())
for cmd in ['suggest-links','plan-maintenance','neighbors','impacted-pages']:
    rc,out,err=cli(cmd,'wiki/LOG.md','--vault',v)
    print('R13',cmd,'relative',rc,err,'absolute',cli(cmd,v/'wiki/LOG.md','--vault',v)[0])
print('R13 external page',cli('plan-maintenance',put(ROOT/'outside.md','external'),'--vault',v))
print('R13 missing',attempt(lambda:plan_maintenance('absent.md',v)),attempt(lambda:ObsidianStore(v).read_page(StorageRef(adapter='obsidian',locator='absent.md'))))

from types import SimpleNamespace
import octopus_kb_compound.cli as app
v=new('cli')
p=prop(v)
file=put(ROOT/'approval.json',{'example':'forwarded'})
with patch.object(app,'validate_proposal_file',return_value=SimpleNamespace(to_dict=lambda:{'status':'stub'})) as spy:
    print('main',cli('validate',p,'--vault',v,'--apply','--json','--approval',file))
    print('forwarded',spy.call_args.kwargs)
```

```python
# replay file managed.py
from common import *
from jsonschema import Draft202012Validator
from tests.test_phase1c_envelope import _bundle,_sign,TENANT,VAULT_ID,LABEL,NOW,FIXTURE
from octopus_kb_compound.envelope import ingest_envelope
from octopus_kb_compound.approvals import manifest_digest, part_digest, parse_private_key, public_key_b64
from octopus_kb_compound.lineage import write_lineage, resolve_source
private=parse_private_key(FIXTURE['private_key_pem'])
os.environ['OCTOPUS_KB_TENANT']=TENANT
os.environ['OCTOPUS_KB_APPROVAL_KEYS']=json.dumps({FIXTURE['key_id']:public_key_b64(private)})
def vault(name):
    v=ROOT/name
    v.mkdir()
    os.environ['OCTOPUS_KB_VAULTS']=json.dumps({VAULT_ID:dict(root=str(v),allowed_access_labels=[LABEL])})
    return v
def activate(v,name,body,ident='part-0'):
    b=_bundle(v,private,[body],placement='docs/'+name+'.docx')
    part=b['parts'][0]
    part['part_id']=ident
    part['part_digest']=part_digest(part)
    m=b['manifest']
    m['parts'][0].update(part_id=ident,part_digest=part['part_digest'])
    m['revision_id']=manifest_digest(m)
    approval=_sign(m,private,'full')
    res=ingest_envelope(VAULT_ID,m,[part],approval,now=NOW)
    print('activate',name,res['status'])
    assert res['status']=='activated'
    return f".octopus-kb/revisions/{m['revision_id']}/0000.md",approval,m
def cmd(name,*rest):
    rc,out,err=cli(name,*rest,*([v] if name=='lint' else ['--vault',v]),'--json')
    assert not err,err
    return rc,json.loads(out)
def drop(obj):
    if isinstance(obj,list): return [drop(x) for x in obj]
    if isinstance(obj,dict): return {k:drop(w) for k,w in obj.items() if k!='authority'}
    return obj
v=vault('active')
page,approval,m=activate(v,'a','needle [[Missing]]')
for args in [('lint',),('lookup','part-0'),('neighbors',page),('retrieve-bundle','needle'),('lookup','absent'),('impacted-pages',page)]:
    rc,out=cmd(*args)
    val=Draft202012Validator(get(TREE/'schemas/cli'/(args[0]+'.json')))
    errors=list(val.iter_errors(out))
    print('R10',args[0],rc,'errors',len(errors),'after stripping authority',len(list(val.iter_errors(drop(out)))),'direct/nested',[(e.validator,[x.validator for x in e.context]) for e in errors])
page2,approval2,m2=activate(v,'b','needle different')
rc,lint=cmd('lint')
print('R10 duplicate',rc,[(r['code'],len(r['path'].split(',')),r['provenance']['ledger_status']) for r in lint['findings']])
rc,lookup=cmd('lookup','part-0')
print('R10 lookup ambiguous',lookup['ambiguous'],len(lookup['collisions']),'canonical',lookup['canonical'])
put(v/'wiki/other.md',render_frontmatter(make_concept_meta('Other',aliases=['part-0'],summary='other'))+'\n')
print('R10 alias',[(r['code'],len(r['path'].split(',')),r['provenance']['ledger_status']) for r in cmd('lint')[1]['findings'] if r['code']=='ALIAS_COLLISION'])
v=vault('inbox')
from scripts.bootstrap_vault import _log_text
put(v/'wiki/LOG.md',_log_text())
page,approval,m=activate(v,'c','body')
def proposal(id):
    q=base(id)
    q['source'].update(path=page,sha256=hashlib.sha256((v/page).read_bytes()).hexdigest())
    q['operations'][0]['confidence']=.5
    return put(v/f'{id}.json',q)
for id in ['missing','approval','stale']:
    path=proposal(id)
    if id!='missing': assert write_lineage(v,get(path))
    inbox=v/f'.octopus-kb/inbox/{id}.json'
    print('R12 managed',id,'dry',validate(path,v).status)
    if id=='stale': put(v/page,'edited')
    res=accept_inbox(v,id,now=NOW)
    rejection=v/f'.octopus-kb/rejections/{id}.json'
    print('R5b',id,res.status,res.message,'inbox present',inbox.exists(),'original',path.exists(),'rejection',rejection.exists(),'retry',attempt(lambda:accept_inbox(v,id,approval=approval,now=NOW)).split(':')[0])
    if id=='approval':
        validate(path,v)
        print('R5b regenerated and reaccepted',accept_inbox(v,id,approval=approval,now=NOW).status)
v=vault('lineage')
put(v/'wiki/LOG.md',_log_text())
page,approval,m=activate(v,'d','body')
path=proposal('check')
q=get(path)
q['operations'][0]['confidence']=1
put(path,q)
print('R12 untracked',pair(path,v))
assert write_lineage(v,q)
print('R12 tracked',validate(path,v).status,validate(path,v,apply=True,now=NOW).message)
(v/'raw').mkdir()
put(v/'raw/x.md','actual source\n')
logical=m['logical_document_id']
staged=v/'.octopus-kb/staging'/logical
print('extra staging',len(logical),len(list(staged.rglob('*.json'))),resolve_source(v,page) is not None)
p=prop(v,id=logical)
print('extra collision',pair(p,v),'staged',staged.exists(),'active',(v/page).exists(),'resolves',resolve_source(v,page) is not None)
```

```python
# replay file graph.py
from common import *
from octopus_kb_compound.links import find_alias_collisions,build_alias_index
from octopus_kb_compound.neighbors import compute_neighbors
from octopus_kb_compound.impact import find_impacted_pages
from octopus_kb_compound.retrieve import build_retrieval_bundle as bundle
from octopus_kb_compound.lint import lint_pages
from octopus_kb_compound.lookup import lookup_term
from octopus_kb_mcp.tools import export_graph
from octopus_kb_compound.eval.tasks import load_task_suite
from octopus_kb_compound.eval.drift import compute_stale_pages
import subprocess
v=ROOT/'graph'
v.mkdir()
a,b,c='wiki/a/overview.md','wiki/b/overview.md','wiki/root.md'
for n in [a,b]:
    put(v/n,'---\ntitle: Overview\ntype: entity\nrole: entity\nlang: en\nlayer: wiki\nsummary: Same\n---\ntext')
put(v/c,render_frontmatter(make_concept_meta('Root',summary='root'))+'\n[[wiki/a/overview]]')
pages=ObsidianStore(v).list_page_records()
print('R11 alias',find_alias_collisions(pages),build_alias_index(pages)['overview'],'lookup ambiguous',lookup_term('Overview',v).ambiguous)
print('R11 source',c,'literal target',a,'neighbors',compute_neighbors(c,v).outbound,'impacted',find_impacted_pages(c,v),'entities',bundle(v,'Root').entities)
g=export_graph(v)
print('R11 export nodes',len(g['nodes']),'edges',g['edges'])
print('R11 lint',[(x.code,x.path) for x in lint_pages(pages)])
put(v/'wiki/third.md',render_frontmatter(make_concept_meta('Third',summary='other',aliases=['Overview']))+'\n')
print('R11 third-page alias',[(x.code,x.path) for x in lint_pages(ObsidianStore(v).list_page_records()) if x.code=='ALIAS_COLLISION'])
v=new('drift')
for state in ['applied','pending','rolled_back']:
    put(v/f'.octopus-kb/audit/{state}.json',dict(status=state,source={'path':'raw/x.md','sha256':'a'*64},applied_pages=['wiki/'+state+'.md']))
print('R14d',compute_stale_pages(v))
suite=put(ROOT/'tasks/tasks.yaml',(TREE/'eval/tasks.yaml').read_text().replace('eval/corpora/small-vault','corpus'))
(suite.parent/'corpus').mkdir()
corpus=load_task_suite(suite).corpus
print('R14d',corpus,'absolute',corpus.is_absolute(),'from CWD',corpus.exists(),'beside yaml',(suite.parent/corpus).is_dir())
hook=TREE/'examples/hooks/kb-grep-guard.sh'
def check(val):
    r=subprocess.run(['bash',hook],cwd=v,text=True,input=json.dumps(dict(tool_name='Grep',tool_input={'path':val})),capture_output=True)
    return (r.returncode,bool(r.stderr))
print('R14f unmarked',[check(x) for x in ['wiki/LOG.md','raw/x.md',str(v/'wiki/LOG.md'),'.','wiki','']])
marker=v/'.octopus-kb/.retrieve-bundle-marker'
print('R14f marker pre',marker.exists(),'cli rc',cli('retrieve-bundle','abc','--vault',v)[0],'post',marker.exists())
os.utime(marker,(1,1))
print('R14f old',check('wiki/LOG.md'))
```

</details>

<details>
<summary>Governance tracing and counterfactual runs · dispute c</summary>

```python
# replay file footprint.py
import os,sys,pytest,collections,json
from pathlib import Path
from collections import Counter,defaultdict
assert Path.cwd().resolve()==Path(os.environ['V']).resolve()/'tree'
mode=sys.argv[1]
allids=defaultdict(set)
failed=set()
interested={
 ('octopus_kb_compound.approvals','verify_attestation'),
 ('octopus_kb_compound.approvals','attestation_matches_activation')
}
def counts(nodes):
    return len({n.split('::')[0] for n in nodes}),len(nodes)
class Footprint:
    def pytest_collection_modifyitems(self,items):
        for item in items:
            key=item.nodeid
            allids['core'].add(key)
            for name in ('phase1c','phase2a'):
                if key.startswith('tests/test_'+name+'_'): allids[name].add(key)
        if mode=='trace': return
        import octopus_kb_compound.lineage as lin
        import octopus_kb_compound.approvals as app
        def unavailable(*a,**kw): raise NotImplementedError('counterfactual')
        replace={app.verify_attestation:unavailable,app.attestation_matches_activation:unavailable}
        if mode=='broad':
            replace.update({f:unavailable for name,f in vars(lin).items()
                if callable(f) and not isinstance(f,type) and not name.startswith('_') and getattr(f,'__module__','')==lin.__name__})
        if mode=='narrow':
            orig=lin._managed_by_inode
            def scan(*a,**kw):
                return orig(*a,**kw) if 'OCTOPUS_KB_VAULTS' in os.environ else None
            replace.update({lin.record_apply:lambda *a,**kw:None,lin._managed_by_inode:scan})
        for name,m in list(sys.modules.items()):
            if not name.startswith(('octopus_kb_compound','tests.')) or m is None: continue
            for k,f in list(vars(m).items()):
                if type(f)==type(unavailable) and f in replace: setattr(m,k,replace[f])
    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self,item,nextitem):
        key=item.nodeid
        def track(frame,event,arg):
            if event not in ('call','return'):return
            m=frame.f_globals.get('__name__')
            name=frame.f_code.co_name
            if event=='call' and (m,name) in interested: allids['attest'].add(key)
            if m=='octopus_kb_compound.lineage':
                if event=='call' and not name.startswith('_') and name!='<module>': allids['lineage'].add(key)
                if event=='return' and name=='managed_source' and arg is not None: allids['managed'].add(key)
        if mode=='trace': sys.setprofile(track)
        try: yield
        finally: sys.setprofile(None)
    def pytest_runtest_logreport(self,report):
        if report.failed: failed.add(report.nodeid)
rc=pytest.main(['tests','-p','no:cacheprovider','--tb=no','-q'],plugins=[Footprint()])
allids['phase']=allids['phase1c']|allids['phase2a']
if mode=='trace':
    allids['any']=allids['attest']|allids['lineage']
    allids['specifically']=allids['attest']|allids['managed']
print('COUNTS',mode,rc,[(n,counts(s)) for n,s in allids.items()])
print('FAIL',mode,counts(failed),Counter(n.split('::')[0] for n in failed))
Path(os.environ['V'],mode+'.json').write_text(json.dumps({k:sorted(v) for k,v in {**allids,'failed':failed}.items()},indent=1))
```

</details>

<details>
<summary>Installed wheel and MCP · C4, R14 and dispute e</summary>

```python
# replay file wheel.py
import subprocess, sys, os, json, zipfile
from pathlib import Path
from types import SimpleNamespace
import octopus_kb_compound
import octopus_kb_compound.propose as proposer
from octopus_kb_compound.proposals import _schema_path
from octopus_kb_compound.apply import _builtins_rules_path
from octopus_kb_compound.eval.tasks import _schema_path as eschema
for k in list(os.environ):
    if k.startswith('OCTOPUS_KB_'): del os.environ[k]
os.environ['OCTOPUS_KB_MODEL_POLICY']='{"endpoints":[]}'
pkg=Path(sys.prefix)
assert Path(octopus_kb_compound.__file__).is_relative_to(pkg)
print('C4 prefix',pkg.name,'contents',[s.split('/')[-1] for s in zipfile.ZipFile(next((pkg.parent/'dist').glob('*.whl'))).namelist() if not (s.endswith('.py') or 'dist-info' in s)])
v=Path('v')
v.mkdir()
(v/'raw.md').write_text('---\ntitle: Evidence\nrole: raw_source\ntype: raw_source\nlang: en\n---\nSource\n')
(v/'p.json').write_text(json.dumps({'id':'probe','operations':[]}))
Path('suite.yaml').write_text((Path(os.environ['V'])/'tree/eval/tasks.yaml').read_text())
for args in [['--help'],['lint','v','--json'],['propose','raw.md','--vault','v'],['validate','p.json','--vault','v'],['eval','run','--tasks','suite.yaml','--out','e']]:
    r=subprocess.run([pkg/'bin/octopus-kb',*args],text=True,capture_output=True)
    print('C4',args[0],r.returncode,r.stderr.splitlines()[-1].replace(str(pkg),'$I') if r.stderr else 'ok')
print('C4 refs',[(x.name,x.is_file()) for x in [proposer._prompt_path(),_schema_path(),_builtins_rules_path(),eschema()]])
```

```python
# replay file mcpcheck.py
from pathlib import Path
import os, sys, asyncio, json, subprocess, importlib.metadata
from unittest.mock import patch
from types import SimpleNamespace
from octopus_kb_mcp import server,tools,cli
import octopus_kb_compound
from octopus_kb_compound import llm
assert Path(octopus_kb_compound.__file__).resolve().is_relative_to(Path(os.environ['V']).resolve()/'tree')
for k in list(os.environ):
    if k.startswith('OCTOPUS_KB_'): del os.environ[k]
scratch=Path(os.environ['V']).resolve()
assert Path.cwd().parent==scratch and Path.cwd().name.startswith('sdk.')
v=Path.cwd()/'v'
v.mkdir()
a=tools.ingest(v,'# Actual document\n\nfirst')
b=tools.ingest(v,'# Another document\n\nsecond')
print('R14a',a,b,[(v/p['path']).read_text().splitlines()[1] for p in [a,b]])
def result(f):
    try: return f()
    except Exception as e: return str(type(e).__name__)+': '+str(e).replace(str(v),'$VAULT')
for path in [a['path'],'./'+a['path'],str(v/a['path'])]:
    print('R14b',result(lambda:tools.neighbors(v,path)['page']))
with patch.object(llm,'_default_transport',side_effect=RuntimeError('stop at new client')),patch.object(tools,'propose_from_raw',return_value=SimpleNamespace(to_dict=lambda:{'result':'called'})) as seen:
    for profile in [None,{},dict(profile_name='local-small')]:
        print('R14c',profile,result(lambda:tools.propose(v,a['path'],profile=profile)),seen.call_count)
async def call():
    registry={t.name:t for t in await server.mcp.list_tools()}
    print('MCP',importlib.metadata.version('mcp'),'profile',registry['kb_propose'].inputSchema['properties']['profile'])
    print('e kb_validate',registry['kb_validate'].inputSchema['properties']['approval'])
    (v/'p.json').write_text('{}')
    with patch.object(tools,'validate_proposal_file',return_value=SimpleNamespace(to_dict=lambda:{'status':'stub'})) as spy:
        await server.mcp.call_tool('kb_validate',dict(vault=str(v),proposal_path='p.json',apply=True,approval={'test':'yes'}))
        print('e downstream kwargs',spy.call_args.kwargs)
asyncio.run(call())
p=subprocess.run([sys.executable,'-m','octopus_kb_mcp.cli','validate','--vault',str(v),'--proposal-path','p.json','--approval','dummy'],capture_output=True,text=True)
print('e CLI',p.returncode,p.stderr.splitlines()[-1])
marker=v/'.octopus-kb/.retrieve-bundle-marker'
tools.retrieve_bundle(v,'first')
print('R14f marker after MCP',marker.exists())
```

</details>
