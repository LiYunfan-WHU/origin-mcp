# Origin MCP stale listener 回归记录

日期：2026-07-20

实现状态：P0 修复已完成源码和自动化测试。新增原子心跳状态、`stale_listener` 诊断、
`snapshot_only` 直读、无活动任务时的同进程安全监听恢复，以及双客户端状态隔离测试。
真实 Origin 2025 验证仍按 AGENTS.md 的重建和人工窗口确认流程执行。

来源任务：`019f650f-f0d8-7602-804f-91a6730f16a5`

本次仅记录和诊断 Origin MCP。没有读取、修改、保存或移动科研 OPJU。

## 1. 现场事实

1. `origin_ping(show=false)` 客户端等待超过 80 秒后终止，没有重复提交。
2. `origin_bridge_list_tasks(limit=10, timeout=5)` 等待超过 40 秒，任务快照回退没有及时
   返回。
3. `origin-mcp doctor --timeout 2 --json` 返回 `stale`，状态年龄约 5814 秒，bridge
   错误为 `origin_bridge_timeout`。
4. 状态文件记录 `origin_pid=21220`，generation 与 lease ID 均为
   `wOnZEozF-Grgk4mShTMM9g`，`updated_at=2026-07-20T08:39:27Z`。
5. `127.0.0.1:47631` 只有 PID 21220 监听。Origin64 PID 21220 的
   `Responding=True`，工作集约 167 MB。
6. `tasks.snapshot.json` 的 generation 一致，只包含两个 completed `origin_ping`，没有
   pending 或 running。
7. `origin_bridge_submit_task(... timeout=5)` 快速返回 WinError 10061 connection
   refused。随后端口仍显示 LISTENING，并出现 CLOSE_WAIT。
8. Computer Use 没有发现可见 Origin 窗口，只发现后台 Origin64 进程。

## 2. 代码路径确认

嵌入式桥接使用单线程 `TCPServer`。`addon.py` 的前台协作循环依次执行
`handle_request()`、任务泵、Windows 消息泵和短暂 sleep。监听套接字的存在不证明该
循环仍在接受或处理请求。

任务快照回退位于 `OriginBridgeClient.request()` 的异常处理分支。只有
`task_status` 或 `list_tasks` 的网络请求先抛出 `origin_bridge_timeout`、
`origin_bridge_unavailable` 或 `origin_bridge_failed` 后，客户端才读取快照。它不是
直接文件状态通道。

`origin_ping` 走同步 `OriginBridgeProxy`，默认超时可以由
`ORIGIN_MCP_BRIDGE_TIMEOUT` 放大。终止调用端等待不会保证 MCP 服务端中的同步调用立即
停止。

## 3. 当前诊断

高可信推断：嵌入式协作循环已经停止取请求或卡在 Origin/UI 调用中，但监听套接字仍由
Origin64 持有。连接积压队列填满后，早期连接可能等待，后续连接可能被拒绝，已接受但
调用端关闭的连接可留下 CLOSE_WAIT。这能同时解释 timeout、hang、connection refused
和 LISTENING。

中等可信推断：超过 40 秒的 `list_tasks` 可能没有进入桥接客户端的快照回退分支。前一个
同步 `origin_ping` 可能仍占用 MCP 工具执行链，或上层会话在串行等待该调用。即使进入
当前回退逻辑，它也必须先等待网络失败，无法保证即时状态读取。

暂时无法确认：协作循环因隐藏窗口、Python Console 生命周期、Origin 模态状态、异常
退出还是其他 UI 线程状态而失活。`Responding=True` 只能说明 Windows 消息响应，不能
证明桥接循环健康。现有状态文件只在启动和停止等事件更新，也不能作为实时心跳。

## 4. 修复方向

### P0 状态读取真正脱离桥接请求

1. 为 task status 和 list tasks 增加客户端快照优先模式，读取文件时不先连接 Origin。
2. MCP 工具层增加显式 `snapshot_only=true`，保证不会进入套接字或共享客户端锁。
3. CLI 增加直接读取握手、状态和任务快照的轻量命令。
4. 状态返回标记 `source=snapshot`、快照年龄和 generation 匹配结果。

### P0 监听健康与自动恢复

1. 状态文件增加 bridge heartbeat，并由协作循环按固定间隔更新。
2. 健康判定同时检查 PID、generation、心跳年龄和一次短 TCP probe；单独的 LISTENING
   不再判定为健康。
3. Start App 发现同 PID、陈旧心跳、无活动任务且探测失败时，提供受控恢复流程。
4. 自动恢复不得关闭 Origin 或切换工程；旧套接字无法在进程内安全回收时，要求用户
   恢复可见窗口或明确重启 Origin。

### P0 同步调用隔离

1. 日常 `origin_ping` 改为快速 bridge ping 或异步 `submit_task` 流程。
2. MCP 调用取消时记录客户端已放弃等待，但保留 task ID 和服务端状态。
3. 状态工具不得排在长 Origin 调用之后，也不得共享会被长调用持有的执行锁。

### P1 一致诊断

统一 doctor、ping 和 submit task 的状态分类。建议状态机包含 `healthy`、`busy`、
`stale_listener`、`origin_ui_unavailable`、`stopped` 和 `generation_mismatch`，并附带一致的
证据字段与下一步操作。

## 5. 回归测试

1. 套接字保持 LISTENING，但 accept loop 停止时，`snapshot_only` 在本地及时返回。
2. accept backlog 被填满后，doctor 稳定分类为 `stale_listener`。
3. 同步 Origin 调用仍在等待时，状态工具可从另一个 MCP 调用读取快照。
4. 隐藏且无窗口的 Origin64 进程不因 `Responding=True` 被误判为桥接健康。
5. 快照 generation 不匹配时明确拒绝陈旧状态。
6. 自动恢复不关闭 Origin、不切换工程、不保存 OPJU。
7. Codex 与 Claude Code 同时连接时，一个客户端的长调用不阻塞另一客户端的状态读取。

## 6. 当前处置

科研任务停止所有写入是正确的安全处置。在恢复可见 Origin、确认活动工程路径和 bridge
generation 前，不应重试写任务，也不应自动提交打开、保存或移动操作。
