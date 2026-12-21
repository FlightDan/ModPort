"""Assemble portable desktop bundles from official downloaded runtimes.

Run from the current source checkout. No migration evidence or credentials are
included. Runtime downloads are prepared separately; this script does not add
checksum or fingerprint verification.
"""
from __future__ import annotations

import argparse
import ast
from collections.abc import Sequence
from email.parser import BytesParser
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import platform as host_platform
import plistlib
import re
import shutil
import subprocess
import sys
import stat
import tarfile
import zipfile

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 with the documented setuptools build dependency.
    from setuptools._vendor import tomli as tomllib

from build_source import copy_file, copy_project_sources, copy_source_tree, require_local_path


SDK_SOURCE_FILES = (
    'pyproject.toml', 'LICENSE', 'NOTICE', 'README.md', 'MANIFEST.in',
)
SDK_RELEASE_FILES = (
    'setup.py', 'setup.cfg', 'README.zh-CN.md', 'CHANGELOG.md', 'CONTRIBUTING.md',
    'SECURITY.md', 'PROVENANCE.md', 'RELEASING.md', 'SOURCE_MANIFEST.json', 'PKG-INFO',
)
SDK_SOURCE_DIRECTORIES = ('docs', 'examples', 'tests', 'scripts', 'wiki', 'DocsforAgents')


def project_metadata(root: Path):
    path = root / 'pyproject.toml'
    require_local_path(path, root)
    with path.open('rb') as stream:
        return tomllib.load(stream)['project']


def workflow_version(root: Path):
    path = root / 'src' / 'modport' / 'workflow_version.py'
    require_local_path(path, root)
    for statement in ast.parse(path.read_text(encoding='utf-8')).body:
        if isinstance(statement, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == 'NEWEST_WORKFLOW_VERSION'
                for target in statement.targets):
            value = ast.literal_eval(statement.value)
            if type(value) is int:
                return value
    raise ValueError('Current source must declare an integer NEWEST_WORKFLOW_VERSION')


def _copy_installed_runtime_closure(requirements: Sequence[str], runtime: Path) -> None:
    """Copy already-installed transitive runtime distributions into `runtime` on offline native hosts."""
    import importlib.metadata as md
    from packaging.markers import default_environment
    from packaging.requirements import Requirement

    def _norm(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower()

    base_env = default_environment()

    def _should_include(req: Requirement, active_extras: set[str]) -> bool:
        if req.marker is None:
            return True
        if req.marker.evaluate({**base_env, "extra": ""}):
            return True
        return any(req.marker.evaluate({**base_env, "extra": ext}) for ext in active_extras if ext)

    copied_packages: set[str] = set()
    evaluated_extras: dict[str, set[str]] = {}
    queue: list[tuple[str, set[str]]] = []
    for req_str in requirements:
        req = Requirement(req_str)
        if _should_include(req, set()):
            queue.append((req.name, {_norm(e) for e in req.extras}))

    while queue:
        pkg_name, req_extras = queue.pop(0)
        norm = _norm(pkg_name)
        tokens_needed = {"", *req_extras}
        already = evaluated_extras.setdefault(norm, set())
        new_tokens = tokens_needed - already
        if not new_tokens and norm in copied_packages:
            continue
        already.update(new_tokens)
        dist = md.distribution(pkg_name)
        if norm not in copied_packages:
            copied_packages.add(norm)
            base = Path(dist.locate_file("")).resolve()
            for rel in dist.files or ():
                rel_str = str(rel)
                if (rel_str.startswith("..")
                        or (rel.parts and rel.parts[0] in {"..", "bin", "Scripts"})
                        or "__pycache__" in rel.parts
                        or rel_str.endswith((".pyc", ".pyo"))):
                    continue
                src = (base / rel_str).resolve()
                if not src.exists() or not src.is_relative_to(base):
                    continue
                dst = runtime / rel_str
                if src.is_dir():
                    dst.mkdir(parents=True, exist_ok=True)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
        active = {e for e in already if e}
        for sub_str in dist.requires or ():
            sub_req = Requirement(sub_str)
            if _should_include(sub_req, active):
                queue.append((sub_req.name, {_norm(e) for e in sub_req.extras}))


def _uv_command() -> list[str]:
    if importlib.util.find_spec("uv") is not None:
        return [sys.executable, "-m", "uv"]
    if uv_bin := shutil.which("uv"):
        return [uv_bin]
    return [sys.executable, "-m", "uv"]


_PLATFORM_SPECS: dict[str, dict[str, object]] = {
    'windows': {
        'bundle_dir': 'ModPort-windows-x64',
        'uv_target': 'x86_64-pc-windows-msvc',
        'python_archive': 'python-windows.zip',
        'opencode_archive': 'opencode-windows.zip',
        'is_macos': False,
        'rust_target': 'x86_64-pc-windows-msvc',
    },
    'linux': {
        'bundle_dir': 'ModPort-linux-x64',
        'uv_target': 'x86_64-unknown-linux-gnu',
        'python_archive': 'python-linux.tar.gz',
        'opencode_archive': 'opencode-linux.tar.gz',
        'is_macos': False,
        'rust_target': 'x86_64-unknown-linux-gnu',
    },
    'macos-arm64': {
        'bundle_dir': 'ModPort-macos-arm64',
        'uv_target': 'aarch64-apple-darwin',
        'python_archive': 'python-macos-arm64.tar.gz',
        'opencode_archive': 'opencode-macos-arm64.tar.gz',
        'is_macos': True,
        'rust_target': 'aarch64-apple-darwin',
    },
    'macos-x64': {
        'bundle_dir': 'ModPort-macos-x64',
        'uv_target': 'x86_64-apple-darwin',
        'python_archive': 'python-macos-x64.tar.gz',
        'opencode_archive': 'opencode-macos-x64.tar.gz',
        'is_macos': True,
        'rust_target': 'x86_64-apple-darwin',
    },
}


def _platform_spec(platform: str) -> dict[str, object]:
    if platform not in _PLATFORM_SPECS:
        raise ValueError(f'Unsupported desktop target platform: {platform}')
    return _PLATFORM_SPECS[platform]


def _host_platform_key() -> str | None:
    if sys.platform == 'win32':
        return 'windows'
    if sys.platform.startswith('linux'):
        return 'linux'
    if sys.platform == 'darwin':
        mach = host_platform.machine().lower()
        return 'macos-arm64' if mach in {'arm64', 'aarch64'} else 'macos-x64'
    return None


def _install_runtime_requirements(
    requirements: Sequence[str],
    runtime: Path,
    *,
    platform: str | None = None,
    python_version: str | None = None,
    wheelhouse: Path | None = None,
) -> None:
    if not requirements:
        return
    host = _host_platform_key()
    local_version = f"{sys.version_info.major}.{sys.version_info.minor}"
    python_version = python_version or local_version
    native_arch = platform is None or host_platform.machine().lower() in {"x86_64", "amd64", "aarch64", "arm64"}
    platform = platform or host
    is_native_local = (platform == host and python_version == local_version and native_arch)
    if is_native_local:
        install = [sys.executable, "-m", "pip", "install", "--ignore-installed"]
    else:
        target = str(_platform_spec(str(platform))["uv_target"])
        install = [*_uv_command(), "pip", "install", "--python-platform", target,
                   "--python-version", python_version]
    if wheelhouse is not None:
        install.extend(["--no-index", "--find-links", str(wheelhouse)])
    try:
        subprocess.run([*install, "--target", str(runtime), "--only-binary", ":all:", *requirements], check=True)
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        if wheelhouse is None and is_native_local:
            _copy_installed_runtime_closure(requirements, runtime)
            return
        if not is_native_local and importlib.util.find_spec("uv") is None and shutil.which("uv") is None:
            raise RuntimeError(
                "Cross-platform or cross-Python desktop runtime assembly requires 'uv' "
                "(install via 'pip install uv' or place 'uv' on PATH)."
            ) from exc
        raise


def extract_sdk_wheel(wheel: Path, runtime: Path, version: str, *, platform: str | None = None,
                      python_version: str | None = None, wheelhouse: Path | None = None,
                      extra_requirements: Sequence[str] = ()):
    """Install the supplied official wheel as-is, including its unconditional runtime dependencies."""
    require_local_path(wheel, wheel.parent)
    with zipfile.ZipFile(wheel) as archive:
        metadata_paths = [name for name in archive.namelist() if name.endswith('.dist-info/METADATA')]
        if len(metadata_paths) != 1:
            raise ValueError('SDK wheel must contain one distribution metadata record')
        metadata = BytesParser().parsebytes(archive.read(metadata_paths[0]))
        if metadata.get('Name') != 'dispatcher-sdk' or metadata.get('Version') != version:
            raise ValueError('SDK wheel release version must match the corresponding SDK source')
        distribution = PurePosixPath(metadata_paths[0]).parts[0]
        for entry in archive.infolist():
            path = PurePosixPath(entry.filename)
            if (not path.parts or path.is_absolute() or '..' in path.parts
                    or '\\' in entry.filename
                    or path.parts[0] not in {'dispatcher_sdk', distribution}
                    or stat.S_ISLNK(entry.external_attr >> 16)):
                raise ValueError(f'Unsafe SDK wheel entry: {entry.filename}')
        archive.extractall(runtime)
    requirements = [
        req for req in metadata.get_all("Requires-Dist", [])
        if not re.search(r";\s*extra\s*==", req)
    ]
    combined_requirements = [*requirements, *extra_requirements]
    _install_runtime_requirements(
        combined_requirements,
        runtime,
        platform=platform,
        python_version=python_version,
        wheelhouse=wheelhouse,
    )


def _verify_runtime_closure(runtime: Path, *, platform: str, python_version: str = "3.13") -> None:
    """Statically verify transitive dist closure, RECORD completeness, and OS binary match for any target."""
    from packaging.requirements import Requirement

    lock_file = runtime / ".lock"
    if lock_file.is_file():
        lock_file.unlink()

    is_win = platform == "windows"
    is_mac = platform.startswith("macos")
    target_env = {
        "os_name": "nt" if is_win else "posix",
        "sys_platform": "win32" if is_win else ("darwin" if is_mac else "linux"),
        "platform_machine": "AMD64" if is_win else ("arm64" if platform == "macos-arm64" else "x86_64"),
        "platform_python_implementation": "CPython",
        "platform_release": "10" if is_win else ("23.0.0" if is_mac else "6.0.0"),
        "platform_system": "Windows" if is_win else ("Darwin" if is_mac else "Linux"),
        "platform_version": "10.0.19045" if is_win else "",
        "python_version": python_version,
        "python_full_version": f"{python_version}.0",
        "implementation_name": "cpython",
        "implementation_version": f"{python_version}.0",
        "extra": "",
    }
    dists: dict[str, tuple[str, list[str]]] = {}
    for info_dir in sorted(runtime.glob("*.dist-info")):
        meta_path = info_dir / "METADATA"
        if not meta_path.is_file():
            continue
        meta = BytesParser().parsebytes(meta_path.read_bytes())
        name = meta.get("Name")
        if name:
            norm = re.sub(r"[-_.]+", "-", name).lower()
            dists[norm] = (name, list(meta.get_all("Requires-Dist", [])))
        rec_path = info_dir / "RECORD"
        if rec_path.is_file():
            for line in rec_path.read_text(encoding="utf-8", errors="replace").splitlines():
                rel = line.split(",", 1)[0].strip()
                if (
                    not rel
                    or rel.startswith("..")
                    or rel.startswith(("bin/", "Scripts/"))
                    or "__pycache__" in rel.split("/")
                    or rel.endswith((".pyc", ".pyo"))
                ):
                    continue
                if not (runtime / rel).exists():
                    raise RuntimeError(f"Bundled runtime for {platform} missing RECORD file {rel!r} from {info_dir.name}")

    missing_reqs: list[str] = []
    for _norm, (pkg_name, reqs) in sorted(dists.items()):
        for raw_req in reqs:
            req = Requirement(raw_req)
            if req.marker is not None and not req.marker.evaluate(target_env):
                continue
            req_norm = re.sub(r"[-_.]+", "-", req.name).lower()
            if req_norm not in dists:
                missing_reqs.append(f"{pkg_name} -> {raw_req}")
    if missing_reqs:
        raise RuntimeError(f"Bundled runtime for {platform} missing transitive dependencies: {', '.join(missing_reqs[:10])}")

    if is_win and any(runtime.rglob("*.so")):
        raise RuntimeError("Windows desktop runtime unexpectedly contains POSIX .so native extensions")
    if not is_win and any(runtime.rglob("*.pyd")):
        raise RuntimeError(f"{platform} desktop runtime unexpectedly contains Windows .pyd native extensions")


def smoke_backend(python: Path, runtime: Path):
    runtime_root = runtime.resolve()
    modules = ["modport.desktop_service"]
    if (runtime / "modport" / "desktop_driver.py").is_file():
        modules.append("modport.desktop_driver")
    if (runtime / "modport" / "cli.py").is_file():
        modules.append("modport.cli")
    checks = [
        "import sys",
        "from pathlib import Path",
        "root = Path(sys.argv[1]).resolve()",
        "sys.path.insert(0, str(root))",
        *[f"from {m} import main as _{idx}" for idx, m in enumerate(modules)],
        "import modport",
        "assert Path(modport.__file__).resolve().is_relative_to(root)",
    ]
    if (runtime / "modport" / "ui_server" / "__init__.py").is_file():
        checks.extend([
            "import fastapi, uvicorn",
            "from modport.ui_server import create_app",
            "assert callable(create_app)",
            'assert Path(fastapi.__file__).resolve().is_relative_to(root)',
            'assert Path(uvicorn.__file__).resolve().is_relative_to(root)',
        ])
    if (runtime / "modport" / "tui" / "__init__.py").is_file() and (runtime / "textual").is_dir():
        checks.extend([
            "import textual, rich",
            "from modport.tui.cli import main as _tui_main",
            "assert callable(_tui_main)",
            'assert Path(textual.__file__).resolve().is_relative_to(root)',
            'assert Path(rich.__file__).resolve().is_relative_to(root)',
        ])
    if (runtime / "modport" / "jvm_ast.py").is_file():
        checks.extend([
            "import click, httpx, packaging.version, psutil, pydantic, pydantic_core, tree_sitter, tree_sitter_java, tree_sitter_kotlin",
            "from modport.jvm_ast import extract_jvm_manifest_facts, java_import_spans",
            "import modport.http_transport, modport.manifest_alignment",
            'assert packaging.version.Version("2.0.0") > packaging.version.Version("1.0.2")',
            "assert psutil.Process().pid > 0",
            'assert java_import_spans("import a.B;\\nclass C {}\\n") == [("a.B", 7, 10)]',
            'assert extract_jvm_manifest_facts("package demo\\nclass K\\n", is_kotlin=True) is not None',
            'for _mod in (pydantic_core, psutil, tree_sitter, tree_sitter_java, tree_sitter_kotlin):\n    assert Path(_mod.__file__).resolve().is_relative_to(root)',
        ])
        if (runtime / "dispatcher_sdk").is_dir():
            checks.extend([
                "import dispatcher_sdk, dbos, greenlet, psycopg, sqlalchemy, yaml",
                "assert Path(dispatcher_sdk.__file__).resolve().is_relative_to(root)",
                "assert Path(greenlet.__file__).resolve().is_relative_to(root)",
                'assert psycopg.pq.__impl__ in {"binary", "c", "python"}',
            ])
    subprocess.run(
        [str(python), "-I", "-S", "-c", "\n".join(checks), str(runtime_root)],
        check=True,
    )
    has_win_pth = any(python.parent.glob("python*._pth")) or (
        len(python.parents) >= 2
        and (python.parents[1] / "Lib" / "site-packages" / "modport-runtime.pth").is_file()
    )
    has_posix_pth = len(python.parents) >= 2 and any(
        (python.parents[1] / "lib").glob("python*/site-packages/modport-runtime.pth")
    )
    if has_win_pth or has_posix_pth:
        pth_checks = [
            "import sys",
            "from pathlib import Path",
            "root = Path(sys.argv[1]).resolve()",
            "import modport",
            "assert Path(modport.__file__).resolve().is_relative_to(root)",
        ]
        if (runtime / "dispatcher_sdk").is_dir():
            pth_checks.extend([
                "import dispatcher_sdk",
                "assert Path(dispatcher_sdk.__file__).resolve().is_relative_to(root)",
            ])
        if (runtime / "modport" / "jvm_ast.py").is_file():
            pth_checks.extend([
                "from modport.jvm_ast import java_import_spans",
                'assert java_import_spans("import a.B;\\nclass C {}\\n") == [("a.B", 7, 10)]',
            ])
        subprocess.run(
            [str(python), "-I", "-c", "\n".join(pth_checks), str(runtime_root)],
            cwd=str(runtime_root.parent),
            check=True,
        )


def copy_sdk_sources(root: Path, destination: Path):
    copy_source_tree(root, 'src/dispatcher_sdk', destination / 'src' / 'dispatcher_sdk')
    for name in SDK_SOURCE_FILES:
        copy_file(root / name, destination / name, root=root)
    for name in SDK_RELEASE_FILES:
        if (root / name).exists() or (root / name).is_symlink():
            copy_file(root / name, destination / name, root=root)
    for name in SDK_SOURCE_DIRECTORIES:
        if (root / name).exists() or (root / name).is_symlink():
            copy_source_tree(root, name, destination / name)
    workflows = root / '.github' / 'workflows'
    if workflows.exists() or workflows.is_symlink():
        require_local_path(workflows, root)
        for path in sorted(workflows.iterdir()):
            if path.suffix in {'.yml', '.yaml'}:
                copy_file(path, destination / path.relative_to(root), root=root)


def archive_bundle(bundle: Path, platform: str):
    destination = bundle.with_suffix('.zip' if platform == 'windows' else '.tar.gz')
    temporary = destination.with_name(destination.name + '.partial')
    if platform == 'windows':
        with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
            for file in sorted(bundle.rglob('*')):
                archive.write(file, file.relative_to(bundle.parent).as_posix())
    else:
        with tarfile.open(temporary, 'w:gz', compresslevel=3) as archive:
            archive.add(bundle, arcname=bundle.name)
    temporary.replace(destination)
    return str(destination)


def _verify_tauri_binary_embeds_frontend(binary_path: Path, root: Path) -> None:
    """Reject dev-mode or stale Tauri shells that omit the built ui_static frontend assets."""
    assets_dir = root / 'src' / 'modport' / 'ui_static' / 'assets'
    if not assets_dir.is_dir():
        return
    expected = sorted(
        f'assets/{entry.name}'
        for entry in assets_dir.iterdir()
        if entry.is_file() and entry.suffix in {'.js', '.css'}
    )
    if not expected:
        return
    payload = binary_path.read_bytes()
    missing = [rel for rel in expected if rel.encode('utf-8') not in payload]
    if missing:
        raise ValueError(
            f'Tauri v2 shell binary {binary_path} is missing embedded frontend assets '
            f'(e.g. {missing[0]}); rebuild src-tauri with `tauri build` or '
            '`cargo build --release --features tauri/custom-protocol` after `pnpm build`'
        )


def _install_tauri_shell(platform: str, root: Path, downloads: Path, shell_dir: Path, tauri_binary: Path | None) -> None:
    spec = _platform_spec(platform)
    target_name = 'ModPort.exe' if platform == 'windows' else 'ModPort'
    installed = shell_dir / target_name
    shell_dir.mkdir(parents=True, exist_ok=True)
    if tauri_binary is not None:
        source = tauri_binary.expanduser().absolute()
        require_local_path(source, source.parent)
        copy_file(source, installed, root=source.parent)
        if platform != 'windows':
            installed.chmod(0o755)
        _verify_tauri_binary_embeds_frontend(installed, root)
        return
    archive_path = downloads / f'tauri-{platform}.zip'
    if archive_path.is_file():
        with zipfile.ZipFile(archive_path) as archive:
            archive.extractall(shell_dir)
        raw_name = 'modport-desktop.exe' if platform == 'windows' else 'modport-desktop'
        if (shell_dir / raw_name).is_file() and not installed.exists():
            (shell_dir / raw_name).rename(installed)
        if not installed.is_file():
            raise FileNotFoundError(f'Tauri v2 shell binary {target_name} missing inside {archive_path}')
        if platform != 'windows':
            installed.chmod(0o755)
        _verify_tauri_binary_embeds_frontend(installed, root)
        return
    raw_name = 'modport-desktop.exe' if platform == 'windows' else 'modport-desktop'
    candidates = [
        root / 'src-tauri' / 'target' / str(spec['rust_target']) / 'release' / raw_name,
        root / 'src-tauri' / 'target' / 'release' / raw_name,
    ]
    for candidate in candidates:
        if candidate.is_file():
            copy_file(candidate, installed, root=root)
            if platform != 'windows':
                installed.chmod(0o755)
            _verify_tauri_binary_embeds_frontend(installed, root)
            return
    raise FileNotFoundError(
        f'Tauri v2 shell binary missing for {platform}; build src-tauri first, '
        f'pass --tauri-binary PATH, or provide {archive_path}'
    )


def _install_tui_launcher(platform: str, bundle: Path) -> None:
    """Write a portable `modport-tui` launcher sharing the bundled isolated Python runtime."""
    if platform == 'windows':
        launcher = bundle / 'modport-tui.cmd'
        launcher.write_text(
            '@echo off\r\n'
            '"%~dp0python\\python.exe" -I -m modport.tui %*\r\n',
            encoding='utf-8',
        )
        return
    rel_py = (
        'ModPort.app/Contents/Resources/python/bin/python3'
        if platform.startswith('macos')
        else 'python/bin/python3'
    )
    launcher = bundle / 'modport-tui'
    launcher.write_text(
        '#!/usr/bin/env sh\n'
        'set -eu\n'
        'HERE="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"\n'
        f'exec "$HERE/{rel_py}" -I -m modport.tui "$@"\n',
        encoding='utf-8',
    )
    launcher.chmod(0o755)


def _write_macos_app_metadata(app_bundle: Path, *, root: Path, application_version: str, identifier: str) -> None:
    contents = app_bundle / 'Contents'
    resources = contents / 'Resources'
    resources.mkdir(parents=True, exist_ok=True)
    icon_src = root / 'src-tauri' / 'icons' / 'icon.icns'
    if icon_src.is_file():
        copy_file(icon_src, resources / 'icon.icns', root=root)
    info_plist = {
        'CFBundleDevelopmentRegion': 'en',
        'CFBundleDisplayName': 'ModPort',
        'CFBundleExecutable': 'ModPort',
        'CFBundleIconFile': 'icon.icns',
        'CFBundleIdentifier': identifier,
        'CFBundleInfoDictionaryVersion': '6.0',
        'CFBundleName': 'ModPort',
        'CFBundlePackageType': 'APPL',
        'CFBundleShortVersionString': application_version,
        'CFBundleVersion': application_version,
        'LSMinimumSystemVersion': '11.0',
        'NSHighResolutionCapable': True,
        'NSSupportsAutomaticGraphicsSwitching': True,
    }
    (contents / 'Info.plist').write_bytes(plistlib.dumps(info_plist, fmt=plistlib.FMT_XML))


def assemble(
    platform: str,
    root: Path,
    destination: Path,
    sdk_root: Path,
    sdk_wheel: Path | None = None,
    *,
    wheelhouse: Path | None = None,
    tauri_binary: Path | None = None,
):
    spec = _platform_spec(platform)
    is_macos = bool(spec['is_macos'])
    sdk_root = sdk_root.expanduser().absolute()
    if not (sdk_root / 'src' / 'dispatcher_sdk').is_dir():
        raise ValueError('SDK source is missing; place the finalized checkout in '
                         'dispatcher-sdk/ or pass --sdk-root PATH')
    modport_project = project_metadata(root)
    sdk_version = project_metadata(sdk_root)['version']
    pins = {match.group(1) for requirement in modport_project.get('dependencies', [])
            if (match := re.fullmatch(r'dispatcher[-_]sdk\s*==\s*([A-Za-z0-9.+_-]+)',
                                      requirement.strip(), re.IGNORECASE))}
    if pins != {sdk_version}:
        raise ValueError('SDK source release must match the exact ModPort dispatcher-sdk dependency pin')
    sdk_wheel = (sdk_wheel or root / 'build' / 'sdk-release' / sdk_version /
                 f'dispatcher_sdk-{sdk_version}-py3-none-any.whl').expanduser().absolute()
    tauri_conf_path = root / 'src-tauri' / 'tauri.conf.json'
    require_local_path(tauri_conf_path, root)
    tauri_conf = json.loads(tauri_conf_path.read_text(encoding='utf-8'))
    application_version = tauri_conf['version']
    bundle_identifier = tauri_conf.get('identifier', 'io.github.flightdan.modport')
    downloads = root / 'build' / 'desktop' / 'downloads'
    bundle = destination / str(spec['bundle_dir'])
    if bundle.exists():
        shutil.rmtree(bundle)
    bundle.mkdir(parents=True)
    if is_macos:
        app_bundle = bundle / 'ModPort.app'
        shell_dir = app_bundle / 'Contents' / 'MacOS'
        payload_root = app_bundle / 'Contents' / 'Resources'
        payload_root.mkdir(parents=True, exist_ok=True)
        _write_macos_app_metadata(
            app_bundle,
            root=root,
            application_version=application_version,
            identifier=bundle_identifier,
        )
    else:
        shell_dir = bundle
        payload_root = bundle
    _install_tauri_shell(platform, root, downloads, shell_dir, tauri_binary)
    _install_tui_launcher(platform, bundle)
    runtime = payload_root / 'runtime'
    runtime.mkdir(parents=True, exist_ok=True)
    copy_source_tree(root, 'src/modport', runtime / 'modport')
    app_requirements = [
        req for req in modport_project.get('dependencies', [])
        if not re.match(r'dispatcher[-_]sdk\b', req.strip(), re.IGNORECASE)
    ]
    extract_sdk_wheel(
        sdk_wheel,
        runtime,
        sdk_version,
        platform=platform,
        python_version="3.13",
        wheelhouse=wheelhouse,
        extra_requirements=app_requirements,
    )
    metadata = runtime / ('modport-' + modport_project['version'] + '.dist-info')
    metadata.mkdir()
    fields = ['Metadata-Version: 2.1', 'Name: ' + modport_project['name'],
              'Version: ' + modport_project['version']]
    if modport_project.get('requires-python'):
        fields.append('Requires-Python: ' + modport_project['requires-python'])
    fields.extend('Requires-Dist: ' + requirement for requirement in modport_project.get('dependencies', []))
    (metadata / 'METADATA').write_text('\n'.join(fields) + '\n', encoding='utf-8')
    _verify_runtime_closure(runtime, platform=platform, python_version="3.13")
    tools = payload_root / 'tools'
    tools.mkdir(parents=True, exist_ok=True)
    has_opencode = False
    opencode_archive = downloads / str(spec['opencode_archive'])
    if platform == 'windows':
        if opencode_archive.is_file():
            with zipfile.ZipFile(opencode_archive) as archive:
                archive.extractall(tools)
            has_opencode = True
    else:
        if opencode_archive.is_file():
            with tarfile.open(opencode_archive) as archive:
                archive.extractall(tools, filter='data')
            if (tools / 'opencode').is_file():
                (tools / 'opencode').chmod(0o755)
            has_opencode = True
    licenses = payload_root / 'licenses'
    licenses.mkdir(parents=True, exist_ok=True)
    for name in ('LICENSE', 'NOTICE', 'ATTRIBUTION.md', 'THIRD_PARTY_NOTICES.md'):
        copy_file(root / name, bundle / name, root=root)
        if payload_root != bundle:
            copy_file(root / name, payload_root / name, root=root)
    for name in ('LICENSE', 'NOTICE'):
        copy_file(sdk_root / name, licenses / ('dispatcher-sdk-' + name + '.txt'), root=sdk_root)
    opencode_license = downloads / 'opencode-LICENSE.txt'
    if opencode_license.is_file():
        copy_file(opencode_license, licenses / 'OpenCode-LICENSE.txt', root=root)
    python_archive = downloads / str(spec['python_archive'])
    if platform == 'windows':
        python = payload_root / 'python'
        python.mkdir()
        with zipfile.ZipFile(python_archive) as archive:
            archive.extractall(python)
        # Embedded Python enables only the bundled source root and stdlib.
        (python / 'python313._pth').write_text('python313.zip\n.\n../runtime\n', encoding='utf-8')
    else:
        with tarfile.open(python_archive) as archive:
            archive.extractall(payload_root, filter='data')
        # -I host MCP subprocesses need the bundled SDK without relying on env.
        site = next((payload_root / 'python' / 'lib').glob('python*/site-packages'))
        (site / 'modport-runtime.pth').write_text('../../../../runtime\n', encoding='utf-8')
    if _host_platform_key() == platform:
        interpreter = payload_root / "python" / ("python.exe" if platform == "windows" else "bin/python3")
        smoke_backend(interpreter.absolute(), runtime)
    copy_file(root / 'docs' / 'DESKTOP.md', bundle / '使用说明.md', root=root)
    if is_macos:
        (bundle / '首次打开说明-macOS.txt').write_text(
            'ModPort macOS 测试包首次打开说明\n'
            '================================\n\n'
            '本测试包采用 ad-hoc 签名（尚未经过 Apple 公证）。首次解压后请先在终端进入\n'
            '本解压目录执行一次以下命令，一并清除 ModPort.app 与 modport-tui 的隔离属性\n'
            '（避免 macOS 提示“已损坏/无法验证开发者”或终端运行报 operation not permitted）：\n\n'
            '  xattr -dr com.apple.quarantine .\n\n'
            '桌面版（GUI）：直接双击 ModPort.app（或将其拖入 /Applications 使用）。\n'
            '终端版（TUI）：在本目录终端中直接运行 ./modport-tui（与桌面版共享同一数据目录）。\n'
            '应用数据默认保存在 ~/.modport，启动日志位于 ~/.modport/logs/startup-error.log。\n',
            encoding='utf-8',
        )
    # Supply the exact editable sources and build instructions with the binaries.
    # Do not package local validation records, Run data or an unrelated SDK tree.
    source = bundle / 'source'
    copy_project_sources(root, source / 'modport')
    sdk_source = source / 'dispatcher-sdk'
    copy_sdk_sources(sdk_root, sdk_source)
    (source / 'README.md').write_text(
        '# Corresponding source\n\n'
        'ModPort source (including `frontend/` and `src-tauri/`) is in `modport/`; '
        'the exact supplied SDK source is in `dispatcher-sdk/`. See `modport/docs/BUILDING.md` '
        'for build instructions.\n'
        'Install the SDK first, then ModPort. Rebuilding the desktop bundle also '
        'requires the Rust toolchain, Node/pnpm, and official Python runtime archives documented there.\n'
        'The runtime Python modules in `../runtime/` are also supplied as source.\n',
        encoding='utf-8',
    )
    build_info = {
        'application_version': application_version,
        'workflow_version': workflow_version(root),
        'modport_version': modport_project['version'],
        'sdk_version': sdk_version,
        'desktop_shell': 'tauri-v2',
        'opencode_version': '1.19.6' if has_opencode else None,
        'agent_runtime': 'DurableAgentRuntime',
        'platform': platform,
        'native_windows_acceptance': 'unverified' if platform == 'windows' else None,
        'native_macos_acceptance': 'unverified' if is_macos else None,
    }
    build_info_text = json.dumps(build_info, indent=2) + '\n'
    (bundle / 'build-info.json').write_text(build_info_text, encoding='utf-8')
    if payload_root != bundle:
        (payload_root / 'build-info.json').write_text(build_info_text, encoding='utf-8')
    archive = archive_bundle(bundle, platform)
    print(archive)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--platform', choices=('linux', 'windows', 'macos-arm64', 'macos-x64', 'both'), default='both')
    parser.add_argument('--sdk-root', type=Path,
                        help='official SDK release source (default: dispatcher-sdk/ in this checkout)')
    parser.add_argument('--sdk-wheel', type=Path,
                        help='official SDK wheel (default: build/sdk-release/VERSION/dispatcher_sdk-VERSION-py3-none-any.whl)')
    parser.add_argument('--tauri-binary', type=Path,
                        help='compiled Tauri v2 modport-desktop binary for the target platform')
    parser.add_argument('--wheelhouse', type=Path, help='offline runtime dependency wheels for the selected target(s)')
    parser.add_argument('--destination', type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    destination = args.destination or root / 'dist' / 'desktop'
    destination.mkdir(parents=True, exist_ok=True)
    for platform in ('linux', 'windows') if args.platform == 'both' else (args.platform,):
        assemble(
            platform,
            root,
            destination,
            args.sdk_root or root / 'dispatcher-sdk',
            args.sdk_wheel,
            wheelhouse=args.wheelhouse,
            tauri_binary=args.tauri_binary,
        )


if __name__ == '__main__':
    main()
