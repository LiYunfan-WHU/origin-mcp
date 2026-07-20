# Origin MCP project path identity 回归记录

日期：2026-07-20

来源任务：`019f650f-f0d8-7602-804f-91a6730f16a5`

实机工程：
`D:\Origin-workspaces\Wavelength-polarization-hybrid\origin-data-reorganized_working_20260720.opju`

本轮只修复 Origin MCP。科研任务在首个写任务安全失败后停止，已复核零写入。

## 1. 现场表现

Origin 2025 能返回 Project Explorer 根和轻量 fingerprint，但 `project_path=null`。
写任务携带完整 `expected_project_*` 和有效项目租约，最终由工程身份守卫以
`project_identity_unavailable` 安全拒绝。

## 2. 根因

Origin MCP 只尝试读取 `originpro` 模块上并不存在的 `project_path`、`project_file`、
`file_name`、`filename` 和 `fname` 属性。

OriginPro 2025 本地官方源码和示例给出的接口为：

1. `originpro.path('p')`，内部使用 LabTalk `%X`，返回项目文件夹。
2. `%G`，返回项目文件名。
3. `%@Q`，返回项目扩展名。
4. 官方示例使用 `%X%G.%@Q` 表示当前项目完整路径。

## 3. 修复

`project_identity()` 现在优先保留未来或替代运行时提供的显式路径属性，随后使用
`originpro.path('p')`、`originpro.get_lt_str('%G')` 和
`originpro.get_lt_str('%@Q')` 组合候选路径。只有扩展名为 OPJ/OPJU 且文件真实存在时
才返回规范化绝对路径。

新增字段：

```text
project_path_available
project_root_available
project_identity_complete
project_path_source
```

`project_identity_available` 保持兼容语义，表示至少一个身份维度可用。调用方需要完整
路径时应检查 `project_path_available` 或 `project_identity_complete`。

## 4. 租约安全边界

项目租约不把客户端提交的路径提升为服务端观察事实。显式请求路径租约时，如果 Origin
无法独立读取当前工程路径，租约申请返回 `project_identity_unavailable`。持有路径租约的
写任务在执行前若无法再次读取当前路径，也会安全拒绝。

因此，`expected_project_path` 继续作为写入前置条件，不能通过删除该字段绕过。

## 5. 验证

自动化覆盖：

1. 官方系统字符串寄存器组合成功解析已保存 OPJU。
2. 候选文件不存在时不伪造项目路径。
3. 工程身份可用性字段正确拆分。
4. Origin 路径不可用时拒绝显式路径租约。
5. 执行前观察路径消失时拒绝租约写入。

自动化结果：`800 passed`，Ruff 和 Mypy 通过。

真实 Origin 2025 验证通过：

```text
origin_pid=56892
generation=vH52AO8nU9YlWcTl0yWQ1w
project_path=D:\Origin-workspaces\Wavelength-polarization-hybrid\origin-data-reorganized_working_20260720.opju
project_root=/origin-data-reorganized_working_20260720/
project_fingerprint=54b9464bb3e640d1a2901fe33243c09f0396375cd91e21b0ee6c578beb46538b
project_path_source=originpro.path('p')+%G+%@Q
project_identity_complete=true
```

显式 D 路径租约申请成功，返回同一 fingerprint 和 `fencing_token=1`，随后已释放。
`doctor --ping-origin` 成功，任务快照为空。实机验证没有提交写任务，没有保存 OPJU。
