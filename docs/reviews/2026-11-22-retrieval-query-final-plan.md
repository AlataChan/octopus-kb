# 多关键词检索终案

日期：2026-11-22。状态：2026-11-23 已实施，完整回归与独立评审通过，尚未提交或推送。

本方案经独立 Astra / medium 子智能体复核，由主智能体收敛接口与实施边界。方案定稿当日仅新增本文件；用户随后授权实施与独立复审，结果见 [实施评审记录](2026-11-23-retrieval-query-implementation-review.md)。

## 结论

同时修正共享技能的查询指引，并为检索器新增显式词项模式。保留现有整串查询行为，不自动按空格切分，不引入中文分词、语义搜索或向量依赖。

只改某个 vault 的 AGENTS.md 会让其他库继续踩坑；只改共享技能可以缓解整句漏召回，却不能提供同一页满足多个条件的确定性检索。共享技能与通用检索接口应一起补齐。

## 已核实的现状

本地 main HEAD：`9f51dfce59985faf3f8eb142f43100a992ffedd6`。`retrieve.py` blob：`24b40799fa1171ef0075cc62b97dbe6a8944581d`。工作区存在其他既有改动。

- `src/octopus_kb_compound/retrieve.py::_matching_concepts`：整串查询；标题归一化后子串匹配，别名归一化后精确匹配，正文大小写折叠后连续子串匹配。
- `src/octopus_kb_compound/links.py::normalize_page_name`：去空格、标点等，因此有空格不必然零命中。
- `skills/kb/SKILL.md`、`skills/kb-retrieve/SKILL.md`、`skills/kb/recipes/kb-retrieve.md`：直接传入 task/question，指引与实际匹配能力不一致。
- `src/octopus_kb_compound/propose.py`：用 raw_title 调用检索。自动切空格会改变提案的上下文选取。
- `mcp/octopus_kb_mcp/tools.py`：调用同一检索函数；工具签名另有快照契约。
- bundle 独立选取 schema/index，概念零命中不等于整个 bundle 为空。

## 最终接口

旧入口保持：

```sh
octopus-kb retrieve-bundle "RAG Operations" --vault . --json
```

新增入口：

```sh
# 默认 all：同一页须满足全部词项
octopus-kb retrieve-bundle --term 生态位 --term 工程 --vault . --json

# 显式 any：满足任意词项
octopus-kb retrieve-bundle --term 生态位 --term 工程 --match any --vault . --json

# 一个词项可以是含空格的固定短语
octopus-kb retrieve-bundle --term "vector store" --term 召回 --vault . --json
```

规则固定如下：

1. 位置参数 query 与可重复的 `--term` 二选一；两者都没有或混用，返回明确参数错误。
2. `--match all|any` 只用于词项模式；未给出时，词项模式使用 all。整串模式不接受该参数。
3. 每个 `--term` 是一个完整词项，内部空格不切分。拒绝空白及归一化后为空的输入。去除首尾空白后，完全相同的词项去重；不按去标点的名称键合并不同正文短语。
4. Python 函数增加仅限关键字的 terms、match 参数，并允许省略 query；保留现有 `(vault, query, *, max_tokens, store)` 的所有合法调用。Python 与 CLI 使用相同校验和匹配逻辑。
5. 默认 query 分支的返回字段、命中、reason、排序和裁剪行为保持。提案与现有 MCP 调用继续走该分支。

## 匹配与结果契约

概念页中，每个词项沿用既有单词项规则，分别检查标题、别名、正文。同一页可在不同字段满足不同词项。all 要求全部词项满足；any 要求至少一个满足。all 按路径排序；any 按命中不同词项数降序，再按路径排序。不要将 all 零结果自动降级成 any。

词项模式下，raw_source 只在正文上采用同样的 all/any 条件，无论是否存在概念命中都执行筛选。这样不会因为命中一个概念就带回全部原始材料。raw 的直接词项命中不能冒充它与某概念之间的来源关系。

实体仍从已命中概念的现有关系扩展。bundle 仍按 schema → index → concepts → entities → raw_sources 排列；列表按页面路径去重。

词项直接命中的概念和 raw 使用新增 `reason: term_match`。JSON Schema 的 reason 枚举同步扩展；现有 reason 值不改。新模式额外返回 `terms` 数组与 `match` 字符串，二者必须成对出现。顶层 query 保留为字符串，以 `" ".join(terms)` 供展示；真实词项边界以 terms 为准，不反向解析 query。旧模式不输出这两个新字段。同步检查并更新仓库内依赖该结构的类型、schema 与消费者；外部严格校验者须升级契约后再启用新模式。

预算沿用现有字符估算与 raw → entities 裁剪顺序，不承诺硬上限，不增加默认 top-k。文档明确 schema/index/concepts 保留后可能仍超过 max_tokens。

## 共享技能的统一工作流

1. 完成已有执行环境预检，再确认所用 CLI 的 `retrieve-bundle --help` 是否支持新参数；同一任务复用检查结果。
2. 用户完整问题保留为回答任务，检索时提取核心概念、专名或固定短语。
3. 单个已知术语/名称使用旧入口；确实要求同页联合条件时使用词项 all。
4. 多主题比较分别检索各主题，按路径去重并保留查询归属；不要用同页 all 代替跨页综合。
5. 需要扩大召回时明确使用 any 并交代放宽条件，不静默降级。旧版本没有新参数时，分别查询术语，再在阅读阶段核对条件。
6. 区分导航页返回与主题证据命中。概念零命中时可读索引、调整为库内术语，并保留检索缺口。
7. lookup 用于已知术语身份解析，neighbors 用于已知页面路径的关联扩展；两者不宣传为多关键词搜索。
8. 移除“固定返回 5 页”等无依据承诺。README 中整句检索示例同步改成实际支持的输入。

## 实施文件范围

- `src/octopus_kb_compound/retrieve.py`：双模式校验、词项匹配、排序、新模式 raw 筛选与结果元数据。
- `src/octopus_kb_compound/cli.py`：参数定义、互斥校验与传参。
- `schemas/cli/retrieve-bundle.json`：新模式元数据及 term_match。
- `skills/kb/SKILL.md`、`skills/kb-retrieve/SKILL.md`、`skills/kb/recipes/kb-retrieve.md`：统一检索步骤及旧版本兼容。
- `README.md`：修正示例，说明匹配边界。
- `tests/test_retrieve.py`、`tests/test_skill_assets.py` 及必要的契约测试：实际入口覆盖和技能示例校验。

实施前核对上述文件的最新差异，不覆盖既有未提交内容。若发现其他消费者，限定为新模式适配所必需的更新并在交付时列明。

## 验收条件

1. 旧模式：英文含空格标题、中文标题归一化、别名、连续正文、分散正文的既有语义保持；原有检索、提案及 MCP 契约测试通过。
2. 临时 vault 包含：双词散落同页、标题与正文各一词、词项分布于不同页、无关页。all 仅收前两种；any 覆盖更多页并按不同词项命中数稳定排序。
3. 中文无空格整句不会自动分词，含空格英文短语不会被自动拆开；词项去重不抹掉正文标点/空格差异。
4. 有概念、无概念两种情况下，无关 raw 均不会混入新模式；raw 只有正文直接匹配理由，不伪造概念来源关系。
5. schema/index 独立返回；零主题命中、低预算、保留页仍超预算的行为明确且通过 JSON Schema；新模式元数据完整可复现。
6. CLI 与公开 Python 函数均覆盖：缺少查询、混用 query/terms、仅给 match、空白和纯符号词项等错误。
7. 通过真实 CLI 和公开 Python 入口执行，不仅测试内部匹配函数。共享技能示例可执行；旧版 fallback 不调用不存在的参数。

以上为方案制定时确定的验收标准；实施后的测试与评审证据见实施评审记录。

## 明确留待后续

- 旧模式有概念即收全部 raw 的行为及旧 reason 的准确性，独立迁移，避免此次静默改变既有输出。
- MCP 新参数公开与签名升级，独立评估；此次保证旧 MCP 调用兼容。
- 中文自动分词、同义词扩展、向量/语义检索、复杂相关性权重、硬 token 预算，不纳入本次。
- 不修改任何用户 vault 的私有规则，不自动发布到本机其他智能体的技能安装目录。
