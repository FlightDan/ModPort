"""Click-based CLI for fresh ModPort v2 Runs and explicit recovery."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import click

from . import cli_i18n
from .execution_budget import apply_unlimited_budget, unlimited_budget_from_env
from .model_policy import (
    DEFAULT_MODEL_CONFIG_PATH,
    load_model_config,
    save_model_config,
    update_model_config,
)
from .models import Budget, MigrationRequest
from .operations import MigrationOperations
from .user_paths import configured_path, runs_root, skill_store
from .workflow import compile_migration_workflow

_UNSET = object()


class _OptionalLimitType(click.ParamType):
    name = "limit"

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> int | None:
        if value is None or value is _UNSET:
            return None
        if isinstance(value, int) and not isinstance(value, bool):
            if value < 0:
                self.fail("limit must be non-negative or 'none'", param, ctx)
            return value
        raw = str(value).strip()
        if raw.lower() == "none":
            return None
        try:
            number = int(raw)
        except ValueError:
            self.fail("limit must be non-negative or 'none'", param, ctx)
        if number < 0:
            self.fail("limit must be non-negative or 'none'", param, ctx)
        return number


class _ConfiguredPathType(click.ParamType):
    name = "path"

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> str | None:
        if value is None or value is _UNSET:
            return None
        return str(configured_path(str(value)))


class _LanguageChoice(click.Choice):
    def __init__(self) -> None:
        super().__init__(cli_i18n.SUPPORTED_LANGUAGES)

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> Any:
        if isinstance(value, str):
            value = cli_i18n.canonical_cli_language(value)
        return super().convert(value, param, ctx)


OPTIONAL_LIMIT = _OptionalLimitType()
CONFIGURED_PATH = _ConfiguredPathType()
LANGUAGE_CHOICE = _LanguageChoice()


def optional_limit(value: str) -> int | None:
    return OPTIONAL_LIMIT.convert(value, None, None)


def _format_localized_usage(cmd: click.Command, ctx: click.Context, formatter: click.HelpFormatter, language: str) -> None:
    pieces = cmd.collect_usage_pieces(ctx)
    prefix = cli_i18n.translate("help.argparse_usage", language) if language == "zh-CN" else "usage:"
    formatter.write_usage(ctx.command_path, " ".join(pieces), prefix=f"{prefix} ")


def _format_localized_options(cmd: click.Command, ctx: click.Context, formatter: click.HelpFormatter, language: str) -> None:
    opts = []
    for param in cmd.get_params(ctx):
        rv = param.get_help_record(ctx)
        if rv is not None:
            if param.name == "help" or "--help" in rv[0]:
                rv = ("-h, --help", cli_i18n.translate("help.argparse_help", language))
            opts.append(rv)
    if opts:
        heading = cli_i18n.translate("help.argparse_options", language).rstrip(":：")
        with formatter.section(heading):
            formatter.write_dl(opts)


class _LocalizedCommand(click.Command):
    def __init__(self, *args: Any, language: str = "en", **kwargs: Any) -> None:
        self.language = language
        super().__init__(*args, **kwargs)

    def format_usage(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        _format_localized_usage(self, ctx, formatter, self.language)

    def format_options(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        _format_localized_options(self, ctx, formatter, self.language)


class _LocalizedGroup(click.Group):
    command_class = _LocalizedCommand

    def __init__(self, *args: Any, language: str = "en", **kwargs: Any) -> None:
        self.language = language
        super().__init__(*args, **kwargs)

    def group(self, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("cls", _LocalizedGroup)
        kwargs.setdefault("language", self.language)
        return super().group(*args, **kwargs)

    def command(self, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("cls", _LocalizedCommand)
        kwargs.setdefault("language", self.language)
        return super().command(*args, **kwargs)

    def format_usage(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        _format_localized_usage(self, ctx, formatter, self.language)

    def format_options(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        _format_localized_options(self, ctx, formatter, self.language)
        self.format_commands(ctx, formatter)

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        commands = []
        for subcommand in self.list_commands(ctx):
            cmd = self.get_command(ctx, subcommand)
            if cmd is not None and not cmd.hidden:
                commands.append((subcommand, cmd.get_short_help_str(limit=formatter.width)))
        if commands:
            heading = "子命令" if self.language == "zh-CN" else "commands"
            with formatter.section(heading):
                formatter.write_dl(commands)


def _lang_option(language: str) -> Any:
    return click.option(
        "--lang",
        "_lang",
        type=LANGUAGE_CHOICE,
        default=None,
        expose_value=False,
        is_eager=True,
        help=cli_i18n.translate("help.lang", language),
    )


def _unlimited_budget_cb(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    if value:
        _record_ns(ctx, unlimited_budget=True)


def _unlimited_budget_option(language: str) -> Any:
    return click.option(
        "--unlimited-budget",
        is_flag=True,
        default=False,
        expose_value=False,
        callback=_unlimited_budget_cb,
        help=cli_i18n.translate("help.unlimited_budget", language),
    )


def _record_ns(ctx: click.Context, **fields: Any) -> None:
    store: dict[str, Any] = ctx.ensure_object(dict)
    for k, v in fields.items():
        if v is not _UNSET:
            store[k] = v


def _check_mutually_exclusive(language: str, *pairs: tuple[str, bool]) -> None:
    active = [flag for flag, present in pairs if present]
    if len(active) > 1:
        if language == "zh-CN":
            raise click.UsageError(f"参数 {active[1]} 不能与参数 {active[0]} 同时使用")
        raise click.UsageError(f"argument {active[1]}: not allowed with argument {active[0]}")


def _build_cli(language: str = "en") -> _LocalizedGroup:
    from .workflow import STAGE_IDS

    language = cli_i18n.resolve_language(language)
    output_default = str(runs_root())
    skill_default = str(skill_store())
    ctx_settings = {"help_option_names": ["-h", "--help"]}

    @click.group(
        name="modport",
        cls=_LocalizedGroup,
        language=language,
        help=cli_i18n.translate("program.description", language),
        context_settings=ctx_settings,
    )
    @_lang_option(language)
    @_unlimited_budget_option(language)
    def root() -> None:
        pass

    # --- wiki ---
    @root.group(
        "wiki",
        help="迁移研究库与本地贡献草稿" if language == "zh-CN" else "Migration research and local contribution drafts",
        context_settings=ctx_settings,
    )
    @_lang_option(language)
    def wiki() -> None:
        pass

    @wiki.command("update", context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--revision", default=None)
    @click.pass_context
    def wiki_update(ctx: click.Context, revision: str | None) -> None:
        _record_ns(ctx, command="wiki", wiki_command="update", revision=revision)

    @wiki.command("import-pack", context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--file", required=True)
    @click.pass_context
    def wiki_import_pack(ctx: click.Context, file: str) -> None:
        _record_ns(ctx, command="wiki", wiki_command="import-pack", file=file)

    @wiki.command("build-pack", context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--library", required=True)
    @click.option("--output", required=True)
    @click.option("--revision", required=True)
    @click.option("--index-output", default=None)
    @click.option("--overview-output", default=None)
    @click.option("--codemod-output", default=None)
    @click.option("--conflicts-output", default=None)
    @click.option("--merge-submissions", is_flag=True)
    @click.pass_context
    def wiki_build_pack(
        ctx: click.Context,
        library: str,
        output: str,
        revision: str,
        index_output: str | None,
        overview_output: str | None,
        codemod_output: str | None,
        conflicts_output: str | None,
        merge_submissions: bool,
    ) -> None:
        _record_ns(
            ctx,
            command="wiki",
            wiki_command="build-pack",
            library=library,
            output=output,
            revision=revision,
            index_output=index_output,
            overview_output=overview_output,
            codemod_output=codemod_output,
            conflicts_output=conflicts_output,
            merge_submissions=merge_submissions,
        )

    @wiki.command("drafts", context_settings=ctx_settings)
    @_lang_option(language)
    @click.pass_context
    def wiki_drafts(ctx: click.Context) -> None:
        _record_ns(ctx, command="wiki", wiki_command="drafts")

    @wiki.command("export", context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--run-dir", required=True)
    @click.pass_context
    def wiki_export(ctx: click.Context, run_dir: str) -> None:
        _record_ns(ctx, command="wiki", wiki_command="export", run_dir=run_dir)

    @wiki.command("export-draft", context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--id", "id", required=True)
    @click.option("--output", required=True)
    @click.pass_context
    def wiki_export_draft(ctx: click.Context, id: str, output: str) -> None:
        _record_ns(ctx, command="wiki", wiki_command="export-draft", id=id, output=output)

    @wiki.command("harvest-inbox", context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--library", required=True)
    @click.option("--worker-url", default=None)
    @click.option("--token-env", default="MODPORT_WIKI_HARVEST_TOKEN")
    @click.option("--ack", is_flag=True)
    @click.pass_context
    def wiki_harvest_inbox(
        ctx: click.Context,
        library: str,
        worker_url: str | None,
        token_env: str,
        ack: bool,
    ) -> None:
        _record_ns(
            ctx,
            command="wiki",
            wiki_command="harvest-inbox",
            library=library,
            worker_url=worker_url,
            token_env=token_env,
            ack=ack,
        )

    # --- models ---
    @root.group("models", help=cli_i18n.translate("help.models", language), context_settings=ctx_settings)
    @_lang_option(language)
    def models() -> None:
        pass

    @models.command("show", help=cli_i18n.translate("help.models.show", language), context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--config", default=None, help=cli_i18n.translate("help.models.config_show", language))
    @click.pass_context
    def models_show(ctx: click.Context, config: str | None) -> None:
        _record_ns(ctx, command="models", models_command="show", config=config)

    @models.command("set", help=cli_i18n.translate("help.models.set", language), context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--role", required=True, type=click.Choice(("default", "planner", "coder", "supervisor", "contract_review", "summary", "subagent")))
    @click.option("--model", required=True)
    @click.option("--reasoning-effort", required=True)
    @click.option("--config", default=None, help=cli_i18n.translate("help.models.config_set", language))
    @click.pass_context
    def models_set(ctx: click.Context, role: str, model: str, reasoning_effort: str, config: str | None) -> None:
        _record_ns(ctx, command="models", models_command="set", role=role, model=model, reasoning_effort=reasoning_effort, config=config)

    # --- web & handoff ---
    @root.command("web", help=cli_i18n.translate("help.web", language), context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--runs-root", type=CONFIGURED_PATH, default=output_default)
    @click.option("--host", default="0.0.0.0")
    @click.option("--port", type=int, default=8765)
    @click.option("--password-file", required=True)
    @click.pass_context
    def web_cmd(ctx: click.Context, **kw: Any) -> None:
        _record_ns(ctx, command="web", **kw)

    @root.command("handoff-create", help=cli_i18n.translate("help.handoff_create", language), context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--source-run-dir", required=True)
    @click.option("--output-dir", required=True)
    @click.option("--include", multiple=True, help=cli_i18n.translate("help.handoff_include", language))
    @click.option("--committed-head-only", is_flag=True, help=cli_i18n.translate("help.handoff_head", language))
    @click.pass_context
    def handoff_create_cmd(ctx: click.Context, source_run_dir: str, output_dir: str, include: tuple[str, ...], committed_head_only: bool) -> None:
        _record_ns(ctx, command="handoff-create", source_run_dir=source_run_dir, output_dir=output_dir, include=list(include), committed_head_only=committed_head_only)

    def _register_migration_cmd(cmd_name: str) -> None:
        opts = [
            _lang_option(language),
            click.option("--mod-id", required=True),
            click.option("--source-repository", required=True),
            click.option("--source-revision", required=True),
            click.option("--source-minecraft", required=True),
            click.option("--target-minecraft", required=True),
            click.option("--source-loader", default="forge"),
            click.option("--target-loader", default="neoforge"),
            click.option("--output-root", type=CONFIGURED_PATH, default=output_default),
            click.option("--dependency-cache", type=CONFIGURED_PATH, default=os.environ.get("MODPORT_DEPENDENCY_CACHE"), help=cli_i18n.translate("help.dependency_cache", language)),
            click.option("--no-dependency-cache", is_flag=True, help=cli_i18n.translate("help.no_dependency_cache", language)),
            click.option("--source-loader-version", default=None),
            click.option("--target-loader-version", default=None),
            click.option("--source-java", default=None),
            click.option("--target-java", default=None),
            click.option("--mdk-revision", default=None),
            click.option("--platform-skill-revision", default=None),
            click.option("--java-skill-revision", default=None),
            click.option("--skill-store", type=CONFIGURED_PATH, default=skill_default),
            click.option("--no-wiki", is_flag=True),
            click.option("--wiki-revision", default=None),
            click.option("--max-parallel-coders", type=int, default=3),
            click.option("--validation-scope", type=click.Choice(("full", "compile_package")), default="full", help=cli_i18n.translate("help.validation_scope", language)),
            click.option("--requirements", default=None, help=cli_i18n.translate("help.requirements", language)),
            click.option("--reset-test-world", is_flag=True, help="explicitly request world reset; default preserves reusable worlds"),
            click.option("--admin-wait-seconds", type=OPTIONAL_LIMIT, default=None),
            click.option("--max-seconds", type=OPTIONAL_LIMIT, default=43200),
            click.option("--max-tokens", type=OPTIONAL_LIMIT, default=None),
            click.option("--max-agent-assignments", type=OPTIONAL_LIMIT, default=None),
            click.option("--max-rework-rounds", type=int, default=10),
            click.option("--execution-max-attempts", type=int, default=3),
            _unlimited_budget_option(language),
        ]
        if cmd_name == "run":
            opts = [
                opts[0],
                click.option("--model-config", default=None, help=cli_i18n.translate("help.run_model_config", language)),
                click.option("--handoff", default=None, help=cli_i18n.translate("help.run_handoff", language)),
                click.option("--verify-artifact", is_flag=True, help=cli_i18n.translate("help.run_verify_artifact", language)),
                *opts[1:],
            ]

        @click.pass_context
        def _cb(ctx: click.Context, **kw: Any) -> None:
            _record_ns(ctx, command=cmd_name, **kw)

        fn = _cb
        for dec in reversed(opts):
            fn = dec(fn)
        root.command(cmd_name, context_settings=ctx_settings)(fn)

    _register_migration_cmd("run")
    _register_migration_cmd("compile")

    @root.command("skill-generate", help=cli_i18n.translate("help.skill_generate", language), context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--kind", type=click.Choice(("platform", "java")), required=True)
    @click.option("--source-minecraft", default=None)
    @click.option("--target-minecraft", default=None)
    @click.option("--source-loader-version", default=None)
    @click.option("--target-loader-version", default=None)
    @click.option("--source-java", default=None)
    @click.option("--target-java", default=None)
    @click.option("--platform-skill-revision", default=None)
    @click.option("--java-skill-revision", default=None)
    @click.option("--skill-store", type=CONFIGURED_PATH, default=skill_default)
    @click.option("--no-wiki", is_flag=True)
    @click.option("--wiki-revision", default=None)
    @click.option("--source-loader", default="forge")
    @click.option("--target-loader", default="neoforge")
    @click.option("--output-root", type=CONFIGURED_PATH, default=output_default)
    @click.option("--max-seconds", type=OPTIONAL_LIMIT, default=43200)
    @click.option("--max-tokens", type=OPTIONAL_LIMIT, default=None)
    @click.option("--max-agent-assignments", type=OPTIONAL_LIMIT, default=4)
    @click.option("--execution-max-attempts", type=int, default=3)
    @_unlimited_budget_option(language)
    @click.pass_context
    def skill_generate_cmd(ctx: click.Context, **kw: Any) -> None:
        _record_ns(ctx, command="skill-generate", **kw)

    for simple_name in ("resume", "drive", "cancel"):
        def _make_simple(cname: str) -> None:
            @root.command(cname, context_settings=ctx_settings)
            @_lang_option(language)
            @click.option("--run-dir", required=True)
            @click.option("--run-id", required=True)
            @click.pass_context
            def _cmd(ctx: click.Context, run_dir: str, run_id: str) -> None:
                _record_ns(ctx, command=cname, run_dir=run_dir, run_id=run_id)
        _make_simple(simple_name)

    @root.command("status", context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--run-dir", required=True)
    @click.option("--run-id", required=True)
    @click.option("--detail", is_flag=True, help=cli_i18n.translate("help.status_detail", language))
    @click.option("--task-id", default=None, help=cli_i18n.translate("help.status_task", language))
    @click.pass_context
    def status_cmd(ctx: click.Context, run_dir: str, run_id: str, detail: bool, task_id: str | None) -> None:
        _check_mutually_exclusive(language, ("--detail", detail), ("--task-id", task_id is not None))
        _record_ns(ctx, command="status", run_dir=run_dir, run_id=run_id, detail=detail, task_id=task_id)

    @root.command("recover", context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--run-dir", required=True)
    @click.option("--run-id", required=True)
    @click.option("--cancel-interrupted-research", is_flag=True)
    @click.option("--resume-native-goals", is_flag=True, help=cli_i18n.translate("help.recover_native_goals", language))
    @click.pass_context
    def recover_cmd(ctx: click.Context, run_dir: str, run_id: str, cancel_interrupted_research: bool, resume_native_goals: bool) -> None:
        _check_mutually_exclusive(
            language,
            ("--cancel-interrupted-research", cancel_interrupted_research),
            ("--resume-native-goals", resume_native_goals),
        )
        _record_ns(
            ctx, command="recover", run_dir=run_dir, run_id=run_id,
            cancel_interrupted_research=cancel_interrupted_research, resume_native_goals=resume_native_goals,
        )

    @root.command("watchdog-reevaluate", help="Request fresh supervision of a restored external prerequisite", context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--run-dir", required=True)
    @click.option("--run-id", required=True)
    @click.option("--incident-id", required=True)
    @click.option("--reason", required=True)
    @click.option("--evidence-ref", multiple=True)
    @click.option("--binding-file", default=None, help="Queue using an observed supervisor binding JSON; current authority is checked by the driver")
    @click.option("--runtime-recovery-file", default=None, help="Host-selected retained runtime, journal, producer and scope for a recovery execution")
    @click.option("--isolate-test-runtime", is_flag=True, help="Allocate a fresh target runtime for subsequent executions of the same Run")
    @click.pass_context
    def watchdog_reeval_cmd(ctx: click.Context, evidence_ref: tuple[str, ...], **kw: Any) -> None:
        _check_mutually_exclusive(
            language,
            ("--runtime-recovery-file", kw["runtime_recovery_file"] is not None),
            ("--isolate-test-runtime", bool(kw["isolate_test_runtime"])),
        )
        _record_ns(ctx, command="watchdog-reevaluate", evidence_ref=list(evidence_ref), **kw)

    @root.command("reopen", help=cli_i18n.translate("help.reopen", language), context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--run-dir", required=True)
    @click.option("--run-id", required=True)
    @click.option("--operation-id", default=None, help="Reuse this ID when retrying the same control operation")
    @click.option("--reason", required=True)
    @click.option("--stage", type=click.Choice(STAGE_IDS), default=None)
    @click.option("--additional-seconds", type=OPTIONAL_LIMIT, default=None)
    @click.option("--max-agent-assignments", type=OPTIONAL_LIMIT, default=None)
    @click.pass_context
    def reopen_cmd(ctx: click.Context, **kw: Any) -> None:
        _record_ns(ctx, command="reopen", **kw)

    @root.command("research-import", help=cli_i18n.translate("help.research_import", language), context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--run-dir", required=True)
    @click.option("--run-id", required=True)
    @click.option("--submission", required=True)
    @click.pass_context
    def research_import_cmd(ctx: click.Context, **kw: Any) -> None:
        _record_ns(ctx, command="research-import", **kw)

    @root.command("sdk-inspect", help=cli_i18n.translate("help.sdk_inspect", language), context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--run-dir", required=True)
    @click.pass_context
    def sdk_inspect_cmd(ctx: click.Context, run_dir: str) -> None:
        _record_ns(ctx, command="sdk-inspect", run_dir=run_dir)

    # --- dependency-cache ---
    @root.group("dependency-cache", help=cli_i18n.translate("help.dependency_cache_command", language), context_settings=ctx_settings)
    @_lang_option(language)
    def dep_cache() -> None:
        pass

    @dep_cache.command("fetch", help=cli_i18n.translate("help.cache_fetch", language), context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--store", required=True)
    @click.option("--coordinate", required=True, help=cli_i18n.translate("help.cache_coordinate", language))
    @click.option("--url", required=True, help=cli_i18n.translate("help.cache_url", language))
    @click.option("--sha256", required=True, help=cli_i18n.translate("help.cache_sha256", language))
    @click.option("--file", default=None, help=cli_i18n.translate("help.cache_file", language))
    @click.option("--pom-url", default=None, help=cli_i18n.translate("help.cache_pom_url", language))
    @click.option("--no-transitive-dependencies", is_flag=True, help=cli_i18n.translate("help.cache_no_transitive", language))
    @click.option("--pom-sha256", default=None)
    @click.option("--pom-file", default=None, help=cli_i18n.translate("help.cache_pom_file", language))
    @click.pass_context
    def dep_cache_fetch(ctx: click.Context, **kw: Any) -> None:
        _check_mutually_exclusive(
            language,
            ("--pom-url", kw["pom_url"] is not None),
            ("--no-transitive-dependencies", bool(kw["no_transitive_dependencies"])),
        )
        if kw["pom_url"] is None and not kw["no_transitive_dependencies"]:
            msg = "以下参数之一 --pom-url --no-transitive-dependencies 为必填项" if language == "zh-CN" else "one of the arguments --pom-url --no-transitive-dependencies is required"
            raise click.UsageError(msg)
        _record_ns(ctx, command="dependency-cache", cache_command="fetch", **kw)

    @dep_cache.command("verify", help=cli_i18n.translate("help.cache_verify", language), context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--store", required=True)
    @click.pass_context
    def dep_cache_verify(ctx: click.Context, store: str) -> None:
        _record_ns(ctx, command="dependency-cache", cache_command="verify", store=store)

    # --- retry & continue ---
    @root.command("retry", context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--parent-run-dir", required=True)
    @click.option("--parent-run-id", required=True)
    @click.option("--run-dir", required=True)
    @click.option("--run-id", default=None)
    @click.option("--max-seconds", default=None)
    @click.option("--max-tokens", default=None)
    @click.option("--max-agent-assignments", default=None)
    @click.option("--max-rework-rounds", type=int, default=None)
    @click.option("--execution-max-attempts", type=int, default=None)
    @click.option("--budget-reason", default=None)
    @click.option("--dependency-cache", default=None, help=cli_i18n.translate("help.retry_dependency_cache", language))
    @_unlimited_budget_option(language)
    @click.pass_context
    def retry_cmd(ctx: click.Context, **kw: Any) -> None:
        out: dict[str, Any] = {
            "command": "retry",
            "parent_run_dir": kw["parent_run_dir"],
            "parent_run_id": kw["parent_run_id"],
            "run_dir": kw["run_dir"],
            "run_id": kw["run_id"],
            "budget_reason": kw["budget_reason"],
            "dependency_cache": kw["dependency_cache"],
        }
        for lim_key in ("max_seconds", "max_tokens", "max_agent_assignments"):
            if ctx.get_parameter_source(lim_key) == click.core.ParameterSource.COMMANDLINE:
                out[lim_key] = OPTIONAL_LIMIT.convert(kw[lim_key], None, ctx)
        for int_key in ("max_rework_rounds", "execution_max_attempts"):
            if ctx.get_parameter_source(int_key) == click.core.ParameterSource.COMMANDLINE:
                out[int_key] = kw[int_key]
        _record_ns(ctx, **out)

    continue_stage_choices = tuple(
        stage for stage in STAGE_IDS if stage not in {"supervisor", "target_partial_build"}
    )

    @root.command("continue", help=cli_i18n.translate("help.continue", language), context_settings=ctx_settings)
    @_lang_option(language)
    @click.option("--run-dir", required=True)
    @click.option("--run-id", required=True)
    @click.option("--next-run-id", default=None)
    @click.option("--operation-id", default=None, help="Reuse this ID when retrying the same control operation")
    @click.option("--reason", required=True)
    @click.option("--start-stage", type=click.Choice(continue_stage_choices), default=None, help=cli_i18n.translate("help.continue_start_stage", language))
    @click.option("--additional-seconds", default=None, help=cli_i18n.translate("help.continue_seconds", language))
    @click.option("--upgrade-workflow", is_flag=True, help=cli_i18n.translate("help.continue_upgrade", language))
    @click.option("--isolate-test-runtime", is_flag=True, help=cli_i18n.translate("help.continue_isolate_runtime", language))
    @click.option("--model-config", default=None, help=cli_i18n.translate("help.continue_model_config", language))
    @click.option("--additional-agent-assignments", type=int, default=0, help=cli_i18n.translate("help.continue_assignments", language))
    @click.option("--no-agent-assignment-limit", is_flag=True, help=cli_i18n.translate("help.continue_no_assignment_limit", language))
    @click.pass_context
    def continue_cmd(ctx: click.Context, **kw: Any) -> None:
        explicit_assign = ctx.get_parameter_source("additional_agent_assignments") == click.core.ParameterSource.COMMANDLINE
        _check_mutually_exclusive(
            language,
            ("--additional-agent-assignments", explicit_assign),
            ("--no-agent-assignment-limit", bool(kw["no_agent_assignment_limit"])),
        )
        add_sec = kw.pop("additional_seconds")
        _record_ns(ctx, command="continue", **kw)
        if ctx.get_parameter_source("additional_seconds") == click.core.ParameterSource.COMMANDLINE:
            _record_ns(ctx, additional_seconds=OPTIONAL_LIMIT.convert(add_sec, None, ctx))

    return root


class _ClickParserAdapter:
    """Thin adapter exposing ``parse_args(argv)`` over the Click command tree."""

    def __init__(self, language: str | None = None, manual_language: str | None = None) -> None:
        self.language = cli_i18n.resolve_language(language)
        self.manual_language = manual_language
        self.cli = _build_cli(self.language)

    def parse_args(self, argv: list[str] | tuple[str, ...] | None = None) -> SimpleNamespace:
        args_list = list(sys.argv[1:] if argv is None else argv)
        captured: dict[str, Any] = {}
        try:
            self.cli.main(args=args_list, prog_name="modport", standalone_mode=False, obj=captured)
        except click.exceptions.Exit as exc:
            if exc.exit_code == 0 and self.manual_language:
                cli_i18n.save_preference(self.manual_language)
            raise SystemExit(exc.exit_code) from None
        except click.ClickException as exc:
            if exc.ctx is not None:
                print(exc.ctx.get_usage(), file=sys.stderr)
            label = "错误：" if self.language == "zh-CN" else "error:"
            msg = cli_i18n.format_click_error(exc, self.language)
            prog = exc.ctx.command_path if exc.ctx is not None else "modport"
            print(f"{prog}: {label} {msg}", file=sys.stderr)
            raise SystemExit(exc.exit_code) from None
        if not captured:
            if self.manual_language:
                cli_i18n.save_preference(self.manual_language)
            raise SystemExit(0)
        return SimpleNamespace(**captured)


def parser(language: str | None = None, manual_language: str | None = None) -> _ClickParserAdapter:
    return _ClickParserAdapter(language=language, manual_language=manual_language)


def _request(args: Any) -> MigrationRequest:
    budget = Budget(
        max_seconds=args.max_seconds,
        max_agent_assignments=args.max_agent_assignments,
        max_rework_rounds=args.max_rework_rounds,
        execution_max_attempts=args.execution_max_attempts,
        max_tokens=getattr(args, "max_tokens", None),
    )
    if getattr(args, "unlimited_budget", False) or unlimited_budget_from_env():
        budget = apply_unlimited_budget(budget)
    return MigrationRequest(
        mod_id=args.mod_id,
        source_repository=args.source_repository,
        source_revision=args.source_revision,
        source_minecraft=args.source_minecraft,
        target_minecraft=args.target_minecraft,
        source_loader=args.source_loader,
        target_loader=args.target_loader,
        output_root=args.output_root,
        wiki_enabled=not args.no_wiki,
        wiki_revision=args.wiki_revision,
        test_world_reset=args.reset_test_world,
        dependency_cache=None if args.no_dependency_cache else str(Path(
            args.dependency_cache or (Path(args.output_root).absolute().parent / "dependency-cache")
        ).absolute()),
        **{
            field: getattr(args, field)
            for field in (
                "source_loader_version", "target_loader_version", "source_java", "target_java",
                "mdk_revision", "skill_store", "platform_skill_revision", "java_skill_revision",
                "max_parallel_coders", "admin_wait_seconds", "validation_scope", "requirements",
            )
        },
        budget=budget,
        workflow_mode=("artifact_verification" if getattr(args, "verify_artifact", False) else "migration"),
    )


def _task_summary(snapshot: Any) -> dict[str, Any]:
    """Report latest SDK execution and business outcomes without conflating them."""
    def mapping(value: Any) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}

    def text(value: Any, limit: int = 1000) -> str | None:
        return value[:limit] if isinstance(value, str) else None

    tasks = mapping(mapping(snapshot).get("tasks"))
    rows = []
    execution_counts: dict[str, int] = {}
    business_counts: dict[str, int] = {}
    for task_id, task in tasks.items():
        attempts = mapping(task).get("attempts") or []
        last = mapping(attempts[-1]) if isinstance(attempts, list) and attempts else {}
        payload = mapping(mapping(last.get("command")).get("payload"))
        value = mapping(mapping(last.get("result")).get("value"))
        execution_state = text(last.get("state")) or "unknown"
        business_status = text(value.get("status")) or "unknown"
        execution_counts[execution_state] = execution_counts.get(execution_state, 0) + 1
        business_counts[business_status] = business_counts.get(business_status, 0) + 1
        if len(rows) >= 100:
            continue
        outputs = mapping(value.get("outputs"))
        review_decision = mapping(outputs.get("decision"))
        decision_action = (
            text(mapping(review_decision.get("decision")).get("action"))
            if review_decision.get("kind") == "review"
            else None
        )
        rows.append({
            "task_id": text(task_id),
            "stage_id": text(payload.get("stage_id")) or text(value.get("stage_id")),
            "execution_state": execution_state,
            "business_status": business_status,
            "error_code": text(value.get("error_code")),
            "detail": text(value.get("detail")),
            "review_verdict": text(outputs.get("verdict")) or decision_action,
        })
    return {
        "tasks": rows,
        "omitted_tasks": max(0, len(tasks) - len(rows)),
        "execution_state_counts": execution_counts,
        "business_status_counts": business_counts,
    }


def main(argv: list[str] | None = None) -> int:
    from .git_installer import ensure_git_on_path
    from .opencode_provider import load_provider_env_file

    ensure_git_on_path()
    load_provider_env_file(override=False)
    command_line = list(sys.argv[1:] if argv is None else argv)
    manual_language = cli_i18n.language_from_arguments(command_line)
    language = cli_i18n.resolve_language(manual_language)
    args = parser(language, manual_language).parse_args(command_line)
    if manual_language:
        cli_i18n.save_preference(manual_language)
    if args.command in {"reopen", "continue"} and not args.operation_id:
        args.operation_id = uuid4().hex
        click.echo(f"--operation-id {args.operation_id}", err=True)
    operations = MigrationOperations()
    try:
        if args.command == "wiki":
            from .user_paths import data_root
            from .wiki_contributions import ContributionStore
            from .wiki_knowledge import (
                build_pack,
                export_run_findings,
                harvest_worker_inbox,
                import_pack,
                refresh_cache,
            )

            if args.wiki_command == "update":
                outcome = refresh_cache(revision=args.revision)
            elif args.wiki_command == "build-pack":
                outcome = build_pack(
                    args.library,
                    args.output,
                    revision=args.revision,
                    index_output=getattr(args, "index_output", None),
                    overview_output=getattr(args, "overview_output", None),
                    codemod_output=getattr(args, "codemod_output", None),
                    conflicts_output=getattr(args, "conflicts_output", None),
                    merge_submissions=bool(getattr(args, "merge_submissions", False)),
                )
            elif args.wiki_command == "import-pack":
                outcome = import_pack(args.file)
            elif args.wiki_command == "export":
                outcome = export_run_findings(Path(args.run_dir))
            elif args.wiki_command == "export-draft":
                outcome = ContributionStore(data_root()).export(args.id, args.output)
            elif args.wiki_command == "harvest-inbox":
                outcome = harvest_worker_inbox(
                    args.library,
                    worker_url=getattr(args, "worker_url", None),
                    token_env=getattr(args, "token_env", "MODPORT_WIKI_HARVEST_TOKEN"),
                    ack=bool(getattr(args, "ack", False)),
                )
            else:
                outcome = {"drafts": ContributionStore(data_root()).list_drafts()}
            print(json.dumps(outcome, ensure_ascii=False, indent=2))
            return 0
        if args.command == "models":
            if args.models_command == "set":
                path = Path(args.config or DEFAULT_MODEL_CONFIG_PATH).expanduser()
                config = load_model_config(path if path.is_file() else Path(__file__).parent / "rules" / "models.json")
                config = update_model_config(config, args.role, args.model, args.reasoning_effort)
                save_model_config(path, config)
            else:
                config = load_model_config(args.config)
            print(json.dumps(config, ensure_ascii=False, indent=2))
            return 0
        if args.command == "web":
            from .web import serve

            return serve(args.runs_root, args.host, args.port, args.password_file)
        if args.command == "dependency-cache":
            from .dependency_cache import fetch_artifact, publish_artifact, verify_store

            if args.cache_command == "verify":
                result = verify_store(Path(args.store))
            else:
                kwargs = {
                    "pom_url": args.pom_url,
                    "pom_sha256": args.pom_sha256,
                    "no_transitive_dependencies": args.no_transitive_dependencies,
                }
                if args.file:
                    result = publish_artifact(
                        Path(args.store), args.coordinate, Path(args.file), args.sha256, args.url,
                        pom_source=Path(args.pom_file) if args.pom_file else None, **kwargs,
                    )
                else:
                    if args.pom_file:
                        raise ValueError(cli_i18n.translate("error.pom_file_requires_file", language))
                    result = fetch_artifact(Path(args.store), args.coordinate, args.url, args.sha256, **kwargs)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "sdk-inspect":
            from .sdk_compat import inspect_runtime

            print(json.dumps(inspect_runtime(args.run_dir), ensure_ascii=False, indent=2))
            return 0
        if args.command == "watchdog-reevaluate":
            from .evidence import atomic_json

            parsed_inputs: dict[str, dict[str, Any]] = {}
            for key_name, fpath, label in (
                ("binding", args.binding_file, "watchdog binding file"),
                ("runtime_recovery", args.runtime_recovery_file, "runtime recovery file"),
            ):
                if fpath:
                    p_obj = Path(fpath)
                    if p_obj.is_symlink() or not p_obj.is_file():
                        raise ValueError(f"{label} must be an existing regular file")
                    with p_obj.open("rb") as stream:
                        raw_bytes = stream.read(64 * 1024 + 1)
                        if len(raw_bytes) > 64 * 1024:
                            raise ValueError(f"{label} exceeds 64 KiB")
                    try:
                        parsed_doc = json.loads(raw_bytes.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise ValueError(f"{label} must contain valid UTF-8 JSON") from exc
                    if not isinstance(parsed_doc, dict):
                        raise ValueError(f"{label} must decode to a JSON object")
                    parsed_inputs[key_name] = parsed_doc
            reopened = operations.reopen(
                args.run_dir,
                args.run_id,
                reason=args.reason,
                isolate_test_runtime=bool(args.isolate_test_runtime),
            )
            report = {
                "status": "reopened",
                "run_id": reopened.run_id,
                "incident_id": args.incident_id,
                "reason": args.reason,
                "isolate_test_runtime": bool(args.isolate_test_runtime),
                "evidence_refs": [{"path": path} for path in args.evidence_ref],
                **({k: v for k, v in parsed_inputs.items()}),
            }
            req_out = Path(args.run_dir).resolve() / "artifacts" / "watchdog" / "reevaluate-receipt.json"
            atomic_json(req_out, report)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        if args.command == "compile":
            print(json.dumps(compile_migration_workflow(_request(args)).to_dict(), ensure_ascii=False, indent=2))
            return 0
        if args.command == "handoff-create":
            from .artifact_handoff import prepare_handoff

            manifest = prepare_handoff(args.source_run_dir, args.output_dir, args.include, committed_head_only=args.committed_head_only)
            print(json.dumps(manifest, ensure_ascii=False, indent=2))
            return 0
        if args.command == "skill-generate":
            skill_budget = Budget(
                max_seconds=args.max_seconds,
                max_agent_assignments=args.max_agent_assignments,
                max_rework_rounds=0,
                execution_max_attempts=args.execution_max_attempts,
                max_tokens=getattr(args, "max_tokens", None),
            )
            if getattr(args, "unlimited_budget", False) or unlimited_budget_from_env():
                skill_budget = apply_unlimited_budget(skill_budget)
            request = MigrationRequest(
                mod_id=f"{args.kind}-skill",
                source_repository="skill://standalone",
                source_minecraft=args.source_minecraft or "0",
                target_minecraft=args.target_minecraft or "0",
                source_loader=args.source_loader,
                target_loader=args.target_loader,
                source_loader_version=args.source_loader_version,
                target_loader_version=args.target_loader_version,
                source_java=args.source_java,
                target_java=args.target_java,
                skill_store=args.skill_store,
                platform_skill_revision=args.platform_skill_revision,
                java_skill_revision=args.java_skill_revision,
                workflow_mode="skill_generation",
                skill_kind=args.kind,
                output_root=args.output_root,
                wiki_enabled=not args.no_wiki,
                wiki_revision=args.wiki_revision,
                budget=skill_budget,
            )
            if args.kind == "platform" and not (args.source_minecraft and args.target_minecraft):
                raise ValueError(cli_i18n.translate("error.platform_requires_versions", language))
            from .skill_runtime import resolve_skill_inputs

            resolve_skill_inputs(request.to_dict(), run_dir=Path(args.output_root).resolve())
            root = Path(args.output_root).resolve() / f"{args.kind}-skill-{uuid4().hex[:12]}"
            run = operations.run(request, run_dir=root)
        elif args.command == "run":
            if args.verify_artifact and not args.handoff:
                raise ValueError(cli_i18n.translate("error.verify_requires_handoff", language))
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            root = Path(args.output_root).resolve() / f"{args.mod_id}-{stamp}-{uuid4().hex[:8]}"
            model_options = {"model_policy": load_model_config(args.model_config)} if args.model_config else {}
            if args.handoff:
                run = operations.execute(operations.submit(_request(args), run_dir=root, artifact_handoff=args.handoff, **model_options))
            else:
                run = operations.run(_request(args), run_dir=root, **model_options)
        elif args.command == "retry":
            parent = operations.load_retry_parent(args.parent_run_dir, args.parent_run_id)
            from .retry_policy import BUDGET_FIELDS

            overrides = {name: getattr(args, name) for name in BUDGET_FIELDS if hasattr(args, name)}
            budget_reason = args.budget_reason
            if getattr(args, "unlimited_budget", False) or unlimited_budget_from_env():
                overrides.update({"max_seconds": None, "max_tokens": None, "max_agent_assignments": None})
                if not budget_reason:
                    budget_reason = "unlimited budget enabled"
            run = operations.retry(
                parent, run_dir=args.run_dir, run_id=args.run_id,
                budget_overrides=overrides, budget_reason=budget_reason, dependency_cache=args.dependency_cache,
            )
        elif args.command == "continue":
            from .continuation import continue_from_planner

            model_options = {"model_policy": load_model_config(args.model_config)} if args.model_config else {}
            run = operations.execute(continue_from_planner(
                operations, args.run_dir, args.run_id,
                next_run_id=args.next_run_id or args.run_id,
                reason=args.reason, operation_id=args.operation_id,
                **({"start_stage": args.start_stage} if args.start_stage else {}),
                **({"additional_seconds": args.additional_seconds} if hasattr(args, "additional_seconds") else {}),
                additional_agent_assignments=args.additional_agent_assignments,
                no_agent_assignment_limit=args.no_agent_assignment_limit,
                upgrade_workflow=args.upgrade_workflow,
                isolate_test_runtime=args.isolate_test_runtime,
                **model_options,
            ))
        elif args.command == "research-import":
            run = operations.execute(operations.import_research(args.run_dir, args.run_id, args.submission))
        elif args.command == "recover":
            run = operations.recover(
                args.run_dir, args.run_id,
                cancel_interrupted_research=args.cancel_interrupted_research,
                resume_native_goals=args.resume_native_goals,
            )
        elif args.command == "reopen":
            run = operations.reopen(
                args.run_dir, args.run_id, stage=args.stage, reason=args.reason, operation_id=args.operation_id,
                additional_seconds=args.additional_seconds, max_agent_assignments=args.max_agent_assignments,
            )
            run = operations.execute(run)
        elif args.command in {"resume", "drive"}:
            run = operations.resume(args.run_dir, args.run_id)
        elif args.command == "status":
            if args.detail:
                run = operations.status(args.run_dir, args.run_id, detail=True)
            elif args.task_id is not None:
                run = operations.status(args.run_dir, args.run_id, task_id=args.task_id)
            else:
                run = operations.status(args.run_dir, args.run_id)
        else:
            run = getattr(operations, args.command)(args.run_dir, args.run_id)

        try:
            import time

            from .lifecycle import _runner_health, driver_snapshot_from_observation, read_driver_observation_readonly
            from .platform_runtime import driver_namespace_match, process_alive

            now = time.time()
            obs = read_driver_observation_readonly(run.run_dir, run.run_id)
            driver_snapshot = driver_snapshot_from_observation(obs, now=now)
            namespace_match = driver_namespace_match(driver_snapshot)
            alive = bool(
                driver_snapshot
                and namespace_match is not False
                and (
                    (driver_snapshot.get("birth") == "lease-held" and driver_snapshot.get("status") == "running")
                    or process_alive(driver_snapshot.get("pid"), driver_snapshot.get("birth"))
                )
            )
            driver_health = _runner_health(
                driver_alive=alive, run_state=run.status, now=now, snapshot=driver_snapshot, namespace_match=namespace_match,
            )
            driver_health["snapshot"] = driver_snapshot
        except (OSError, ValueError, RuntimeError) as error:
            driver_health = {"status": "unknown", "detail": str(error)}

        if args.command == "status" and not args.detail:
            summary = run.snapshot.get("status_summary", {})
            app_state = run.snapshot.get("application_state") or {}
            overall = summary.get("overall_status", run.status)
            if run.status == "running" and driver_health["status"] in {"interrupted", "unresponsive"}:
                overall = "execution_interrupted"
            report = {
                "run_id": run.run_id,
                "run_dir": str(run.run_dir),
                "status": run.status,
                "overall_status": overall,
                "runner_health": driver_health,
                "acceptance_status": app_state.get("acceptance_status", "unverified"),
                "execution": {
                    "state": run.status,
                    "revision": summary.get("revision"),
                    "generation": summary.get("generation"),
                    "task_count": summary.get("task_count"),
                    "source": summary.get("source"),
                    "observed_at": summary.get("observed_at"),
                    "stale": summary.get("stale", True),
                },
                "availability": summary.get("availability"),
                "current_wait": summary.get("current_wait"),
                "last_code_change": summary.get("last_code_change"),
                "last_successful_authenticated_verification": summary.get("last_successful_authenticated_verification"),
                "active_tasks": summary.get("active_tasks", []),
                "requested_task": summary.get("requested_task"),
                "recovery": summary.get("recovery"),
            }
        else:
            report = {
                "run_id": run.run_id,
                "run_dir": str(run.run_dir),
                "status": run.status,
                "overall_status": (
                    "execution_interrupted"
                    if run.status == "running" and driver_health["status"] in {"interrupted", "unresponsive"}
                    else run.status
                ),
                "execution": {"state": run.status},
                "runner_health": driver_health,
                "acceptance_status": (run.snapshot.get("application_state") or {}).get("acceptance_status", "unverified"),
                "snapshot": run.snapshot,
                "task_summary": _task_summary(run.snapshot),
            }
        print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
        if args.command == "drive" and run.status != "succeeded":
            return 78
        return 0 if run.status == "succeeded" or args.command == "status" else (2 if run.status in {"running", "waiting"} else 1)
    except (ValueError, RuntimeError, OSError, KeyError) as error:
        prefix = cli_i18n.translate("error.prefix", language)
        print(f"{prefix}: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        prefix = cli_i18n.translate("error.prefix", language)
        message = cli_i18n.translate("error.keyboard_interrupt", language)
        print(f"{prefix}: {message}", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
