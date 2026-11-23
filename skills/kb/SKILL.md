---
name: kb
description: Operating procedure for octopus-kb knowledge bases. Use this skill EVERY TIME you are asked to find, edit, or explain information in a vault under `wiki/` or `raw/`. Grep is forbidden until you have run retrieve-bundle.
---

# Operating Procedure

## 0. 执行前预检

执行任何知识库操作前，先读取并遵循[统一预检规则](references/runtime-preflight.md)。
即使本技能被单独调用，也必须先确定工具调用方式与知识库路径。
同一任务中已有有效验证记录时直接复用；下文的 `octopus-kb` 均替换为已验证的调用前缀，
命令工作目录使用知识库绝对路径，不假定全局安装、当前目录或激活状态。

## 查询选择与兼容

完成执行前预检后，检查已验证调用前缀的 `octopus-kb retrieve-bundle --help`，确认是否有 `--term` 和 `--match`；同一任务复用检查结果。用户完整问题用于组织回答，不直接当成关键词组合查询。

- 提取核心术语、专名或固定短语。单个术语用 `octopus-kb retrieve-bundle "RAG" --vault . --json`。旧入口是整串匹配：标题去空格/标点后子串、别名归一化精确匹配、正文连续子串；不会自动分词。
- 同一页需满足多个条件时，用 `octopus-kb retrieve-bundle --term 生态位 --term 工程 --vault . --json`，默认 `all`；每个 `--term` 保留内部空格，不拆分中文整句。query 与 --term 不可混用。
- 需要扩大召回时明确加 `--match any` 并说明放宽条件；不得把 all 零命中静默降级为 any。
- 比较不同主题时分别检索，按页面路径去重并保留各次查询归属；不同页面各有一个词不满足同页 all。
- 旧版本无 --term 时分别检索核心术语，再阅读核对条件；现有 MCP 工具仍使用单个整串 query，不传入新的 CLI 参数。
- `concepts=[]` 只代表没有匹配概念页；schema/index 是导航，不作为主题已命中的证据。可读索引换用库内术语；缺口须明确说明。
- `lookup` 解析已知术语或别名；`neighbors` 接受已知页面相对路径扩展关联，均不是多关键词检索的替代品。
- 新模式 raw_sources 是正文直接命中，不代表它与概念页之间已验证的来源关系。旧模式 raw_sources 可能包含其他材料，引用前仍须核实。
- `--max-tokens` 是字符估算预算，先裁 raw_sources，再裁 entities；保留 schema/index/concepts 后仍可能超出预算。

## Workflow

1. Before any Grep or Read on `wiki/` or `raw/`, run:
   `octopus-kb retrieve-bundle "{核心术语或固定短语}" --vault . --json`
   Read pages in the returned order: schema → index → concepts → entities → raw_sources. Stop when you have enough context.

2. Before creating a new page or alias, run:
   `octopus-kb lookup "{term}" --vault . --json`
   If `canonical` is non-null and `ambiguous` is false, reuse that page.

3. Before editing an existing page, run:
   `octopus-kb impacted-pages "{page_path}" --vault . --json`
   Your edit must stay consistent with the returned impacted set.

4. To understand a page's graph context, run:
   `octopus-kb neighbors "{page_path}" --vault . --json`

5. To lint before finishing, run:
   `octopus-kb lint . --json`
   Fix every `DUPLICATE_CANONICAL_PAGE`, `CANONICAL_ALIAS_COLLISION`, `SCHEMA_INVALID_FIELD`, and `SCHEMA_MISSING_FIELD`.

6. To ingest a raw source into the KB:
   `octopus-kb propose raw/<file> --vault . --json`
   `octopus-kb validate .octopus-kb/proposals/<id>.json --vault . --apply --json`

7. At least weekly, triage deferred proposals:
   `octopus-kb inbox --vault . --list --json`
   `octopus-kb inbox --vault . --review <id> [--accept | --reject --reason "..."] --json`

8. If a `validate --apply` run is interrupted, recover before retrying:
   `octopus-kb recover <proposal_id> --vault .`

## Forbidden

- Grep on `wiki/**` or `raw/**` without first running `retrieve-bundle`.
- Creating a concept page without first running `lookup`.
- Editing a page without first running `impacted-pages`.
- Pasting raw page bodies into prompts. Use `retrieve-bundle` JSON output.

## Why

`retrieve-bundle` 按知识库约定组织导航与匹配页面，便于先复用 wiki 再核实原始材料。命中数量和相关性取决于查询及库内内容，不保证固定页数或语义理解。
