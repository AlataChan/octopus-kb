# octopus-kb

<p align="center">
  <img src="docs/ui/assets/octopus-praser-icon-1024.png" alt="octopus-kb logo" width="112" height="112" />
</p>

> The agent's operating procedure for Obsidian-style knowledge bases.

Instead of letting agents grep your vault, octopus-kb returns **decisions**: canonical identity, ordered evidence bundles, graph context, impact plans, and rule-gated LLM-assisted maintenance.

**Version:** 0.6.1 · **Python:** 3.11+ · **License:** see repo

中文入门：[资料怎样变成知识百科](docs/user-workflow.md) · [新手流程图](docs/diagrams/beginner/README.md)。
包含文档分类处理方法、实际流程和现有能力边界；复杂图文与长文的外部处理建议不代表已实现自动处理。

---

## What It Does

1. **Deterministic core** — canonical pages, alias resolution, wikilink graph, frontmatter schema, guarded resumable migration.
2. **Agent-facing decision CLI** — every command returns schema-validated JSON so agents don't fall back to grep.
3. **Rule-gated LLM propose loop** — LLMs *propose* changes, declarative YAML rules gate what auto-applies, the inbox handles exceptions.
4. **Deterministic eval harness** — pure-Python grep vs octopus-kb baseline, bit-identical across platforms.

No LLM vendor lock-in. Any OpenAI-compatible endpoint works (local Ollama, DeepSeek, Gemini, Anthropic via compat, etc.).

---

## Install

```bash
git clone <this-repo>
cd octopus-kb
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
pytest -q                                          # Run the current test suite
octopus-kb --help
```

No-install smoke check:

```bash
PYTHONPATH=src python3 -m octopus_kb_compound.cli --help
```

---

## Quickstart (5-command Agent Loop)

```bash
# 1. Before grepping the vault, ask for an ordered evidence bundle
octopus-kb retrieve-bundle "RAG" --vault . --json

# 2. Before creating a page or alias, resolve the canonical identity
octopus-kb lookup "RAG Ops" --vault . --json

# 3. Understand a page's graph neighborhood before editing it
octopus-kb neighbors wiki/concepts/RAG\ Operations.md --vault . --json

# 4. Before editing, find all pages that would be affected
octopus-kb impacted-pages wiki/concepts/RAG\ Operations.md --vault . --json

# 5. Lint before finishing
octopus-kb lint . --json
```

---

## Command Reference

All agent-facing commands accept `--json` for structured output validated against schemas under `schemas/cli/`.
Exit codes: `0` success · `1` runtime error (or findings for `lint`) · `2` invalid user input.

### Agent Decision Verbs

Commands designed to be the first call an agent makes, before `grep`/`read`.

| Command | Purpose |
|---|---|
| `octopus-kb lookup <term> --vault <v> [--json]` | Resolve a term to canonical page + aliases; report ambiguity |
| `octopus-kb retrieve-bundle <query> --vault <v> [--max-tokens N] [--json]` | Ordered evidence: `schema → index → concepts → entities → raw_sources`. Trim drops `raw_sources` first, then `entities` |
| `octopus-kb neighbors <page> --vault <v> [--json]` | Inbound/outbound wikilinks + `related_entities`, aliases, canonical identity |
| `octopus-kb impacted-pages <page> --vault <v> [--json]` | Pages likely affected by a change (including INDEX/LOG) |

### Propose Loop (LLM-assisted maintenance)

```
raw source ──propose──▶ .proposals/<id>.json
                │
                ▼
     declarative YAML rule chain
     ├─ reject → .rejections/    (hard fail, with rule_id)
     ├─ defer  → .inbox/         (human triage)
     └─ pass   → staged apply → vault + .audit/
```

| Command | Purpose |
|---|---|
| `octopus-kb propose <raw.md> --vault <v> [--profile name] [--json]` | LLM proposes structured diff; provenance (SHA + prompt version) computed locally, never trusted from model |
| `octopus-kb validate <proposal.json> --vault <v> [--apply] [--json]` | Run rule chain; with `--apply`, stage + atomic-commit + audit entry |
| `octopus-kb recover --vault <v> -- <proposal_id>` | Roll back an apply interrupted mid-commit (uses pending-audit marker); see [docs/recovery.md](docs/recovery.md) for manual recovery |
| `octopus-kb inbox --vault <v> --list [--json]` | List deferred proposals |
| `octopus-kb inbox --vault <v> --review <id> [--accept \| --reject --reason "…"] [--json]` | Human triage: accept re-runs chain with override; hard rejects still block |

Supported ops in v1: `create_page`, `add_alias`, `append_log`. Risky ops (`update_body`, `delete_page`, `rename_page`) deferred to v0.7+.

> **Behavior guarantees (v0.7.0):**
> - **Frontmatter & comment preservation:** `add_alias` surgically edits only the `aliases` value span (or appends an `aliases:` block in a block-style root mapping), preserving every byte outside `aliases` — including comments elsewhere, quotes, CRLF, and raw scalar spellings. Comments or anchors inside the replaced `aliases` span, and flow-style root mappings (`{...}`) without an existing `aliases` key, safely refuse with `FrontmatterNotRoundTrippableError` (a flow-style root mapping with an existing `aliases` key is updated in place).
> - **Explicit path resolution:** Across wikilink resolution and `lookup`, any target containing `/`, starting with `./` or `/`, or ending in `.md` (classified before stripping) strips at most one leading `./` or `/` and matches an exact, case-sensitive vault-relative path as given and then with `.md` appended — with no title, alias, or case-fold fallback. The sole exception is verbatim `page.title` lookup of active delivery-envelope revision part identifiers on `.octopus-kb/revisions/<rev>/<part>.md` pages when the target has no leading `./` or `/` and does not end in `.md`.
> - **Recovery apply-log consistency check:** Every recovery branch (pending rollback and terminal cleanup, scoped `.octopus-kb/txn/<id>.a<N>/` and legacy bare `.octopus-kb/txn/<id>/`, across `pending`, `applied`, `rolled_back`, and `rolled_back_with_conflicts`) validates `.octopus-kb/apply-log.jsonl` at the byte level before any page mutation, deletion, or quarantine — refusing malformed `attempt` fields on any matching row (`apply_log_invalid_attempt:<id>`) regardless of order, and refusing `pending` audits superseded by a valid `applied` log row at `attempt >= N` or a visible later closed audit (`txn_superseded:<id>@a<M>` for scoped, `legacy_txn_superseded:<id>@a<M>` for legacy layouts). Finish syncing replicas before running recovery: recovery still judges only locally present evidence (missing, empty, or lagging logs remain a documented limitation; see [docs/recovery.md](docs/recovery.md)).

### Maintenance

| Command | Purpose |
|---|---|
| `octopus-kb lint <vault> [--json]` | Schema findings + broken links + alias collisions + orphans |
| `octopus-kb validate-frontmatter <path> [--json]` | Strict parse + PageMeta JSON Schema findings (file or directory) |
| `octopus-kb vault-summary <vault>` | Page counts by role/layer, entry-file presence, lint summary |
| `octopus-kb plan-maintenance <page> --vault <v>` | Non-mutating follow-up actions after a page change |
| `octopus-kb suggest-links <page> --vault <v>` | Propose canonical wikilinks for an existing page |

### Ingestion

| Command | Purpose |
|---|---|
| `octopus-kb ingest-url <url> --vault <v> [--tags t1,t2] [--lang <code>]` | Fetch a public URL via Jina Reader → `raw/*.md` (auto-detects `zh`/`en` when `--lang` is omitted). Rejects localhost and private IPs |
| `octopus-kb ingest-file <path> --vault <v> [--tags t1,t2] [--lang <code>] [--keep-original]` | Convert a local file via `markitdown` → `raw/*.md` (auto-detects `zh`/`en` when `--lang` is omitted; preserves DOCX images in `raw/assets/`; `--keep-original` copies original binary to `raw/originals/`) |

> **Note:** The `[ingest]` extra (`markitdown[docx,pdf]>=0.1.5`) supports DOCX and PDF only; `.pptx` files are unsupported and fail with a missing-dependency error. Generated ingest slugs and filenames (ingest titles and URL fallback slugs, carried uncapped from fetch to write on `ingest-url`) are capped at **120 UTF-8 bytes** on a character boundary with a `-<sha256[:8]>` suffix hashed once from the full source slug when truncated (short names stay unchanged). Proposal paths are never rewritten on apply; validation checks component length across every proposal path field (`source.path`, operation targets, and `source_span.path`) before rule deferral or inbox placement and refuses any component longer than **255 UTF-8 bytes** as `path_component_too_long:<path>`. `ingest-file` enforces a configurable input file size limit via `ingest.max_file_bytes` in `.octopus-kb/config.toml` (default **64 MiB** / `67108864` bytes) and forwards it to conversion, refusing larger files before conversion with `ingest_file_too_large:<bytes>><limit>`. Converter exceptions (including `markitdown`'s internal archive limits such as `ArchiveLimitExceeded`) are caught at the ingest boundary and reported as `ingest_conversion_failed:<ExcName>: <short message>` with exit `2` and no traceback while preserving the converter's own limits.

### Migration / Export

| Command | Purpose |
|---|---|
| `octopus-kb inspect-vault <vault>` | Read-only single-snapshot migration preview (honors `exclude_globs`, including required pages; skips symlinks, hard links, and non-regular files without reading their content; checks descriptor stability across each read and strict UTF-8 on notes needing frontmatter, reporting `inspection_failure\t<path>\t<reason>` with `unreadable`, `changed_during_read`, or `not_utf8` and exiting `2` while keeping dry-run output usable): malformed frontmatter, inspection failures, missing entry files |
| `octopus-kb normalize-vault <vault> [--apply] [--in-place] [--lang zh]` | Single-snapshot staged-by-default migration honoring `exclude_globs` and one link-safe eligibility rule (skips symlinks, hard links, and non-regular files; stops `--apply` with exit `2` and zero writes before creating any run directory on `parse_failure`, `inspection_failure` (`unreadable`, `changed_during_read`, or `not_utf8`), or unsafe output ancestors including required pages and `.octopus-kb-migration`). Notes needing frontmatter must be valid UTF-8 (convert notes in other encodings to UTF-8 or exclude them first; notes that already have valid UTF-8 frontmatter are copied byte-for-byte regardless of body encoding). Allocates exclusive private (`0700` at `mkdir`) per-run staging and backup directories without modifying earlier run directories; files inside keep their source modes, with exact modes set on the open descriptor before publication (no post-publication `chmod`, including on volumes without hard links and after failed fsyncs) while newly created required pages use the default umask. Generates schema-valid frontmatter (`raw/` as `raw_source`/`source`, others as `note`/`wiki`, auto `zh`/`en` or `--lang`, first prose line summary up to 160 chars) while keeping existing frontmatter blocks (including empty/comment-only) byte-identical. `--in-place` records ownership via `guarded_replace`'s publication callback, treats detected concurrent byte/mode/inode changes as conflicts (a change made in the instant between the last check and the replace cannot be detected), unwinds post-mutation exceptions in reverse publication order through one handler (including late boundary errors), requires recorded identity, content, and published mode to undo a modified page (identity and content for generated required pages), keeps and names partial/unverifiable outputs alongside the private backup directory on conflict (exit `1`), and never sweeps unrelated `*.octopus-tmp` files. Empty directories created during an undone migration may remain on disk. Interrupting (`Ctrl-C`) leaves already-finished pages migrated with their backups; rerunning completes the remaining pages, and newly generated required pages (`AGENTS.md`, `wiki/INDEX.md`, `wiki/LOG.md`) should be checked before rerunning: move an empty one aside first, otherwise it is treated as an ordinary note |
| `octopus-kb export-graph <vault> --out <dir>` | Atomic export: `nodes.json` + `edges.json` + `manifest.json` + `aliases.json` |
| `octopus-kb export-wiki --vault <v> --out <dir>` | Copy `wiki/**.md` into a brand-new `<dir>` (refuses existing paths); rewrites local image links/embeds to `export.asset_base_url` when configured |

### Eval Harness

Deterministic benchmark: pure-Python grep vs `octopus-kb` path, no subprocess, bit-identical across platforms.

| Command | Purpose |
|---|---|
| `octopus-kb eval run --tasks <tasks.yaml> --out <dir> [--json]` | Execute a task suite; writes per-task deterministic JSON + `summary.md`; ephemeral `*.metrics.json` (gitignored) carry latency |
| `octopus-kb eval report --run <dir> [--format markdown]` | Re-render `summary.md` from prior run artifacts |

See `docs/benchmarks/v1.md` for the committed v1 baseline under `eval/runs/2026-04-18-baseline/`.

---

## Images

`octopus-kb` stays lightweight (no OCR, no VLM, no vector database) and handles DOCX images locally:

- **Local preservation (`ingest-file`):** Embedded images in `.docx` files are located by scanning code-masked converter output for image data URIs only (`data:image/<subtype>[;params];base64,<payload>`, independent of balanced Markdown image syntax, while respecting backslash-escaped backticks and preserving real fenced/inline code examples). Strict ASCII base64 payload boundaries (`re.ASCII`) replace only the image URI span so surrounding punctuation, prose, and Unicode case-folding neighbors such as U+212A and U+0130 stay byte-identical, and non-image `data:` URIs (such as `data:text/plain;base64,...`) are left untouched and do not count against the image budget. The parenthesis-matching table in the Markdown image parser, the wrapped-image destination scan, and ingest replacements are linear, while long malformed MIME parameter chains, many inline code spans in a single paragraph, and many replacements in a single exported page are not yet linear. Line-wrapped base64 image destinations (`![alt](data:image/...;base64,...\n...)` outside code, including Markdown hard breaks with spaces or tabs before LF/CRLF, followed by `)` or a title opener `"`, `'`, or `(` — including multi-line quoted titles and parenthesised captions) are detected linearly before the standalone scan, replaced once with `#image-unavailable`, counted as one drop in `images_dropped`, and warned while keeping the title and surrounding text byte-identical. In rewritten image links, bare pipes in alt text become `\|` to preserve table cells. Already escaped pipes stay unchanged. Complete payloads followed by a newline and `)` or a title are still saved, bare wrapped URIs in prose keep standalone-scan behavior, and an image link with malformed text after wrapped data (such as a missing closing delimiter or stray trailing punctuation) can still be saved truncated. Images are checked against per-image and per-document bounds *before* base64 decoding from encoded length and padding, strictly decoded, deduplicated and accounted once by full SHA-256 into `raw/assets/<doc-slug>/<sha256[:12]>.<ext>` (matching the raw page's T3-capped final stem, including collision suffixes, with canonical MIME-to-extension mapping from the first occurrence), and referenced via standard escaped relative Markdown links (`![alt](assets/<doc-slug>/<file>)`; standalone image URI hits replace only the URI). Configurable limits in `.octopus-kb/config.toml` cap **retained image files** (`ingest.max_image_bytes`, default **20 MiB** per retained image, and `ingest.max_total_image_bytes`, default **200 MiB** total retained images per document; converter text is materialized in memory and very long single-line data URIs need significantly more memory than their own size); malformed or over-limit images leave `#image-unavailable` placeholders counted in `images_dropped` with warnings printed to stderr, and an in-code invariant verifies no `data:image/...;base64,` URI remains outside real code. EMF/WMF images are saved and counted in `images_unsupported` with a warning; unknown `image/*` MIME types are saved as `.bin` with a warning; SVG is saved as a file and never inlined. Passing `--keep-original` also copies the source binary (from the same single file snapshot used for hashing and conversion) to `raw/originals/<final-stem>.<ext>`; `source_sha256` and basename-only `source_file` are always recorded. On ingest failure, cleanup opens each created dependency with `O_NONBLOCK` (so a swapped named pipe fails cleanly via `fstat` without blocking), checks both file identity (`(st_dev, st_ino)`) and SHA-256 content, and re-checks with `lstat` that the page is still absent immediately before the final identity check and `unlink`; if the page appears or cannot be checked (`guard_present`), cleanup stops immediately and retains that file and every remaining created file in `ingest_retained:<paths>` (as with every POSIX check-then-delete, a very small window remains between that check and `os.unlink`). Any mismatch, missing identity, or visible/uncertain page retains the files and reports `ingest_retained:<paths>`. PDF, HTML, and URLs keep their existing behavior (`images_dropped: unknown` for PDF/other local formats).
- **PDF text recovery** runs once when `markitdown` produces at least 10 runs of 26 or more ASCII letters outside recognized URLs. `ingest-file` switches to `pdfminer` plain text only if the run count drops to at most a quarter, the total number of letters in those runs does not grow, and the text retains at least 80% of its letters and digits (`str.isalnum`). The comparison ignores Markdown punctuation and `(cid:N)` placeholders. A warning tells you whether plain text may have lost table layout or the original text may still contain joined words.
- **Reaching Dify and other downstream tools (`export-wiki`):** Because downstream tools such as Dify fetch only `http://` or `https://` image URLs (and ignore local relative paths), images preserved locally in `raw/assets/` do **not** render in Dify by default. To deliver images to Dify:
  1. Host your vault's `raw/assets/` tree over HTTP(S) and configure `export.asset_base_url` (HTTP/HTTPS only, no query string, fragment, or URL credentials) in `.octopus-kb/config.toml`.
  2. Run `octopus-kb export-wiki --vault <v> --out <dir>`. This writes a mirrored copy of `wiki/**.md` under `<dir>/wiki/` (never modifying the vault) and rewrites in-vault Markdown image links and Obsidian image embeds (`![[file.ext]]`) to `<asset_base_url>/<vault-relative path>` with RFC 3986 segment percent-encoding. `export-wiki` always writes a new directory and never deletes anything: if an ordinary error occurs after creating `<dir>`, the partial export is left in `<dir>` with `export_incomplete:<dir>` so you can inspect or delete it and run again (an interrupt also leaves the partial tree intact, without that message); to re-export, choose a new path or delete the old export. Without `export.asset_base_url`, `export-wiki` writes a byte-identical copy and notes that relative images will not render in downstream tools.
- **Verification status:** The `asset_base_url` + `export-wiki` workflow for Dify has **not yet been verified end-to-end on a live Dify deployment**; treat live Dify image rendering as pending verification with a real deployment.

---

## Configuration

LLM provider is config-driven. `.octopus-kb/config.toml` in the vault root:

```toml
version = 1

[llm]
default_profile = "local-small"

[llm.profiles.local-small]
base_url = "http://localhost:11434/v1"
model = "qwen2.5:7b-instruct"
# api_key_env = ""    # empty / omitted → no auth

[llm.profiles.local-large]
base_url = "http://localhost:11434/v1"
model = "qwen2.5:32b-instruct"
timeout = 180

[llm.profiles.cloud-cheap]
base_url = "https://api.deepseek.com/v1"
model = "deepseek-flash"
api_key_env = "DEEPSEEK_API_KEY"
max_output_tokens = 32000  # includes thinking, which varies widely between runs
timeout = 300

[llm.profiles.cloud-strong]
base_url = "https://api.anthropic.com/v1"
model = "claude-sonnet-5-5"
api_key_env = "ANTHROPIC_API_KEY"
send_temperature = false
json_mode = "none"
max_output_tokens = 16000
timeout = 300
```

Override per-call: `octopus-kb propose raw/foo.md --vault . --profile cloud-cheap`.

Optional per-profile request settings under `[llm.profiles.*]`:
- `send_temperature` (boolean, default `true`): set `false` to omit `temperature` (required by models such as Claude 4.7+ that reject low temperatures).
- `json_mode` (`"json_object"` or `"none"`, default `"json_object"`): set `"none"` to omit `response_format` for endpoints that reject `json_object`; replies are still validated strictly as raw JSON without stripping Markdown fences.
- `max_output_tokens` (positive integer, default `4000`) sets `max_tokens` and reserves that many output tokens. For `finish_reason: "length"`, `propose` reports credential and served-model errors first. Otherwise it reports the cutoff and explains how to raise the limit. It never publishes a cut-off reply.

Non-default settings change the request identity so replies cannot be reused across settings. Defaults preserve existing request bytes, digests and proposal IDs when the prompt template and masked input are unchanged.

The default HTTP transport bypasses environment proxies (`trust_env=False`) for loopback endpoints, including `localhost` and its subdomains with IDNA dot variants, IPv4 spellings such as `127.1` and `0x7f000001`, `[::1]` and IPv4-mapped loopback addresses such as `[::ffff:127.0.0.1]`. It also bypasses them for `0.0.0.0` (including equivalent numeric forms) and `[::]`. Names under `.localhost` are treated as local without a DNS check, so they must resolve to this machine. This bypass does not change the model allowlist or PII policy.

Other endpoints use HTTPX environment settings, including `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` in any letter case. SOCKS support comes from `httpx[socks]`. Invalid headers, proxy setup errors and HTTP 407 stop without a retry. The CLI reports a one-line error and exits with status `1`.

Proxy passwords of at least 8 characters are active secrets only when the endpoint can use an environment proxy. Calls that bypass the proxy do not bind its password. Active passwords are masked as written and percent-decoded in prompts, diagnostics, HTTP logs and stored content types. Replies echoing an active password are rejected. Exact matching excludes shorter values. Use a random password because a common word of 8 or more characters can change an ordinary prompt or cause a matching source path to be rejected.

Optional `[ingest]` section in `.octopus-kb/config.toml` sets `max_file_bytes` (positive integer, default `67108864` = 64 MiB), `max_image_bytes` (default `20971520` = 20 MiB limit on each retained DOCX image file), and `max_total_image_bytes` (default `209715200` = 200 MiB limit on total retained DOCX image files per document; checked before base64 decoding, while converter output is still held in memory and very long single-line data URIs need significantly more memory than their own size) for `ingest-file`; `max_file_bytes` is forwarded into file conversion so raising or lowering it takes effect, refusing larger files before conversion with `ingest_file_too_large:<bytes>><limit>`.

Optional `[export]` section sets `asset_base_url` (HTTP or HTTPS URL without query string, fragment, or credentials) used by `octopus-kb export-wiki` (and MCP `kb_export_wiki`) to rewrite local image links and embeds to absolute URLs without modifying the vault.

Optional `[propose]` section sets `max_catalog_bytes` (non-negative integer, default `32768` = 32 KiB; `0` disables the catalog completely and skips scanning `wiki/`; booleans and negative values are refused). When enabled, `propose` sends a redacted catalog of eligible `wiki/` pages (`path`, `title`, `role`, `aliases`, and a one-line `summary` clipped to 160 characters after redaction — never body text, excluded pages, symlinks, hard links, or active revision parts; frontmatter is scanned incrementally with opened-file identity verification and rejects duplicate/invalid keys identically to normal parsing without falling back to body text) with every request to **both local and remote models**. Redaction masks credentials and PII per policy, but **cannot recognise confidential page names**; set `propose.max_catalog_bytes = 0` to turn the catalog off. Because the catalog is part of the request replay key, changing a listed title, alias, or summary makes the next `propose` of the same source a new model call.

`propose` imposes no input size limit of its own: documents of any size are sent whole. When a source file exceeds **128 KiB** of UTF-8, `propose` prints one warning to stderr before sending (noting the source path, size, and that a model with a smaller context window may ignore part of the text without saying so); cached replies print no warning. To enforce a hard input limit, set `budget.input_tokens` in `OCTOPUS_KB_MODEL_POLICY`, which defers larger requests with `oversized_prompt`.

### Model Policy (`OCTOPUS_KB_MODEL_POLICY`)

`propose` sends vault content only to an allowlisted endpoint and model. With `OCTOPUS_KB_MODEL_POLICY` unset, the built-in allowlist permits only `http://localhost:11434/v1` with `qwen2.5:7b-instruct` (`local-small` above). **Setting `OCTOPUS_KB_MODEL_POLICY` replaces the default allowlist.** Include `local-small` in the new policy to keep using the default profile. The example below lists all four profiles.

```bash
export OCTOPUS_KB_MODEL_POLICY='{
  "endpoints": [
    {
      "name": "local-small",
      "base_url": "http://localhost:11434/v1",
      "model": "qwen2.5:7b-instruct",
      "accounting": {
        "byte_bounded": true,
        "per_message_overhead": 8,
        "per_request_overhead": 16,
        "image_cost": 1105,
        "max_image_dimension": 2048
      }
    },
    {
      "name": "local-large",
      "base_url": "http://localhost:11434/v1",
      "model": "qwen2.5:32b-instruct",
      "accounting": {
        "byte_bounded": true,
        "per_message_overhead": 8,
        "per_request_overhead": 16,
        "image_cost": 1105,
        "max_image_dimension": 2048
      }
    },
    {
      "name": "cloud-cheap",
      "base_url": "https://api.deepseek.com/v1",
      "model": "deepseek-flash",
      "accounting": {
        "byte_bounded": true,
        "per_message_overhead": 8,
        "per_request_overhead": 16,
        "image_cost": 1105,
        "max_image_dimension": 2048
      }
    },
    {
      "name": "cloud-strong",
      "base_url": "https://api.anthropic.com/v1",
      "model": "claude-sonnet-5-5",
      "accounting": {
        "byte_bounded": true,
        "per_message_overhead": 8,
        "per_request_overhead": 16,
        "image_cost": 1105,
        "max_image_dimension": 2048
      }
    }
  ],
  "budget": {
    "family": "kb.propose",
    "calls": 32,
    "input_tokens": 50000000,
    "output_tokens": 200000,
    "images": 8,
    "gpu_seconds": 0
  }
}'
```

Policy format:
- `endpoints[]`: allowlisted `(base_url, model)` pairs (trailing `/` on `base_url` is ignored). Each entry must include `accounting` with `byte_bounded: true`, `per_message_overhead`, `per_request_overhead`, `image_cost`, and `max_image_dimension`. Optional `text_f4` (`"observe"` or `"enforce"`) overrides the default PII redaction mode (secrets are always masked; PII defaults to `"observe"` on loopback endpoints and `"enforce"` on remote endpoints). Explicit `null` or non-string `text_f4` values fail closed, and setting `text_f4` inside `config.toml` is rejected (set `text_f4` in `OCTOPUS_KB_MODEL_POLICY` instead).
- **Credential-free endpoint URLs:** `base_url` values in `config.toml`, `OCTOPUS_KB_MODEL_POLICY`, and `ChatClient` must not contain URL userinfo (`user:pass@`) or query parameter names matching the built-in sensitive name check: whole parameter-name tokens split on `_`, `-`, `.`, and camelCase boundaries (case-insensitive) or compacted names matching `key`, `apikey`, `token`, `secret`, `sig`, `signature`, `auth`, `authorization`, `pass`, `passwd`, `password`, `pwd`, `cred`, `creds`, `credential`, `credentials`, `session`, or `cookie`, plus compacted names ending with `token`, `secret`, `password`, `passwd`, or `apikey` (for example, `api_key`, `accessToken`, `password`, `session_id`, `sessionId`, and `accesstoken` are rejected, while `author`, `design`, `api-version`, `keyword`, `monkey`, and single-word `sessionid` are accepted; this name-based check targets common credential parameter names rather than arbitrary query-credential detection). `/chat/completions` is appended to the parsed URL path while preserving any query string. Credential-bearing URLs are rejected at load so credentials never reach HTTP client logs or diagnostics; pass API keys via `api_key_env` instead.
- `budget` (optional): per-request `RunBudget` limits for `kb.propose` (`calls`, `input_tokens`, `output_tokens`, `images`, `gpu_seconds`). A fresh `RunBudget` is instantiated on each `propose` invocation, bounding prompt/output size and in-call retries rather than cumulative spend across separate runs. Omit to use the built-in default budget. Each reported token count must be a nonnegative integer. Missing or invalid counts, including booleans, keep that part of the reservation. A valid count applies even to invalid JSON and cut-off replies. An overrun prevents a schema retry.
- **Served-model equality:** `propose` compares the raw provider-reported response `model` against the requested model and allowlist before any display sanitising (if a provider omits `model`, it defaults to the requested model; explicit `null`, empty, or non-string values fail closed with `served_model_invalid`). A raw served name failing `^[A-Za-z0-9._:/@+-]{1,128}$` (or containing a secret span) fails closed with `served_model_invalid` and receives no allowlist suggestion snippet; the display placeholder `<invalid served model name>` is rejected as a profile or allowlist model value. For valid but different names (e.g., a dated snapshot like `gpt-4o-mini-2024-07-18`), `served_model_mismatch` reports both names and prints a sanitized `OCTOPUS_KB_MODEL_POLICY` snippet.

### Redaction & Credential Protection Boundary

- **Best-effort free-text masking vs. hard protection boundary:** Free-text secret masking in notes is **best-effort and pattern-based**. The actual protection boundary is the **fail-closed model allowlist** plus **exact active-credential scrub and reject**: configured active credentials bound in `secret_scope` (API keys, proxy passwords only for endpoints that use the proxy, and sensitive request headers, length ≥ 8) are masked in outbound prompts (including direct `ChatClient` message copies), diagnostics, and `httpx`/`httpcore` logs (including `exc_info`, `exc_text`, and `stack_info`); `propose` also refuses before sending if `source_path`, `provenance`, `profile_name`, or `model` contains an active credential (without repeating the value), checks the normalized reply before publication or save, and rejects duplicate JSON keys at every nesting level on both fresh and stored replies (checking shadowed values for credentials first and persisting only byte length and SHA-256 on refusal). Any selected model output (live response, cache replay, or late store winner) containing an active credential in raw text or decoded JSON keys and string values is rejected with `model_output_contains_credential` before publishing (no proposal, inbox item, replay copy, new interpretation record, or wiki write; only SHA-256 and byte length are persisted).
- **Exact free-text detection rule:** Bare auth-scheme credentials (`Bearer` / `Basic` / `Token`) match only on the **same line**, with **value length ≥ 8**, and **containing a digit or punctuation** (`[0-9._~+/=-]`); explicit `Authorization` and `Proxy-Authorization` **header values are masked to end of line** (including indented folded continuations after trailing whitespace and a line break). In `enforce` mode, all secret, active-secret, and PII spans are resolved in one sorted merge.
- **Known redaction gaps:** Inline-code continuations (wrapped keys inside backticks) and plain/alphabetic split continuations followed by prose, percent-encoded query parameter names in free-text notes (endpoint URLs at config/policy/client load decode and reject them), short values (known active secrets shorter than 8 characters are ignored for scrubbing to avoid corrupting ordinary text, and bare scheme values shorter than 8 characters are not masked outside headers), and mixed-separator phone formats.

Prompts and response schemas are packaged resources — at runtime `propose` loads `src/octopus_kb_compound/_prompts/propose.md` and `src/octopus_kb_compound/_schemas/llm/propose-response.json` via `importlib.resources` (the repo-root `prompts/propose.md` and `schemas/llm/propose-response.json` are reference mirrors, not read directly at runtime).

---

## Validator Rules (declarative, YAML only)

Rules in `src/octopus_kb_compound/validators/builtins.yaml` + optional user rules in `.octopus-kb/rules.yaml`. **Never** executable Python. v1 primitives:

| Primitive | Fires when |
|---|---|
| `op_count.gt: N` | Total ops > N |
| `any_op_confidence_below: X` | Any op confidence < X |
| `vault_has_canonical_key_for_new_page: true` | `create_page` duplicates an existing canonical identity |
| `proposal_schema_invalid: true` | Proposal fails JSON Schema (runs first, before `applies_to` filter) |
| `new_frontmatter_schema_invalid: true` | `create_page` frontmatter fails PageMeta schema |
| `op_target_outside_vault: true` | Target is absolute, contains `..`, or starts with `.` |
| `op_target_in_forbidden_area: true` | Target under `.octopus-kb/`, `.git/`, `.venv/` |

Worst verdict wins: `reject > defer > downgrade > pass`. Rules tagged `human_overridable: true` can be demoted via `inbox --accept`; hard rejects cannot.

See `docs/validators.md`.

---

## Domain Schema and Typed Graph

Add an optional `.octopus-kb/domain-schema.yaml` to opt a vault into lightweight domain-level governance checks and typed relation edges without changing behavior when the file is absent:

- **Schema & example:** Conforms to `schemas/domain-schema/v1.json` or `schemas/domain-schema/v2.json` (packaged under `src/octopus_kb_compound/_schemas/domain-schema/`). See `examples/domain-schemas/pump-service.yaml`, `examples/domain-schemas/pump-service-v2.yaml`, and the synthetic reference corpus in `eval/corpora/domain-vault/`.
- **Schema v2 additions:** Per-relation `expand` (`true`/`false`, default `false`), top-level `scope_aliases` (normalized NFKC + casefold + whitespace-collapsed alias map without chains or cycles), `mutually_exclusive_scopes` (disjoint groups of at least two distinct canonical scopes), and `trees` (`<entity_type>: {columns: {id, levels, standard, condition, scope}, max_empty_standard_ratio}`). Display values remain unchanged; comparisons use the shared canonical scope form.
- **Fault-tree tables & tree lint (v2 `trees`):** Fault trees are recognized **only at the top level** of pages whose `entity_type` is declared under `trees`: the first qualifying marker `<!-- octopus:tree -->` starting at column 0 (no leading whitespace; trailing spaces/tabs allowed), on the first body line or directly preceded by a blank line, and outside fenced code blocks (```` ``` ```` / `~~~`) and CommonMark HTML blocks of types 1–5 (`<pre`/`<script`/`<style`/`<textarea`, `<!--`, `<?`, `<!X`, `<![CDATA[`). Markers or tables inside list items, blockquotes, or indented blocks are not recognized. Top-level fences and HTML blocks (0–3 leading spaces, no prefix) close on their matching delimiter or EOF; nested list/quote/indented fences and HTML blocks close on a matching delimiter (after stripping leading whitespace and `>`) or at the first non-blank column-0 line not starting with `>` (known limitations: a 1–3 space fence line without a prefix that CommonMark would assign to a list item is treated as a top-level fence, list/quote fences end at the first column-0 line not starting with `>`, and page bodies are split by the existing vault reader so U+000C, U+0085, and U+2028 act as line boundaries for tree recognition). After the marker and zero or more blank lines, the header, separator, and at least one data row must follow directly and consecutively with every table line starting with `|` at column 0; the table ends at the first blank line or EOF, and any non-blank intervening or malformed table line (including indented lines or rows missing leading `|`) fails with `DOMAIN_TREE_PARSE_ERROR`. Limits: ≤ 2,000 rows, ≤ 30 columns including extra columns, ≤ 2,000 chars per header, separator, or data cell. Each declared column must match exactly one normalized header; cells split on unescaped pipes outside code spans, trim, and unescape `\|`; row `id` is unique and case-sensitive; first cause level must be non-blank with no interior gaps and no implicit row-above inheritance. The `scope` cell holds one single scope (canonicalized) or is empty (universal) — there is no multi-scope cell grammar in this version. Domain lint emits `DOMAIN_TREE_PARSE_ERROR` (error; at most one per malformed tree with no other tree findings), `DOMAIN_TREE_EMPTY_STANDARD` (warning; once per tree when empty-standard ratio exceeds `max_empty_standard_ratio`), and `DOMAIN_TREE_STANDARD_CONFLICT` (warning; linear grouping by normalized cause tuple and condition across overlapping canonical scopes, capped at 50 per tree with exact omitted count). Trees do not alter `export-graph` or `neighbors` output.
- **Deterministic graph queries (`octopus-kb graph ...`):** Run live from the vault through `domain_index` (never reading export directories); require `.octopus-kb/domain-schema.yaml` (exit `2` when absent; v1 schemas run with empty alias/group maps and expansion disabled).
  - `octopus-kb graph resolve <query> --vault <v> [--scope S] [--variant V] [--json]` (schema: `schemas/cli/graph-resolve.json`): Matches identity-valid participating pages by exact `entity_id` or NFKC+casefold exact title/alias (duplicate `entity_id` reports `ambiguous` with `duplicate_entity_id`, exit `1`), applies `--scope` and `--variant` filters before deciding ambiguity (recording one exclusion reason per page with precedence `scope_invalid` > `scope_mismatch` > `variant_mismatch`), and expands 1 hop along deduplicated valid outgoing `expand: true` edges only when a unique match survives. Exits `0` on a unique match, `1` on no match or ambiguity, `2` on invalid input, missing/invalid schema, or limit/budget exceeded.
  - `octopus-kb graph traverse <start> --vault <v> [--max-hops N] [--relation-type T ...] [--direction out|in|both] [--json]` (schema: `schemas/cli/graph-traverse.json`): Resolves `<start>` uniquely (hop 0) and runs bounded BFS (`--max-hops` `1..5`, default `2`; `--direction` `out|in|both`, default `out`; repeatable `--relation-type` union over declared types). Returns nodes ordered by `(hop, path)`, original deduplicated typed edges ordered by `(discovery_hop, dedupe_key)`, and `cycles_detected` (deterministic DFS back-edge count in the discovered directed subgraph; self-loops count while diamond convergence and reverse inspection under `both` do not). Exits `0` when executed, `1` on missing/ambiguous start, `2` on invalid input, undeclared relation type, missing/invalid schema, or limit/budget exceeded.
  - `octopus-kb graph step-tree <tree> --vault <v> [--scope S] [--ruled-out X ...] [--confirmed X ...] [--json]` (schema: `schemas/cli/graph-step-tree.json`): Selects a valid fault-tree page by exact visible vault-relative path or unique C1 entity match (never opening arbitrary caller paths), validates all `--ruled-out` and `--confirmed` tokens against the original tree before pruning (`--ruled-out` prioritizes exact case-sensitive row `id` then normalized whole cause; `--confirmed` matches normalized whole causes only; same normalized cause in both is a contradiction exiting `2`), prunes rows in mutually exclusive scopes (keeping universal and out-of-group rows), and returns complete remaining path counts and first-level cause groups (in first-appearance order) with bounded leaf standards and row details. Exits `0` when executed (including `0` remaining paths), `1` on missing/ambiguous selection, `2` on invalid input/tokens/tree or limits exceeded.
  - **MCP read-only graph tools:** `kb_graph_resolve(vault, query, scope=None, variant=None)`, `kb_graph_traverse(vault, start, max_hops=2, relation_types=None, direction="out")`, and `kb_graph_step_tree(vault, tree, scope=None, ruled_out=None, confirmed=None)` return the exact CLI `--json` payloads, resolve the vault per request via `resolve_vault`, and strictly validate raw JSON argument types and bounds (`query`/`start`/`tree`/`scope`/`variant` strings ≤ 500 chars kept literally without JSON coercion, `max_hops` integer `1..5`, `relation_types`/`ruled_out`/`confirmed` lists ≤ 50 items of ≤ 500 chars, whole argument mapping ≤ 64 KiB) with bounded one-line tool errors and no input or vault-content echo. The pre-coercion dispatch adapter relies on FastMCP internal tool-manager hooks (`_tool_manager`, `fn_metadata.convert_result`) and runs a startup compatibility check (`verify_fastmcp_adapter_compat`); `mcp/pyproject.toml` declares `mcp>=1,<2`, while protocol compatibility in this release is verified against `mcp==1.30.0` (other `1.x` releases are not separately verified).
  - **Non-UTF-8 titles:** Page titles that cannot be encoded as UTF-8 (such as YAML escaped lone surrogates) are replaced by the page's vault-relative path (or `<unencodable>` fallback) in graph query JSON and text output instead of raising serialization errors.
  - **Index, execution, and output limits:** Index limits (≤ 20,000 participating pages, ≤ 200,000 raw relation entries before validation/dedup), per-query execution limits (≤ 5,000 distinct candidate/visited pages, ≤ 20,000 examined candidate edges before filtering, ≤ 2,000 tree rows examined), and shared output presentation budget (≤ 200 detail items total and ≤ 256 KiB compact UTF-8 JSON across all nested `{items, total, truncated}` collections; mandatory aggregates are always computed completely before presentation). Note that these limits apply after the existing vault reader has loaded its view; no whole-vault memory ceiling is claimed.
- **Lint (`octopus-kb lint <vault>`):** Composes domain findings after core findings at the CLI boundary (`lint_pages`, `validate`, `apply`, `vault-summary`, and `propose` do not read the domain schema). Use `--domain-only` to run only domain checks (exits `2` if no schema exists) and `--fail-on {any,error}` (`error` treats domain warnings as non-fatal while core findings remain errors).
- **Graph & neighbors:** When a domain schema is present, `export-graph` and MCP `kb_export_graph` project validated domain fields onto identity-valid page nodes, append deduplicated typed relation edges after existing wikilink/alias edges, and record `domain_schema` (`version`, `domain`, `sha256`) in `manifest.json`. `neighbors` and MCP `kb_neighbors` append `via: "relation"` entries (`relation_type`, plus deduplicated edge `count` on inbound rows).
- **Wiki export header materialization (`export-wiki --materialize {none,header}`):** Precedence is CLI `--materialize` > `[export] materialize` in `.octopus-kb/config.toml` (`schemas/config/v1.json`, mirrored at `src/octopus_kb_compound/_schemas/config/v1.json`) > `none`; MCP `kb_export_wiki` honors the config without changing its signature. `none` leaves the existing v0.8.0 export path untouched (even when a domain schema is absent or malformed). `header` loads the domain schema and builds the live index before creating `--out` (exiting `2` / MCP tool error if missing, invalid, if exported bytes diverge from the indexed view, or if an identity-valid page's frontmatter cannot be split consistently), rewrites images in the original body first using the parser-consistent frontmatter boundary, and inserts a deterministic blockquote block (`entity_type`, `entity_id`, `component`, `variant`, `applies_to`, `aliases`, `negative_constraints`, and deduplicated valid outgoing `<relation_type>: <target title>` lines targeting exported pages) after the closing frontmatter delimiter on identity-valid pages using single-pass Markdown/HTML escaping while preserving raw frontmatter, body bytes, and original line endings (including LF, CRLF, CR, and Unicode `splitlines()` closing-delimiter boundaries).
- **Error handling:** A malformed or unsafe `.octopus-kb/domain-schema.yaml` (symlink, hard link, non-regular file, YAML anchors/aliases, limit violations, unknown or invalid keys, or v2-only keys in a v1 schema) fails with a bounded one-line error without echoing file content: core CLI commands (`lint`, `export-graph`, `neighbors`, `graph`, `export-wiki --materialize header`) exit `2`, the MCP CLI wrapper exits `1` with JSON stderr, and the MCP server returns a tool error while continuing to serve subsequent requests.

**Known boundaries (v0.8 Phase 1):**

- **Unparseable frontmatter pages:** Pages whose YAML frontmatter fails to parse have empty metadata (`entity_type` is absent) and do not participate in domain checks.
- **Orphan page detection:** Core `ORPHAN_PAGE` checks only inspect Markdown body wikilinks; pages connected solely through frontmatter `relations` may still report `ORPHAN_PAGE`.
- **Internal symlink aliases:** Page identity is keyed by literal vault-relative path. If a vault-internal symlink exposes the same file carrying an `entity_id` at two paths, both paths are treated as a duplicate `entity_id` (`DOMAIN_DUPLICATE_ENTITY_ID`) and neither page is identity-valid.
- **No-schema compatibility boundary:** Byte-identical v0.7.0 compatibility applies whenever absence of `.octopus-kb/domain-schema.yaml` can be established; inspection errors such as a regular file named `.octopus-kb` (`ENOTDIR`) are reported as domain-schema load errors.

---

## Agent Skill Integration

### Claude Code

1. Copy or reference `skills/kb/SKILL.md` (opinionated SOP, not a menu).
2. Optional: install the PreToolUse grep guard — see `docs/hooks/claude-code-pretooluse.md`. It reminds agents to run `retrieve-bundle` before grepping `wiki/` or `raw/` by checking a marker file that `retrieve-bundle` touches.
3. Sample `settings.json` under `examples/.claude/`.

### Codex / others

Point your skill directory at `skills/kb/SKILL.md` and use recipes in `skills/kb/recipes/`.

The skill tells agents:

- Before `Grep`/`Read` on `wiki/` or `raw/` → run `retrieve-bundle`.
- Before creating a page/alias → run `lookup`.
- Before editing a page → run `impacted-pages`.
- To ingest a raw source → `propose` then `validate --apply`.
- Weekly → `inbox --list` to triage.

---

## Vault Layout

```
my-vault/
├── AGENTS.md              # schema anchor (operator SOP)
├── wiki/
│   ├── INDEX.md           # navigation hub
│   ├── LOG.md             # maintenance trail
│   ├── concepts/          # synthesized knowledge pages
│   ├── entities/          # canonical graph nodes
│   ├── comparisons/       # A-vs-B pages
│   └── timelines/         # chronological pages
├── raw/                   # immutable evidence (raw sources)
├── .octopus-kb/
│   ├── config.toml        # LLM provider profiles
│   ├── rules.yaml         # (optional) user validator rules
│   ├── proposals/         # LLM-proposed diffs
│   ├── deferred/          # propose-stage deferred requests (policy/budget)
│   ├── audit/             # stateful per-proposal record (pending→applied|rolled_back)
│   ├── inbox/             # deferred proposals awaiting human review
│   ├── rejections/        # rejected proposals with reason / rule_id
│   ├── txn/               # in-flight apply transaction workspace
│   └── staging/           # delivery-envelope staging area (ingest-envelope)
```

`examples/minimal-vault/` and `examples/expanded-vault/` ship as reference shapes.

---

## Design Principles

- **Curation over extraction.** The wiki is a persistent synthesis layer, not disposable RAG context.
- **Decisions over data.** CLI returns canonical identity, ordered bundles, next-command hints — not grep-style match lines.
- **Deterministic gates, LLM proposals.** LLMs propose; declarative rules decide; humans see exceptions.
- **Never trust LLM provenance.** `source.sha256` and `prompt_version` computed locally, always.
- **Audit-first commit.** Pending audit written *before* file replacements. Crash recovery reads the pending audit as authoritative.
- **No vendor lock-in.** OpenAI-compat HTTP only. Swap providers by editing `config.toml`.

---

## Release History

| Version | Focus | Tests |
|---|---|---|
| 0.6.0 | Deterministic eval harness | 200 |
| 0.5.0 | Propose / validate / inbox / recover loop | 180 |
| 0.4.0 | Skill shelf + decision-level JSON outputs + PreToolUse hook | 129 |
| 0.3.0 | PageMeta JSON Schema + validate-frontmatter | 104 |
| 0.2.1 | Remediation batch (atomicity, rollback, alias dedup) | 85 |
| 0.2.0 | Operator CLI expansion + metadata & lint model | 70 |
| 0.1.0 | Initial scaffold | — |

See `CHANGELOG.md` and `docs/roadmap.md` for details.

---

## Docs

- `docs/roadmap.md` — release-by-release roadmap
- `docs/architecture.md` — operating model and layer boundaries
- `docs/validators.md` — rule chain primitives reference
- [docs/recovery.md](docs/recovery.md) — manual transaction recovery, legacy/orphan refusals, and `legacy-quarantine/` procedure
- `docs/benchmarks/v1.md` — v1 deterministic benchmark
- `docs/hooks/claude-code-pretooluse.md` — grep-guard hook install
- `docs/production-vault.md` — adopt the framework in an existing vault
- `CONTRIBUTING.md` — contribution workflow

---

## Phase 1c vault ingress

These settings come from the deployment, not from a request:

| Setting | Meaning |
|---|---|
| `OCTOPUS_KB_VAULTS` | JSON map of `vault_id` to `{"root", "allowed_access_labels"}`. When it is set, every path is resolved with `realpath` and must stay inside a configured root. Unset keeps single-vault CLI behaviour. |
| `OCTOPUS_KB_ALLOW_UNMAPPED` | Set to `1` only for trusted local MCP use when `OCTOPUS_KB_VAULTS` is unset. Without it, MCP server mode warns and refuses to start. The plain CLI does not read this flag and keeps working. |
| `OCTOPUS_KB_TENANT` | Deployment tenant. It is not taken from an envelope. |
| `OCTOPUS_KB_APPROVAL_KEYS` | JSON map of `key_id` to a base64 Ed25519 public key. Pins trust locally. This process does not fetch the parser's key route to decide what to trust. |
| `OCTOPUS_KB_MODEL_POLICY` | Optional JSON policy and budget for `propose`. Unset keeps the local default endpoint and a wide `kb.propose` budget. |

MCP `kb_ingest` automatically detects `zh` or `en` from the supplied Markdown, just like `ingest-file` and `ingest-url`. Python callers can override detection with `tools.ingest(..., lang="zh")`.

`kb_ingest_envelope` stages delivery parts and activates one revision with compare-and-swap. Reads (`lookup`, `retrieve-bundle`, `neighbors`, `export`, and `lint`) use the active revision only. Provenance is taken from the activation record that matches the pointer. A page with no matching record is `unledgered`.

An identical replayed `propose` returns the stored proposal with `replayed: true` and does not call the transport. A different body under the same id is still a collision.

Write paths (`validate --apply` and `inbox --accept`) require valid lineage and may require approval, depending on the activation authority (for example, reviewer-approved vs verifier-attested activation), when a proposal's source is parser-managed (from an activated revision under `.octopus-kb/revisions/`); unledgered local sources, `migrate`, and the other legacy mutation commands stay ungated and are reported `unledgered`.

> **Known limitation (Gov-auth, frozen per D1):** A signed `publish` approval that activates a revision also authorizes applying proposals derived from that revision, and approval verification checks `expires_at` without checking `issued_at`. Hardening this scope is deferred until after v0.8.

## Status

0.6.1 (Unreleased): safety & installability hardening (single open transaction, guarded writes, wheel packaging, pure dry `validate`, `.octopus-kb/rules.yaml`, D5 redaction, and contract fixes) on top of the 0.6.0 deterministic core, agent decision CLI, rule-gated LLM propose loop, and eval baseline.

Contributions welcome. Issues and PRs on the upstream repo.

### Retrieval query modes

The positional query is a whole string, not a natural-language or multi-keyword search: titles use normalized substring matching, aliases normalized equality, and bodies contiguous case-insensitive matching. Existing query calls, proposal retrieval, and MCP signatures keep their behavior.

For explicit same-page conditions, repeat `--term` (default `--match all`):

```sh
octopus-kb retrieve-bundle --term 生态位 --term 工程 --vault . --json
octopus-kb retrieve-bundle --term "vector store" --term 召回 --match any --vault . --json
```

Do not mix positional query and `--term`; `--match` requires terms. Terms retain internal spaces and are not automatically split. Each condition may match a concept's title, alias, or body; all requires every condition on the same page, while any sorts by distinct term coverage then path. Raw sources match terms in their bodies only and are not automatically proven sources of the concepts.

Term-mode JSON adds paired `terms`/`match` metadata and `reason: term_match`; `query` is a display string joined with spaces. Upgrade strict schema consumers before enabling this mode. The Python API is `build_retrieval_bundle(vault, terms=["生态位", "工程"], match="all")`. MCP retains its existing single-query interface.

Skills should check the verified CLI's `retrieve-bundle --help`, extract core terms, and fall back to separate single-term queries on older versions. Retrieve comparison topics separately rather than requiring them on one page. Schema/index alone are navigation, not topic evidence; zero concept matches are not proof that the vault lacks relevant knowledge. `lookup` resolves known terms; `neighbors` expands a known page path.

The token estimate is character-based. Trimming removes raw sources before entities; retained schema/index/concepts may still exceed `--max-tokens`. Legacy raw-source selection and legacy match reasons remain unchanged.
