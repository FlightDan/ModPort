# 迁移工作流

ModPort 按准备、实现、确定性硬门禁与交付四个部分推进一次迁移。安装、模型配置与启动命令见 [README](../README.md)；桌面操作见 [桌面版说明](DESKTOP.md)。

## 准备与规划

提供源码仓库或本地项目，并指定源、目标 Minecraft、加载器和 Java 版本。ModPort 在环境准备阶段即执行只读版本规则扫描（缺少版本对规则时明确标记未完整覆盖）并对照目标 Minecraft/加载器 JAR 字节码核对 `@Mixin` 目标类、成员与描述符（同时覆盖常规迁移与 `handoff_candidate` 交接路径），将结构化确定性提示交付 `architect` 与 `coder`；随后完成构建准备与早期目标编译诊断，再结合源树静态清单（`source-manifest.json`）与依赖符号索引生成 `migration_inventory` 与 `migration_plan`。

### 按目标版本并行准备运行时探针

对于完整迁移（`validation_scope=full`）与独立制品验证（`artifact_verification`），`environment` 完成后立即启动并发子工作流 `probe_prepare_pipeline`，与 `codemod_prepare`、`architect`、`coder` 及集成构建**并行执行**，仅在 `target_verify` 之前等待探针锁定：

- **双层职责隔离**：检查项清单、报告格式、`MODPORT_NEOFORGE_PROBE` 标记/nonce 协议与评分规则固定归宿主所有；调用目标 Minecraft/加载器 API 的探针源码随目标版本适配。
- **缓存与分支策略**：按 `(target_loader, minecraft_version, loader_version)` 跨 Run 缓存已通过宿主验证的探针。缓存未命中时，对 NeoForge 26.x 目标优先在干净 MDK 空项目中编译并验证宿主模板；模板失败或目标为非 26.x 版本时，在隔离空工作区（不可见被迁移模组代码、独立会话）拉起 `probe_adapter` 代理按固定契约修改或编写，最多尝试 10 次，耗尽后提前挂起并报告宿主探针问题。
- **宿主验证与反例检测**：探针须在空 MDK 中编译通过、基线服务端/客户端运行通过并抵达 `TitleScreen`，且须检出宿主注入的反例缺陷（缺失期望模组，以及宿主反例模组 `modport_negctrl` 的无有效方块实体、异常物品、未绑定菜单、控件重叠与渲染异常）；反例模组与目标版本不兼容时如实标记为未验证，不计作通过。验证通过后锁定至宿主只读目录 `artifacts/harness-wiring/locked-probe` 供 `target_verify` 使用。

## 实现、集成与审查

`implementation`、`coder` 与 `development_integrate` 完成锁定目标版本下的代码与资源迁移；`code_cleanup` 与 `final_cleanup` 在不删减功能和不改动语义的前提下整理代码。`code_review` 负责只读审查代码实现是否存在占位、TODO 省略、双端安全缺陷或清单缺口，并通过结构化决策工具提交 `ok` 或 `rework`。

## 确定性硬门禁与待验证（`pending_verification`）

完整迁移与制品验证不再依赖模型抽取行为契约或编写自定义测试套件，而是由宿主统一执行三项零提示词确定性硬门禁：

1. **构建与静态清单对齐（`target_build`）**：执行清理、条件式 `runData` 与打包，校验工作区无未提交改动并产出主 JAR；抽取源树、目标工作区与成品 JAR 的静态清单（Mod ID、mixin、`DeferredRegister` 注册条目、MC 1.21+/26.1 单数化数据包目录、客户端物品模型/定义、语言键、`META-INF/neoforge.mods.toml` 及残留 `net.minecraftforge` 引用）完成交叉对齐（`artifacts/manifest-alignment-report.json`）。
2. **通用 NeoForge 服务端探针（`acceptance_build`）**：宿主在只读工作区与写时复制（CoW）隔离运行时中注入通用只读/自检探针模组 `modport_probe`，执行无头 `runServer`（如存在原生 `@GameTest` 则同步运行 `runGameTestServer`），核验 `ModList` 加载、全量实时 `BuiltInRegistries` 与静态清单一致性、主世界方块/实体置入与 `BlockEntity` 元数据保存、`ItemStack`/创造模式标签页实例化以及日志零资源解析错误（`artifacts/neoforge-server-probe-report.json`）。
3. **通用 NeoForge 客户端探针（`client_smoke`）**：在 `Xvfb` 虚拟显示环境中运行 `runClient` 与 `ClientDiagnostics` 生命周期监督，处理新手引导屏并稳定抵达 `TitleScreen`，校验客户端物品与创造模式标签页后优雅退出（`artifacts/neoforge-client-probe-report.json`）。
4. **独立制品验证（`artifact_verification`）**：对交付 JAR 在隔离类路径上复跑上述静态清单对齐与双端通用探针，且确保受保护产品源码与配置零篡改。

选择 `compile_package` 模式时，完成 `target_build`、静态清单对齐与 `code_review` 后直接进入 `acceptance_preflight` 与 `delivery`，延迟运行时探针。所有模式下，`delivery-report.json` 与 `artifact-verification-report.json` 均如实标记 `hard_gates_status: passed`、`acceptance_status: unverified` 及 `pending_verification` 待人工确认范围（自定义玩法语义、GUI 视觉与多人边界场景）。

## 运行隔离与预算调度

- **写时复制（CoW）运行时与缓存复用**：服务端、客户端探针及制品执行均从最近的干净 `committed/<seq>` 基线复制隔离运行时目录运行，崩溃或超时时自动隔离保存现场并回到干净基线；版本化 Gradle 缓存、JDK 与 NeoForm/Minecraft 资产通过宿主租约跨迁移安全复用。
- **按域监督与预算约束**：各阶段共享 Run 的总截止时间与总预算；停滞监督与异常诊断依据真实进程日志和结构化报告调度修复，可用 `modport status` 与 `modport continue` 检查与恢复已暂停或已修复软件的实例。
