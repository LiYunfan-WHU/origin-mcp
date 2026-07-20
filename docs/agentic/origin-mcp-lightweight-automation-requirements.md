# Origin MCP 轻量化自动化需求

本文档是 Origin MCP 工程维护、开发和测试的单一需求入口。任务目录为
`C:\Users\杨鑫\Documents\Codex\origin-mcp`。本文档承接 Figure 2 整理任务中的
Origin MCP 需求，避免科研 OPJU 工作与软件工程工作混在同一上下文中。

## 1. 工作边界

本任务负责：

1. Origin MCP 服务端、客户端、Start/Stop App、任务队列、握手、性能和测试。
2. Windows 下 Codex、Claude 等多个客户端访问同一 Origin 时的稳定性。
3. 大型 OPJU 的轻量查询、批处理、保存、视觉检索和 Computer Use 协作体验。
4. 个人 fork 内的源码改进、测试和基准。

来源 Figure 2 任务负责图页、工作簿、Project Explorer、SVG 导出、Illustrator
重绑和 Figure 文档同步。本任务不得修改或保存科研 OPJU，来源任务也不继续修改
Origin MCP 配置和源码。

后续源码改动只在个人仓库
`https://github.com/LiYunfan-WHU/origin-mcp` 中进行。暂时不向官方仓库新建或
推进 PR。官方草稿 PR #24 保持现状，除非用户另行指示，不关闭、不更新、不推进。

## 2. 已确认的生命周期基线

以下修复已在个人 fork 分支
`agent/origin-bridge-single-instance-recovery` 的 commit `9f28629` 中完成：

1. Windows 独占端口绑定。
2. Start App 启动前端口占用检测。
3. Stop App 使用唯一请求 ID。
4. 握手版本 2。
5. `generation`、`lease_id`、`origin_pid`、`client_id`。
6. 多客户端令牌热刷新。
7. 嵌入模式停止桥接时保留宿主 Origin。
8. data 配置加入 `origin_export_worksheet_csv`。

已有验证记录：最新基线 `772 passed`；真实 Origin 2025 单进程、单端口和握手
验证通过；Stop App 停止桥接后 Origin 与 OPJU 保持打开；data 配置注册 59 个
工具。回归时应将这些行为作为固定门槛，避免重复设计同一生命周期方案。

## 3. 大型工程现场基线

以下数据只代表现场工程
`E:\AI_workspace\Wavelength-polarization hybrid processing chip\figures\origin-data-reorganized.opju`，不能外推到其他 OPJU。该工程约 120 MB，曾记录：

1. 159 个工作簿，39 个矩阵簿，1052 个图页。
2. 1365 个 Project Explorer 条目，140 个文件夹。
3. Origin 工作集约 3.4 GB。
4. 一次完整保存约 165 秒。
5. 一次冷重载约 488 秒，缓存后的重载约 9 秒。

已观察到的风险包括：Project Explorer 递归查询和大量移动导致卡顿；Origin 单线程
执行使并行 MCP 请求排队；长任务占用主通道时 task 状态也可能超时；超时后可能
缺少稳定 `task_id`；根级递归返回过多元数据；移动有依赖的工作簿触发依赖重建；
连续 `view_graph` 反复激活和渲染；保存与冷重载造成磁盘和前台输入延迟；相对路径
曾按活动文件夹解析而漂移；`ping` 缺少工程身份信息；多客户端曾造成双监听、令牌
冲突和 Stop 恢复死锁。

新一轮测试必须先复核这些基线。测试优先使用脱敏副本、合成大型项目或检查点副本，
不能对科研原件做破坏性基准。

## 4. 优化目标与优先级

目标是让自动化流程快速、轻量、可恢复，并让 Origin 在运行期间保持可操作，减少
重复操作和不可恢复状态。需求按优先级执行。

### P0 可观察性与恢复

1. 修改请求被接受后立即返回稳定 `task_id`。
2. `task_status` 使用独立轻量通道，不被 Origin 主任务锁阻塞。
3. 修改请求支持 `idempotency_key`。
4. `ping` 返回 `project_path`、`project_root`、`dirty`、`origin_pid`、
   `bridge_generation`、`lease_id`、`queue_length`、`active_task`。
5. 修改接口支持 `expected_project_path`、`expected_project_root`、
   `expected_project_fingerprint`，身份不匹配时拒绝修改。
6. 长任务报告 `scan`、`dependency rebuild`、`write temp`、`replace target` 等阶段。
7. 客户端超时只结束等待，不丢失任务身份。
8. 批次保存记录 `completed`、`failed`、`skipped`、`rolled_back`。

### P0 轻量查询

1. `list_project_summary` 支持 `folder`、`recursive`、`counts_only`、
   `page_types`、`name_regex`、`long_name_regex`、`source_regex`。
2. `list_project_folder` 支持服务端过滤、分页和 `depth_limit`。
3. 默认不返回完整 worksheet 尺寸、所有图页属性和无关对象。
4. 移动工作簿前，`find_dependents` 返回直接引用者和估算成本。
5. `find_graphs_by_signature` 支持轴标题、曲线数、数据源、图层数和 Long Name 过滤。
6. 查询优先局部 Component ID 文件夹，禁止默认根级全量递归。

### P1 低资源执行

1. 增加 `lightweight=true`。
2. 轻量模式不激活图页、不重绘、不 rescale、不改变 Origin 可见性。
3. 支持 `yield_interval_ms` 和 `cooperative_yield`。
4. 支持 `pause_when_foreground_busy` 和低 I/O 保存优先级。
5. 默认单任务串行，拒绝没有收益的并行 Origin 请求。
6. 批量目录和对象操作减少 MCP 往返。
7. 图页及其直接依赖工作簿作为 Component 单元整体移动。
8. 只修改 Project Explorer 元数据时避免图页激活。

### P1 保存与事务

1. `save_project` 支持 `atomic`、`background`、`io_priority`、`create_checkpoint`。
2. 一个批次默认只保存一次，默认不执行冷重载验证。
3. `execute_project_changes` 接收 `plan_id`、`stop_on_error`、`save=false`。
4. 批次记录每个操作的源、目标、对象类型和结果，桥接退出后仍能定位完成项。
5. 任何 OPJU 修改前生成可回滚检查点，不能覆盖唯一原始工程。

### P1 视觉检索

1. `view_graph` 支持低分辨率、灰度和缓存。
2. 未变化图页复用预览哈希，并提供 perceptual hash 或视觉嵌入索引。
3. 支持 Figure 整图 panel 裁切与 Origin 图页预览的候选排序。
4. 默认只返回少量候选，后续定向查看。
5. 检索过程不得连续激活大量图页。

### P1 Figure Component 审计

建议审计对象包含 `component_id`、`panel`、`graph_short_name`、`graph_long_name`、
`data_objects`、`project_folder`、`export_path`、`evidence_type`、`sync_status`。

`audit_figure_components` 至少检查：每个数据 panel 是否有图页；图页和直接数据
对象是否位于同一 Component ID 文件夹；Long Name 是否等于 Component ID；SVG 是否
存在且可编辑；Figure README 映射是否与工程一致；Python 派生数据导入后是否保留
provenance。

## 5. Computer Use 协作边界

MCP 优先完成可验证的语义操作，Computer Use 只处理 API 无法表达的窗口、弹窗和
人工确认。自动化应使用稳定窗口和控件标识，避免频繁激活 Origin、反复整屏截图和
连续输入。长任务要显示阶段进度，并在前台用户输入时主动让出。

遇到 Save、Overwrite、Recovery 等高风险弹窗，立即暂停并请求确认。UI 与 MCP 操作
共享同一 `task_id` 和工程身份，避免双重执行。测试覆盖窗口失焦、后台运行、前台
忙碌和用户取消。

## 6. 基准与验收

先做 profiling 和 tracing，再实施优化。基准至少测量：`ping` 和 `task_status` 延迟；
局部目录摘要及根级 `counts_only` 延迟；创建十个目录和移动十个无依赖对象的耗时；
移动有依赖工作簿的耗时与 UI 输入延迟；连续预览十个图页的 CPU、内存和缓存命中；
原子保存期间的磁盘队列与前台输入延迟；客户端超时后的任务恢复；Codex 与 Claude
同时连接时的单实例和租约行为。

验收阈值应根据复核后的基线确定。最低行为门槛为：UI 可取消或恢复；长任务期间
`task_status` 可读取；超时后不重复移动或保存；工程身份错误时零写入；默认操作
不根级全量扫描、不冷重载 OPJU；前台输入期间自动让出资源；失败批次能定位最后
成功项。

## 7. 开发和验证约束

1. 生命周期修复和性能优化使用独立提交。
2. 单元测试、集成测试和真实 Origin 验证分层报告。
3. 不修改系统网络、证书、全局 Git、Codex 登录或其他 MCP。
4. 新 PowerShell 自动化使用
   `C:\Program Files\PowerShell\7\pwsh.exe -NoLogo -NoProfile`。
5. Bash 脚本使用
   `D:\Program Files\Git\bin\bash.exe --noprofile --norc`。
6. 不输出令牌明文。
7. 个人 fork 内开发，暂不推进官方 PR。

当改动涉及 `addon.py`、App 启动器、安装和构建脚本，或 Origin-side bridge 执行的
`origin_mcp` 代码时，真实 Origin 验证前必须停止运行桥接，并执行：

```powershell
python scripts\build_origin_app.py --force --install
```

安装后重新启动 **Origin MCP Bridge Start**，再用 `origin-mcp status` 和
`origin-mcp doctor --ping-origin` 验证。测试 App 包装、元数据、注册或可分发安装时，
必须重新打包并安装两个 OPX；普通本地源码调试可用 `--install` 覆盖已注册 App。

## 8. 实施顺序

1. 审计查询、任务队列、图页预览和保存路径。
2. 建立 profiling、tracing 和当前瓶颈排名。
3. 在个人仓库建立小型 Issue 或 backlog，独立拆分变更。
4. 优先实现独立 task status、局部摘要查询和 lightweight 模式。
5. 再实现批次事务、低 I/O 保存和视觉缓存。
6. 最后在复制工程上进行真实 Origin 2025 验证。

在开始可能造成明显资源占用的实机基准前，先向用户报告审计结果和实施计划。

## 9. 相关文档

Figure 2 现场需求原文位于：
`E:\AI_workspace\Wavelength-polarization hybrid processing chip\figures\figure2\working-notes\Origin-MCP轻量化操作需求.md`。
该文件用于背景参考，本仓库文档是 Origin MCP 工程侧的需求入口。

后续工程设计和现场回归记录：

1. `docs/agentic/origin-mcp-multi-client-coordination-design.md`
2. `docs/agentic/origin-mcp-stale-listener-regression-2026-07-20.md`
3. `docs/agentic/origin-mcp-project-path-identity-regression-2026-07-20.md`
