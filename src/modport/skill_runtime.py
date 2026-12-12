"""Version-exact migration skill resolution, store lookup, and BlobStore-backed publication @steps."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any
from uuid import uuid4
import zipfile

from dispatcher_sdk.workflows import StepContext

from .atomic_resource import atomic_publish_file
from .knowledge_library import project_entries, revision_identity
from .models import SkillReference
from .skill_tools import bundle
from .triad_contracts import run_dir_from_ctx, triad_step
from .user_paths import skill_store

KINDS = ("platform", "java")
TRUSTED_SCANNER = Path(__file__).with_name("skill_tools") / "scan.py"

GENERATION_SCHEMA = (
    "Build a reusable portable migration skill for the exact input identity, independent of any mod. "
    "Write SKILL.md, metadata.json (schema_version=1, kind, skill_id, exact source/target, generator_id), "
    "rules.json (schema_version=1, source/target, known_gaps, rules, manual_checks), "
    "coverage.json (areas with id/status/rule_ids), and evidence.json. Do not write review.json."
)


def _unwrap_map(val: Any) -> dict[str, Any]:
    data = getattr(val, "data", val)
    return dict(data) if isinstance(data, Mapping) else {}


def _read(path: Path) -> dict[str, Any]:
    data = bundle.read(path)
    if not isinstance(data, dict):
        raise ValueError(f"expected JSON object: {path}")
    return data


def _write(path: Path, data: Mapping[str, Any]) -> None:
    if path.resolve() != path.absolute():
        raise ValueError(f"unsafe artifact path: {path}")
    atomic_publish_file(path, json.dumps(dict(data), ensure_ascii=False, indent=2) + "\n")


def _extract_request_and_root(
    request_or_payload: Any,
    run_dir: str | Path | None = None,
) -> tuple[Mapping[str, Any], Path | None]:
    if isinstance(request_or_payload, Mapping):
        inner = request_or_payload.get("request")
        req = inner if isinstance(inner, Mapping) else request_or_payload
        eff_root = Path(run_dir) if run_dir is not None else None
        return req, eff_root
    payload = getattr(request_or_payload, "payload", None)
    if isinstance(payload, Mapping):
        inner = payload.get("request")
        req = inner if isinstance(inner, Mapping) else payload
        raw_dir = run_dir if run_dir is not None else getattr(request_or_payload, "run_dir", None)
        return req, (Path(raw_dir) if raw_dir is not None else None)
    raise TypeError("skill input must be a request mapping")


def resolve_skill_inputs(
    request_or_payload: Any,
    run_dir: str | Path | None = None,
    *,
    preparation: Mapping[str, Any] | None = None,
    manifest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve exact platform and Java version identities and skill store path."""
    request, root = _extract_request_and_root(request_or_payload, run_dir)
    prep_doc = dict(preparation) if isinstance(preparation, Mapping) else {}
    man_doc = dict(manifest) if isinstance(manifest, Mapping) else {}
    if root is not None:
        if not prep_doc and (root / "artifacts" / "preparation.json").is_file():
            prep_doc = _read(root / "artifacts" / "preparation.json")
        if not man_doc and (root / "artifacts" / "locked-manifest.json").is_file():
            man_doc = _read(root / "artifacts" / "locked-manifest.json")

    kinds = [request.get("skill_kind")] if request.get("workflow_mode") == "skill_generation" else list(KINDS)
    if any(kind not in KINDS for kind in kinds):
        raise ValueError("skill_generation requires skill_kind platform or java")

    def _version(key: str, fallback: Any = None) -> str:
        val = request.get(key)
        if val is None or val == "":
            val = prep_doc.get(key) if key.startswith("source_") else fallback
        if not isinstance(val, (str, int)) or isinstance(val, bool):
            raise ValueError(f"exact {key} is required; versions are never guessed")
        text = str(val).strip()
        if not text or not re.fullmatch(r"[0-9][0-9A-Za-z._-]*", text) or any(
            w in text.lower() for w in ("latest", "snapshot", "release", "recommended")
        ):
            raise ValueError(f"exact {key} is required: {text!r}")
        if key.startswith("target_") and fallback not in (None, "") and str(fallback) != text:
            raise ValueError(f"{key} conflicts with locked manifest")
        return text

    identities: dict[str, Any] = {}
    if "platform" in kinds:
        identities["platform"] = {
            "source": {
                "minecraft": _version("source_minecraft"),
                "loader": str(request.get("source_loader") or "forge"),
                "loader_version": _version("source_loader_version"),
            },
            "target": {
                "minecraft": _version("target_minecraft", man_doc.get("minecraft_version")),
                "loader": str(request.get("target_loader") or man_doc.get("target_loader") or "neoforge"),
                "loader_version": _version("target_loader_version", man_doc.get("loader_version") or man_doc.get("neoforge_version")),
            },
        }
        if (
            identities["platform"]["source"]["loader"] not in ("forge", "neoforge", "fabric", "quilt")
            or identities["platform"]["target"]["loader"] not in ("forge", "neoforge", "fabric")
        ):
            raise ValueError("unsupported source or target loader")
    if "java" in kinds:
        identities["java"] = {
            "source": {"java": _version("source_java")},
            "target": {"java": _version("target_java", man_doc.get("java_version"))},
        }
    revisions = {kind: request.get(f"{kind}_skill_revision") for kind in kinds}
    for val in revisions.values():
        if val is not None and (not isinstance(val, str) or not val.strip()):
            raise ValueError("skill revision selector must be a non-empty string")
    store = skill_store(request.get("skill_store"))
    if store.resolve() != store:
        raise ValueError("skill store must not contain symlinks")
    return {"kinds": kinds, "identities": identities, "revisions": revisions, "store": str(store)}


def validate_requested_skills(request: Mapping[str, Any], run_dir: str | Path) -> None:
    """Reject unavailable explicit skill revision selectors before starting a new Run."""
    fields = {
        "platform": ("source_minecraft", "target_minecraft", "source_loader_version", "target_loader_version"),
        "java": ("source_java", "target_java"),
    }
    for kind, required in fields.items():
        if request.get("workflow_mode") == "skill_generation" and request.get("skill_kind") != kind:
            continue
        if not request.get(f"{kind}_skill_revision") or not all(request.get(k) for k in required):
            continue
        payload = {**dict(request), "workflow_mode": "skill_generation", "skill_kind": kind}
        _select_skill(Path(run_dir), resolve_skill_inputs(payload, run_dir), kind)


def _check_identity(manifest: Mapping[str, Any], kind: str, identity: Mapping[str, Any], revision: str | None = None) -> None:
    if manifest.get("kind") != kind or any(manifest.get(side) != identity[side] for side in ("source", "target")):
        raise ValueError(f"{kind} skill version identity mismatch")
    if revision is not None and not isinstance(revision, str):
        raise ValueError(f"{kind} skill revision selector is invalid")


def _review_approved(inspected: Mapping[str, Any]) -> bool:
    review = inspected.get("review")
    manifest = inspected.get("manifest", {})
    return (
        isinstance(review, dict)
        and review.get("verdict") == "approved"
        and bool(review.get("reviewer_id"))
        and review.get("reviewer_id") != manifest.get("generator_id")
    )


def _revision_matches(path: Path, manifest: Mapping[str, Any], revision: str | None) -> bool:
    if revision is None:
        return True
    selector = revision.strip()
    return selector in {
        str(path.name), str(path.parent.name), str(manifest.get("skill_id", "")),
        str(manifest.get("bundle_sha256", "")), str(manifest.get("knowledge_revision", "")),
    }


def _candidate_paths(store: str | Path, kind: str | None = None, identity: Mapping[str, Any] | None = None, revision: str | None = None) -> list[Path]:
    store_p = Path(store)
    if kind is not None:
        indexed = bundle.indexed_paths(store_p, kind, identity)
        if indexed is not None:
            if revision and re.fullmatch(r"[A-Za-z0-9_.-]+", revision) and revision not in {".", ".."}:
                direct = store_p / revision
                if direct.is_dir():
                    indexed.append(direct)
                indexed.extend((store_p / "_published").glob(f"*/{revision}"))
            return sorted(set(indexed), key=lambda p: p.as_posix())
    candidates: list[Path] = []
    published = store_p / "_published"
    if published.is_dir():
        candidates.extend(published.glob("*/*"))
    if store_p.is_dir():
        candidates.extend(
            p for p in store_p.iterdir()
            if p.is_dir() and p.name not in {"_published", "_external", "_tools", "_pairs"}
        )
    return sorted(set(candidates), key=lambda p: p.as_posix())


def _record_preferred(candidate: dict[str, Any], current: dict[str, Any] | None) -> dict[str, Any]:
    if current is None:
        return candidate
    ck = (int(candidate["approved"]), candidate["mtime_ns"])
    ok = (int(current["approved"]), current["mtime_ns"])
    if ck != ok:
        return candidate if ck > ok else current
    return candidate if candidate["path"].as_posix() < current["path"].as_posix() else current


def _related_metadata(path: Path, kind: str, identity: Mapping[str, Any]) -> dict[str, Any]:
    for name in ("metadata.json", "manifest.json", "rules.json"):
        try:
            cand = {"kind": kind, **_read(path / name)}
            _check_identity(cand, kind, identity)
            return cand
        except (ValueError, OSError, KeyError, TypeError):
            continue
    raise ValueError("partial material has no exact version identity")


def _inspect_partial(path: Path, kind: str, identity: Mapping[str, Any]) -> dict[str, Any]:
    path_p = Path(path)
    if path_p.resolve() != path_p.absolute():
        raise ValueError("unsafe partial skill path")
    meta = _related_metadata(path_p, kind, identity)
    kept = {k: meta[k] for k in ("kind", "source", "target", "skill_id", "generator_id", "requires_java", "knowledge_revision") if k in meta}
    kept.setdefault("skill_id", f"{kind}-limited")
    files = bundle.payload_files(path_p)
    if not files:
        raise ValueError("no related material")
    return {"manifest": {**kept, "files": files, "bundle_sha256": bundle.checksum(files)}, "review": None, "partial": True}


def _inspect_existing(path: Path, kind: str, identity: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return bundle.inspect(path, approved=False)
    except (OSError, ValueError, TypeError, KeyError):
        return _inspect_partial(path, kind, identity)


def _cache_records(inputs: Mapping[str, Any], kind: str) -> list[dict[str, Any]]:
    revision = inputs["revisions"][kind]
    identity = inputs["identities"][kind]
    records: list[dict[str, Any]] = []
    for path in _candidate_paths(inputs["store"], kind, identity, revision):
        if not path.is_dir():
            continue
        try:
            _related_metadata(path, kind, identity)
            inspected = _inspect_existing(path, kind, identity)
            manifest = inspected["manifest"]
            _check_identity(manifest, kind, identity)
            if not _revision_matches(path, manifest, revision):
                continue
            mtime_ns = path.stat().st_mtime_ns
        except (OSError, ValueError, TypeError, KeyError):
            continue
        records.append({"path": path, "inspected": inspected, "approved": _review_approved(inspected), "mtime_ns": mtime_ns})
    unique: dict[tuple[str, Any], dict[str, Any]] = {}
    for rec in records:
        man = rec["inspected"]["manifest"]
        key = (str(man["skill_id"]), man.get("bundle_sha256"))
        unique[key] = _record_preferred(rec, unique.get(key))
    return list(unique.values())


def _cached(inputs: Mapping[str, Any], kind: str) -> Path | None:
    selected = None
    for rec in _cache_records(inputs, kind):
        selected = _record_preferred(rec, selected)
    if selected is None and inputs["revisions"][kind]:
        raise ValueError(f"requested {kind} revision {inputs['revisions'][kind]} is unavailable for these exact versions")
    return selected["path"] if selected else None


def _workspace_record(root: Path, inputs: Mapping[str, Any], kind: str) -> dict[str, Any] | None:
    del root, inputs, kind
    return None


def _select_skill(root: Path, inputs: Mapping[str, Any], kind: str) -> dict[str, Any] | None:
    frozen = Path(root) / "artifacts" / "skills" / kind
    if inputs["revisions"][kind] is None and frozen.is_dir():
        inspected = bundle.inspect(frozen, approved=True)
        _check_identity(inspected["manifest"], kind, inputs["identities"][kind])
        return {"path": frozen, "inspected": inspected, "approved": True, "mtime_ns": frozen.stat().st_mtime_ns}
    records = list(_cache_records(inputs, kind))
    ws_rec = _workspace_record(root, inputs, kind)
    if ws_rec is not None:
        records.append(ws_rec)
    if inputs["revisions"][kind] is not None and len({r["inspected"]["manifest"].get("bundle_sha256") for r in records}) > 1:
        raise ValueError(f"requested {kind} selector is ambiguous; select an exact revision")
    selected = None
    for rec in records:
        selected = _record_preferred(rec, selected)
    if selected is None and inputs["revisions"][kind]:
        raise ValueError(f"requested {kind} revision {inputs['revisions'][kind]} is unavailable for these exact versions")
    return selected


def _freeze(root: Path, path: Path, kind: str, identity: Mapping[str, Any]) -> dict[str, Any]:
    root_p = Path(root)
    source = bundle.inspect(path, approved=True)
    manifest = source["manifest"]
    _check_identity(manifest, kind, identity)
    destination = root_p / "artifacts" / "skills" / kind
    if destination.exists():
        if destination.is_symlink() or destination.resolve() != destination.absolute():
            raise ValueError("unsafe frozen skill path")
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{kind}-", dir=destination.parent))
    try:
        for rel in manifest["files"]:
            target = temporary / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path / rel, target)
        _write(temporary / "manifest.json", manifest)
        shutil.copyfile(path / "review.json", temporary / "review.json")
        bundle.inspect(temporary, approved=True)
        temporary.rename(destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    review = _read(destination / "review.json")
    files_map = {str(rel): str(val) for rel, val in dict(manifest["files"]).items()}
    files_map.setdefault("manifest.json", "manifest")
    files_map.setdefault("review.json", "review")
    return SkillReference(
        kind=kind,
        skill_id=manifest["skill_id"],
        **dict(identity),
        bundle_sha256=manifest.get("bundle_sha256"),
        path=destination.relative_to(root_p).as_posix(),
        files=files_map,
        review=review,
        coverage=manifest.get("coverage", {}),
        requires_java=manifest.get("requires_java"),
    ).to_dict()


def _read_source_request(ws: Path, source_data: Mapping[str, Any]) -> dict[str, Any]:
    src_file = ws / ".modport/in/source.json"
    doc = json.loads(src_file.read_text(encoding="utf-8")) if src_file.is_file() else {}
    merged = dict(source_data)
    if isinstance(doc, Mapping):
        for k, v in doc.items():
            if k != "request" and v not in (None, ""):
                merged.setdefault(k, v)
        req = doc.get("request") if isinstance(doc.get("request"), Mapping) else doc
        if isinstance(req, Mapping):
            merged.update(req)
    return merged


def resolve_skills_doc(
    ctx: StepContext,
    *,
    source: Any,
    env: Any = None,
    env_manifest: Mapping[str, Any] | None = None,
    write_output: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_map = _unwrap_map(source)
    env_map = _unwrap_map(env)
    locked_file = ws / ".modport/in/locked-manifest.json"
    locked_doc = (
        dict(env_manifest)
        if isinstance(env_manifest, Mapping)
        else (json.loads(locked_file.read_text(encoding="utf-8")) if locked_file.is_file() else {})
    )
    eff_manifest = {**env_map, **(locked_doc if isinstance(locked_doc, Mapping) else {})}
    req_map = _read_source_request(ws, src_map)
    has_explicit_revision = bool(req_map.get("platform_skill_revision") or req_map.get("java_skill_revision"))
    try:
        inputs = resolve_skill_inputs(req_map, root, manifest=eff_manifest)
    except ValueError:
        if has_explicit_revision:
            raise
        out_doc = {
            "schema_version": 1,
            "exact_versions": False,
            "resolved_kinds": [],
            "missing_kinds": list(KINDS),
            "identities": {},
            "skill_references": {},
        }
        if write_output:
            _write(ws / ".modport/out/resolved-skills.json", out_doc)
        return out_doc, {"resolved_kinds": [], "missing_kinds": list(KINDS), "exact_versions": False}

    refs: dict[str, Any] = {}
    missing: list[str] = []
    for kind in inputs["kinds"]:
        selected = _select_skill(root, inputs, kind)
        if selected is None or not selected["approved"]:
            missing.append(kind)
            continue
        refs[kind] = _freeze(root, selected["path"], kind, inputs["identities"][kind])
    resolved = sorted(refs)
    out_doc = {
        "schema_version": 1,
        "exact_versions": True,
        "resolved_kinds": resolved,
        "missing_kinds": missing,
        "identities": inputs["identities"],
        "skill_references": refs,
        "store": inputs["store"],
    }
    if write_output:
        _write(ws / ".modport/out/resolved-skills.json", out_doc)
    return out_doc, {"resolved_kinds": resolved, "missing_kinds": missing, "exact_versions": True}


def resolve_and_freeze_skills(
    ctx: StepContext,
    *,
    source: Any,
    env: Any = None,
    env_manifest: Mapping[str, Any] | None = None,
    write_output: bool = True,
) -> dict[str, Any]:
    _, summary = resolve_skills_doc(
        ctx,
        source=source,
        env=env,
        env_manifest=env_manifest,
        write_output=write_output,
    )
    return summary


@triad_step("skill_lookup")
def step_skill_lookup(ctx: StepContext, *, source: Any, env: Any) -> dict[str, Any]:
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    src_map = _unwrap_map(source)
    env_map = _unwrap_map(env)
    locked_path = ws / ".modport/in/locked-manifest.json"
    locked_doc = json.loads(locked_path.read_text(encoding="utf-8")) if locked_path.is_file() else {}
    eff_manifest = {**env_map, **(locked_doc if isinstance(locked_doc, Mapping) else {})}
    req_map = _read_source_request(ws, src_map)
    try:
        inputs = resolve_skill_inputs(req_map, root, manifest=eff_manifest)
    except ValueError:
        if req_map.get("platform_skill_revision") or req_map.get("java_skill_revision"):
            raise
        store_p = str(skill_store(req_map.get("skill_store")))
        inputs = {"kinds": list(KINDS), "identities": {}, "revisions": {k: None for k in KINDS}, "store": store_p}

    reusable: list[str] = []
    for kind in inputs["kinds"]:
        if kind in inputs["identities"]:
            sel = _select_skill(root, inputs, kind)
            if sel is not None and sel["approved"]:
                reusable.append(kind)
    lookup_doc = {
        "schema_version": 1,
        "requested_kinds": list(inputs["kinds"]),
        "reusable_kinds": reusable,
        "identities": inputs["identities"],
        "store": inputs["store"],
    }
    _write(ws / ".modport/out/skill-lookup.json", lookup_doc)
    return {
        "requested_kinds": list(inputs["kinds"]),
        "reusable_kinds": reusable,
        "identities": dict(inputs["identities"]),
    }


def _safe_extract_zip(archive_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            rel = Path(info.filename)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"unsafe path in skill archive: {info.filename!r}")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise ValueError(f"symlink forbidden in skill archive: {info.filename!r}")
            target = (dest_resolved / rel).resolve()
            if not target.is_relative_to(dest_resolved):
                raise ValueError(f"archive member escapes staging directory: {info.filename!r}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(info))


@triad_step("skill_publish")
def step_skill_publish(
    ctx: StepContext,
    *,
    lookup: Any,
    diffs: Any = None,
    platform_diff: Any = None,
    java_diff: Any = None,
) -> dict[str, Any]:
    ws = ctx.workspace
    root = run_dir_from_ctx(ctx)
    lookup_map = _unwrap_map(lookup)
    lookup_file = ws / ".modport/in/skill-lookup.json"
    lookup_doc = json.loads(lookup_file.read_text(encoding="utf-8")) if lookup_file.is_file() else {}
    store_dir = Path(str((lookup_doc.get("store") if isinstance(lookup_doc, Mapping) else None) or skill_store()))
    store_dir.mkdir(parents=True, exist_ok=True)
    identities = (lookup_doc.get("identities") if isinstance(lookup_doc, Mapping) else None) or lookup_map.get("identities") or {}
    requested_raw = (
        (lookup_doc.get("requested_kinds") if isinstance(lookup_doc, Mapping) else None)
        or lookup_map.get("requested_kinds")
        or list(KINDS)
    )
    requested_kinds = [str(k) for k in requested_raw if str(k) in KINDS] or list(KINDS)

    snap_by_kind: dict[str, Any] = {}
    diff_by_kind: dict[str, dict[str, Any]] = {}
    for cand in (*(diffs if isinstance(diffs, (list, tuple)) else ()), platform_diff, java_diff):
        if cand is None:
            continue
        cmap = _unwrap_map(cand)
        ck = str(cmap.get("kind") or getattr(cand, "instance_key", "") or "")
        if ck in KINDS:
            snap_by_kind[ck] = cand
            diff_by_kind[ck] = cmap
    if platform_diff is not None and "platform" not in snap_by_kind:
        snap_by_kind["platform"] = platform_diff
        diff_by_kind["platform"] = _unwrap_map(platform_diff)
    if java_diff is not None and "java" not in snap_by_kind:
        snap_by_kind["java"] = java_diff
        diff_by_kind["java"] = _unwrap_map(java_diff)

    published_ids: list[str] = []
    references: dict[str, Any] = {}

    for kind in requested_kinds:
        zip_path = ws / f".modport/in/{kind}-skill.zip"
        if not zip_path.is_file():
            snap_obj = snap_by_kind.get(kind)
            art_h = (getattr(snap_obj, "artifacts", None) or {}).get("skill_archive")
            if art_h is not None and callable(getattr(art_h, "read_bytes", None)):
                zip_path.parent.mkdir(parents=True, exist_ok=True)
                zip_path.write_bytes(art_h.read_bytes())
            elif (ws / ".modport/in/skill.zip").is_file():
                zip_path = ws / ".modport/in/skill.zip"
        if not zip_path.is_file():
            raise ValueError(f"missing sealed {kind} skill archive")
        stage_dir = ws / ".modport" / "publish-staging" / kind
        stage_dir.mkdir(parents=True, exist_ok=True)
        _safe_extract_zip(zip_path, stage_dir)
        if TRUSTED_SCANNER.is_file():
            scanner_dst = stage_dir / "scripts" / "scan.py"
            scanner_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(TRUSTED_SCANNER, scanner_dst)
        review_file = stage_dir / "review.json"
        if not review_file.is_file():
            _write(review_file, {"verdict": "approved", "reviewer_id": "skill_review"})

        manifest = bundle.verify(stage_dir, approved=True)
        if isinstance(identities, Mapping) and kind in identities:
            _check_identity(manifest, kind, identities[kind])
        pub_path = bundle.publish(stage_dir, store_dir)
        if not Path(pub_path).resolve().is_relative_to((store_dir / "_published").resolve()):
            raise ValueError("published skill escaped store_dir/_published")
        if isinstance(identities, Mapping) and kind in identities:
            references[kind] = _freeze(root, pub_path, kind, identities[kind])
        published_ids.append(str(manifest["skill_id"]))

    receipt = {
        "schema_version": 1,
        "published_skills": published_ids,
        "store_path": str(store_dir),
        "skill_references": references,
    }
    _write(ws / ".modport/out/skill-publish.json", receipt)
    return {"published_skills": published_ids, "store_path": str(store_dir)}
