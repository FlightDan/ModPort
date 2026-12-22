# 从源码构建

直接安装和使用请先看 [README](../README.md)。本页供下载源码后需要
自行构建 Python 包或桌面包的用户使用。

## Python 包

使用 Python 3.10+，从源码根目录运行：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install 'setuptools>=77' wheel
.venv/bin/python scripts/build_source.py
```

Windows 将解释器路径替换为 `.venv\Scripts\python.exe`。默认输出为
`dist/opensource/` 下的 wheel 和 sdist；可用 `--destination PATH` 修改
输出位置。脚本按公开文件清单构建，不下载 SDK，也不启动迁移或模型调用。
离线构建需预先准备 setuptools 和 wheel。

ModPort 依赖 `dispatcher-sdk==0.9.0.dev2`（及其运行时依赖，如 `dbos>=3.0.0,<4`、`SQLAlchemy` 与可选的 `PyYAML`）。先安装 SDK 及其运行时依赖，再安装构建生成的 ModPort wheel。

```sh
git clone --depth 1 --branch v0.9.0.dev2 https://github.com/FlightDan/dispatcher-sdk.git dispatcher-sdk
.venv/bin/python -m pip wheel --no-deps ./dispatcher-sdk -w .
.venv/bin/python -m pip install ./dispatcher_sdk-0.9.0.dev2-py3-none-any.whl PyYAML
.venv/bin/python -m pip install /path/to/modport-VERSION-py3-none-any.whl
.venv/bin/python -m pip check
.venv/bin/python -c "import modport; print(modport.__file__)"
```

将路径和 `VERSION` 替换为实际下载或构建的文件。独立 ModPort 源码包与
wheel 不包含 SDK 或桌面运行时；不要假定 SDK 可从 PyPI 获取。
运行迁移还需按 README 配置模型服务凭据与平台依赖（默认使用 SDK 内嵌的 `DurableAgentRuntime`，无需安装 OpenCode）。

## 前端构建与 OpenAPI 类型校验

桌面版和远程进度监控页面共享同一套构建于 `src/modport/ui_static/` 的前端资源（React 19 + TypeScript + Vite + Tailwind CSS v4 + React Flow），API 类型由 FastAPI OpenAPI Schema 自动生成：

```sh
cd frontend
pnpm install --frozen-lockfile
pnpm check:api
pnpm typecheck
pnpm test
pnpm build
```

如需在修改后端 Pydantic Schema 后重新生成前端类型，运行 `pnpm gen:api`。

## 桌面包

仓库包含 Windows 沙箱所需的 `src/modport/windows_java/volume-agent.jar`。
修改对应 Java 源码后，用 JDK 17 和本地的 `org.ow2.asm:asm:9.9.1` 重新生成它。

```sh
.venv/bin/python scripts/build_windows_volume_agent.py /path/to/asm-9.9.1.jar
```

桌面外壳位于 `src-tauri/`（Tauri v2 + Rust），构建需要 Rust stable、Node.js 22+ 与 pnpm；Linux 另需系统 WebKitGTK 4.1 开发头文件（如 `libwebkit2gtk-4.1-dev`、`libgtk-3-dev`、`librsvg2-dev`、`libayatana-appindicator3-dev`），Windows 使用系统 WebView2，macOS 使用系统 WKWebView：

```sh
./frontend/node_modules/.bin/tauri build
```

若直接调用 Cargo 交叉编译（如 `--target aarch64-apple-darwin`），须保持 `src-tauri/Cargo.toml` 默认启用的 `custom-protocol` 特性（或显式传入 `--features tauri/custom-protocol`），以确保 `src/modport/ui_static/` 静态资源嵌入二进制而非回退到 `devUrl`。`scripts/build_desktop.py` 在组装前会校验外壳二进制已内嵌当前前端构建产物。

如需组装包含嵌入式 Python 运行时、Dispatcher SDK 与对应源码的便携分发包，组装脚本使用 Python 3.12+。将已编译的 Tauri 二进制文件置于 `src-tauri/target/<rust-target>/release/` 或 `src-tauri/target/release/`（或传入 `--tauri-binary PATH` / 准备 `tauri-<platform>.zip`），并准备官方 Python 运行时到 `build/desktop/downloads/`：

| 文件 | 来源 |
| --- | --- |
| `tauri-linux.zip`、`tauri-windows.zip`、`tauri-macos-arm64.zip`（或 `--tauri-binary PATH`） | 从本仓库 `src-tauri/` 使用 Tauri v2 构建的 `modport-desktop` / `modport-desktop.exe` |
| `opencode-linux.tar.gz`、`opencode-windows.zip`、`opencode-macos-arm64.tar.gz`、`opencode-LICENSE.txt`（可选） | [OpenCode 1.19.6](https://github.com/anomalyco/opencode/releases/tag/v1.19.6)，相应平台及许可证（仅使用 OpenCode 适配器时需要） |
| `python-windows.zip` | [Python 3.13.12 embeddable x64](https://www.python.org/ftp/python/3.13.12/python-3.13.12-embed-amd64.zip) |
| `python-linux.tar.gz`、`python-macos-arm64.tar.gz`、`python-macos-x64.tar.gz` | [python-build-standalone](https://github.com/astral-sh/python-build-standalone/releases)，Python 3.13 对应平台，解压内容包含 `python/` |

组装脚本为目标 CPython 3.13 x64 联合解析并打包 SDK 与 ModPort 的运行时依赖（含 `fastapi`、`uvicorn`、`dbos`、`SQLAlchemy`、`psycopg[binary]`、`pydantic-core`、`psutil`、`tree-sitter` 及其 Java/Kotlin 语法包、`httpx`、`click`、`packaging` 等平台标记与二进制 wheel）。跨平台或跨 Python 版本组装需要构建工具 `uv`（安装在构建环境中或置于 `PATH` 上）。离线时传入 `--wheelhouse PATH`，目录须包含该目标的全部传递依赖 wheel。同平台构建会使用隔离模式的干净 Python 解释器（`python -I`）对 `modport.ui_server`、`modport.desktop_service`、`modport.desktop_driver` 等后端入口、已编译原生扩展（含 Tree-sitter JVM AST 解析）以及 `.pth`/`._pth` 隔离派生进程发现执行启动校验。

保留运行时归档中的 LICENSE 和第三方声明。组装时指定 SDK 0.9.0.dev2 源码和从该源码构建的 wheel（`opencode` 归档现已可选，默认使用嵌入式 `DurableAgentRuntime`）。

```sh
.venv/bin/python -m pip install uv
.venv/bin/python scripts/build_desktop.py --platform linux --sdk-root ./dispatcher-sdk --sdk-wheel ./dispatcher_sdk-0.9.0.dev2-py3-none-any.whl
```

默认输出为 `dist/desktop/`。包中包含运行时、ModPort 与 SDK 的对应源码、
构建脚本及许可文件。桌面包的 `source/README.md` 说明对应源码位置；在
`source/modport/` 下运行构建脚本时仍需准备上表的官方运行时。

构建成功只说明包已生成。原生平台启动、恢复、沙箱及实际目标游戏行为
需要另行执行验证，判断方法见 [结果与运行证据](EVIDENCE_PROTOCOL.md)。
