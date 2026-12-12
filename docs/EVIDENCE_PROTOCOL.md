# 结果与运行证据

收到 JAR 后，请先查看 `artifacts/delivery-report.json`（或产物验证中的 `artifacts/artifact-verification-report.json`）中的 `hard_gates_status`、`acceptance_status`、`pending_verification` 与硬门禁报告，再决定用于实际游戏测试。

| 字段 / 报告 | 可以据此判断什么 |
| --- | --- |
| `target_build` 与 `manifest-alignment-report.json` 通过 | 源码编译打包成功，工作区干净，且打包 JAR 的 mod 描述符、静态注册项、数据包目录（含 1.21+/26.1 单数化）、客户端物品定义与语言键均与源模组静态清单对齐 |
| `probe_prepare_pipeline` 与 `probe-lock.json` 通过 | 目标版本探针已与主线并行完成编译、基线双端运行与宿主反例检测（不兼容版本的反例项如实列为未验证），并锁定到只读目录供 `target_verify` 复用 |
| `acceptance_build` 与 `neoforge-server-probe-report.json` 通过 | 通用 NeoForge 服务端探针在无头隔离服务端启动成功，目标 mod 正常加载，实时 `BuiltInRegistries` 与静态清单一致，所有方块、方块实体 NBT 保存、物品与创造模式标签页完成基础实例化与存档探测 |
| `client_smoke` 与 `neoforge-client-probe-report.json` 通过 | 通用 NeoForge 客户端探针在 `Xvfb` 虚拟显示下完成资源加载、正常到达主界面且客户端物品/标签页无初始化异常 |
| `hard_gates_status: passed` 且 `acceptance_status: unverified` | 所有确定性编译、静态对齐与引擎探针硬门禁均已通过；`pending_verification` 所列定制游戏语义仍待人工玩法验收 |

## 确定性硬门禁与待验证语义边界

ModPort 不再由模型自行抽取源模组行为契约或编写定制玩法测试用例；原 mod 功能以用户确认为前提，由宿主直接执行编译器、静态清单对齐与通用 NeoForge 探针硬门禁。

因此，`custom_gameplay_semantics`（自定义机器配方逻辑、红石行为、特殊实体 AI）、`gui_visual_layout_and_interaction`（GUI 排版与交互）和 `multiplayer_and_edge_case_interactions` 等无法仅凭通用探针判定的语义，统一显式保留在 `pending_verification` 中，而不会伪装为“完整游戏玩法已验收”。

## 查看证据

在桌面实例中展开失败或需要关注的任务，查看任务 ID、原始错误和诊断。命令行可按 README 中的 `modport status` 用法读取实例或单个任务详情。具体报告引用位于：
- `artifacts/manifest-alignment-report.json`（静态清单对齐详情）
- `artifacts/neoforge-server-probe-report.json`（通用服务端探针与实时注册表比对）
- `artifacts/neoforge-client-probe-report.json`（通用客户端探针与主界面诊断）
- `artifacts/delivery-report.json` 或 `artifacts/artifact-verification-report.json`（最终交付与待验证清单）

对照所选 Minecraft、NeoForge、Java 版本以及被测试的交付产物；保留原始报告，避免手工更改冻结输入或 SDK 数据库。平台要求及已知边界见 [桌面版说明](DESKTOP.md)。
