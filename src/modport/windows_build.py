"""Create the native build sandbox command used by production handlers."""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
from uuid import uuid4

from .atomic_resource import remove_staging_path
from .platform_files import atomic_write, assert_no_reparse

_POWERSHELL_UTF8_PREAMBLE = (
    "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "$OutputEncoding = [Console]::OutputEncoding; "
)


def _windows_shell_needs_utf8_preamble() -> bool:
    from dispatcher_sdk.core._shell_env import windows_needs_utf8_override

    return bool(windows_needs_utf8_override())


def _resolve_windows_shell(root: Path, *, which_fn=None) -> tuple[str, Path | None]:
    eff_which = shutil.which if which_fn is None else which_fn
    system = Path(os.environ.get('SystemRoot', r'C:\Windows'))
    pwsh_hit = eff_which('pwsh.exe') or (eff_which('pwsh') if os.name == 'nt' else None)
    if not pwsh_hit and os.name == 'nt':
        for env_key in ('ProgramFiles', 'ProgramW6432'):
            base = os.environ.get(env_key)
            if base:
                cand = Path(base) / 'PowerShell' / '7' / 'pwsh.exe'
                if cand.is_file():
                    pwsh_hit = str(cand)
                    break
    if pwsh_hit:
        pwsh_path = Path(pwsh_hit).absolute()
        if pwsh_path.is_file() and not pwsh_path.is_symlink():
            try:
                is_system = pwsh_path.is_relative_to(system.absolute())
            except ValueError:
                is_system = False
            if is_system:
                return str(pwsh_path), None
            try:
                materialized = _materialize_runtime(root, pwsh_path.parent, 'pwsh')
                exe_cand = materialized / pwsh_path.name
                if exe_cand.is_file():
                    return str(exe_cand), materialized
            except OSError:
                pass
    return str(system / 'System32' / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe'), None


def _materialize_runtime(root: Path, source: Path, kind: str) -> Path:
    """Give the sandbox a private user-owned copy of an installed runtime.

Granting AppContainer rights on Program Files requires administrator rights.
Runtime copies live outside project/cache write grants and carry no credentials.
The source path is navigation/provenance, not an added fingerprint gate.
"""
    from .platform_files import FileLock, make_private_directory, safe_open
    destination = make_private_directory(root / 'toolchains' / 'native-runtimes')
    with FileLock(destination / 'publication.lock'):
        registry = destination / 'runtimes.json'
        records = []
        if registry.exists():
            fd = safe_open(destination, registry.name)
            with os.fdopen(fd, 'r', encoding='utf-8') as stream:
                records = json.load(stream)
        for record in records:
            if record['source'] == str(source) and record['kind'] == kind:
                candidate = destination / record['directory']
                assert_no_reparse(candidate)
                return candidate
        name = kind + '-' + uuid4().hex[:8]
        candidate = destination / name
        def copy(directory, target):
            assert_no_reparse(directory)
            target.mkdir()
            for entry in directory.iterdir():
                if kind == 'python' and entry.name.lower() in {'site-packages', 'scripts', '__pycache__'}:
                    continue
                if kind == 'git' and entry.name.lower() in {'gitconfig', '.gitconfig', '.git-credentials'}:
                    continue
                assert_no_reparse(entry)
                if entry.is_dir():
                    copy(entry, target / entry.name)
                elif entry.is_file():
                    if kind == 'python' and entry.name.lower().endswith('._pth'):
                        lines = [
                            ln for ln in entry.read_text(encoding='utf-8', errors='replace').splitlines()
                            if not ln.strip().startswith('..')
                        ]
                        (target / entry.name).write_text('\n'.join(lines) + '\n', encoding='utf-8')
                    else:
                        shutil.copyfile(entry, target / entry.name)
        try:
            copy(source, candidate)
            records.append({'source': str(source), 'kind': kind, 'directory': name})
            atomic_write(registry, (json.dumps(records, ensure_ascii=False) + '\n').encode())
        except BaseException:
            try:
                remove_staging_path(candidate)
            except OSError:
                shutil.rmtree(candidate, ignore_errors=True)
            raise
        return candidate


def _extract_dependency_mounts(root: Path, args, private: Path):
    from .dependency_cache import dependency_mounts
    from .windows_sandbox import SandboxMount

    raw_mounts, updated_args = dependency_mounts(root, args)
    if not raw_mounts:
        return [], list(updated_args), None
    mounts = []
    dep_repo = None
    dep_init_src = None
    idx = 0
    while idx + 2 < len(raw_mounts):
        flag, src, dst = raw_mounts[idx], raw_mounts[idx + 1], raw_mounts[idx + 2]
        if flag == '--ro-bind':
            if dst == '/modport-dependencies':
                dep_repo = Path(src).absolute()
                mounts.append(SandboxMount(dep_repo, '/modport-dependencies', True))
            elif dst == '/modport-dependency.init.gradle':
                dep_init_src = Path(src).absolute()
        idx += 3

    rewritten_init = None
    if dep_init_src is not None and dep_repo is not None and dep_init_src.is_file():
        text = dep_init_src.read_text(encoding='utf-8')
        repo_uri = (dep_repo / 'repository').resolve().as_uri()
        text = text.replace('file:/modport-dependencies/repository', repo_uri)
        init_dir = private / 'dependency-wiring'
        init_dir.mkdir(parents=True, exist_ok=True)
        rewritten_init = init_dir / 'modport-dependency.init.gradle'
        atomic_write(rewritten_init, text.encode('utf-8'))
        mounts.append(SandboxMount(init_dir, '/modport-dependency-wiring', True))
        updated_args = [
            str(rewritten_init) if item == '/modport-dependency.init.gradle' else item
            for item in updated_args
        ]
    return mounts, list(updated_args), rewritten_init


def build_command(root, worktree, args, *, cache_name='gradle-cache', java_home=None,
                  environment=None, readonly_workspace=False,
                  gradle_ro_cache=None, operation=None, timeout_seconds=None,
                  writable_workspace_paths=(), artifact_runtime_directory=None,
                  artifact_init_script=None, runtime_selection=None,
                  _workspace_staged=False, _project_git=None,
                  _defer_shared_lease=False):
    from .runtime_selection import validate_runtime_selection
    from .windows_sandbox import SandboxMount, WindowsSandboxSpec
    from .target_runtime import (
        TARGET_RUNTIME_MOUNT,
        clear_pending_runtime_tx,
        cow_runtime_writable,
        prepare_target_runtime,
        reject_runtime_override,
    )
    reject_runtime_override(environment)
    from .target_session import reject_nested_gradle_override
    reject_nested_gradle_override(environment)
    if not re.fullmatch(r'[a-z][a-z0-9-]*', cache_name):
        raise ValueError('invalid isolated Gradle cache name')

    validated_sel = validate_runtime_selection(runtime_selection) if runtime_selection is not None else None
    eff_operation = operation
    if validated_sel is not None and operation is not None:
        if isinstance(operation, Mapping):
            merged_opts = dict(operation.get('options') or {})
            merged_opts.setdefault('target_runtime_selection', dict(validated_sel))
            eff_operation = {**operation, 'options': merged_opts}
        else:
            from dataclasses import is_dataclass as _is_dc, replace as _dc_replace

            cur_opts = dict(getattr(operation, 'options', None) or {})
            cur_opts.setdefault('target_runtime_selection', dict(validated_sel))
            if _is_dc(operation):
                eff_operation = _dc_replace(operation, options=cur_opts)

    root, worktree = Path(root).absolute(), Path(worktree).absolute()
    assert_no_reparse(worktree)
    if not _workspace_staged:
        from .local_workspace_sandbox import external_workspace, windows_stage_command
        if external_workspace(root, worktree):
            staged = windows_stage_command(root, worktree, args, cache_name=cache_name,
                java_home=java_home, environment=environment,
                readonly_workspace=readonly_workspace, gradle_ro_cache=gradle_ro_cache,
                operation=eff_operation, timeout_seconds=timeout_seconds,
                writable_workspace_paths=list(writable_workspace_paths),
                artifact_runtime_directory=artifact_runtime_directory,
                artifact_init_script=artifact_init_script,
                runtime_selection=validated_sel)
            from .shared_gradle import leased_build, shared_layout
            if _defer_shared_lease:
                return staged
            ext_layout = shared_layout(root, worktree, eff_operation, runtime_selection=validated_sel)
            return leased_build(root, worktree, staged, eff_operation, layout=ext_layout)
    from .shared_gradle import shared_layout, shared_support, leased_build
    shared = shared_layout(root, worktree, eff_operation, runtime_selection=validated_sel)
    storage_support = shared_support(root, shared) if shared is not None else None
    cache = shared.gradle_user_home if shared is not None else root / 'toolchains' / cache_name
    cache.mkdir(parents=True, exist_ok=True)
    for name in ('init.gradle', 'init.gradle.kts', 'init.d'):
        if (cache / name).exists():
            raise RuntimeError('isolated Gradle cache contains an untrusted init script')
    if java_home is None:
        from .java_installer import discover_java_runtime

        discovered = discover_java_runtime(root, which_fn=shutil.which)
        if discovered is not None and (Path(discovered.java_home) / 'bin' / 'java.exe').is_file():
            java_home = discovered.java_home
        if java_home is None or not (Path(java_home) / 'bin' / 'java.exe').is_file():
            configured = os.environ.get('JAVA_HOME')
            if configured and (Path(configured) / 'bin' / 'java.exe').is_file():
                java_home = Path(configured)
            else:
                java = shutil.which('java')
                if java:
                    java_home = Path(java).resolve().parents[1]
    if java_home is None or not (Path(java_home) / 'bin' / 'java.exe').is_file():
        raise RuntimeError('a native Windows JDK is required for isolated project execution')
    java_home = Path(java_home).absolute()
    java_home = _materialize_runtime(root, java_home, 'jdk')
    private = root / 'toolchains' / 'windows-sandboxes' / uuid4().hex[:12]
    private.mkdir(parents=True)
    target_runtime, extra_environment = prepare_target_runtime(
        root, eff_operation, environment=environment, native=True
    )
    try:
        dep_mounts, work_args, dep_init_path = _extract_dependency_mounts(root, args, private)

        def native_workload(values):
            if len(values) >= 2 and values[0] in ('bash', 'sh') and values[1] == '/workspace/gradlew':
                return [str(java_home / 'bin' / 'java.exe'), '-classpath',
                    str(worktree / 'gradle' / 'wrapper' / 'gradle-wrapper.jar'),
                    'org.gradle.wrapper.GradleWrapperMain', *values[2:]]
            return list(values)

        argv = native_workload(list(work_args))
        python_home = None
        pwsh_home = None
        is_shell_cmd = len(argv) == 3 and argv[:2] in (['/bin/sh', '-lc'], ['bash', '-lc'])
        if argv and argv[0] in ('python3', 'python'):
            python_home = _materialize_runtime(root, Path(sys.base_prefix).absolute(), 'python')
            python = python_home / 'python.exe'
            if not python.is_file():
                raise RuntimeError('native Python runtime unavailable for target client support')
            argv[0] = str(python)
            if '--' in argv:
                split = argv.index('--') + 1
                argv[split:] = native_workload(argv[split:])
        elif is_shell_cmd:
            ps_exe, pwsh_home = _resolve_windows_shell(root)
            cmd_body = argv[2]
            if _windows_shell_needs_utf8_preamble():
                cmd_body = _POWERSHELL_UTF8_PREAMBLE + cmd_body
            argv = [ps_exe, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', cmd_body]
        elif argv and argv[0] in ('java', '/java-home/bin/java'):
            argv[0] = str(java_home / 'bin' / 'java.exe')
        elif argv and not Path(argv[0]).is_absolute() and not argv[0].startswith(('/gradle-cache/', '/java-home/')):
            raise ValueError('native sandbox commands require a declared executable')
        mounts = [SandboxMount(worktree, '/workspace', readonly_workspace,
                               credential_filtered=_workspace_staged),
                  SandboxMount(cache, '/gradle-cache', False),
                  SandboxMount(java_home, '/java-home', True),
                  *dep_mounts]
        if python_home is not None:
            mounts.append(SandboxMount(python_home, '/python-home', True))
        if pwsh_home is not None:
            mounts.append(SandboxMount(pwsh_home, '/pwsh-home', True))
        for index, relative in enumerate(writable_workspace_paths):
            relative = Path(relative)
            if relative.is_absolute() or '..' in relative.parts or not relative.parts:
                raise ValueError('sandbox writable output must be a contained relative directory')
            output = worktree / relative
            output.mkdir(parents=True, exist_ok=True)
            assert_no_reparse(output)
            mounts.append(SandboxMount(output, '/workspace-output-' + str(index), False))
        op_stage = eff_operation.get('stage_id') if isinstance(eff_operation, Mapping) else getattr(eff_operation, 'stage_id', None)
        if target_runtime is not None:
            ro_rt = bool(op_stage == 'test_recover' or readonly_workspace)
            mounts.append(SandboxMount(target_runtime, TARGET_RUNTIME_MOUNT, ro_rt))
        ro_diag = bool(readonly_workspace and op_stage == 'supervisor')
        diag_build_root = None
        diag_proj_cache = None
        if shared is not None:
            mounts.append(SandboxMount(storage_support, '/modport-storage-support', True))
            if shared.gradle_build_cache is not None:
                mounts.append(SandboxMount(shared.gradle_build_cache, '/modport-build-cache', ro_diag))
            diag_build_root = shared.project_build_root
            diag_proj_cache = shared.project_cache_root
            if ro_diag:
                extra_environment['MODPORT_READONLY_DIAGNOSTIC'] = 'true'
                if shared.project_build_root is not None:
                    diag_build_root = private / 'diag-build'
                    diag_build_root.mkdir(parents=True, exist_ok=True)
                    mounts.append(SandboxMount(diag_build_root, '/modport-build', False))
                if shared.project_cache_root is not None:
                    diag_proj_cache = private / 'diag-project-cache'
                    diag_proj_cache.mkdir(parents=True, exist_ok=True)
                    mounts.append(SandboxMount(diag_proj_cache, '/modport-project-cache', False))
            else:
                if shared.project_build_root is not None:
                    mounts.append(SandboxMount(shared.project_build_root, '/modport-build', False))
                if shared.project_cache_root is not None:
                    mounts.append(SandboxMount(shared.project_cache_root, '/modport-project-cache', False))
            if shared.minecraft_artifacts_root is not None:
                mounts.append(SandboxMount(shared.minecraft_artifacts_root, '/modport-minecraft-artifacts', ro_diag))
                extra_environment['MODPORT_MINECRAFT_ARTIFACTS'] = str(shared.minecraft_artifacts_root)
        from .shared_gradle import shared_jdk_installations
        installation_paths = shared_jdk_installations(shared, sandbox_home=str(cache))
        if installation_paths:
            extra_environment['MODPORT_GRADLE_JDK_PATHS'] = ','.join(installation_paths)
        if _project_git is not None:
            git_directory = Path(_project_git).absolute()
            if git_directory.parent.parent != root / 'toolchains' / 'local-build-stages':
                raise ValueError('build Git view must be a Run-owned isolated snapshot')
            mounts.append(SandboxMount(git_directory, '/project-git', True))
            extra_environment.update(GIT_DIR=str(git_directory), GIT_WORK_TREE=str(worktree),
                GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                GIT_CONFIG_NOSYSTEM='1', GIT_ATTR_NOSYSTEM='1', GIT_OPTIONAL_LOCKS='0')
            from .git_installer import discover_git_runtime

            discovered_git = discover_git_runtime(root, which_fn=shutil.which)
            git_raw = str(discovered_git.git_executable) if discovered_git is not None else shutil.which('git')
            if git_raw:
                git = Path(git_raw).absolute()
                if git.parent.name.lower() not in {'cmd', 'bin'}:
                    raise RuntimeError('native Git must come from a declared Git installation')
                git_source_root = discovered_git.git_home if discovered_git is not None else git.parent.parent
                rel_bin = (
                    git.parent.relative_to(git_source_root)
                    if git.parent.is_relative_to(git_source_root)
                    else Path(git.parent.name)
                )
                runtime = _materialize_runtime(root, git_source_root, 'git')
                mounts.append(SandboxMount(runtime, '/git-home', True))
                extra_environment['MODPORT_GIT_HOME'] = str(runtime / rel_bin)
        if gradle_ro_cache is not None:
            mounts.append(SandboxMount(Path(gradle_ro_cache).absolute(), '/gradle-ro-cache', True))
            extra_environment['GRADLE_RO_DEP_CACHE'] = str(Path(gradle_ro_cache).absolute())
        from .target_session import harness_support_directory
        support = harness_support_directory(root, eff_operation)
        for directory, alias in ((support, '/modport-support'),
                                 (root / 'artifacts/harness-wiring', '/modport-wiring')):
            if directory.is_dir():
                mounts.append(SandboxMount(directory, alias, True))
        launcher = (storage_support if shared is not None else support) / 'gradle-launch.py'
        if launcher.is_file() and not launcher.is_symlink():
            from .target_session import nested_gradle_environment
            if python_home is None:
                python_home = _materialize_runtime(root, Path(sys.base_prefix).absolute(), 'python')
                mounts.append(SandboxMount(python_home, '/python-home', True))
            python = python_home / 'python.exe'
            if not python.is_file():
                raise RuntimeError('native Python runtime unavailable for nested Gradle support')
            init_scripts = []
            if dep_init_path is not None:
                init_scripts.append(str(dep_init_path))
            if shared is not None:
                init_scripts.append(str(storage_support / 'shared.init.gradle'))
            extra_environment.update(nested_gradle_environment(cache, launcher,
                init_scripts,
                python_executable=python,
                build_root=diag_build_root,
                project_cache_root=diag_proj_cache,
                build_cache=shared.gradle_build_cache if shared is not None else None,
                world_reset=shared.reset_world if shared is not None else False,
                readonly_workspace=readonly_workspace))
            wrapper_file = worktree / ('gradlew.bat' if (worktree / 'gradlew.bat').is_file() else 'gradlew')
            if shared is not None:
                if tuple(work_args[:2]) in (('bash', '/workspace/gradlew'), ('sh', '/workspace/gradlew')):
                    argv = [str(python), str(launcher), '--', str(wrapper_file), *work_args[2:]]
                elif '--' in work_args:
                    sep = work_args.index('--')
                    if tuple(work_args[sep + 1 : sep + 3]) in (('bash', '/workspace/gradlew'), ('sh', '/workspace/gradlew')):
                        argv = [*argv[: sep + 1], str(python), str(launcher), '--', str(wrapper_file), *work_args[sep + 3 :]]
                elif is_shell_cmd and 'python3 /modport-storage-support/gradle-launch.py -- /workspace/gradlew' in argv[-1]:
                    argv[-1] = argv[-1].replace(
                        'python3 /modport-storage-support/gradle-launch.py -- /workspace/gradlew',
                        f'& "{python}" "{launcher}" -- "{wrapper_file}"',
                    )
        opts = eff_operation.get('options') if isinstance(eff_operation, Mapping) else (getattr(eff_operation, 'options', None) if eff_operation is not None else None)
        eff_art_rt = artifact_runtime_directory or (opts.get('artifact_runtime_directory') if isinstance(opts, Mapping) else None)
        eff_art_init = artifact_init_script or (opts.get('artifact_init_script') if isinstance(opts, Mapping) else None)
        if eff_art_rt is not None:
            directory = Path(eff_art_rt).absolute()
            if not directory.is_relative_to(root / 'artifacts' / 'artifact-runtime') and not (directory / 'classes').is_dir():
                raise ValueError('unsafe delivered artifact runtime directory')
            if any(p.is_symlink() for p in directory.rglob('*')):
                raise ValueError('unsafe delivered artifact runtime directory')
            mounts.append(SandboxMount(directory, '/modport-artifact', True))
            if eff_art_init is not None:
                script = Path(eff_art_init).absolute()
                if script.parent != root / 'artifacts' / 'harness-wiring' or script.is_symlink() or not script.is_file():
                    raise ValueError('unsafe artifact Gradle wiring')
                extra_environment['MODPORT_ARTIFACT_INIT_SCRIPT'] = str(script)
        if timeout_seconds is None:
            deadline = opts.get('deadline_epoch') if isinstance(opts, Mapping) else None
            timeout_seconds = max(0.05, float(deadline) - time.time()) if isinstance(deadline, (float, int)) else 1800.0
        spec = WindowsSandboxSpec(argv, worktree, private, mounts,
            environment=extra_environment, java_home=java_home)
        value = {'argv': list(spec.argv), 'cwd': str(spec.cwd), 'private_root': str(private),
                 'mounts': [{'source': str(m.source), 'target': m.target, 'readonly': m.readonly,
                             'credential_filtered': m.credential_filtered} for m in mounts],
                 'environment': extra_environment, 'java_home': str(java_home),
                 'network_policy': spec.network_policy}
        path = private / 'command.json'
        atomic_write(path, (json.dumps(value, ensure_ascii=False) + '\n').encode())
        source_root = Path(__file__).absolute().parents[1]
        launcher_code = (f'import sys; sys.path.insert(0, {str(source_root)!r}); '
                         'from modport.windows_sandbox import main; raise SystemExit(main())')
        command = [sys.executable, '-I', '-c', launcher_code, '--spec', str(path),
                   '--timeout', str(timeout_seconds)]
        if _defer_shared_lease:
            return command
        if shared is None:
            clear_pending_runtime_tx()
            return command
        return leased_build(root, worktree, command, eff_operation, layout=shared)
    except BaseException:
        clear_pending_runtime_tx()
        raise
