# Origin MCP 多客户端协调设计

日期：2026-07-20

实现状态：第一阶段已实现。包含稳定进程级 client ID、可读 client name、共享只读、
单项目写租约、fencing token、排队任务执行前二次校验、按客户端和项目隔离幂等键，
以及 `ORIGIN_MCP_REQUIRE_WRITE_LEASE=1` 严格模式。公平轮询和命名多实例仍属于后续范围。

适用场景：Codex 与 Claude Code 连接同一个 Origin MCP 桥接，并可能操作不同论文
项目。本文只定义软件行为，不授权修改任何科研 OPJU。

## 1. 问题边界

现有 Windows 独占端口、单桥接实例、Origin 调用锁和单任务队列可以避免重复监听及
底层 Origin API 并行执行。它们不能阻止两个客户端的任务在队列中交错，也不能阻止
客户端 A 切换工程后，客户端 B 的排队写任务继续作用于新的活动工程。

一个 Origin 进程同一时间只有一个活动工程。因此，同一实例同时服务不同 OPJU 时，
主要风险是活动工程所有权、排队任务的工程身份和保存边界，不是 TCP 连接数量。

bridge `lease_id` 仍与 generation 相同，只识别桥接代次。项目写租约由独立 token 和
fencing token 表达，二者不能混用。

## 2. 推荐默认模型

默认采用单 Origin、共享只读、独占写入模型：

1. 多个客户端可以查询桥接状态和任务状态。
2. 只读工程查询必须匹配当前工程身份。
3. 打开、切换、移动、重命名、保存、关闭工程需要项目级独占写租约。
4. 同一 Origin 实例不允许两个客户端同时操作不同 OPJU。
5. 全局 Origin 执行队列保持串行，按客户端公平轮询并限制每个客户端的排队数量。

建议新增接口：

```text
acquire_project_lease(project_path, mode="write", ttl_seconds=120, wait=false)
renew_project_lease(lease_token)
release_project_lease(lease_token)
list_project_leases()
list_bridge_clients()
```

租约状态至少记录：

```text
client_id
client_name
session_id
project_path
project_fingerprint
owner_since
expires_at
fencing_token
active_task
```

## 3. 执行约束

所有写任务携带 `client_id`、项目身份、租约 token 和单调递增的
`fencing_token`。服务端在任务受理时检查一次，在任务真正开始执行前再次检查。
第二次检查用于覆盖排队期间发生的工程切换、租约过期或桥接重启。

项目租约固定规范化 OPJU 路径。会随正常写入变化的 dirty、文件大小、修改时间和轻量
fingerprint 不作为租约期间的不变量；逐次调用仍可用 `expected_project_*` 做精确校验。

桥接重启或租约重新授予后，旧 `fencing_token` 永久失效。长任务由服务端续租，客户端
断开后按 TTL 回收。`open_project`、`new_project`、`save_project`、`close_project` 和
bridge shutdown 视为全局独占操作。

`idempotency_key` 的索引范围应扩展为
`(client_id, project_identity, idempotency_key)`，防止两个客户端使用相同业务键时发生
碰撞。

## 4. 兼容迁移

第一阶段保留旧客户端连接能力：

1. 未携带租约的客户端默认只读。
2. 兼容模式下，写工具仅在无人持有租约且工程身份匹配时自动取得短租约。
3. 先通过 `ORIGIN_MCP_REQUIRE_WRITE_LEASE=1` 选择性启用严格模式。
4. Codex 使用 `codex:<thread-id>`，Claude Code 使用
   `claude:<project>:<session>` 作为可读客户端名称。
5. 经过双客户端回归验证后，再考虑默认要求写租约。

## 5. 显式并行模式

确实需要同时操作两个 OPJU 时，应启动命名桥接实例，每个 Origin 实例绑定独立的
`instance_id`、端口、握手文件、Origin PID 和项目路径。每个实例只服务一个工程。

该模式会显著增加内存和许可压力。大型 OPJU 的单实例工作集可能达到数 GB，因此它
只适合作为用户显式开启的高级模式，不能作为默认调度策略。

## 6. 当前使用规则

在租约功能实现前，每个 Origin 实例只能指定一个写入客户端。另一客户端保持只读或
暂停 Origin MCP。每轮写操作前检查工程路径、bridge generation、队列长度和活动任务，
并携带稳定 task ID、`idempotency_key` 和 `expected_project_*`。

非所有者不得调用打开、切换、保存、新建工程或关闭桥接。项目切换由当前所有者完成
批次、确认保存状态并明确释放后进行。Codex 和 Claude Code 应复用同一个已经运行的
桥接，避免分别点击 Start App。

## 7. 测试矩阵

实现前先覆盖：双客户端写冲突、不同工程切换、排队期间租约变化、客户端崩溃、租约
过期、桥接重启、长任务续租、幂等键隔离、公平调度和只读客户端误写。所有真实 Origin
验证使用合成工程或检查点副本。
