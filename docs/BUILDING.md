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

ModPort 依赖 `dispatcher-sdk==0.9.0.dev1`（及其运行时依赖，如 `dbos>=3.0.0,<4`、`SQLAlchemy` 与可选的 `PyYAML`）。先安装 SDK 及其运行时依赖，再安装构建生成的 ModPort wheel。

```sh
git clone --depth 1 --branch v0.9.0.dev1 https://github.com/FlightDan/dispatcher-sdk.git dispatcher-sdk
.venv/bin/python -m pip wheel --no-deps ./dispatcher-sdk -w .
.venv/bin/python -m pip install ./dispatcher_sdk-0.9.0.dev1-py3-none-any.whl PyYAML
.venv/bin/python -m pip install /path/to/modport-VERSION-py3-none-any.whl
.venv/bin/python -m pip check
.venv/bin/modport --help
```

将路径和 `VERSION` 替换为实际下载或构建的文件。独立 ModPort 源码包与
wheel 不包含 SDK 或桌面运行时；不要假定 SDK 可从 PyPI 获取。
运行迁移还需按 README 配置模型服务凭据与平台依赖（默认使用 SDK 内嵌的 `BashHarnessAdapter`，无需安装 OpenCode）。

## 桌面包

组装脚本使用 Python 3.12+。准备官方运行时到 `build/desktop/downloads/`：

| 文件 | 来源 |
| --- | --- |
| `electron-linux.zip`、`electron-windows.zip` | [Electron 44.5.1](https://github.com/electron/electron/releases/tag/v44.5.1)，相应平台 x64 |
| `opencode-linux.tar.gz`、`opencode-windows.zip`、`opencode-LICENSE.txt`（可选） | [OpenCode 1.19.6](https://github.com/anomalyco/opencode/releases/tag/v1.19.6)，相应平台 x64 及许可证（仅使用 OpenCode 适配器时需要） |
| `python-windows.zip` | [Python 3.13.12 embeddable x64](https://www.python.org/ftp/python/3.13.12/python-3.13.12-embed-amd64.zip) |
| `python-linux.tar.gz` | [python-build-standalone](https://github.com/astral-sh/python-build-standalone/releases)，Python 3.13 x64，解压内容包含 `python/` |

组装脚本为目标 CPython 3.13 x64 联合解析并打包 SDK 与 ModPort 的运行时依赖（含 `dbos`、`SQLAlchemy`、`psycopg[binary]`、`pydantic-core`、`psutil`、`tree-sitter` 及其 Java/Kotlin 语法包、`httpx`、`click`、`packaging` 等平台标记与二进制 wheel）。跨平台或跨 Python 版本组装需要构建工具 `uv`（安装在构建环境中或置于 `PATH` 上）。离线时传入 `--wheelhouse PATH`，目录须包含该目标的全部传递依赖 wheel。同平台构建会使用隔离模式的干净 Python 解释器（`python -I`）对 `modport.desktop_service`、`modport.desktop_driver` 与 `modport.cli` 入口、已编译原生扩展（含 Tree-sitter JVM AST 解析）以及 `.pth`/`._pth` 隔离派生进程发现执行启动校验。

保留运行时归档中的 LICENSE 和第三方声明。组装时指定 SDK 0.9.0.dev1 源码和从该源码构建的 wheel（`opencode` 归档现已可选，默认使用嵌入式 `BashHarnessAdapter`）。

```sh
.venv/bin/python -m pip install uv
.venv/bin/python scripts/build_desktop.py --platform linux --sdk-root ./dispatcher-sdk --sdk-wheel ./dispatcher_sdk-0.9.0.dev1-py3-none-any.whl
```

默认输出为 `dist/desktop/`。包中包含运行时、ModPort 与 SDK 的对应源码、
构建脚本及许可文件。桌面包的 `source/README.md` 说明对应源码位置；在
`source/modport/` 下运行构建脚本时仍需准备上表的官方运行时。

构建成功只说明包已生成。原生平台启动、恢复、沙箱及实际目标游戏行为
需要另行执行验证，判断方法见 [结果与运行证据](EVIDENCE_PROTOCOL.md)。
