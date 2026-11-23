# 多关键词检索实施与评审记录

日期：2026-11-23。结论：已实施，独立评审 PASS，未提交或推送。

依据：[终案](2026-11-22-retrieval-query-final-plan.md)。

## 交付内容

- CLI 增加可重复 `--term` 和 `--match all|any`，默认 all；Python 公共入口支持对应关键字参数。
- 整串 query 与 terms 互斥；空词、纯符号、错误组合给出参数错误。旧 query 模式继续原有行为。
- 新模式支持同页跨标题、别名、正文满足条件；any 按不同词项覆盖数、路径排序；不自动分词，不静默降级。
- 新模式 raw 按正文词项筛选，直接匹配使用 term_match；terms/match 成对输出并同步 JSON Schema。
- 两个共享技能、检索 recipe 和 README 对齐新旧能力、零命中解释、预算限制及 MCP 兼容方式。
- 未更改现有 MCP 签名、提案调用方式、其他智能体的技能安装目录或用户 vault。

## 验证证据

代码修改前：已有检索与技能测试 10 passed。新增能力测试先得到 17 failed / 14 passed，失败原因包括 Python 不接受 terms、CLI 不识别 --term，确认覆盖实际能力缺口。

最终完整回归命令：

```sh
PYTHONPATH=src:mcp .venv/bin/python -m pytest tests mcp/tests -q
```

结果：**339 passed，18.34 秒**。包含主项目与 MCP 测试。git diff --check 通过。

测试使用真实临时 Markdown 知识库、公开 Python 函数、CLI main 及独立 CLI 模块进程。覆盖同页分散词、跨字段命中、跨页不满足 all、英文短语与分散词干扰、中文旧行为、别名、去重、非法参数、原始材料筛选、导航独立返回、预算裁剪与 JSON Schema。recipe 中两条真实命令也已执行验证。

## 独立评审

评审者：独立子智能体 `/root/retrieval_solution_review`，Astra / medium，只读评审。

首轮：功能 PASS；指出 any 排序样例中覆盖数排序恰好与路径顺序一致，防回归力度不足。已修改概念和 raw 的样例，让单词命中页路径先于双词命中页，预期仍要求双词命中优先；并加入英文短语分散干扰页。

最终独立复审命令：

```sh
PYTHONPATH=src:mcp .venv/bin/python -m pytest -q -p no:cacheprovider \
  tests/test_retrieve.py tests/test_mcp_contract_snapshot.py \
  tests/test_propose.py tests/test_skill_assets.py mcp/tests/test_tools.py
```

结果：**44 passed，5.53 秒；最终 PASS，无阻断问题。** 评审确认排序缺口关闭、all 不静默放宽、旧查询回归与真实 recipe/CLI 进程验证通过。

## 范围与限制

- 不是语义搜索，不新增中文分词、同义词或向量检索。
- max_tokens 仍是原有字符估算与软裁剪，保留页可能继续超限。
- 为保持兼容，旧模式 raw 收集及旧匹配理由保留；MCP 仍使用旧 query 接口。
- 既有未提交的 inbox、架构说明等无关修改未被改写。README 仅追加本次说明并修正整句检索示例，保留原有内容。
- 本次修改仅在当前工作区；没有安装到其他智能体技能库，没有 commit 或 push。
