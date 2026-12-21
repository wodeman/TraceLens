# TraceLens

**TraceLens 把智能体出过的错变成发布前可以重复执行的测试。** 它基于 [Tracedown](https://github.com/nbn07/agent-tracedown) 的执行追踪、根因分析和回放能力，补充了迟到数据重算、双语故障聚类、模型调用熔断和版本回归检查。

假设退款助手查到了两份政策。旧政策写着退 120 元，新政策写着退 80 元。工具调用成功，助手却选了排在第一位的旧政策。修好以后，怎么防止同样的问题在下次发布时重现？

在下面的例子里，TraceLens 取出当时的问题，让新旧版本各回答三次。两边拿到完全相同的政策列表，开发者只需给出判断标准 `amount == 80`。如果候选版本又报出 120 元，检查就会失败，开发者可以点开那次执行的记录追查原因。

[运行退款示例](#运行退款示例) · [查看关键改动](#从执行记录到回归用例) · [复现聚类评测](#故障聚类的取舍)

## 运行退款示例

[示例脚本](examples/release_gate.py)用本地数据模拟政策查询，无需模型密钥或真实账单服务。

| 检查场景 | 基线版本 | 候选版本 | 用例判定 | 进程退出码 |
| --- | --- | --- | --- | --- |
| 修复旧政策被误用的问题 | 3 次都答 120 | 3 次都答 80 | `fixed` | `0` |
| 重新引入旧逻辑 | 3 次都答 80 | 3 次都答 120 | `regressed` | `1` |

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

### 工具调用记录来晚了，诊断会更新吗？

有时服务端先收到「任务已结束」，之后才收到「查询工具超时」。[接收流程](server/tracedown_server/pipeline.py)在新步骤到达后重新分析整条执行记录，写入前再次核对版本。即使旧分析更晚完成，也不能覆盖新证据产生的结论。[乱序与并发测试](server/tests/test_pipeline_revisions.py)覆盖了两种到达顺序和重复上报。

### 辅助诊断的模型超时了怎么办？

系统默认使用本地规则。启用模型辅助诊断后，如果模型调用连续失败 3 次，当前进程会暂时只使用规则。冷却 30 秒后，先放行一次探测请求。探测期间，其他任务可以继续使用规则完成诊断。阈值和冷却时间均可在[熔断配置](docs/judge-resilience.md)中调整。

### 一百条报错，需要写一百个测试吗？

同一工具可能因为同一种故障在不同订单上反复报错。系统先对订单号、时间戳等易变字段做归一化，再结合错误码、操作阶段和文本模板[归并同类故障](docs/incident-grouping.md)。例如，识别到的「读取超时」和 `ReadTimeout` 可以归为一组，连接阶段的超时则单独处理。

每组故障提供一个回归用例。问题解决后，用例仍会保留，后续版本可以继续验证它。

### 怎样判断一次修复是否可靠？

开发者提供预期结果和模拟工具。[Python SDK](sdk/python/agent_tracedown/gate.py) 用历史输入交替运行两个版本，[服务端](server/tracedown_server/regression.py)核对每次执行的来源、版本和检查结果。每个用例都必须稳定通过或确认修复。缺少判断条件、结果不稳定或问题复发都会让检查失败。

接入 CI 时，读取 [`check_release` 返回的 `passed` 字段](docs/regression.md)。HTTP 请求成功只说明报告已保存。

## 故障聚类的取舍

批量导入员工时，工号重复和邮箱重复都可能返回 `SQLSTATE 23505`。把它们合在一起，修复工号冲突后就可能漏测邮箱冲突。TraceLens 会在能识别约束名时区分 `members_employee_no_key` 和 `members_email_key`。

在 [120 条中英合成日志](benchmark/incidents/blind-v3.json)上，[加入约束名匹配](https://github.com/wodeman/TraceLens/commit/9624cb087de223daf5214accefe64f5805dbd6fe)后，误合并从 **4 对降到 0 对**，误拆分从 **138 对增至 140 对**。有些日志只报告错误码，缺少约束名，同一个故障仍可能被拆开。这个结果来自查看错例后在同一批数据上的复测。

<details>
<summary>查看四组离线评测结果及复现命令</summary>

每组数据按 5 种顺序写入独立的内存数据库，取平均值。配对 F1 衡量两条日志是否被正确分到同一组。它不衡量根因定位准确率或 Agent 的任务成功率。

| 合成数据集 | 日志数 | 误合并对数 | 误拆分对数 | 配对 F1 |
| --- | ---: | ---: | ---: | ---: |
| `dev` | 182 | 0 | 0 | 100.00% |
| `holdout` | 80 | 0 | 0 | 100.00% |
| `blind-v2` | 120 | 0 | 102 | 60.47% |
| `blind-v3` | 120 | 0 | 140 | 36.36% |

以上是[版本 `950c9c9`](https://github.com/wodeman/TraceLens/commit/950c9c927c56a02bc115151fc29741609907aa4d)在已知样本上的回归结果。数据集名称保留了首次评测时的命名。各轮首次测试和后续修改的关系见[评测说明](benchmark/incidents/README.md)。

```bash
python -I -B -X utf8 benchmark/incidents/score.py --split dev
python -I -B -X utf8 benchmark/incidents/score.py --split holdout
python -I -B -X utf8 benchmark/incidents/score.py --split blind-v2
python -I -B -X utf8 benchmark/incidents/score.py --split blind-v3
```

</details>

## 项目来源与许可

本分支从 [nbn07/agent-tracedown 的 `86adbc4`](https://github.com/nbn07/agent-tracedown/tree/86adbc4b9cbd0d19dfffdcb67cc6b2c133edc1eb) 开始开发。可查看[本分支相对上游基线的改动](https://github.com/wodeman/TraceLens/compare/86adbc4b9cbd0d19dfffdcb67cc6b2c133edc1eb...main)。项目沿用 [Apache License 2.0](LICENSE)。
