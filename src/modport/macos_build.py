"""Create the native macOS Seatbelt build sandbox command used by production handlers."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any
from uuid import uuid4

from .macos_sandbox import MacOSSandboxSpec
from .platform_files import assert_no_reparse, atomic_write
from .windows_sandbox import SandboxMount


def _resolve_macos_java_home(root: Path, java_home: Path | None) -> Path:
    if java_home is not None:
        candidate = Path(java_home).absolute()
        if (candidate / "bin" / "java").is_file():
            return candidate
        raise RuntimeError("locked Java home is invalid")

    from .java_installer import discover_java_runtime

    discovered = discover_java_runtime(root, which_fn=shutil.which)
    if discovered is not None and (discovered.java_home / "bin" / "java").is_file():
        return discovered.java_home.absolute()

    configured = os.environ.get("JAVA_HOME")
    if configured:
        candidate = Path(configured).absolute()
        if (candidate / "bin" / "java").is_file():
            return candidate

    java_home_helper = Path("/usr/libexec/java_home")
    if java_home_helper.is_file():
        try:
            proc = subprocess.run(
                [str(java_home_helper)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            resolved = proc.stdout.strip()
            if proc.returncode == 0 and resolved:
                candidate = Path(resolved).absolute()
                if (candidate / "bin" / "java").is_file():
                    return candidate
        except (OSError, subprocess.SubprocessError):
            pass

    java_bin = shutil.which("java")
    if java_bin:
        resolved = Path(java_bin).resolve()
        candidate = resolved.parent.parent
        if (candidate / "bin" / "java").is_file():
            return candidate

    raise RuntimeError("a native macOS JDK is required for isolated project execution")


def _collect_run_owned_git_alternates(root: Path, worktree: Path) -> list[Path]:
    """Validate Run-owned Git alternate object directories so git works inside Seatbelt."""
    objects = worktree / ".git" / "objects"
    if not objects.is_dir() or objects.is_symlink():
        return []
    pending = [objects]
    visited: set[Path] = set()
    extras: list[Path] = []
    while pending:
        current = pending.pop()
        normalized = Path(os.path.normpath(current))
        if normalized in visited:
            continue
        if normalized != Path(os.path.normpath(objects)):
            try:
                rel = normalized.relative_to(root)
            except ValueError as exc:
                raise ValueError("Git alternate is not a Run-owned object directory") from exc
            owned = (
                rel in {
                    Path("repository.git/objects"),
                    Path(".modport/sdk/.sdk/git/repo.git/objects"),
                    Path(".sdk/git/repo.git/objects"),
                }
                or (rel.parts[:1] == ("workspaces",) and rel.parts[-2:] == (".git", "objects"))
            )
            if not owned:
                raise ValueError("Git alternate is not a Run-owned object directory")
            if normalized.is_dir() and not normalized.is_symlink():
                extras.append(normalized)
        visited.add(normalized)
        if len(visited) > 64:
            raise ValueError("Git alternate graph exceeds sandbox bound")
        alt_file = normalized / "info" / "alternates"
        if not alt_file.is_file() or alt_file.is_symlink():
            continue
        content = alt_file.read_text(encoding="utf-8")
        if len(content) > 65536:
            raise ValueError("Git alternates file exceeds sandbox bound")
        for line in content.splitlines():
            if not line:
                continue
            if len(pending) >= 64 or any(ord(ch) < 32 for ch in line):
                raise ValueError("Git alternates exceed sandbox bound")
            alt = Path(line)
            pending.append(alt if alt.is_absolute() else normalized / alt)
    return extras


def _resolve_posix_shell(name: str) -> str:
    if name in ("bash", "/bin/bash"):
        return "/bin/bash" if Path("/bin/bash").is_file() else (shutil.which("bash") or "/bin/bash")
    return "/bin/sh" if Path("/bin/sh").is_file() else (shutil.which("sh") or "/bin/sh")


def _extract_dependency_mounts(root: Path, args: Sequence[str], private: Path) -> tuple[list[SandboxMount], list[str], Path | None]:
    from .dependency_cache import dependency_mounts

    raw_mounts, updated_args = dependency_mounts(root, args)
    if not raw_mounts:
        return [], list(updated_args), None
    mounts: list[SandboxMount] = []
    dep_repo: Path | None = None
    dep_init_src: Path | None = None
    idx = 0
    while idx + 2 < len(raw_mounts):
        flag, src, dst = raw_mounts[idx], raw_mounts[idx + 1], raw_mounts[idx + 2]
        if flag == "--ro-bind":
            if dst == "/modport-dependencies":
                dep_repo = Path(src).absolute()
                mounts.append(SandboxMount(dep_repo, "/modport-dependencies", True))
            elif dst == "/modport-dependency.init.gradle":
                dep_init_src = Path(src).absolute()
        idx += 3

    rewritten_init: Path | None = None
    if dep_init_src is not None and dep_repo is not None and dep_init_src.is_file():
        text = dep_init_src.read_text(encoding="utf-8")
        repo_uri = (dep_repo / "repository").resolve().as_uri()
        text = text.replace("file:/modport-dependencies/repository", repo_uri)
        init_dir = private / "dependency-wiring"
        init_dir.mkdir(parents=True, exist_ok=True)
        rewritten_init = init_dir / "modport-dependency.init.gradle"
        atomic_write(rewritten_init, text.encode("utf-8"))
        mounts.append(SandboxMount(init_dir, "/modport-dependency-wiring", True))
        updated_args = [
            str(rewritten_init) if item == "/modport-dependency.init.gradle" else item
            for item in updated_args
        ]
    return mounts, list(updated_args), rewritten_init


def build_command(
    root: Path | str,
    worktree: Path | str,
    args: Sequence[str],
    *,
    cache_name: str = "gradle-cache",
    java_home: Path | None = None,
    environment: Mapping[str, str] | None = None,
    readonly_workspace: bool = False,
    gradle_ro_cache: Path | None = None,
    operation: Any = None,
    timeout_seconds: float | None = None,
    writable_workspace_paths: Sequence[str] = (),
    artifact_runtime_directory: Path | str | None = None,
    artifact_init_script: Path | str | None = None,
    runtime_selection: Mapping[str, Any] | None = None,
    _workspace_staged: bool = False,
    _project_git: Path | str | None = None,
    _defer_shared_lease: bool = False,
) -> list[str]:
    from .runtime_selection import validate_runtime_selection
    from .shared_environment import storage_root as _active_storage_root
    from .shared_gradle import leased_build, shared_jdk_installations, shared_layout, shared_support
    from .target_runtime import (
        TARGET_RUNTIME_MOUNT,
        clear_pending_runtime_tx,
        cow_runtime_writable,
        prepare_target_runtime,
        reject_runtime_override,
    )
    from .target_session import harness_support_directory, nested_gradle_environment, reject_nested_gradle_override

    reject_runtime_override(environment)
    reject_nested_gradle_override(environment)
    if not re.fullmatch(r"[a-z][a-z0-9-]*", cache_name):
        raise ValueError("invalid isolated Gradle cache name")

    validated_sel = validate_runtime_selection(runtime_selection) if runtime_selection is not None else None
    eff_operation = operation
    if validated_sel is not None and operation is not None:
        if isinstance(operation, Mapping):
            merged_opts = dict(operation.get("options") or {})
            merged_opts.setdefault("target_runtime_selection", dict(validated_sel))
            eff_operation = {**operation, "options": merged_opts}
        else:
            from dataclasses import is_dataclass as _is_dc, replace as _dc_replace

            cur_opts = dict(getattr(operation, "options", None) or {})
            cur_opts.setdefault("target_runtime_selection", dict(validated_sel))
            if _is_dc(operation):
                eff_operation = _dc_replace(operation, options=cur_opts)

    root_p, worktree_p = Path(root).absolute(), Path(worktree).absolute()
    assert_no_reparse(worktree_p)

    if not _workspace_staged:
        from .local_workspace_sandbox import external_workspace, macos_stage_command

        if external_workspace(root_p, worktree_p):
            staged = macos_stage_command(
                root_p,
                worktree_p,
                args,
                cache_name=cache_name,
                java_home=java_home,
                environment=environment,
                readonly_workspace=readonly_workspace,
                gradle_ro_cache=gradle_ro_cache,
                operation=eff_operation,
                timeout_seconds=timeout_seconds,
                writable_workspace_paths=list(writable_workspace_paths),
                artifact_runtime_directory=artifact_runtime_directory,
                artifact_init_script=artifact_init_script,
                runtime_selection=validated_sel,
            )
            if _defer_shared_lease:
                return staged
            ext_layout = shared_layout(root_p, worktree_p, eff_operation, runtime_selection=validated_sel)
            return leased_build(root_p, worktree_p, staged, eff_operation, layout=ext_layout)

    shared = shared_layout(root_p, worktree_p, eff_operation, runtime_selection=validated_sel)
    storage_support = shared_support(root_p, shared) if shared is not None else None
    cache = shared.gradle_user_home if shared is not None else root_p / "toolchains" / cache_name
    cache.mkdir(parents=True, exist_ok=True)
    for name in ("init.gradle", "init.gradle.kts", "init.d"):
        if (cache / name).exists():
            raise RuntimeError("isolated Gradle cache contains an untrusted automatic init script")

    resolved_java_home = _resolve_macos_java_home(root_p, java_home)

    private = root_p / "toolchains" / "macos-sandboxes" / uuid4().hex[:12]
    private.mkdir(parents=True, mode=0o700)

    target_runtime, extra_environment = prepare_target_runtime(
        root_p, eff_operation, environment=environment, native=True
    )
    try:
        dep_mounts, work_args, dep_init_path = _extract_dependency_mounts(root_p, args, private)
        argv = list(work_args)

        mounts: list[SandboxMount] = [
            SandboxMount(worktree_p, "/workspace", readonly_workspace, credential_filtered=_workspace_staged),
            SandboxMount(cache, "/gradle-cache", False),
            SandboxMount(resolved_java_home, "/java-home", True),
            *dep_mounts,
        ]
        seen_sources: set[Path] = {m.source.resolve() for m in mounts}

        def _add_mount(source: Path, alias: str, readonly: bool) -> None:
            resolved = source.resolve()
            if resolved in seen_sources:
                return
            seen_sources.add(resolved)
            mounts.append(SandboxMount(source.absolute(), alias, readonly))

        # Validate workspace .modport/caches symlinks just like Linux bwrap.
        auth_storage = (
            Path(shared.storage_root).resolve()
            if (shared is not None and getattr(shared, "storage_root", None) is not None)
            else Path(_active_storage_root()).resolve()
        )
        allowed_cache_mounts = {
            ".modport/caches/gradle-build-cache": auth_storage / "toolchains" / "gradle-cache" / "build-cache-v1",
            ".modport/caches/minecraft-artifacts": auth_storage / "toolchains" / "gradle-cache" / "minecraft-artifacts",
        }
        for idx_c, (cache_mount_rel, expected_host_dir) in enumerate(allowed_cache_mounts.items()):
            link_p = worktree_p / cache_mount_rel
            if link_p.is_symlink():
                if expected_host_dir.is_symlink():
                    raise PermissionError(f"host cache mount target must not be a symlink: {cache_mount_rel}")
                target_cache = link_p.resolve()
                if target_cache != expected_host_dir.resolve():
                    raise PermissionError(f"unauthorized workspace cache symlink target for {cache_mount_rel}")
                if target_cache.is_dir():
                    _add_mount(target_cache, f"/modport-workspace-cache-{idx_c}", True)

        for idx_alt, alt_dir in enumerate(_collect_run_owned_git_alternates(root_p, worktree_p)):
            _add_mount(alt_dir, f"/modport-git-alt-{idx_alt}", True)

        python_mounted = False

        def _ensure_python_mount() -> Path:
            nonlocal python_mounted
            py_exe = Path(sys.executable).absolute()
            if not python_mounted:
                py_prefix = Path(sys.base_prefix).resolve()
                _add_mount(py_prefix, "/python-home", True)
                if py_exe.parent.parent.resolve() != py_prefix:
                    _add_mount(py_exe.parent.parent.resolve(), "/python-venv", True)
                python_mounted = True
            return py_exe

        for index, relative in enumerate(writable_workspace_paths):
            rel_p = Path(relative)
            if rel_p.is_absolute() or ".." in rel_p.parts or not rel_p.parts:
                raise ValueError("sandbox writable output must be a contained relative directory")
            output = worktree_p / rel_p
            output.mkdir(parents=True, exist_ok=True)
            assert_no_reparse(output)
            mounts.append(SandboxMount(output, f"/workspace-output-{index}", False))

        op_stage = operation.get("stage_id") if isinstance(operation, Mapping) else getattr(operation, "stage_id", None)
        if target_runtime is not None:
            rt_ro = bool(operation is not None and not cow_runtime_writable(operation))
            _add_mount(Path(target_runtime), TARGET_RUNTIME_MOUNT, rt_ro)

        if gradle_ro_cache is not None:
            dep_seed = Path(gradle_ro_cache)
            if not dep_seed.is_absolute() or dep_seed.is_symlink() or not dep_seed.is_dir() or not (dep_seed / "modules-2").is_dir():
                raise RuntimeError("verified read-only Gradle cache is unavailable")
            _add_mount(dep_seed, "/gradle-ro-cache", True)
            extra_environment["GRADLE_RO_DEP_CACHE"] = str(dep_seed)

        ro_diag = bool(readonly_workspace and op_stage == "supervisor")
        if shared is not None:
            _add_mount(storage_support, "/modport-storage-support", True)
            _add_mount(shared.gradle_build_cache, "/modport-build-cache", ro_diag)
            diag_build_root: Path | None = shared.project_build_root
            diag_proj_cache: Path | None = shared.project_cache_root
            if ro_diag:
                extra_environment["MODPORT_READONLY_DIAGNOSTIC"] = "true"
                if shared.project_build_root is not None:
                    diag_build_root = private / "tmp" / "diag-build"
                    diag_build_root.mkdir(parents=True, exist_ok=True)
                if shared.project_cache_root is not None:
                    diag_proj_cache = private / "tmp" / "diag-project-cache"
                    diag_proj_cache.mkdir(parents=True, exist_ok=True)
            else:
                if shared.project_build_root is not None:
                    _add_mount(shared.project_build_root, "/modport-build", False)
                if shared.project_cache_root is not None:
                    _add_mount(shared.project_cache_root, "/modport-project-cache", False)
            if shared.minecraft_artifacts_root is not None:
                _add_mount(shared.minecraft_artifacts_root, "/modport-minecraft-artifacts", ro_diag)
                extra_environment["MODPORT_MINECRAFT_ARTIFACTS"] = str(shared.minecraft_artifacts_root)
        else:
            diag_build_root = None
            diag_proj_cache = None

        support = harness_support_directory(root_p, eff_operation)
        if support.is_dir():
            if support.is_symlink() or support.resolve() != support.absolute():
                raise RuntimeError("unsafe client harness support directory")
            _add_mount(support, "/modport-support", True)

        wiring_support = root_p / "artifacts" / "harness-wiring"
        if wiring_support.exists():
            if (
                not wiring_support.is_dir()
                or wiring_support.is_symlink()
                or wiring_support.resolve() != wiring_support.absolute()
                or any(p.is_symlink() for p in wiring_support.rglob("*"))
            ):
                raise RuntimeError("unsafe characterization wiring support directory")
            _add_mount(wiring_support, "/modport-wiring", True)

        launcher_dir = storage_support if shared is not None else support
        launcher = launcher_dir / "gradle-launch.py" if launcher_dir is not None else None
        if launcher is not None and launcher.is_file() and not launcher.is_symlink():
            py_exe = _ensure_python_mount()
            init_scripts: list[str] = []
            if dep_init_path is not None:
                init_scripts.append(str(dep_init_path))
            if shared is not None:
                init_scripts.append(str(storage_support / "shared.init.gradle"))
            extra_environment.update(
                nested_gradle_environment(
                    cache,
                    launcher,
                    init_scripts,
                    python_executable=py_exe,
                    build_root=diag_build_root,
                    project_cache_root=diag_proj_cache,
                    build_cache=shared.gradle_build_cache if shared is not None else None,
                    world_reset=shared.reset_world if shared is not None else False,
                    readonly_workspace=readonly_workspace,
                )
            )
            if shared is not None:
                if tuple(argv[:2]) == ("bash", "/workspace/gradlew"):
                    argv = [str(py_exe), str(launcher), "--", "/workspace/gradlew", *argv[2:]]
                elif "--" in argv:
                    sep = argv.index("--")
                    if tuple(argv[sep + 1 : sep + 3]) == ("bash", "/workspace/gradlew"):
                        argv = [*argv[: sep + 1], str(py_exe), str(launcher), "--", "/workspace/gradlew", *argv[sep + 3 :]]

        op_opts = eff_operation.get("options") if isinstance(eff_operation, Mapping) else getattr(eff_operation, "options", None)
        eff_art_rt = artifact_runtime_directory or (op_opts.get("artifact_runtime_directory") if isinstance(op_opts, Mapping) else None)
        eff_art_init = artifact_init_script or (op_opts.get("artifact_init_script") if isinstance(op_opts, Mapping) else None)
        if eff_art_rt is not None:
            rt_dir = Path(eff_art_rt).absolute()
            if not (rt_dir / "classes").is_dir() or any(p.is_symlink() for p in rt_dir.rglob("*")):
                raise RuntimeError("unsafe delivered artifact runtime directory")
            _add_mount(rt_dir, "/modport-artifact", True)
            if eff_art_init is not None:
                art_script = Path(eff_art_init).absolute()
                if art_script.parent != root_p / "artifacts" / "harness-wiring" or art_script.is_symlink() or not art_script.is_file():
                    raise RuntimeError("unsafe delivered artifact Gradle wiring")
                extra_environment["MODPORT_ARTIFACT_INIT_SCRIPT"] = str(art_script)

        inst_paths = shared_jdk_installations(shared, sandbox_home=str(cache))
        if inst_paths:
            extra_environment["MODPORT_GRADLE_JDK_PATHS"] = ",".join(inst_paths)

        if _project_git is not None:
            git_dir = Path(_project_git).absolute()
            if git_dir.parent.parent != root_p / "toolchains" / "local-build-stages":
                raise ValueError("build Git view must be a Run-owned isolated snapshot")
            _add_mount(git_dir, "/project-git", True)
            extra_environment.update(
                GIT_DIR=str(git_dir),
                GIT_WORK_TREE=str(worktree_p),
                GIT_CONFIG_GLOBAL=os.devnull,
                GIT_CONFIG_SYSTEM=os.devnull,
                GIT_CONFIG_NOSYSTEM="1",
                GIT_ATTR_NOSYSTEM="1",
                GIT_OPTIONAL_LOCKS="0",
            )
            from .git_installer import discover_git_runtime

            discovered_git = discover_git_runtime(root_p, which_fn=shutil.which)
            if discovered_git is not None and discovered_git.git_home not in {Path("/"), Path("/usr")}:
                try:
                    assert_no_reparse(discovered_git.git_home)
                except (OSError, ValueError):
                    pass
                else:
                    _add_mount(discovered_git.git_home, "/git-home", True)
                    extra_environment["MODPORT_GIT_HOME"] = str(discovered_git.git_executable.parent)

        # Normalize executable token to an explicit absolute path.
        if not argv:
            raise ValueError("native sandbox commands require a declared executable")
        head = argv[0]
        if head in ("python3", "python"):
            argv[0] = str(_ensure_python_mount())
        elif head in ("bash", "/bin/bash", "sh", "/bin/sh"):
            argv[0] = _resolve_posix_shell(head)
        elif head in ("java", "/java-home/bin/java"):
            argv[0] = str(resolved_java_home / "bin" / "java")
        elif not Path(head).is_absolute() and not head.startswith(("/gradle-cache/", "/java-home/", "/workspace/")):
            raise ValueError("native sandbox commands require a declared executable")

        if timeout_seconds is None:
            deadline = op_opts.get("deadline_epoch") if isinstance(op_opts, Mapping) else None
            timeout_seconds = max(0.05, float(deadline) - time.time()) if isinstance(deadline, (float, int)) else 1800.0

        spec = MacOSSandboxSpec(
            argv,
            worktree_p,
            private,
            mounts,
            environment=extra_environment,
            java_home=resolved_java_home,
        )
        payload = {
            "argv": list(spec.argv),
            "cwd": str(spec.cwd),
            "private_root": str(private),
            "mounts": [
                {
                    "source": str(m.source),
                    "target": m.target,
                    "readonly": m.readonly,
                    "credential_filtered": m.credential_filtered,
                }
                for m in mounts
            ],
            "environment": extra_environment,
            "java_home": str(resolved_java_home),
            "network_policy": spec.network_policy,
        }
        spec_path = private / "command.json"
        atomic_write(spec_path, (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        source_root = Path(__file__).absolute().parents[1]
        sandbox_launcher = (
            f"import sys; sys.path.insert(0, {str(source_root)!r}); "
            "from modport.macos_sandbox import main; raise SystemExit(main())"
        )
        command = [
            sys.executable,
            "-I",
            "-c",
            sandbox_launcher,
            "--spec",
            str(spec_path),
            "--timeout",
            str(timeout_seconds),
        ]
        if _defer_shared_lease:
            return command
        if shared is None:
            clear_pending_runtime_tx()
            return command
        return leased_build(root_p, worktree_p, command, eff_operation, layout=shared)
    except BaseException:
        clear_pending_runtime_tx()
        raise
