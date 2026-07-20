# Origin MCP 轻量化自动化审计

审计分支：`agent/lightweight-automation-audit-lifecycle`

审计基线：已完成生命周期修复的 commit `9f28629`，其父提交为官方 `main`
的 `d413b68`。本轮没有连接真实 Origin，也没有读取、修改或保存科研 OPJU。

## 1. 审计范围和结果

本轮检查了桥接服务、任务管理、握手与客户端刷新、项目查询、保存、图页预览、
工具注册和现有测试。相关回归测试结果为：

```text
278 passed in 5.86s
```

已确认的生命周期修复保持有效：Windows 独占绑定、握手版本 2、generation、
lease、Origin PID、client ID、令牌刷新和嵌入式宿主保留均已有代码和测试覆盖。

需求文档中提出的轻量查询、工程身份、持久化任务状态、批次事务、预览缓存和
cooperative yield 当前尚未实现。本报告用于决定第一批源码变更，不构成真实 Origin
性能结论。

## 2. 当前调用链

普通桥接使用 `ThreadingTCPServer`，请求处理线程和任务 worker 可以并存。所有
Origin 调用通过 `_origin_call_lock` 串行化，避免 originpro 跨线程执行。嵌入式桥接
使用 `TCPServer`，在 Origin UI 线程的 serving loop 中处理请求，再通过
`pump_pending()` 执行任务。

关键路径：

1. `submit_task` 在 `_bridge_tasks.py:92` 生成 UUID、写入内存字典并入队。
2. `task_status` 在 `_bridge_tasks.py:105` 读取同一内存字典。
3. worker 或 `pump_pending()` 在 `_bridge_tasks.py:217` 执行 Origin 调用。
4. 嵌入式 `serve_forever()` 在 `_bridge_server.py:213` 依次调用
   `handle_request()` 和 `_pump_cooperative_tasks()`。
5. `ping` 在 `_bridge_server.py:382` 只返回 bridge、runtime、generation、lease、
   Origin PID、taskable methods 和 max_tasks。

## 3. 主要瓶颈和风险排序

### P0 任务状态的嵌入式阻塞

普通线程桥接的状态请求可以进入独立 handler，任务执行期间只短暂竞争任务管理器
的锁。嵌入式桥接则在同一 serving loop 内同步执行 `_run_one()`，长 Origin 调用
期间无法继续接受或处理 `task_status`、`list_tasks` 和取消请求。

因此，增加一个普通 Python 锁或缩短序列化时间不能解决 P0。需要设计独立的状态
读取路径，或设计可被 Origin UI 线程安全轮询的状态快照机制。不能直接把 Origin
调用移到任意后台线程，否则会违反当前 originpro 单线程约束。

### P0 任务身份没有跨重启持久性

`BridgeTaskManager` 只保存进程内 `dict`，达到 `max_tasks` 后会清理终态任务。
`submit_task` 没有 `idempotency_key`，每次提交都会生成新 UUID。桥接重启后，客户端
无法区分任务未受理、执行中断和已完成后状态丢失。

当前 `_RequestReplayCache` 只处理同一传输 request ID 的重复请求，不能替代操作级
幂等键和批次日志。

### P0 工程身份信息不足

当前 `ping` 有 bridge generation、lease 和 Origin PID，但 `OriginClient.connect()`
只返回连接、可见性和 Origin 版本。没有当前 OPJU 绝对路径、Project Explorer 根、
dirty 状态、工程指纹、队列长度或 active task。

修改请求因此无法在写入前验证“客户端看到的工程”和“Origin 当前工程”一致。
工程指纹字段的具体来源需要先通过合成项目和真实 Origin API 做兼容性验证。

### P0 根级 Project Explorer 查询过重

`client/graph_formatting.py:13` 的 `list_project()` 遍历 `op.pages()`，并为每个
workbook 遍历所有 worksheet，默认返回 rows、cols 和所有对象元数据。它没有 folder、
page type、分页、深度或 `counts_only` 参数。

`client/project_organization.py:180` 的 `list_project_folder()` 使用 `pe_dir`，
只支持 path、page type 和 recursive，返回完整原始条目；递归查询仍在 Origin 内一次
展开。`move_project_item()` 在 `client/project_organization.py:278` 直接移动，
没有依赖者预检或成本估算。

### P1 图页预览会重复激活和渲染

`client/export.py:142` 的 `export_preview()` 每次创建 UUID 文件并调用
`export_graph()`，后者可能激活目标图页并执行导出检查。`render_graph_png()` 在
`client/export.py:187` 查找目标图页后直接 `save_fig()`，没有预览哈希、结果缓存、
低资源模式或未变化复用策略。现有保留策略只限制临时文件数量，不能减少 Origin
渲染次数。

### P1 保存没有事务语义

`client/lifecycle.py:105` 的 `save_project()` 直接调用 `originpro.save()`，失败后
回退到 `pe_save`。当前没有 atomic、checkpoint、background、I/O 优先级、批次计划、
逐项结果或回滚日志。

## 4. 现有测试覆盖和缺口

已覆盖：

1. 任务提交、完成、取消、容量上限、日志和终态清理。
2. 请求 replay、握手版本 2、generation mismatch 和令牌热刷新。
3. Origin 调用锁的串行化。
4. Project Explorer 基本创建、查询、移动、重命名和删除。
5. 保存回退路径、图页预览文件清理和真实 Origin health gate 的模拟流程。

缺口：

1. 嵌入式长任务期间 `task_status` 是否可读。
2. bridge 重启后 task ID、批次日志和客户端恢复。
3. `idempotency_key` 的重复提交和参数冲突。
4. `ping` 工程身份不匹配时的零写入保证。
5. 局部摘要、分页、过滤和 depth limit 的响应上限。
6. 依赖者预检及移动成本估算。
7. 预览缓存命中和连续十个图页的资源占用。
8. atomic checkpoint、单批次保存和中断恢复。
9. Codex 与 Claude 同时连接时的任务身份和租约行为。

## 5. 第一批源码设计建议

建议先实现一个范围很小的 P0 slice，保持现有生命周期代码不变：

1. 抽象 `BridgeTaskSnapshot`，让提交、状态和日志共享稳定字段。
2. 增加可选 `idempotency_key`，以方法、参数和工程身份生成冲突指纹。
3. 为任务状态增加轻量快照存储接口，先提供进程内 append-only 实现，再决定是否
   使用 SQLite 或 JSONL 持久化。接口应能记录 accepted、started、progress、finished
   和 bridge shutdown。
4. 将 `ping` 的工程身份采集设计成可选能力，不在 Origin API 不支持时伪造路径或
   dirty 状态。
5. 先增加无 Origin 副作用的协议和 fake-client 测试，再实现 Origin 侧字段采集。

第一批不包含保存事务、图像 embedding、根级递归优化和真实科研 OPJU 基准。这些
功能依赖任务身份和查询响应模型稳定后再做。

## 6. 需要在实现前确定的方案

### 状态持久化

候选方案为进程内快照、JSONL 追加日志和 SQLite。进程内方案实现最小，但不能跨桥接
重启恢复；JSONL 易审计但并发和清理规则需要明确；SQLite 适合查询和批次状态，但会
增加 Origin App 运行时的文件锁和部署约束。

### 独立状态通道

普通桥接可以保留当前 TCP 服务并增加只读快照接口。嵌入式桥接需要在不把 originpro
调用移出 UI 线程的前提下，让状态读取不等待长任务。候选做法包括外部轻量状态线程、
文件快照轮询，或由 UI loop 在任务阶段主动发布快照。

### 工程指纹

候选来源包括当前 OPJU 绝对路径、Project Explorer 根路径、文件 stat 信息和 Origin
公开的 dirty 状态。需要通过 fake client、Origin 版本差异和复制工程验证字段可用性，
不能先假定所有 Origin 版本都暴露相同属性。

### 分页模型

建议优先使用稳定的 `page_token`，避免 Project Explorer 变更导致 offset 漂移。响应
应包含 query、工程 generation、返回数量、总数是否已知和下一页 token。

## 7. 下一阶段验收

在开始源码实现前，方案应至少明确：状态存储边界、嵌入式状态通道、工程指纹字段、
分页模型和兼容策略。确定后再添加协议测试和 fake-client 测试。

真实 Origin 验证仍遵守仓库规则：涉及 `addon.py`、App 构建或 Origin-side bridge
代码时，必须先执行 `python scripts\build_origin_app.py --force --install`，再启动
Bridge Start，并运行 `origin-mcp status` 和 `origin-mcp doctor --ping-origin`。

本轮审计未执行真实 Origin 验证，也未修改系统网络、全局 Git、Codex 登录或其他 MCP。
