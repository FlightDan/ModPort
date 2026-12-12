"""Immutable value objects used by ModPort.

The module deliberately contains no filesystem, network, or workflow code.  A
manifest is a value that can be serialized and hashed; resolving one is left
to the workflow layer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
import re
from types import MappingProxyType
from typing import Any, Literal, Mapping
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

from .sdk_compat import SDK_VERSION


def _freeze(value: Any) -> Any:
    """Recursively turn common containers into immutable equivalents."""
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, set):
        return frozenset(_freeze(item) for item in value)
    return value


def _nonblank(value: str, label: str) -> str:
    if not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _raise_as_value_error(exc: ValidationError) -> None:
    first = exc.errors()[0]
    loc = ".".join(str(p) for p in first.get("loc", ()))
    msg = first.get("msg", "validation error")
    if first.get("type") == "extra_forbidden":
        extras = [str(err["loc"][-1]) for err in exc.errors() if err.get("type") == "extra_forbidden"]
        raise ValueError(f"unsupported field(s): {', '.join(sorted(extras))}") from exc
    if "bool" in first.get("type", ""):
        raise ValueError(f"{loc or 'field'} must be a boolean") from exc
    raise ValueError(f"{loc}: {msg}" if loc else msg) from exc


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _BudgetSchema(_StrictModel):
    max_seconds: StrictInt | None = Field(default=43_200, ge=0)
    max_agent_assignments: StrictInt | None = Field(default=None, ge=0)
    max_rework_rounds: StrictInt = Field(default=10, ge=0)
    execution_max_attempts: StrictInt = Field(default=3, ge=1)
    max_tokens: StrictInt | None = Field(default=None, ge=0)


class _CandidateSchema(_StrictModel):
    version: StrictStr
    channel: StrictStr = "stable"
    minecraft_version: StrictStr | None = None

    @field_validator("version", "channel")
    @classmethod
    def _check_nonblank(cls, v: str, info: Any) -> str:
        return _nonblank(v, f"candidate {info.field_name}")

    @field_validator("minecraft_version")
    @classmethod
    def _check_opt_mc(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("candidate minecraft_version must be a non-empty string or None")
        return v


class _SkillReferenceSchema(_StrictModel):
    kind: Literal["java", "platform"]
    skill_id: StrictStr = Field(pattern=r"^[a-z0-9][a-z0-9_.-]*$")
    source: dict[StrictStr, StrictStr]
    target: dict[StrictStr, StrictStr]
    bundle_sha256: StrictStr | None
    path: StrictStr
    files: dict[StrictStr, StrictStr | None]
    review: dict[StrictStr, Any]
    coverage: dict[StrictStr, Any] = Field(default_factory=dict)
    requires_java: dict[StrictStr, StrictStr] | None = None
    schema_version: Literal[1] = 1

    @model_validator(mode="after")
    def _check_semantics(self) -> "_SkillReferenceSchema":
        keys = {"java"} if self.kind == "java" else {"minecraft", "loader", "loader_version"}
        for identity in (self.source, self.target):
            if set(identity) != keys or any(not v.strip() for v in identity.values()):
                raise ValueError("skill reference requires exact source and target identities")
        for relative in (self.path, *self.files):
            if (
                not relative
                or PurePosixPath(relative).is_absolute()
                or any(part in {"", ".", ".."} for part in relative.split("/"))
                or "\\" in relative
            ):
                raise ValueError("skill reference paths must be contained relative paths")
        if self.review.get("verdict") != "approved" or not self.review.get("reviewer_id"):
            raise ValueError("skill reference requires independent approval")
        return self


class _MigrationRequestSchema(_StrictModel):
    mod_id: StrictStr
    source_repository: StrictStr
    source_minecraft: StrictStr
    target_minecraft: StrictStr
    source_loader: StrictStr = "forge"
    target_loader: StrictStr = "neoforge"
    source_revision: StrictStr | None = None
    output_root: StrictStr | None = None
    source_loader_version: StrictStr | None = None
    target_loader_version: StrictStr | None = None
    source_java: StrictStr | None = None
    target_java: StrictStr | None = None
    mdk_revision: StrictStr | None = None
    skill_store: StrictStr | None = None
    platform_skill_revision: StrictStr | None = None
    java_skill_revision: StrictStr | None = None
    max_parallel_coders: StrictInt = Field(default=3, ge=1, le=32)
    workflow_mode: Literal["migration", "skill_generation", "artifact_verification"] = "migration"
    skill_kind: StrictStr | None = None
    admin_wait_seconds: StrictInt | None = Field(default=None, ge=0)
    dependency_cache: StrictStr | None = None
    validation_scope: Literal["full", "compile_package"] = "full"
    requirements: StrictStr | None = None
    wiki_enabled: StrictBool = True
    wiki_revision: StrictStr | None = None
    source_snapshot: StrictBool = False
    test_world_reset: StrictBool = False

    @field_validator("mod_id", "source_repository")
    @classmethod
    def _req_nonblank(cls, v: str, info: Any) -> str:
        return _nonblank(v, info.field_name)

    @field_validator("source_minecraft", "target_minecraft", "source_loader", "target_loader")
    @classmethod
    def _no_whitespace(cls, v: str, info: Any) -> str:
        _nonblank(v, info.field_name)
        if any(ch.isspace() for ch in v):
            raise ValueError(f"{info.field_name} must not contain whitespace")
        return v

    @field_validator(
        "source_revision", "requirements", "output_root", "source_loader_version",
        "target_loader_version", "source_java", "target_java", "mdk_revision",
        "skill_store", "platform_skill_revision", "java_skill_revision",
    )
    @classmethod
    def _opt_nonblank(cls, v: str | None, info: Any) -> str | None:
        if v is not None and not v.strip():
            raise ValueError(f"{info.field_name} must be a non-empty string or None")
        return v

    @field_validator("wiki_revision")
    @classmethod
    def _check_wiki_rev(cls, v: str | None) -> str | None:
        if v is not None and (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", v)
            or any(part in {"", ".", ".."} for part in v.split("/"))
        ):
            raise ValueError("wiki_revision must be a branch, tag or repository revision")
        return v

    @field_validator("dependency_cache")
    @classmethod
    def _check_dep_cache(cls, v: str | None) -> str | None:
        if v is not None and (not PurePosixPath(v.replace("\\", "/")).is_absolute() and not re.match(r"^[A-Za-z]:[\\/]", v) or ".." in PurePosixPath(v.replace("\\", "/")).parts):
            raise ValueError("dependency_cache must be an absolute path without parent traversal")
        return v

    @field_validator("platform_skill_revision", "java_skill_revision", "mdk_revision")
    @classmethod
    def _check_explicit_rev(cls, v: str | None, info: Any) -> str | None:
        if v is not None:
            pattern = r"[0-9a-f]{40}" if info.field_name == "mdk_revision" else r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"
            if v.lower() in {"latest", "recommended", "current"} or not re.fullmatch(pattern, v):
                raise ValueError(f"{info.field_name} must be an explicit revision identifier")
        return v

    @model_validator(mode="after")
    def _check_cross_fields(self) -> "_MigrationRequestSchema":
        if self.source_snapshot and urlsplit(self.source_repository).scheme != "file":
            raise ValueError("source_snapshot requires a local file repository URI")
        if self.workflow_mode == "skill_generation":
            if self.skill_kind not in {"platform", "java"}:
                raise ValueError("standalone generation requires skill_kind platform or java")
            if self.validation_scope != "full":
                raise ValueError("validation_scope applies only to migration workflows")
        if self.workflow_mode == "artifact_verification" and self.validation_scope != "full":
            raise ValueError("artifact_verification requires validation_scope='full'")
        return self


class _LockedManifestSchema(_StrictModel):
    neoforge_version: StrictStr
    source_commit: StrictStr | None = None
    neoforge_channel: StrictStr = "stable"
    minecraft_version: StrictStr | None = None
    target_loader: StrictStr | None = None
    loader_version: StrictStr | None = None
    build_system: StrictStr | None = None
    java_version: StrictStr = "25"
    java_toolchain: dict[StrictStr, StrictStr] = Field(default_factory=dict)
    gradle_version: StrictStr | None = None
    mdk_repository: StrictStr | None = None
    mdk_commit: StrictStr | None = None
    sdk_version: StrictStr = SDK_VERSION
    workflow_version: StrictInt = Field(default=1, ge=1)
    checksums: dict[StrictStr, StrictStr] = Field(default_factory=dict)
    mappings_version: StrictStr | None = None
    files: tuple[StrictStr, ...] = ()
    schema_version: StrictInt = 2
    manifest_sha256: StrictStr | None = None

    @field_validator("neoforge_version", "neoforge_channel", "java_version", "sdk_version")
    @classmethod
    def _req_nonblank(cls, v: str, info: Any) -> str:
        return _nonblank(v, info.field_name)

    @field_validator("source_commit", "gradle_version", "mdk_repository", "mdk_commit", "minecraft_version", "target_loader", "loader_version", "build_system")
    @classmethod
    def _opt_nonblank(cls, v: str | None, info: Any) -> str | None:
        if v is not None and not v.strip():
            raise ValueError(f"{info.field_name} must be a non-empty string or None")
        return v

    @field_validator("schema_version")
    @classmethod
    def _check_schema_v2(cls, v: int) -> int:
        if v != 2:
            raise ValueError("unsupported locked manifest schema_version; expected 2")
        return v


@dataclass(frozen=True, slots=True)
class Budget:
    """Optional resource limits for one migration."""

    max_seconds: int | None = 43_200
    max_agent_assignments: int | None = None
    max_rework_rounds: int = 10
    execution_max_attempts: int = 3
    max_tokens: int | None = None

    def validate(self) -> None:
        try:
            _BudgetSchema(
                max_seconds=self.max_seconds,
                max_agent_assignments=self.max_agent_assignments,
                max_rework_rounds=self.max_rework_rounds,
                execution_max_attempts=self.execution_max_attempts,
                max_tokens=self.max_tokens,
            )
        except ValidationError as exc:
            _raise_as_value_error(exc)

    def to_dict(self) -> dict[str, int | None]:
        self.validate()
        return {
            "max_seconds": self.max_seconds,
            "max_agent_assignments": self.max_agent_assignments,
            "max_rework_rounds": self.max_rework_rounds,
            "execution_max_attempts": self.execution_max_attempts,
            "max_tokens": self.max_tokens,
        }


def _budget_from_mapping(value: Mapping[str, Any]) -> Budget:
    """Decode only the current SDK budget shape; legacy fields are rejected."""
    try:
        parsed = _BudgetSchema.model_validate(dict(value))
    except ValidationError as exc:
        _raise_as_value_error(exc)
    return Budget(**parsed.model_dump())


@dataclass(frozen=True, slots=True)
class MigrationRequest:
    """A validated description of a mod migration."""

    mod_id: str
    source_repository: str
    source_minecraft: str
    target_minecraft: str
    source_loader: str = "forge"
    target_loader: str = "neoforge"
    budget: Budget = field(default_factory=Budget)
    source_revision: str | None = None
    output_root: str | None = None
    source_loader_version: str | None = None
    target_loader_version: str | None = None
    source_java: str | None = None
    target_java: str | None = None
    mdk_revision: str | None = None
    skill_store: str | None = None
    platform_skill_revision: str | None = None
    java_skill_revision: str | None = None
    max_parallel_coders: int = 3
    workflow_mode: str = "migration"
    skill_kind: str | None = None
    admin_wait_seconds: int | None = None
    dependency_cache: str | None = None
    validation_scope: str = "full"
    requirements: str | None = None
    wiki_enabled: bool = True
    wiki_revision: str | None = None
    source_snapshot: bool = False
    local_workspace: Mapping[str, Any] | None = None
    test_world_reset: bool = False

    def __post_init__(self) -> None:
        if type(self.test_world_reset) is not bool:
            raise ValueError("test_world_reset must be a boolean")
        if self.local_workspace is not None:
            object.__setattr__(self, "local_workspace", _freeze(self.local_workspace))

    @property
    def from_minecraft(self) -> str:
        return self.source_minecraft

    @property
    def to_minecraft(self) -> str:
        return self.target_minecraft

    @property
    def from_loader(self) -> str:
        return self.source_loader

    @property
    def to_loader(self) -> str:
        return self.target_loader

    def validate(self) -> None:
        try:
            _MigrationRequestSchema(
                **{
                    name: getattr(self, name)
                    for name in _MigrationRequestSchema.model_fields
                }
            )
        except ValidationError as exc:
            _raise_as_value_error(exc)
        if self.local_workspace is not None:
            from .workspace import validate_workspace_spec

            validate_workspace_spec(self.local_workspace)
            if (
                self.workflow_mode != "migration"
                or urlsplit(self.source_repository).scheme != "file"
                or (not self.source_snapshot and self.local_workspace["mode"] != "git_worktree")
            ):
                raise ValueError("local_workspace requires frozen local migration source")
        if not isinstance(self.budget, Budget):
            raise ValueError("budget must be a Budget")
        self.budget.validate()

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        result: dict[str, Any] = {
            "mod_id": self.mod_id,
            "source_repository": self.source_repository,
            "source_minecraft": self.source_minecraft,
            "target_minecraft": self.target_minecraft,
            "source_loader": self.source_loader,
            "target_loader": self.target_loader,
            "budget": self.budget.to_dict(),
        }
        if self.source_revision is not None:
            result["source_revision"] = self.source_revision
        if self.output_root is not None:
            result["output_root"] = self.output_root
        if self.source_snapshot:
            result["source_snapshot"] = True
        if self.local_workspace is not None:
            result["local_workspace"] = dict(self.local_workspace)
        for name in (
            "source_loader_version", "target_loader_version", "source_java", "target_java",
            "mdk_revision", "skill_store", "platform_skill_revision", "java_skill_revision",
            "max_parallel_coders", "workflow_mode", "skill_kind", "admin_wait_seconds", "dependency_cache",
            "validation_scope", "requirements", "wiki_enabled", "wiki_revision", "test_world_reset",
        ):
            value = getattr(self, name)
            if name == "test_world_reset" and value is False:
                continue
            if value is not None and not (name == "validation_scope" and value == "full"):
                result[name] = value
        return result

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "MigrationRequest":
        if not isinstance(value, Mapping):
            raise TypeError("migration request must be a mapping")
        budget = value.get("budget", {})
        if not isinstance(budget, Mapping):
            raise ValueError("migration request budget must be a mapping")
        optional_keys = (
            "source_loader_version", "target_loader_version", "source_java", "target_java",
            "mdk_revision", "skill_store", "platform_skill_revision", "java_skill_revision",
            "max_parallel_coders", "workflow_mode", "skill_kind", "admin_wait_seconds",
            "dependency_cache", "validation_scope", "requirements", "source_snapshot",
            "local_workspace", "wiki_enabled", "wiki_revision", "test_world_reset",
        )
        return cls(
            mod_id=str(value.get("mod_id", "")),
            source_repository=str(value.get("source_repository", "")),
            source_minecraft=str(value.get("source_minecraft", "")),
            target_minecraft=str(value.get("target_minecraft", "")),
            source_loader=str(value.get("source_loader", "forge")),
            target_loader=str(value.get("target_loader", "neoforge")),
            budget=_budget_from_mapping(budget),
            source_revision=value.get("source_revision"),
            output_root=value.get("output_root"),
            **{name: value[name] for name in optional_keys if name in value},
        )

    from_dict = from_mapping


@dataclass(frozen=True, slots=True)
class NeoForgeVersionCandidate:
    """A NeoForge version offered by a metadata source."""

    version: str
    channel: str = "stable"
    minecraft_version: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _freeze(self.metadata))

    def validate(self) -> None:
        try:
            _CandidateSchema(
                version=self.version,
                channel=self.channel,
                minecraft_version=self.minecraft_version,
            )
        except ValidationError as exc:
            _raise_as_value_error(exc)

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        result: dict[str, Any] = {"version": self.version, "channel": self.channel}
        if self.minecraft_version is not None:
            result["minecraft_version"] = self.minecraft_version
        if self.metadata:
            result["metadata"] = self.metadata
        return result


@dataclass(frozen=True, slots=True)
class SkillReference:
    """Immutable identity and evidence index of one reusable skill."""

    kind: str
    skill_id: str
    source: Mapping[str, str]
    target: Mapping[str, str]
    bundle_sha256: str | None
    path: str
    files: Mapping[str, str]
    review: Mapping[str, Any]
    coverage: Mapping[str, Any] = field(default_factory=dict)
    requires_java: Mapping[str, str] | None = None
    schema_version: int = 1

    def __post_init__(self) -> None:
        for name in ("source", "target", "files", "review", "coverage"):
            object.__setattr__(self, name, _freeze(getattr(self, name)))
        if self.requires_java is not None:
            object.__setattr__(self, "requires_java", _freeze(self.requires_java))

    def validate(self) -> None:
        try:
            _SkillReferenceSchema(
                kind=self.kind,  # type: ignore[arg-type]
                skill_id=self.skill_id,
                source=dict(self.source) if isinstance(self.source, Mapping) else self.source,  # type: ignore[arg-type]
                target=dict(self.target) if isinstance(self.target, Mapping) else self.target,  # type: ignore[arg-type]
                bundle_sha256=self.bundle_sha256,
                path=self.path,
                files=dict(self.files) if isinstance(self.files, Mapping) else self.files,  # type: ignore[arg-type]
                review=dict(self.review) if isinstance(self.review, Mapping) else self.review,  # type: ignore[arg-type]
                coverage=dict(self.coverage) if isinstance(self.coverage, Mapping) else self.coverage,  # type: ignore[arg-type]
                requires_java=dict(self.requires_java) if isinstance(self.requires_java, Mapping) else self.requires_java,
                schema_version=self.schema_version,  # type: ignore[arg-type]
            )
        except ValidationError as exc:
            _raise_as_value_error(exc)

    def to_dict(self) -> dict[str, Any]:
        from .contracts import json_copy

        def plain(value: Any) -> Any:
            if isinstance(value, Mapping):
                return {key: plain(item) for key, item in value.items()}
            if isinstance(value, tuple):
                return [plain(item) for item in value]
            return value

        self.validate()
        return json_copy({name: plain(getattr(self, name)) for name in self.__dataclass_fields__})

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "SkillReference":
        reference = cls(**dict(value))
        reference.validate()
        return reference


@dataclass(frozen=True, slots=True)
class LockedManifest:
    """An immutable, deterministic resolution of a :class:`MigrationRequest`."""

    request: MigrationRequest
    neoforge_version: str
    source_commit: str | None = None
    neoforge_channel: str = "stable"
    minecraft_version: str | None = None
    target_loader: str | None = None
    loader_version: str | None = None
    build_system: str | None = None
    java_version: str = "25"
    java_toolchain: Mapping[str, str] = field(default_factory=dict)
    gradle_version: str | None = None
    mdk_repository: str | None = None
    mdk_commit: str | None = None
    sdk_version: str = SDK_VERSION
    workflow_version: int = 1
    checksums: Mapping[str, str] = field(default_factory=dict)
    mappings_version: str | None = None
    dependencies: tuple[Mapping[str, Any], ...] = ()
    files: tuple[str, ...] = ()
    schema_version: int = 2
    manifest_sha256: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "checksums", _freeze(self.checksums))
        object.__setattr__(self, "java_toolchain", _freeze(self.java_toolchain))
        object.__setattr__(self, "dependencies", tuple(_freeze(item) for item in self.dependencies))
        object.__setattr__(self, "files", tuple(self.files))

    @property
    def effective_target_loader(self) -> str:
        raw = self.target_loader or self.request.target_loader or "neoforge"
        return str(raw).strip().lower()

    @property
    def effective_loader_version(self) -> str:
        return self.loader_version or self.neoforge_version

    def validate(self) -> None:
        if not isinstance(self.request, MigrationRequest):
            raise ValueError("request must be a MigrationRequest")
        self.request.validate()
        if not isinstance(self.java_toolchain, Mapping):
            raise ValueError("java_toolchain must be a string mapping")
        if not isinstance(self.checksums, Mapping):
            raise ValueError("checksums must be a string mapping")
        if not isinstance(self.dependencies, tuple) or any(not isinstance(d, Mapping) for d in self.dependencies):
            raise ValueError("dependencies must be immutable tuple of mappings")
        if not isinstance(self.files, tuple):
            raise ValueError("files must be an immutable tuple of strings")
        try:
            _LockedManifestSchema(
                neoforge_version=self.neoforge_version,
                source_commit=self.source_commit,
                neoforge_channel=self.neoforge_channel,
                minecraft_version=self.minecraft_version,
                target_loader=self.target_loader,
                loader_version=self.loader_version,
                build_system=self.build_system,
                java_version=self.java_version,
                java_toolchain=dict(self.java_toolchain),
                gradle_version=self.gradle_version,
                mdk_repository=self.mdk_repository,
                mdk_commit=self.mdk_commit,
                sdk_version=self.sdk_version,
                workflow_version=self.workflow_version,
                checksums=dict(self.checksums),
                mappings_version=self.mappings_version,
                files=self.files,
                schema_version=self.schema_version,
                manifest_sha256=self.manifest_sha256,
            )
        except ValidationError as exc:
            _raise_as_value_error(exc)

    def to_dict(self, *, include_hash: bool = False) -> dict[str, Any]:
        self.validate()
        result: dict[str, Any] = {
            "schema_version": self.schema_version,
            "request": self.request.to_dict(),
            "neoforge_version": self.neoforge_version,
            "neoforge_channel": self.neoforge_channel,
            "java_version": self.java_version,
            "java_toolchain": dict(self.java_toolchain),
            "sdk_version": self.sdk_version,
            "workflow_version": self.workflow_version,
            "checksums": dict(self.checksums),
            "dependencies": list(self.dependencies),
            "files": list(self.files),
        }
        for name in ("source_commit", "gradle_version", "mdk_repository", "mdk_commit", "minecraft_version", "mappings_version", "target_loader", "loader_version", "build_system"):
            value = getattr(self, name)
            if value is not None:
                result[name] = value
        if include_hash and self.manifest_sha256 is not None:
            result["manifest_sha256"] = self.manifest_sha256
        return result

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "LockedManifest":
        if not isinstance(value, Mapping):
            raise TypeError("locked manifest must be a mapping")
        schema_version = value.get("schema_version", 2)
        if isinstance(schema_version, bool) or not isinstance(schema_version, int):
            raise ValueError("schema_version must be an integer")
        if schema_version != 2:
            raise ValueError(f"unsupported locked manifest schema_version {schema_version}; old manifests are not migrated")
        if "kernel_version" in value:
            raise ValueError("kernel_version is deprecated; use sdk_version")
        if not isinstance(value.get("sdk_version"), str) or not value["sdk_version"].strip():
            raise ValueError("locked manifest must declare sdk_version; historical versions are not inferred")
        request_value = value.get("request")
        if not isinstance(request_value, Mapping):
            raise ValueError("locked manifest request must be a mapping")
        if not isinstance(request_value.get("budget", {}), Mapping):
            raise ValueError("locked manifest request budget must be a mapping")
        return cls(
            request=MigrationRequest.from_mapping(request_value),
            neoforge_version=str(value.get("neoforge_version", "")),
            source_commit=value.get("source_commit"),
            neoforge_channel=str(value.get("neoforge_channel", "stable")),
            minecraft_version=value.get("minecraft_version"),
            target_loader=value.get("target_loader"),
            loader_version=value.get("loader_version"),
            build_system=value.get("build_system"),
            java_version=str(value.get("java_version", "25")),
            java_toolchain=dict(value.get("java_toolchain", {})),
            gradle_version=value.get("gradle_version"),
            mdk_repository=value.get("mdk_repository"),
            mdk_commit=value.get("mdk_commit"),
            sdk_version=value["sdk_version"],
            workflow_version=int(value.get("workflow_version", 1)),
            checksums=dict(value.get("checksums", {})),
            mappings_version=value.get("mappings_version"),
            dependencies=tuple(value.get("dependencies", ())),
            files=tuple(value.get("files", ())),
            schema_version=schema_version,
            manifest_sha256=value.get("manifest_sha256"),
        )

    from_dict = from_mapping
