"""Bind ordinary and nested builds to host-owned cross-migration caches."""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import time
from typing import Any
from uuid import uuid4

from .atomic_resource import atomic_publish_file
from .shared_environment import (
    _shared_directory,
    active_shared_environment_owner,
    prepare_leased_command,
    shared_environment_layout,
)

# Gradle owns incremental input tracking and its normal build-cache protocol.
# Test outcomes must always be produced by this invocation even when compilation
# is up-to-date. No extra content identity check is introduced here.
_SHARED_INIT = r'''
import org.gradle.api.tasks.compile.JavaCompile
import org.gradle.api.tasks.testing.Test

gradle.projectsEvaluated {
    gradle.rootProject.allprojects { project ->
        project.tasks.withType(JavaCompile).configureEach { compileTask ->
            if (compileTask.options.encoding == null) {
                compileTask.options.encoding = 'UTF-8'
            }
            def args = compileTask.options.compilerArgs
            if (args != null && !args.any { it == '-Xmaxerrs' || it.toString().startsWith('-Xmaxerrs') }) {
                args.addAll(['-Xmaxerrs', '10000'])
            }
        }
    }
}

gradle.beforeProject { project ->
    def sessionBuild = project.findProperty('modport.sessionBuildDirectory')
    if (sessionBuild) {
        def relative = project.path == ':' ? '' : project.path.substring(1).replace(':', '/')
        project.layout.buildDirectory.set(new File(sessionBuild.toString(), relative))
    }
}

def sharedCache = System.getenv('MODPORT_GRADLE_BUILD_CACHE')
if (sharedCache) {
    settingsEvaluated { settings ->
        settings.buildCache { local { directory = new File(sharedCache); enabled = true; push = System.getenv('MODPORT_READONLY_DIAGNOSTIC') != 'true' } }
    }
    gradle.projectsEvaluated {
        gradle.rootProject.allprojects { project ->
            project.tasks.withType(Test).configureEach { test ->
                test.outputs.upToDateWhen { false }
                test.outputs.cacheIf { false }
            }
            def sharedArtifacts = System.getenv('MODPORT_MINECRAFT_ARTIFACTS')
            if (sharedArtifacts) {
                if (gradle.startParameter.offline) {
                    def catalog = new File(gradle.gradleUserHomeDir,
                        'caches/neoformruntime/artifacts/minecraft_launcher_manifest.json')
                    if (catalog.isFile()) {
                        def nfrt = project.extensions.findByName('neoFormRuntime')
                        if (nfrt != null) nfrt.launcherManifestUrl.set(catalog.toURI().toString())
                    }
                }
                project.tasks.matching { it.class.name.startsWith('net.neoforged.nfrtgradle.CreateMinecraftArtifacts') }.configureEach { task ->
                    def generic = task.accessTransformers.empty && task.validatedAccessTransformers.empty &&
                        task.interfaceInjectionData.empty && !task.parchmentEnabled.getOrElse(false) &&
                        task.additionalResults.getOrElse([:]).isEmpty()
                    def sessionBuild = project.findProperty('modport.sessionBuildDirectory')
                    def sharedGeneric = generic && (!sessionBuild || System.getenv('MODPORT_READONLY_WORKSPACE') == 'true')
                    def projectBuild = sessionBuild ?: System.getenv('MODPORT_BUILD_ROOT')
                    if (sharedGeneric || projectBuild) {
                        def encode = { value -> java.net.URLEncoder.encode(value.toString(), 'UTF-8') }
                        def tool = task.neoFormRuntime.files.collect { it.name }.sort().join('+')
                        def variant = [tool, task.neoForgeArtifact.getOrElse('none'), task.neoFormArtifact.getOrElse('none'),
                            task.includeNeoForgeInGameJar.getOrElse(false), task.includeResourcesInGameJar.getOrElse(false),
                            task.useEclipseCompiler.getOrElse(false), task.disableRecompilation.getOrElse(false)].collect(encode).join('/')
                        def base = sharedGeneric ? sharedArtifacts : new File(projectBuild.toString(),
                            'minecraft-artifacts/' + encode(project.path)).path
                        def directory = new File(base, variant)
                        ['gameJarArtifact', 'gameJarWithSourcesArtifact', 'gameSourcesArtifact', 'resourcesArtifact'].each { name ->
                            def property = task."${name}"
                            if (property.present) {
                                def filename = property.get().asFile.name
                                property.set(new File(directory, filename))
                            }
                        }
                    }
                }
            }
            def runtime = System.getenv('MODPORT_TARGET_RUNTIME_DIR')
            def neoforge = project.extensions.findByName('neoForge')
            if (runtime && neoforge != null) {
                neoforge.runs.configureEach { run ->
                    run.gameDirectory.set(project.layout.dir(project.providers.provider {
                        new File(runtime, 'games/' + java.net.URLEncoder.encode(run.name, 'UTF-8'))
                    }))
                    run.systemProperty('modport.worldReset', System.getenv('MODPORT_WORLD_RESET') ?: 'false')
                }
            }
        }
    }
}
'''


def shared_layout(
    root: Path | str, workspace: Path | str | None, context: Any = None, *,
    payload: Mapping[str, Any] | None = None, runtime_selection: Mapping[str, Any] | None = None,
    prefer_wrapper: bool = False,
):
    options: dict[str, Any] = {"prefer_wrapper": bool(prefer_wrapper)}
    eff_payload: dict[str, Any] = dict(payload or {})
    if context is not None:
        ctx_opts = context.get("options") if isinstance(context, Mapping) else getattr(context, "options", None)
        if isinstance(ctx_opts, Mapping):
            options.update(ctx_opts)
        stage_id = context.get("stage_id") if isinstance(context, Mapping) else getattr(context, "stage_id", None)
        if stage_id in {"environment_lock", "bootstrap"}:
            options["prefer_wrapper"] = True
        ctx_payload = context.get("payload") if isinstance(context, Mapping) else getattr(context, "payload", None)
        if isinstance(ctx_payload, Mapping):
            eff_payload.update(ctx_payload)
    if runtime_selection is not None:
        options["target_runtime_selection"] = dict(runtime_selection)
    layout = shared_environment_layout(root, payload=eff_payload, options=options, worktree=workspace)
    return layout if layout.gradle_user_home is not None else None


def shared_support(root: Path | str, layout: Any) -> Path:
    """Publish a per-command support copy; frozen prior support is untouched."""
    from .target_session import target_session_support_files

    directory = _shared_directory(Path(root), Path(root) / "artifacts/shared-environments" / uuid4().hex)
    atomic_publish_file(directory / "shared.init.gradle", _SHARED_INIT.encode("utf-8"))
    atomic_publish_file(directory / "gradle-launch.py", target_session_support_files()["gradle-launch.py"].encode("utf-8"))
    for path in (*layout.lease_paths, layout.project_build_root):
        if path is not None and not path.is_dir():
            _shared_directory(layout.storage_root, path)
    return directory


def shared_jdk_installations(layout: Any, *, sandbox_home: str = "/gradle-cache") -> list[str]:
    """Expose completed imported JDKs even without Gradle provisioning markers."""
    if layout is None or layout.gradle_user_home is None:
        return []
    home = layout.gradle_user_home / "jdks"
    if not home.is_dir() or home.resolve() != home:
        return []
    executable = "java.exe" if os.name == "nt" else "java"
    return [
        str(Path(sandbox_home) / "jdks" / p.name)
        for p in sorted(home.iterdir())
        if p.name.startswith("imported-") and p.is_dir() and p.resolve() == p
        and all(item.is_file() and item.resolve() == item for item in (p / "release", p / "bin" / executable))
    ]


def leased_build(
    root: Path | str, workspace: Path | str, argv: list[str], context: Any = None, *,
    layout: Any = None, owner: Mapping[str, Any] | None = None,
    deadline_epoch: float | None = None, execution_id: str | None = None,
) -> list[str]:
    layout = layout or shared_layout(root, workspace, context)
    if layout is None:
        return argv
    dl = deadline_epoch
    if dl is None and context is not None:
        opts = context.get("options") if isinstance(context, Mapping) else getattr(context, "options", None)
        if isinstance(opts, Mapping):
            dl = opts.get("deadline_epoch")
    if dl is None:
        from .lifecycle import read_run_config_readonly
        cfg = read_run_config_readonly(Path(root))
        dl = cfg.get("deadline_epoch")
    if not isinstance(dl, (int, float)) or isinstance(dl, bool):
        dl = time.time() + 1800.0
    path = Path(root) / "artifacts/shared-environments" / uuid4().hex / "lease-command.json"
    path.parent.mkdir(parents=True, mode=0o700)
    from .target_runtime import consume_pending_runtime_tx

    ctx_cmd_id = (
        context.get("command_id")
        if isinstance(context, Mapping)
        else (getattr(context, "command_id", None) if context is not None else None)
    )
    eff_exec_id = execution_id or ctx_cmd_id
    return prepare_leased_command(
        argv, layout=layout, cwd=workspace, spec_path=path, deadline_epoch=float(dl),
        owner=owner if owner is not None else active_shared_environment_owner(context, run_dir=Path(root)),
        runtime_tx=consume_pending_runtime_tx(expected_execution_id=eff_exec_id),
    )
