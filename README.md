# TraceLens

**TraceLens 是基于开源 [Tracedown](https://github.com/nbn07/agent-tracedown) 二次开发的 Agent 故障诊断与回归测试平台。** 它把历史故障转成可重复执行的测试，让团队在发布前发现旧问题是否重现。

[运行退款示例](#运行退款示例) · [根因定位](#根因定位与乱序重算) · [模型熔断](#模型超时与规则降级) · [故障聚类](#故障聚类的取舍) · [查询优化](#查询与存储开销) · [评测数据](benchmark/readme/results.json)

## 为什么做二次开发

假设退款助手查到了两份政策。旧政策写着退 120 元，新政策写着退 80 元。查询工具调用成功，助手却选了排在第一位的旧政策。原版 Tracedown 能记录每一步的输入输出，沿数据流追查错误来源，归并同类故障，还能回放这次失败，尝试不同修法。

这次修好后，下次换模型、改提示词或调整检索排序，怎样确认助手不会又退错钱？故障越多，逐条挑选历史记录、准备输入、对比两个版本就越费力。**TraceLens 为每组故障自动生成一条回归用例，保留来源链路，再用相同输入交替运行新旧版本。** 开发者提供业务断言和工具替身，接入检查的 CI 根据整套用例的结果决定是否放行。

![上游采集 Trace、定位根因并归档故障。TraceLens 从故障生成用例，分别执行新旧版本，综合评测后决定是否拦截发布。](benchmark/readme/workflow.svg)

回归用例的质量取决于诊断和分组。漏掉一次工具超时，系统就可能找错根因。把两类错误合成一组，发布前就可能少测一种故障。因此，二次开发也改进了原有的链路分析、故障聚类和回放机制。

## 运行退款示例

[示例脚本](examples/release_gate.py)用本地数据模拟政策查询，无需模型密钥或真实账单服务。两版拿到同一份政策列表，判断标准是 `amount == 80`。把修复版和旧版交换位置，就能验证同一个用例能否拦住回退。

![第一次检查由 120 元修正为 80 元，三轮均通过，退出码 0。交换版本后，候选版三次都退 120 元，检查失败，退出码 1。](benchmark/readme/refund.svg)

准备 Python 3.10 或更高版本。以下命令从本仓库安装 SDK 和服务端，命令行工具沿用上游的 `tracedown` 名称。

**终端一**　下载源码并创建虚拟环境。

```bash
git clone https://github.com/wodeman/TraceLens.git
cd TraceLens
python -m venv .venv
```

在 PowerShell 中执行 `.\.venv\Scripts\Activate.ps1`，在 macOS 或 Linux 中执行 `source .venv/bin/activate`。激活环境后运行以下命令。服务使用内存数据库，关闭后会清空本次演示数据。

```bash
python -m pip install -e ./sdk/python -e ./server
tracedown up --no-open --no-demo --db :memory: --port 7070
```

**终端二**　进入同一个仓库目录，激活同一虚拟环境，依次运行两次检查。

```bash
python examples/release_gate.py
python examples/release_gate.py --regress
```

第二条命令故意让旧问题重现。看到 `"passed": false` 和退出码 `1`，说明检查成功拦下了这次回退。

<details>
<summary>在网页上对比每次执行的输入与输出</summary>

在仓库根目录使用 Node.js 22 或 24 构建前端。若服务正在运行，先停止它。

```bash
npm ci --prefix web
node web/scripts/build-static.mjs
```

重新启动服务并运行上面的两条示例命令。打开[本地回归报告](http://127.0.0.1:7070/releases/?project=regression-demo&agent=RefundDemo)，选择一次检查，再点击 Baseline 或 Candidate 下的任一次执行，查看对应的调用记录。

</details>

## 从执行记录到回归用例

[用例库](docs/regression.md)按项目和 Agent 保存故障来源、发生次数、上次判定和最近通过的版本。已解决的故障继续参与回归，失败或结果不稳定的用例在下轮优先执行。系统从原始记录提取输入。预期结果由开发者提供，避免把当时答错的 120 元当成标准答案。

[Python SDK](sdk/python/agent_tracedown/gate.py) 默认让两个版本各完整运行 3 次，每次独立复制输入。[服务端](server/tracedown_server/regression.py)核对输入摘要、版本标签和执行记录。每次试跑都要执行成功、业务断言为真，且没有置信度 ≥ 0.7 的故障诊断。只有所有用例都稳定通过（`passed`）或确认修复（`fixed`），整批才通过。结果不稳定、缺少证据或出现回退都会拦截。

接入 CI 时，读取 `check_release` 返回的 **`report["passed"]`**，HTTP 200 仅表示报告已保存。仓库自身的[软件包发布流程](.github/workflows/release.yml)另行校验标签与包版本，等待 CI 和构建成功。[CI](.github/workflows/ci.yml) 要求合成留出集的根因首选命中率至少达到 95%，并归档测试和评测报告。故障聚类 F1 目前只记录成绩。

<details>
<summary>为什么双版本检查要完整运行？局部回放如何避免重复调用工具？</summary>

如果复用旧结果，恰好发生在回放起点之前的代码变更就可能被跳过。双版本检查使用完整回放，在当前同步上下文中拦截未提供替身的 SDK 工具。模型请求、直接网络访问、后台线程等仍需在测试环境中隔离。

调试单次故障时，可以从指定步骤恢复执行。[Python](sdk/python/agent_tracedown/tracer.py) 和 [TypeScript](sdk/typescript/src/tracer.ts) SDK 会先核对之前的工具名与输入摘要。下面用 Python 从第 2 步恢复，用本地计数器代替真实业务操作。

| 第 1 步与录制时相比 | 上游基线 | TraceLens |
| --- | --- | --- |
| 工具名和参数一致 | 复用录制结果 | 复用录制结果 |
| 预约参数改变 | 重新执行工具 1 次 | 中止，调用 0 次 |
| 预约工具换成取消工具 | 误用预约结果 | 中止，调用 0 次 |

</details>

## 根因定位与乱序重算

服务端可能先收到“任务已结束”，稍后才收到“查询工具超时”。原版在根节点到达时就分析，漏掉了后到的错误。[接收流程](server/tracedown_server/pipeline.py)现在分别记录数据版本和已分析版本。新步骤到达后，在事务外重算，写入时在事务内复核版本。[PostgreSQL](server/tracedown_server/storage/postgres.py) 用事务级 Advisory Lock串行化同一条 Trace 的写入，防止旧分析覆盖新结果。

链路很长时，即便记录齐全，辅助诊断的模型（LLM Judge）也可能看不到关键步骤。[根因引擎](server/tracedown_server/rca/engine.py)沿用上游 BFS 反向溯源，优先采信输入输出摘要一致或结构化字段值相同的关联，降低文本子串匹配的权重。[Judge](server/tracedown_server/rca/judge.py) 围绕报错步骤、候选根因及上游依赖选取上下文，保留原始步骤编号，并在送审文本中显示子 Agent 的错误信息。

![同批 100 条合成链路中，根节点先到时最终归因命中从 0 条变为 100 条，另外两种顺序都为 100 条。200 步链路中两项证据同时可见的场景从 0 个增至 7 个。](benchmark/readme/diagnosis.svg)

**改善集中在乱序和证据缺失场景。** 图中第一项使用内存 SQLite，先写入输入输出，再按三种顺序提交执行步骤。最终保存的首条诊断同时命中类别和步骤才计分。第二项在第 42 步生成引用，将子 Agent 的报错放在 7 个不同位置，检查 120 步预算内能否同时看到引用和错误信息。它测量的是证据可见性，包含文本渲染和裁剪两项改动。完整日志上的公开数据集归因成绩持平。

<details>
<summary>查看三版离线对照、干扰样本和重复投递结果</summary>

使用 Python 3.12.13、同一份数据和 [`c4e2ef4` 的评分脚本](https://github.com/wodeman/TraceLens/tree/c4e2ef4240d2926773d0164b7cfe82ec961d35bf)，关闭模型辅助诊断。下表均为命中数 / 样本数。

| 评测项目 | 上游 `86adbc4` | 中间版 `1790a66` | TraceLens `3a7f4d3` |
| --- | ---: | ---: | ---: |
| [合成 test](benchmark/README.md) 首选类别及步骤 | 120/120 | 120/120 | 120/120 |
| 合成 holdout 首选类别及步骤 | 100/100 | 100/100 | 100/100 |
| 同一 holdout，根节点先到 | 0/100 | 100/100 | 100/100 |
| [Who&When](realworld/whowhen/score.py) 同时命中 Agent 和步骤 | 38/184 | 38/184 | 38/184 |
| Who&When 只核对首选 Agent | 94/184 | 94/184 | 94/184 |
| Who&When 前三项包含目标步骤 | 60/184 | 60/184 | 60/184 |
| [τ-bench](realworld/score.py) 首选步骤命中 | 282/383 | 282/383 | 282/383 |
| τ-bench 前三项包含目标步骤 | 309/383 | 309/383 | 309/383 |
| τ-bench 首选故障类别符合映射 | 2/499 | 2/499 | 2/499 |

[Who&When](https://github.com/mingyin1/Agents_Failure_Attribution/tree/b2bae5c5b06d681d04ea5e9b63b7a30525c04925) 的“首个出错步骤”基线同样命中 38/184。[τ-bench 的 499 条失败轨迹](https://github.com/sierra-research/tau-bench/tree/59a200c6d575d595120f1cb70fea53cef0632f6b/historical_trajectories)使用[启发式标注](realworld/LABELING.md)，其中 383 条有可定位步骤。定位命中允许出错步骤或发起该调用的步骤，类别吻合度仍低。两组数据都只含失败案例，无法据此推算业务 Agent 的成功率。

另做了两个小实验。将包含 `Friday` 的结构化输出与无关文本 `Frid` 交换先后顺序，正确定位来源的次数从 1/2 变为 2/2。把同一批失败记录连续上报 6 次，分析次数和模拟 OTLP 转发次数都从 6 次降到 1 次，模拟通知始终为 1 次。更多边界见[乱序与并发测试](server/tests/test_pipeline_revisions.py)。

</details>

## 模型超时与规则降级

默认使用本地规则。开启模型辅助诊断后，上游版本会将模型请求失败写进故障列表，容易让人误以为业务 Agent 又出了错。中间版保留本地规则结论，但每次需要模型时仍会发出请求。TraceLens 在连续失败 3 次后暂停调用 30 秒，随后只放行一个探测请求，成功后再恢复调用。[熔断器](docs/judge-resilience.md)按进程维护状态，旧请求迟到也不会改变新一轮的状态。

![同一冷却窗口内模拟持续超时，三版分别尝试调用模型 143、143、3 次，故障列表与纯规则一致的记录分别为 113、184、184 条。](benchmark/readme/outage.svg)

在 184 条 Who&When 记录上固定时钟，让每次模型请求都抛出超时异常。开启熔断后，调用尝试从 143 次降到 3 次，减少 **97.9%**。184 条记录的故障列表都与关闭模型时一致。这项实验没有访问真实模型，未测请求耗时或费用。

## 故障聚类的取舍

同一种故障可能在上百个订单上重复出现，按原文分组会生成大量重复用例。TraceLens 先掩去订单号、时间戳等变量，保留 HTTP 状态码、异常名和业务错误码。对同一工具的中英文报错，再结合操作阶段与原因识别同义表达。例如，“读取超时”可与 `ReadTimeout` 归组，建立连接时的超时单独处理。

对于无法直接匹配的日志，[Drain 在线聚类](docs/incident-grouping.md)按词数和首词缩小候选范围，在同一分支中最多比较 128 个近期模板。对于含 4 至 128 个词元的日志，至少要有 3 个词元在相同位置匹配且相似度达到 70%，通配符不计分。

![配对 F1 对比。开发集由 47.88% 到 100%。三组双语样本首次盲测依次为 10.29%、10.53%、37.17%，在已知样本上复测为 100%、60.47%、36.36%。](benchmark/readme/grouping.svg)

**配对 F1** 综合衡量两件事，分到一起的日志有多少确实同类，以及所有同类日志对中有多少被找了出来。把不同故障合错、把相同故障拆散，都会扣分。图中“改造前”取引入 Drain 前的 `c4e2ef4`。“首次盲测”是查看该组错例前的成绩，“当前复测”用的是已知样本，不能据此推断新日志的表现。

例如，工号重复和邮箱重复都可能返回 `SQLSTATE 23505`，但修复方式不同。[增加约束名校验](https://github.com/wodeman/TraceLens/commit/9624cb087de223daf5214accefe64f5805dbd6fe)后，`blind-v3` 的误合并从 **4 对降到 0 对**。部分日志缺少约束名，误拆分从 **138 对增至 140 对**，所以 F1 略降。

<details>
<summary>查看各轮版本、错误对数及复现命令</summary>

每组数据按 5 种固定顺序写入独立的内存 SQLite，按到达时返回的故障组 ID 计分并取平均。配对 F1 = 2 × 正确合并对数 /（2 × 正确合并对数 + 误合并对数 + 误拆分对数）。下表后三列为 `3a7f4d3` 的复测结果。

| 合成数据集 | 日志数 | 首次盲测版本 | 误合并 | 误拆分 | 配对 F1 |
| --- | ---: | --- | ---: | ---: | ---: |
| [dev](benchmark/incidents/samples.json) | 182 | 开发集 | 0 | 0 | 100.00% |
| [holdout](benchmark/incidents/holdout.json) | 80 | `6449ee6` | 0 | 0 | 100.00% |
| [blind-v2](benchmark/incidents/blind-v2.json) | 120 | `170973e` | 0 | 102 | 60.47% |
| [blind-v3](benchmark/incidents/blind-v3.json) | 120 | `af4cf9d` | 0 | 140 | 36.36% |

只看一中一英的同类日志对，后两组分别认出 52/120 和 28/120。加入约束名校验前，`blind-v2` 在 `af4cf9d` 的复测 F1 为 64.15%。[评测说明](benchmark/incidents/README.md)列出了各轮样本的冻结顺序，以及如何用同一评分脚本对比多个版本。

```bash
python -I -B -X utf8 benchmark/incidents/score.py --split dev
python -I -B -X utf8 benchmark/incidents/score.py --split holdout
python -I -B -X utf8 benchmark/incidents/score.py --split blind-v2
python -I -B -X utf8 benchmark/incidents/score.py --split blind-v3
```

</details>

## 故障分级与复发

同样是 25 次报错，集中在几分钟内和分散在几个月里，需要的处理优先级不同。TraceLens 分别统计最近 5 分钟和 1 小时内出错的独立运行数。下图固定时钟，连续写入 25 条同一工具的 HTTP 403 错误，再停止写入。

![第 25 条错误到达时 TraceLens 将故障升为严重，5 分钟无新增后降为高，1 小时后降为低。原版按累计数量分级，一直维持高。](benchmark/readme/activity.svg)

等级随时间降低，故障仍保持打开。手动标记解决后，重复上报和补交解决前的记录都不会重开故障。只有发生在解决之后的新错误才计为[复发](server/tests/test_incident_clustering.py)。

## 查询与存储开销

运行列表需要读诊断，Agent 拓扑图需要读调用步骤。原版每多一条运行记录就要多查一次数据库。改成[按 Trace ID 批量读取](server/tests/test_batch_reads.py)后，在 50 条记录下，列表从 **52 次降至 3 次**，拓扑图从 **51 次降至 2 次**，各少执行 49 次 SELECT。

![静态密钥下，运行数从 1 增至 50，列表查询从随记录数增长的 3 至 52 次变为固定 3 次，拓扑图从 2 至 51 次变为固定 2 次。](benchmark/readme/queries.svg)

在内存 SQLite 中用静态密钥请求两个 FastAPI 接口，关闭业务缓存，统计单次 GET 执行的顶层 SELECT。这里测的是查询次数，不能换算成响应时间降幅。

<details>
<summary>查看不同鉴权方式、缓存隔离和路由容量对照</summary>

| 50 条运行记录 | 运行列表 | Agent 拓扑图 |
| --- | ---: | ---: |
| 静态密钥 | 52 → 3 | 51 → 2 |
| 开放模式，先查列表 | 53 → 4 | 51 → 2 |
| 开放模式，先查拓扑图 | 52 → 3 | 52 → 3 |
| 项目 viewer 密钥 | 53 → 4 | 52 → 3 |

开放模式下，首次请求多查一次权限。随后的请求命中短期缓存，所以交换顺序后多出的一次查询也会换到另一个接口。静态密钥不需要查库鉴权。

| 本地模拟场景 | 上游基线 | TraceLens |
| --- | --- | --- |
| 预热项目 A、B 和汇总缓存后，写入 A | 三份都要重算 | [按项目失效](server/tracedown_server/cache.py)，B 继续命中 |
| 写入 20,000 个不同 Trace ID | 路由表保留 20,000 项 | [LRU 淘汰](server/tracedown_server/enterprise/clickhouse.py)后保留 10,000 项 |

以上两项使用内存替身验证客户端策略，未对 Redis 或 ClickHouse 实例压测。另有[审计分页选项](server/tracedown_server/api/enterprise.py)，默认仍验证完整链条，显式传入 `verify=false` 可跳过验链，结果标记为未验证。

</details>

## 评测版本与数据

除聚类专项对照外，各图所用版本为[上游基线 `86adbc4`](https://github.com/wodeman/TraceLens/tree/86adbc4b9cbd0d19dfffdcb67cc6b2c133edc1eb)、[中间版 `1790a66`](https://github.com/wodeman/TraceLens/tree/1790a666c6fff14d7607fad7644aea360f0e2a88)和 [TraceLens `3a7f4d3`](https://github.com/wodeman/TraceLens/tree/3a7f4d33f2b73cd4d3bc8f4e954684512e48be9e)。[图表数据](benchmark/readme/results.json)记录完整提交号、数据来源、样本摘要、分组计数、各场景结果和 64 次接口请求的查询次数。

## 项目来源与许可

本分支从 [nbn07/agent-tracedown 的 `86adbc4`](https://github.com/nbn07/agent-tracedown/tree/86adbc4b9cbd0d19dfffdcb67cc6b2c133edc1eb) 开始开发。可查看[本分支相对上游基线的改动](https://github.com/wodeman/TraceLens/compare/86adbc4b9cbd0d19dfffdcb67cc6b2c133edc1eb...main)。项目沿用 [Apache License 2.0](LICENSE)。
