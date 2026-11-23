# kb-retrieve

Retrieve the ordered evidence bundle for a task before reading or grepping vault content.

Command:

```bash
octopus-kb retrieve-bundle "RAG operations" --vault . --json
```

Example input:

```text
Find the canonical page for RAG operations and summarize the relevant context.
```

The question above is the task; the command extracts its core phrase, `RAG operations`. This is whole-string matching, not natural-language search.

For a same-page conjunction (only after `retrieve-bundle --help` confirms support):

```bash
octopus-kb retrieve-bundle --term RAG --term operations --match all --vault . --json
```

Use explicit `--match any` to broaden recall, never as a silent fallback. On older CLIs, query each term separately and verify conditions when reading. For cross-topic comparisons, retrieve each topic separately and deduplicate paths while preserving query attribution. `lookup` resolves a term; `neighbors` takes an existing page path. Schema/index alone do not prove topic hits. `--max-tokens` estimates characters and may remain exceeded after raw/entity trimming.

Output stub (legacy query):

```json
{
  "query": "RAG operations",
  "bundle": {
    "schema": ["AGENTS.md"],
    "index": ["wiki/INDEX.md"],
    "concepts": [{"path": "wiki/concepts/RAG Operations.md", "title": "RAG Operations", "reason": "title_match"}],
    "entities": [],
    "raw_sources": []
  },
  "warnings": [],
  "token_estimate": 120,
  "next": ["octopus-kb impacted-pages \"wiki/concepts/RAG Operations.md\" --vault \".\""]
}
```
