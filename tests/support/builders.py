"""Reusable ModPort 2.0.0 Triad test builders for run roots, Git repos, artifacts, and StepContext."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import subprocess
from typing import Any

from dispatcher_sdk.workflows import Decision, StepContext
from dispatcher_sdk.workspace import BlobStore, GitStore

from modport.evidence import atomic_json, file_digest
from modport.sdk_compat import sdk_state_dir
from modport.sdk_workflows import ALL_WORKFLOW_ROLES


def init_git_repo(repo_dir: Path, files: Mapping[str, str] | None = None) -> str:
    """Create a real git repository at `repo_dir` and return its HEAD commit hash."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in (files or {"README.md": "fixture\n"}).items():
        target = repo_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    env = {
        "GIT_AUTHOR_NAME": "ModPort Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "ModPort Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True, env=env)
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True, env=env)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True)
    return head.stdout.strip()


def make_run_root(
    base_dir: Path,
    *,
    run_id: str = "run-1",
    with_git: bool = True,
    files: Mapping[str, str] | None = None,
) -> tuple[Path, str]:
    """Create an isolated Run root directory initialized with SDK GitStore and BlobStore."""
    root = Path(base_dir) / run_id
    (root / "artifacts").mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)
    sdir = sdk_state_dir(root)
    sdir.mkdir(parents=True, exist_ok=True)
    sdir.chmod(0o700)
    blobs = BlobStore(sdir / ".sdk" / "blobs")
    del blobs
    git = GitStore(sdir / ".sdk" / "git" / "repo.git")
    if with_git:
        sample_files = dict(
            files
            or {
                "src/main/java/ExampleMod.java": "class ExampleMod {}\n",
                "gradle.properties": "neo_version=21.1.77\n",
                "build.gradle": "plugins { id 'java' }\njava { toolchain { languageVersion = JavaLanguageVersion.of(17) } }\n// forge 47.3.0\n",
            }
        )
        sha = git.commit_synthetic(
            base_sha=None,
            files=sample_files,
            ticket_id="seed",
            rev=1,
            run_id=run_id,
            message="seed fixture",
        ).head_sha
    else:
        sha = git.ensure_empty_root_commit()
    return root, sha


def write_artifact_json(run_root: Path, rel_path: str, data: Any) -> dict[str, Any]:
    """Write JSON under `run_root/rel_path` and return a verified ref mapping."""
    target = Path(run_root) / rel_path
    atomic_json(target, data)
    return {"path": target.relative_to(Path(run_root)).as_posix(), "sha256": file_digest(target)}


def make_step_context(
    run_root: Path,
    *,
    ticket_id: str,
    role: str,
    instance_key: str | None = None,
    rev: int = 1,
    ticket_kind: str = "step",
    rework_feedback: dict[str, Any] | None = None,
    decision_context: dict[str, Any] | None = None,
    base_sha: str | None = None,
    session_id: str | None = None,
    workspace: Path | None = None,
    input_artifacts: Mapping[str, tuple[bytes | str, str]] | None = None,
    cancel_check: Any = None,
) -> StepContext:
    """Build a real SDK `StepContext` backed by `run_root/.modport/sdk/.sdk/{blobs,git}`."""
    root = Path(run_root).resolve()
    sdir = sdk_state_dir(root)
    sdir.mkdir(parents=True, exist_ok=True)
    sdir.chmod(0o700)
    blobs = BlobStore(sdir / ".sdk" / "blobs")
    git = GitStore(sdir / ".sdk" / "git" / "repo.git")
    ws = Path(workspace).resolve() if workspace is not None else (
        sdir / "workspaces" / ticket_id.replace("/", "_").replace(":", "_") / "workspace"
    )
    to_mat = {}
    for art_name, (content, rel_dest) in (input_artifacts or {}).items():
        h = (
            blobs.put_bytes(content, name=art_name, source_path=rel_dest)
            if isinstance(content, bytes)
            else blobs.put_text(str(content), name=art_name, source_path=rel_dest)
        )
        to_mat[art_name] = (h, rel_dest)
    if workspace is None:
        resolved_base, _ = git.checkout_workspace(ws, base_sha, artifacts_to_materialize=to_mat, blob_store=blobs)
    else:
        ws.mkdir(parents=True, exist_ok=True)
        for _name, (h, rel_dest) in to_mat.items():
            blobs.materialize(h, ws / rel_dest, workspace_root=ws, read_only=False)
        resolved_base = base_sha
    c_obj = ALL_WORKFLOW_ROLES.get(role)
    if c_obj is not None and hasattr(c_obj, "for_instance"):
        c_obj = c_obj.for_instance(instance_key)
    decls = dict(c_obj.declared_artifacts) if c_obj is not None else {}
    return StepContext(
        ticket_id=ticket_id,
        rev=rev,
        workspace=ws,
        blobs=blobs,
        git=git,
        base_sha=resolved_base,
        rework_feedback=rework_feedback,
        session_id=session_id,
        declared_artifacts=decls,
        decision_context=decision_context,
        role=role,
        ticket_kind=ticket_kind,
        instance_key=instance_key,
        cancel_check=cancel_check,
    )


def make_decision(action: str, *, reason: str = "explicit host decision", target: str | None = None, instructions: str | None = None) -> Decision:
    """Construct an authoritative SDK `Decision` value."""
    if action == "rework":
        return Decision.rework(target or "coder", instructions=instructions or reason)
    if action == "retry":
        return Decision.retry(reason)
    if action == "wait":
        return Decision.wait(wait_key=target or "external_prerequisite", reason=reason)
    if action == "escalate":
        return Decision.escalate(instructions or reason)
    return Decision.ok(reason)
