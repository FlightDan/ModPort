"""Thin read-only web dashboard adapter over `native_projection` and `lifecycle`."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
import time
from typing import Any

from .contracts import FORMAT_VERSION
from .desktop_state import _read_driver_health_summary, read_sdk_token_breakdown_by_role_readonly, read_sdk_token_budget_readonly
from .lifecycle import (
    _runner_health,
    driver_snapshot_from_observation,
    ensure_run_driver_active,
    inspect_rework_recommendation_readonly,
    read_driver_observation_readonly,
    submit_rework_or_unblock,
)
from .native_projection import read_run_snapshot_readonly
from .operations import header_matches_sdk_input
from .platform_files import file_os as _fos
from .platform_runtime import driver_namespace_match, process_alive
from .sdk_compat import (
    COMPATIBLE_RUN_SDK_VERSIONS,
    SDK_VERSION,
    inspect_storage,
    open_sdk_state_readonly,
    sdk_release,
    sdk_state_db_path,
)
from .telemetry import NO_FINAL_AGENT_MESSAGE
from .workflow import REVIEW_STAGES, stage_routes

_MAX_SNAPSHOT_BYTES = 512 * 1024 * 1024
_MAX_DISCOVERY_DIRECTORIES = 4000
_MAX_DISCOVERED_RUNS = 200
_MAX_STATUS_HEADER_BYTES = 256 * 1024
_MAX_WEB_SAMPLES = 8

_DISPLAY_REVIEW_STAGES = frozenset(REVIEW_STAGES) | {
    "behavior_review",
    "test_review",
    "target_fixture_review",
    "gap_review",
    "contract_review",
}
_ACTIVE = {"running", "leased", "queued", "pending_dispatch", "recovery_required"}
_TERMINAL = {"succeeded", "failed", "cancelled"}
_GENERIC_RESULTS = {
    "暂无结果",
    "completed",
    "agent completed",
    "agent assignment completed",
    "coding agent completed",
    "fixture result",
    NO_FINAL_AGENT_MESSAGE,
}

_LABELS: dict[str, str] = {
    "skill_resolve": "解析现有迁移规则",
    "build_prepare": "准备目标构建",
    "env_prepare": "构建环境适配",
    "codemod": "机械迁移",
    "early_compile": "早期目标编译",
    "source": "获取源码",
    "background": "背景资料",
    "preparation": "准备迁移",
    "project_init": "初始化项目",
    "environment": "准备环境",
    "environment_repair": "环境诊断与修复",
    "baseline_build": "基线构建",
    "skill_lookup": "查找迁移知识",
    "skill_publish": "发布迁移知识",
    "mod_scan": "扫描模组",
    "mod_analysis": "分析模组",
    "contract_draft": "起草行为契约",
    "contract_verify": "验证行为契约",
    "contract_review": "审查行为契约",
    "contract_freeze": "冻结行为契约",
    "migration_inventory": "迁移清单",
    "migration_plan": "迁移方案",
    "migration_tasks": "拆分迁移任务",
    "parallel_review": "并行方案审查",
    "implementation": "执行迁移",
    "development_integrate": "集成开发结果",
    "target_build": "目标构建",
    "code_review": "代码审查",
    "test_design": "设计测试",
    "test_review": "测试审查",
    "test_execute": "执行测试",
    "acceptance_preflight": "验收预检",
    "acceptance_build": "验收构建",
    "client_smoke": "客户端冒烟测试",
    "gap_review": "缺口审查",
    "delivery": "交付",
    "platform_diff": "平台差异研究",
    "java_diff": "Java 差异研究",
    "platform_skill_review": "平台知识审查",
    "java_skill_review": "Java 知识审查",
    "gap_research": "补充研究",
    "coder": "编码任务",
    "goal_prepare": "准备编码目标",
    "development_prepare": "开发准备",
    "development_prepare_integrate": "集成开发准备",
    "gap_plan": "缺口研究计划",
    "gap_plan_review": "缺口计划审查",
    "research_review": "研究结果审查",
    "admin_review": "管理员审查",
    "knowledge_publish": "发布知识",
    "supervisor": "监督检查",
    "research_cleanup": "整理源码与材料索引",
    "behavior_extract": "提取源模组行为",
    "behavior_review": "审查行为需求",
    "behavior_freeze": "冻结行为契约",
    "code_cleanup": "代码清理与规范化",
    "target_fixture_smoke": "目标测试夹具冒烟",
    "target_fixture_review": "审查目标测试夹具",
    "target_contract_freeze": "冻结目标测试契约",
    "test_prepare": "准备独立测试底座",
    "test_prepare_check": "校验独立测试底座",
    "independent_fixture_smoke": "独立测试夹具冒烟",
    "test_assemble": "组装独立测试候选",
    "final_cleanup": "交付前最终清理",
    "artifact_test_design": "设计产物验证测试",
    "artifact_test_execute": "执行产物验证测试",
    "artifact_test_report": "生成产物验证报告",
    "target_partial_build": "局部目标编译诊断",
    "codemod_prepare": "规则迁移与构建预备",
    "compile_inventory": "预编译与迁移清单",
    "architect": "架构适配与拆包规划",
    "plan_lock": "冻结拆包拓扑",
    "target_integrate_build": "集成与目标构建",
    "target_verify": "目标预检与运行探针",
    "skill_diff": "提取版本差异规则",
    "skill_review": "迁移规则审查",
    "probe_prepare_pipeline": "探针并行准备流水线",
    "probe_prepare": "探针预检与缓存查找",
    "probe_adapter": "探针版本适配编写",
    "probe_validate": "探针编译与反例验证",
    "probe_lock": "锁定只读探针",
}
for _scope, _name in (("contract", "契约"), ("target", "目标")):
    for _suffix, _action in (("diagnose", "诊断"), ("repair_plan", "修复计划"), ("repair_tasks", "修复任务"), ("repair_review", "修复审查")):
        _LABELS[f"{_scope}_{_suffix}"] = f"{_name}{_action}"

_GROUPS = (
    ("prepare", "源码与环境准备", ("source", "environment", "environment_repair", "probe_prepare_pipeline", "probe_prepare", "probe_adapter", "probe_validate", "probe_lock", "codemod_prepare", "skill_lookup", "skill_diff", "skill_review", "skill_publish", "skill_resolve", "mod_scan", "codemod", "background", "preparation", "project_init", "build_prepare", "early_compile", "baseline_build", "test_prepare", "test_prepare_check")),
    ("analysis", "源码梳理与行为契约", ("research_cleanup", "behavior_extract", "behavior_review", "behavior_freeze", "mod_analysis", "contract_draft", "contract_verify", "contract_review", "contract_freeze")),
    ("planning", "架构适配与迁移规划", ("architect", "compile_inventory", "plan_lock", "migration_inventory", "migration_plan", "migration_tasks", "parallel_review")),
    ("implementation", "编码迁移与集成构建", ("coder", "target_integrate_build", "implementation", "goal_prepare", "development_integrate", "code_cleanup")),
    ("validation", "目标探针与独立审查", ("target_verify", "code_review", "artifact_test_report", "target_fixture_smoke", "target_fixture_review", "target_contract_freeze", "target_build", "test_design", "independent_fixture_smoke", "test_review", "test_assemble", "test_execute", "acceptance_preflight", "acceptance_build", "client_smoke", "gap_review", "final_cleanup", "artifact_test_design", "artifact_test_execute")),
    ("delivery", "交付", ("delivery",)),
    ("support", "监督、返工与支持", ()),
)
_PROGRESS = {
    "running": "正在执行",
    "leased": "执行器已领取任务",
    "queued": "已排队等待执行",
    "pending_dispatch": "等待调度",
    "planned": "等待依赖完成",
    "succeeded": "执行完成",
    "failed": "执行失败",
    "blocked": "业务步骤受阻",
    "cancelled": "已取消",
    "recovery_required": "需要恢复处理",
    "timed_out": "执行超时",
    "dead": "执行已终止",
}
_PURPOSES: dict[str, str] = {
    "skill_resolve": "按锁定版本解析现有规则，缺口如实传递，不自动重研究。",
    "build_prepare": "补齐可认证的缺失构建文件；定制配置保留并生成合并草案。",
    "codemod": "应用已核实的精确映射，保留补丁、未适用项与候选身份。",
    "early_compile": "在主规划前收集目标编译诊断，不以编译结果代替行为验收。",
    "source": "获取指定版本源码并记录提交身份。",
    "environment": "准备锁定的 Java、构建工具与加载器环境。",
    "environment_repair": "根据构建异常选择修复操作，重新验证工具链与 MDK。",
    "mod_scan": "扫描模组使用的 API、资源与配置。",
    "mod_analysis": "分析受版本差异影响的代码与行为。",
    "migration_inventory": "列出需迁移的模块、接口与资源。",
    "migration_plan": "制定迁移顺序和验证方案。",
    "migration_tasks": "将迁移方案拆成有明确依赖和验收要求的任务。",
    "parallel_review": "审查任务能否安全并行执行。",
    "implementation": "按审定的任务与契约实施迁移。",
    "coder": "完成分配的编码任务并记录自检与回归验证结果。",
    "development_integrate": "集成各开发任务的修改并检查兼容性。",
    "target_build": "构建迁移 JAR 并执行静态清单对齐硬门禁（注册项、数据包与资产路径、neoforge.mods.toml）。",
    "code_review": "独立审查代码改动，确认实现未被占位或省略。",
    "acceptance_preflight": "检查无 Forge 残留、锁定工具链与静态清单对齐通过状态。",
    "acceptance_build": "运行通用无头 NeoForge 服务端探针并核对实时注册表、方块/实体置入与存档。",
    "client_smoke": "在 Xvfb 虚拟显示中运行通用 NeoForge 客户端探针至主界面并核对物品与创造模式标签页。",
    "gap_review": "审查未解决缺口是否影响交付。",
    "delivery": "校验所有确定性硬门禁通过并整理 JAR、硬门禁报告与待验证清单。",
    "codemod_prepare": "在单工作区内完成规则解析、源码扫描、机械迁移与初始构建脚手架准备。",
    "architect": "在同一连续会话内完成构建环境适配与有界深度的拆包拓扑规划。",
    "compile_inventory": "基于适配后的构建环境运行预编译并生成带文件归因的迁移清单。",
    "probe_prepare_pipeline": "与主线并行地按目标版本准备、验证并锁定只读运行时探针。",
    "probe_prepare": "检查探针缓存；26.x 目标先编译验证宿主模板，其他版本交由探针适配代理编写。",
    "probe_adapter": "在隔离空工作区内按固定宿主契约编写或适配目标版本探针源码。",
    "probe_validate": "在空 MDK 项目中编译并运行基线与宿主反例模组以校验探针未削弱检查。",
    "probe_lock": "将通过宿主验证的探针锁定到只读目录供目标验证使用。",
    "plan_lock": "确定性校验拆包拓扑深度与全覆盖性，并一次性切分所有单元目标。",
    "target_integrate_build": "合并开发单元改动、执行目标打包构建与静态清单对齐门禁。",
    "target_verify": "一次物化目标 JAR，执行静态预检以及服务端与客户端真实启动探针。",
    "skill_diff": "提取源/目标版本之间的平台或 Java 迁移规则包。",
    "skill_review": "独立审查生成的迁移规则包准确性、证据与正则安全性。",
}


def _safe(value: Any, limit: int = 800) -> str:
    """Only scalar, bounded text leaves the provider; redact common credentials."""
    if not isinstance(value, (str, int, float, bool)):
        return ""
    text = str(value)[: limit * 2]
    text = re.sub(r"(?is)-----BEGIN [^-]*PRIVATE KEY-----.*", "[已隐藏密钥]", text)
    text = re.sub(r"(?i)(https?://)[^\s/@]+:[^\s/@]+@", r"\1[已隐藏]@", text)
    text = re.sub(r"(?i)\b(Bearer\s+)\S+", r"\1[已隐藏]", text)
    text = re.sub(r"(?i)((?:password|passwd|token|api[_-]?key|secret|authorization)\s*[\"']?\s*[:=]\s*[\"']?)[^\s,;\"']+", r"\1[已隐藏]", text)
    text = re.sub(r"\b(?:sk-[A-Za-z0-9_-]{12,}|cpa-local-[A-Za-z0-9_-]{12,}|oc_sk_[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,})\b", "[已隐藏]", text)
    return text[:limit] + ("…" if len(text) > limit else "")


class ProgressReadError(ValueError):
    """A bounded, public diagnostic; underlying exceptions stay server-side."""


def _oid(value: Any) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()


def _review_verdict(outputs: Any) -> tuple[str | None, str | None]:
    if not isinstance(outputs, dict):
        return None, None
    verdict = outputs.get("verdict")
    if isinstance(verdict, str) and verdict.strip():
        return verdict.strip(), None
    if outputs.get("fixture_review_status") == "failed":
        return "failed", (outputs.get("fixture_review_error") or outputs.get("fixture_review_detail"))
    for key in ("decision", "agent_decision"):
        raw = outputs.get(key)
        if not isinstance(raw, dict):
            continue
        inner = raw.get("decision") if isinstance(raw.get("decision"), dict) else raw
        action = inner.get("action")
        if isinstance(action, str) and action.strip():
            reason = inner.get("reason")
            return action.strip(), reason if isinstance(reason, str) else None
    if outputs.get("fixture_smoke_reviewed") is True and outputs.get("fixture_review_status") == "completed":
        return "ok", None
    return None, None


def _format_deterministic_scan_brief(outputs: Any) -> list[str]:
    if not isinstance(outputs, dict):
        return []
    lines: list[str] = []
    if "source_scan_complete" in outputs or "scan_complete" in outputs:
        sc = outputs["source_scan_complete"] if "source_scan_complete" in outputs else outputs["scan_complete"]
        f_cnt = outputs.get("finding_count", outputs.get("scan_finding_count"))
        missing_k = outputs.get("missing_skill_kinds")
        if sc is False:
            if isinstance(missing_k, list) and missing_k:
                joined = ", ".join(_safe(x, 32) for x in missing_k if _safe(x, 32))
                lines.append(f"规则扫描：未完整覆盖（缺少版本对规则：{joined}）")
            else:
                lines.append("规则扫描：未完整覆盖")
        elif sc is True and isinstance(f_cnt, int):
            lines.append(f"规则扫描：已完成（候选改动 {f_cnt} 处）")
    if "mixin_checked_count" in outputs or "mixin_mismatch_count" in outputs:
        mc_ok = outputs.get("mixin_check_complete", True)
        mc_checked = int(outputs.get("mixin_checked_count") or 0)
        mc_mm = int(outputs.get("mixin_mismatch_count") or 0)
        if mc_ok is False:
            if mc_mm:
                lines.append(f"@Mixin 目标核对：未完成（目标 JAR 未就绪，检测到 {mc_checked} 个 Mixin，已检出 {mc_mm} 处问题）")
            else:
                lines.append(f"@Mixin 目标核对：未完成（目标 JAR 未就绪，共 {mc_checked} 个 Mixin）")
        elif mc_checked > 0 or mc_mm > 0:
            lines.append(f"@Mixin 目标核对：已核对 {mc_checked} 个，发现 {mc_mm} 处目标/签名不匹配")
    return lines


def _format_unblock_action(raw: Mapping[str, Any]) -> dict[str, Any]:
    def _target_label(role: str, display: str) -> str:
        role_label = _LABELS.get(role, _safe(role, 64))
        return f"{role_label} · {display}" if display and display != role else role_label

    targets = []
    label_by_display: dict[str, str] = {}
    for item in raw.get("available_targets") or ():
        if not isinstance(item, Mapping):
            continue
        role = _safe(item.get("role"), 64)
        display = _safe(item.get("display"), 120)
        label = _target_label(role, display)
        if display:
            label_by_display[display] = label
        targets.append({
            "ticket_id": _safe(item.get("ticket_id"), 256),
            "role": role,
            "instance_key": _safe(item.get("instance_key"), 120) or None,
            "display": display,
            "label": label,
            "reworkable": bool(item.get("reworkable")),
            "state": _safe(item.get("state"), 32) or "unknown",
        })
    rec_displays = [_safe(d, 120) for d in (raw.get("recommended_displays") or ()) if _safe(d, 120)]
    rec_labels = []
    for disp in rec_displays:
        if disp in label_by_display:
            rec_labels.append(label_by_display[disp])
        else:
            role_part = disp.split("[", 1)[0]
            rec_labels.append(_target_label(role_part, disp))
    return {
        "can_unblock": bool(raw.get("can_unblock")),
        "can_extend_budget": bool(raw.get("can_extend_budget")),
        "time_exhausted": bool(raw.get("time_exhausted")),
        "token_exhausted": bool(raw.get("token_exhausted")),
        "block_kind": _safe(raw.get("block_kind"), 48) or "unknown",
        "block_reason": _safe(raw.get("block_reason"), 300) or None,
        "disabled_reason": _safe(raw.get("disabled_reason"), 64) or None,
        "recommended_targets": [_safe(t, 256) for t in (raw.get("recommended_targets") or ()) if _safe(t, 256)],
        "recommended_displays": rec_displays,
        "recommended_labels": rec_labels,
        "recommended_instructions": _safe(raw.get("recommended_instructions"), 1200) or None,
        "available_targets": targets,
    }


def _step(stage: str, task: dict[str, Any] | None = None) -> dict[str, Any]:
    attempts = (task or {}).get("attempts", [])
    last = attempts[-1] if attempts else {}
    payload = last.get("command", {}).get("payload", {})
    result = (last.get("result") or {}).get("value") or {}
    if not isinstance(result, dict):
        result = {}
    outputs = result.get("outputs") if isinstance(result.get("outputs"), dict) else {}
    verdict, reason = _review_verdict(outputs) if stage in _DISPLAY_REVIEW_STAGES else (None, None)
    state = last.get("state", "pending")
    if state == "succeeded" and result.get("status") in {"failed", "blocked"}:
        state = result["status"]
    if state == "succeeded" and stage in _DISPLAY_REVIEW_STAGES and verdict not in {"approved", "ok"}:
        state = "failed"
    name = _LABELS.get(stage, _safe(stage, 100))
    task_id = (task or {}).get("task_id", stage)
    if task_id != stage:
        name += " · " + _safe(task_id, 100)
    rows = []
    for index, attempt in enumerate(attempts, 1):
        val = (attempt.get("result") or {}).get("value") or {}
        if not isinstance(val, dict):
            val = {}
        kernel = attempt.get("kernel_snapshot") or {}
        att_outputs = val.get("outputs") if isinstance(val.get("outputs"), dict) else {}
        att_verdict, att_reason = _review_verdict(att_outputs) if stage in _DISPLAY_REVIEW_STAGES else (None, None)
        b_state = val.get("status")
        if b_state == "completed" and stage in _DISPLAY_REVIEW_STAGES and att_verdict not in {"approved", "ok"}:
            b_state = "failed"
        att_detail = _safe(val.get("detail"))
        if (not att_detail or att_detail in _GENERIC_RESULTS) and att_reason:
            att_detail = _safe(att_reason)
        if not att_detail or att_detail in _GENERIC_RESULTS:
            att_scan_lines = _format_deterministic_scan_brief(att_outputs)
            if att_scan_lines:
                att_detail = "；".join(att_scan_lines)
        rows.append({
            "label": "业务执行 %d%s" % (index, "（返工）" if index > 1 else ""),
            "state": b_state if b_state in {"failed", "blocked"} else attempt.get("state", "pending"),
            "detail": att_detail or "暂无结果",
            "execution_attempt": kernel.get("attempt", 0),
            "execution_retries": max(0, int(kernel.get("attempt", 0)) - 1),
        })
    execution_error = (last.get("result") or {}).get("error") or {}
    detail_text = _safe(result.get("detail"))
    if (not detail_text or detail_text in _GENERIC_RESULTS) and reason:
        detail_text = _safe(reason)
    brief = [detail_text or _safe(execution_error.get("message"))]
    brief.extend(_format_deterministic_scan_brief(outputs))
    if isinstance(outputs, dict):
        shown_verdict = outputs.get("verdict") if outputs.get("verdict") is not None else verdict
        if shown_verdict is not None:
            brief.append("审查结论：" + _safe(shown_verdict, 300))
        for key, title in (("parallel_decision", "执行方式"), ("summary", "摘要"), ("source_commit", "源码提交")):
            if outputs.get(key) is not None:
                brief.append(title + "：" + _safe(outputs[key], 300))
    inputs = ["前置步骤：" + "、".join(_LABELS.get(x, _safe(x, 100)) for x in task.get("dependencies", [])[:20])] if task and task.get("dependencies") else []
    request = payload.get("payload", {}).get("request", {}) if isinstance(payload, dict) else {}
    for key, title in (("source_minecraft", "源版本"), ("target_minecraft", "目标版本")):
        if request.get(key):
            inputs.append(title + "：" + _safe(request[key], 100))
    dependencies = [_oid(dep) for dep in task.get("dependencies", [])] if task is not None else []
    return {
        "id": _oid(task_id),
        "task_id": _safe(task_id, 120),
        "stage_id": _safe(stage, 80),
        "label": name,
        "state": state,
        "scheduled": task is not None,
        "dependencies": dependencies,
        "purpose": _PURPOSES.get(stage, "根据已有证据处理当前研究或修复任务，并产出供独立审查的结果。"),
        "inputs": inputs,
        "progress": (_PROGRESS.get(state, "状态：" + _safe(state, 50)) + f"（SDK 最近记录；业务执行 {len(attempts)} 次）") if attempts else "尚未调度",
        "result": "\n".join(x for x in brief if x) or "暂无结果",
        "error": _safe(result.get("error_code") or execution_error.get("code")) or None,
        "attempts": rows,
    }


class ProgressStore:
    """Bounded read-only dashboard store directly backed by `state.sqlite3`."""

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self._lock = threading.RLock()
        self._cache: dict[str, tuple[float, Any, dict[str, Any]]] = {}
        self._summary_refs: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self._evidence_cache: dict[str, tuple[float, str, dict[str, Any]]] = {}
        self._live_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._sdk_checked = False

    def _contained(self, path: Path) -> Path:
        path = Path(path)
        relative = path.relative_to(self.root)
        cursor = self.root
        for part in relative.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise ProgressReadError("运行路径包含符号链接")
        if not path.resolve().is_relative_to(self.root):
            raise ProgressReadError("运行路径超出根目录")
        return path

    def _discover(self) -> dict[str, Path]:
        found: dict[str, Path] = {}
        if not self.root.is_dir():
            return found
        visited = 0
        for current, dirs, files in os.walk(self.root, followlinks=False):
            visited += 1
            if visited > _MAX_DISCOVERY_DIRECTORIES:
                break
            dirs[:] = sorted(
                d for d in dirs
                if not d.startswith(".")
                and d not in {"node_modules", "__pycache__", "build", "dist", "deployments"}
                and not Path(current, d).is_symlink()
            )
            if len(Path(current).relative_to(self.root).parts) >= 4:
                dirs[:] = []
            if "run.json" in files or "control.sqlite3" in files:
                path = self._contained(Path(current))
                found[_oid(path.relative_to(self.root))] = path
                dirs[:] = []
                if len(found) >= _MAX_DISCOVERED_RUNS:
                    break
        return found

    def _fingerprint(self, path: Path) -> tuple[Any, ...]:
        records: list[Any] = []
        for name in ("run.json", ".modport/sdk/state.sqlite3", ".modport/sdk/state.sqlite3-wal", ".modport/sdk/state.sqlite3-shm", ".modport/sdk/state.sqlite3-journal"):
            file = self._contained(path / name)
            try:
                st = file.stat()
                if name.endswith("-wal") and st.st_size == 0:
                    records.append((name, None))
                elif not name.endswith("-shm"):
                    records.append((name, st.st_ino, st.st_size, st.st_mtime_ns))
            except FileNotFoundError:
                if not name.endswith("-shm"):
                    records.append((name, None))
        return tuple(records)

    def _database_footprint(self, path: Path) -> int:
        total = 0
        for name in (".modport/sdk/state.sqlite3", ".modport/sdk/state.sqlite3-wal", ".modport/sdk/state.sqlite3-journal"):
            file = self._contained(path / name)
            try:
                total += file.stat().st_size
            except FileNotFoundError:
                continue
        return total

    def _read_header(self, path: Path, *, max_bytes: int = 4 * 1024 * 1024) -> dict[str, Any]:
        if (path / "control.sqlite3").exists():
            raise ProgressReadError("旧版运行记录：当前进度页不支持读取其步骤和状态")
        marker = self._contained(path / "run.json")
        if marker.stat().st_size > max_bytes:
            raise ProgressReadError("运行头文件过大")
        header = json.loads(marker.read_text(encoding="utf-8"))
        if (path / "control.sqlite3").exists() or header.get("format_version") != FORMAT_VERSION:
            raise ProgressReadError("不支持旧版运行格式")
        if header.get("sdk_identity", {}).get("source_version") not in COMPATIBLE_RUN_SDK_VERSIONS:
            raise ProgressReadError(f"运行未声明受支持的 SDK {SDK_VERSION} 身份")
        if header.get("run_dir") != str(path):
            raise ProgressReadError("运行目录与冻结输入不一致")
        return header

    @staticmethod
    def _finite_number(value: Any) -> float | None:
        return float(value) if not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value)) else None

    @staticmethod
    def _metric(value: Any) -> Any:
        if isinstance(value, bool):
            return value
        if type(value) is int:
            return value if -(2**63) <= value <= 2**63 - 1 else None
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        return None

    @staticmethod
    def _read_raw_bounded_json(path: Path, *, max_bytes: int = 65536) -> dict[str, Any] | None:
        try:
            if not path.is_file() or path.is_symlink():
                return None
            fd = _fos.open(path, _fos.O_RDONLY | _fos.O_NONBLOCK | _fos.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return None
                raw = stream.read(max_bytes + 1)
            if len(raw) > max_bytes:
                return None
            doc = json.loads(raw.decode("utf-8"))
            return doc if isinstance(doc, dict) else None
        except Exception:
            return None

    @classmethod
    def _read_raw_watchdog_control(cls, path: Path) -> dict[str, Any] | None:
        return cls._read_raw_bounded_json(Path(path) / "desktop-watchdog-control.json")

    def _read_watchdog_health(self, path: Path) -> dict[str, Any] | None:
        ctrl = self._read_raw_watchdog_control(path)
        wd = self._read_raw_bounded_json(Path(path) / "desktop-watchdog-state.json")
        if ctrl is None and wd is None:
            return None
        suppressed = bool(ctrl and ctrl.get("suppressed") is True)
        return {
            "state": "stopped" if suppressed else (_safe((wd or {}).get("state"), 32) or "unknown"),
            "mode": "standby",
            "reason": _safe((wd or {}).get("reason"), 120) or None,
            "suppressed": suppressed,
            "suppress_reason": _safe((ctrl or {}).get("reason"), 120) if suppressed else None,
            "observed_at": self._finite_number((wd or {}).get("at") or (ctrl or {}).get("at")),
        }

    def _project_evidence_from_snapshot(self, path: Path, header: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        tasks = snapshot.get("tasks") or {}
        waits = snapshot.get("waits") or {}

        def _latest_match(stage_names: set[str]) -> dict[str, Any]:
            best_ts = -1.0
            best_stage = None
            for task in tasks.values():
                for att in task.get("attempts") or ():
                    if att.get("state") != "succeeded":
                        continue
                    val = (att.get("result") or {}).get("value") or {}
                    if not isinstance(val, dict) or val.get("status", "completed") != "completed":
                        continue
                    stage = (att.get("command") or {}).get("payload", {}).get("stage_id") or val.get("stage_id")
                    if stage in stage_names:
                        ts = self._finite_number((att.get("kernel_snapshot") or {}).get("updated_at")) or now
                        if ts >= best_ts:
                            best_ts = ts
                            best_stage = stage
            if best_stage is None:
                return {"status": "none", "selection_complete": True, "stale": False, "source": "dispatcher-sdk snapshot", "observed_at": now}
            return {
                "status": "observed",
                "selection_complete": True,
                "stale": False,
                "source": f"dispatcher-sdk ({_LABELS.get(best_stage, _safe(best_stage, 40))})",
                "observed_at": best_ts,
            }

        open_waits = [w for w in waits.values() if isinstance(w, dict) and w.get("state") == "open"]
        ctrl = self._read_raw_watchdog_control(path)
        obs = read_driver_observation_readonly(path, header.get("run_id"))
        hist = obs.get("driver_history") if isinstance(obs.get("driver_history"), dict) else {}
        is_stopped_or_terminal = (
            snapshot.get("state") in _TERMINAL
            or bool(ctrl and ctrl.get("suppressed"))
            or (not obs.get("lease_held") and bool(hist.get("released_at")))
        )
        wait_ts = (
            self._finite_number(hist.get("released_at"))
            or self._finite_number((ctrl or {}).get("at"))
            or self._finite_number(header.get("started_at"))
            or now
        ) if is_stopped_or_terminal else now
        wait_status = "historical_open" if (open_waits and is_stopped_or_terminal) else ("open" if open_waits else "none")
        samples = [
            {
                "reason": _safe((w.get("payload") or {}).get("reason") or w.get("kind") or "等待中", 200),
                "stage": _safe((w.get("payload") or {}).get("scope_key") or "", 80),
                "source": "dispatcher-sdk waits",
                "observed_at": wait_ts,
                "stale": bool(is_stopped_or_terminal),
            }
            for w in open_waits[:_MAX_WEB_SAMPLES]
        ]
        return {
            "run_id": _safe(header["run_id"], 150),
            "source": "dispatcher-sdk snapshot",
            "revision": self._metric(snapshot.get("revision")),
            "observed_at": now,
            "stale": False,
            "last_code_change": _latest_match({"codemod_prepare", "architect", "coder", "target_integrate_build", "codemod", "development_integrate", "code_cleanup"}),
            "last_successful_authenticated_verification": _latest_match({
                "compile_inventory", "target_integrate_build", "target_verify",
                "early_compile", "target_build", "acceptance_build", "client_smoke", "artifact_test_execute",
            }),
            "current_wait": {
                "status": wait_status,
                "source": "dispatcher-sdk waits",
                "observed_at": wait_ts,
                "samples": samples,
                "detail": samples[0]["reason"] if samples else None,
            },
        }

    def _read(self, identifier: str, path: Path) -> dict[str, Any]:
        header = self._read_header(path)
        if not self._sdk_checked:
            sdk_release()
            self._sdk_checked = True
        if self._database_footprint(path) > _MAX_SNAPSHOT_BYTES:
            raise ProgressReadError("运行数据库超过单次快照资源限制")
        report = inspect_storage(path)
        if not report["compatible"]:
            raise ProgressReadError("运行数据库格式不兼容或已损坏")
        snapshot = read_run_snapshot_readonly(path, header["run_id"])
        if not header_matches_sdk_input(snapshot.get("input"), header, generation=int(snapshot.get("generation", 0) or 0)):
            raise ProgressReadError("运行头文件与数据库不一致，状态同步中")

        evidence = self._project_evidence_from_snapshot(path, header, snapshot)
        request = header.get("request", {})
        tasks = deepcopy(snapshot.get("tasks", {}))
        app = snapshot.get("application_state") or {}
        effective = app.get("effective", {})
        inherited: set[str] = set()
        for alias, outcome in effective.items():
            if not isinstance(outcome, dict):
                continue
            tid = outcome.get("task_id") or alias
            if tid not in tasks:
                stage = outcome.get("stage_id") or alias
                tasks[tid] = {
                    "task_id": tid,
                    "dependencies": [],
                    "attempts": [{"state": "succeeded", "command": {"execution_id": outcome.get("command_id"), "payload": {"stage_id": stage}}, "result": {"value": outcome}}],
                }
                inherited.add(tid)

        summary_refs: dict[str, list[dict[str, Any]]] = {}
        for task in tasks.values():
            attempts = task.get("attempts", [])
            val = ((attempts[-1].get("result") or {}).get("value") or {}) if attempts else {}
            outputs = val.get("outputs", {}) if isinstance(val, dict) else {}
            refs = outputs.get("artifact_refs", {}) if isinstance(outputs, dict) else {}
            candidates = [
                ref for alias, ref in refs.items()
                if (alias.startswith(("planning_summary:", "stage_output:")) or alias.endswith(":last_message")) and isinstance(ref, dict)
            ]
            if isinstance(outputs.get("last_message"), str):
                msg_path = outputs["last_message"]
                auth = next((ref for ref in refs.values() if isinstance(ref, dict) and ref.get("path") == msg_path), None)
                if not any(ref.get("path") == msg_path for ref in candidates):
                    candidates.append(auth or {"path": msg_path})
            summary_refs[_oid(task["task_id"])] = candidates[:4]

        grouped: dict[str, list[dict[str, Any]]] = {key: [] for key, _, _ in _GROUPS}
        stages: dict[str, list[dict[str, Any]]] = {}
        for task in tasks.values():
            attempts = task.get("attempts", [])
            stage = attempts[-1].get("command", {}).get("payload", {}).get("stage_id") if attempts else None
            stage = stage or task["task_id"].split(".")[0]
            stages.setdefault(stage, []).append(task)
        effective_commands = (
            {outcome.get("command_id") for outcome in effective.values() if isinstance(outcome, dict)}
            | {val for val in (app.get("effective_tasks") or {}).values() if isinstance(val, str)}
        )
        processed = set(app.get("processed", []))

        def _gen(t: dict[str, Any]) -> int:
            m = re.search(r"\.g(\d+)(?:\.|$)", t["task_id"])
            return int(m[1]) if m else 0

        latest_generations = {st_name: max(_gen(t) for t in members) for st_name, members in stages.items()}

        def _project(stage: str, task: dict[str, Any] | None) -> dict[str, Any]:
            step = _step(stage, task)
            step["inherited"] = bool(task and task["task_id"] in inherited)
            if task and task["task_id"] in inherited:
                step["progress"] = "继承已有的工作流有效结果。"
                step["attempts"][0]["label"] = "继承的业务结果"
            elif task and task.get("attempts"):
                cmd_id = task["attempts"][-1].get("command", {}).get("execution_id")
                if step["state"] in {"succeeded", "failed", "cancelled", "blocked"} and _gen(task) < latest_generations.get(stage, 0):
                    step["state"] = "superseded"
                    step["progress"] = "已被后续执行替代；此处保留历史结果。"
                elif step["state"] == "succeeded" and cmd_id in processed and cmd_id not in effective_commands:
                    step["state"] = "pending"
                    step["progress"] = "历史结果已失效，等待返工；历史执行记录保留在下方。"
                    step["result"] = "暂无本轮有效结果"
            return step

        current_main = set(stage_routes(header)[0])
        for key, _, members in _GROUPS:
            for stage in members:
                if stage not in current_main and stage not in stages:
                    continue
                for task in stages.pop(stage, [None]):
                    grouped[key].append(_project(stage, task))
        for stage, members in stages.items():
            grouped["support"].extend(_project(stage, task) for task in members)
        groups = [{"id": key, "label": label, "steps": grouped[key]} for key, label, _ in _GROUPS if grouped[key]]

        active = [s["label"] for g in groups for s in g["steps"] if s["state"] in _ACTIVE]
        waiting = any(w.get("state") == "open" for w in snapshot.get("waits", {}).values())
        state = snapshot["state"]
        if waiting:
            if not active and state == "running":
                state = "waiting"
            active.append("等待外部处理")
        if state in _TERMINAL:
            active = []
        timestamps = [header.get("started_at", 0)]
        for task in tasks.values():
            timestamps.extend((a.get("kernel_snapshot") or {}).get("updated_at") or 0 for a in task.get("attempts", []))
        acceptance_status = app.get("acceptance_status", "unverified")
        if not isinstance(acceptance_status, str) or acceptance_status not in {"unverified", "verified", "failed"}:
            acceptance_status = "unknown"
        flat_steps = [s for g in groups for s in g["steps"]]
        step_counts = {
            "total": len(flat_steps),
            "scheduled": sum(1 for s in flat_steps if s.get("scheduled")),
            "succeeded": sum(1 for s in flat_steps if s["state"] == "succeeded"),
            "running": sum(1 for s in flat_steps if s["state"] in _ACTIVE),
            "failed": sum(1 for s in flat_steps if s["state"] in {"failed", "blocked", "dead", "timed_out"}),
            "planned": sum(1 for s in flat_steps if s["state"] in {"planned", "pending"}),
        }
        token_budget = read_sdk_token_budget_readonly(path, header["run_id"])
        token_roles = read_sdk_token_breakdown_by_role_readonly(path, header["run_id"], limit=16)
        raw_bd = token_budget.get("token_breakdown") if isinstance(token_budget.get("token_breakdown"), Mapping) else {}
        token_usage = {
            "used_tokens": self._metric(token_budget.get("used_tokens")),
            "max_tokens": self._metric(token_budget.get("max_tokens")),
            "usage_complete": bool(token_budget.get("usage_complete")),
            "exhausted": bool(token_budget.get("exhausted")),
            "token_breakdown": {
                "input_tokens": self._metric(raw_bd.get("input_tokens")),
                "cache_creation_input_tokens": self._metric(raw_bd.get("cache_creation_input_tokens")),
                "cache_read_input_tokens": self._metric(raw_bd.get("cache_read_input_tokens")),
                "total_input_tokens": self._metric(raw_bd.get("total_input_tokens")),
                "output_tokens": self._metric(raw_bd.get("output_tokens")),
                "reasoning_tokens": self._metric(raw_bd.get("reasoning_tokens")),
                "visible_output_tokens": self._metric(raw_bd.get("visible_output_tokens")),
                "total_tokens": self._metric(raw_bd.get("total_tokens")),
                "model_turns": self._metric(raw_bd.get("model_turns")),
                "cache_hit_ratio": self._finite_number(raw_bd.get("cache_hit_ratio")),
                "reasoning_ratio": self._finite_number(raw_bd.get("reasoning_ratio")),
                "breakdown_complete": bool(raw_bd.get("breakdown_complete")),
            },
            "by_role": [
                {
                    "role": _safe(item.get("role"), 96),
                    "calls": self._metric(item.get("calls")),
                    "model_turns": self._metric(item.get("model_turns")),
                    "input_tokens": self._metric(item.get("input_tokens")),
                    "cache_creation_input_tokens": self._metric(item.get("cache_creation_input_tokens")),
                    "cache_read_input_tokens": self._metric(item.get("cache_read_input_tokens")),
                    "total_input_tokens": self._metric(item.get("total_input_tokens")),
                    "output_tokens": self._metric(item.get("output_tokens")),
                    "reasoning_tokens": self._metric(item.get("reasoning_tokens")),
                    "visible_output_tokens": self._metric(item.get("visible_output_tokens")),
                    "total_tokens": self._metric(item.get("total_tokens")),
                    "cache_hit_ratio": self._finite_number(item.get("cache_hit_ratio")),
                    "reasoning_ratio": self._finite_number(item.get("reasoning_ratio")),
                    "breakdown_complete": bool(item.get("breakdown_complete")),
                }
                for item in token_roles
            ],
        }
        value = {
            "id": identifier,
            "run_id": _safe(header["run_id"], 150),
            "mod_id": _safe(request.get("mod_id"), 150),
            "source_version": _safe(request.get("source_minecraft"), 100),
            "target_version": _safe(request.get("target_minecraft"), 100),
            "workflow_version": self._metric(header.get("definition", {}).get("workflow_version", 1)),
            "deadline_epoch": self._finite_number(header.get("deadline_epoch")),
            "generation": self._metric(snapshot.get("generation")),
            "revision": self._metric(snapshot.get("revision")),
            "agent_assignments": self._metric(app.get("agent_assignments")),
            "state": state,
            "acceptance_status": acceptance_status,
            "created_at": header.get("started_at", 0),
            "updated_at": max(timestamps),
            "observed_at": time.time(),
            "stale": False,
            "error": _safe(app.get("stop_reason") or app.get("terminal_reason")) or None,
            "active_steps": active,
            "step_counts": step_counts,
            "groups": groups,
            "watchdog_health": self._read_watchdog_health(path),
            "token_usage": token_usage,
            "last_code_change": evidence["last_code_change"],
            "last_successful_authenticated_verification": evidence["last_successful_authenticated_verification"],
            "current_wait": evidence["current_wait"],
        }
        with self._lock:
            self._summary_refs[identifier] = summary_refs
            self._evidence_cache[identifier] = (time.monotonic(), str(path), evidence)
        return value

    def _unavailable(self, identifier: str, path: Path, message: str) -> dict[str, Any]:
        return {
            "id": identifier,
            "run_id": _safe(path.name, 150),
            "mod_id": _safe(path.name, 150),
            "source_version": "",
            "target_version": "",
            "workflow_version": None,
            "deadline_epoch": None,
            "generation": None,
            "revision": None,
            "state": "unavailable",
            "acceptance_status": "unknown",
            "created_at": 0,
            "updated_at": 0,
            "observed_at": None,
            "stale": True,
            "error": message,
            "active_steps": [],
            "step_counts": {"total": 0, "scheduled": 0, "succeeded": 0, "running": 0, "failed": 0, "planned": 0},
            "groups": [],
            "watchdog_health": self._read_watchdog_health(path),
            "current_wait": {"status": "unknown", "source": "unavailable", "observed_at": None, "samples": []},
            "last_code_change": {"status": "unknown", "selection_complete": False, "stale": True, "source": "unavailable", "observed_at": None},
            "last_successful_authenticated_verification": {"status": "unknown", "selection_complete": False, "stale": True, "source": "unavailable", "observed_at": None},
        }

    def _get(self, identifier: str, path: Path) -> dict[str, Any]:
        now = time.monotonic()
        previous = self._cache.get(identifier)
        if previous and now - previous[0] < 2.0:
            return deepcopy(previous[2])
        try:
            fp = self._fingerprint(path)
            if previous and previous[1] == fp and not previous[2].get("stale"):
                self._cache[identifier] = (now, fp, previous[2])
                return deepcopy(previous[2])
            value = self._read(identifier, path)
            self._cache[identifier] = (now, fp, value)
            return deepcopy(value)
        except Exception as error:
            message = str(error) if isinstance(error, ProgressReadError) else "暂时无法读取运行进度（数据库繁忙、格式异常或资源受限）"
            if previous and not previous[2].get("stale"):
                fallback = deepcopy(previous[2])
                fallback["stale"] = True
                fallback["error"] = message
                return fallback
            return self._unavailable(identifier, path, message)

    @staticmethod
    def _with_driver_health(row: dict[str, Any], path: Path) -> dict[str, Any]:
        row = deepcopy(row)
        row["execution_state"] = row["state"]
        obs: dict[str, Any] = {}
        try:
            now = time.time()
            obs = read_driver_observation_readonly(path)
            row["driver_health"] = _read_driver_health_summary(
                path, path.name, {"run_id": obs.get("run_id"), "started_at": row.get("created_at")}, observation=obs,
            )
            snapshot = driver_snapshot_from_observation(obs, now=now)
            if snapshot is None:
                row["runner_health"] = (
                    _runner_health(driver_alive=False, run_state=row["state"], now=now)
                    if row["state"] in _TERMINAL
                    else {"status": "unknown", "reason": "heartbeat_missing"}
                )
            else:
                namespace_match = driver_namespace_match(snapshot)
                alive = namespace_match is not False and (
                    (snapshot.get("birth") == "lease-held" and snapshot.get("status") == "running")
                    or process_alive(snapshot.get("pid"), snapshot.get("birth"))
                )
                row["runner_health"] = _runner_health(
                    driver_alive=alive,
                    run_state=row["state"],
                    now=now,
                    snapshot=snapshot,
                    namespace_match=namespace_match,
                )
                parked_wait = obs.get("status") in {"waiting", "parked_action_required"} or bool(obs.get("open_waits"))
                if row["state"] == "running" and not parked_wait and row["runner_health"]["status"] in {"interrupted", "unresponsive"}:
                    row["state"] = "interrupted"
                    row["active_steps"] = ["执行驱动失联；需核对恢复状态，不能直接重跑任务。"]
        except (OSError, ValueError, RuntimeError):
            row["runner_health"] = {"status": "unknown", "reason": "heartbeat_unavailable"}

        if (row.get("driver_health") or {}).get("stalled_without_worker") and row["execution_state"] == "running":
            row["state"] = "interrupted"
            row["runner_health"] = {"status": "interrupted", "reason": "stalled_without_worker", "driver_alive": False}
            row["active_steps"] = []
        ctrl = ProgressStore._read_raw_watchdog_control(path)
        if (
            ctrl is not None
            and ctrl.get("suppressed") is True
            and row.get("state") not in _TERMINAL
            and (row.get("runner_health") or {}).get("status") in {"interrupted", "unresponsive", "stopped", "unknown"}
        ):
            reason = ctrl.get("reason")
            row["state"] = "superseded" if str(reason or "").startswith("superseded") else "stopped"
            row["active_steps"] = []
            row["runner_health"] = {
                **(row.get("runner_health") or {}),
                "status": "stopped",
                **({"reason": reason} if reason else {}),
            }
        wd_marker = ProgressStore._read_raw_bounded_json(Path(path) / "desktop-watchdog-state.json")
        obs_err = obs.get("error") if isinstance(obs, dict) else None
        underlying_err = (obs_err.get("message") if isinstance(obs_err, dict) else None) or (wd_marker.get("error") if isinstance(wd_marker, dict) else None)
        if underlying_err:
            safe_err = _safe(underlying_err, 300)
            row["underlying_error"] = safe_err
            if not row.get("error"):
                row["error"] = safe_err
            elif safe_err and safe_err not in str(row.get("error")):
                row["error"] = _safe(f"{row['error']} · 底层异常：{safe_err}", 300)
        try:
            row["unblock_action"] = _format_unblock_action(
                inspect_rework_recommendation_readonly(path, row.get("run_id") or None)
            )
        except (OSError, ValueError, RuntimeError):
            row["unblock_action"] = _format_unblock_action({"can_unblock": False, "block_kind": "unavailable", "disabled_reason": "unavailable"})
        return row

    def submit_rework(
        self,
        identifier: str,
        *,
        target_ticket_ids: list[str] | None = None,
        instructions: str | None = None,
        resume_only: bool = False,
        operation_id: str | None = None,
        additional_seconds: int | None = None,
        additional_tokens: int | None = None,
        additional_agent_assignments: int | None = None,
        unlimited_budget: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            path = self._discover().get(identifier)
            if path is None:
                raise KeyError(identifier)
            header = self._read_header(path, max_bytes=_MAX_STATUS_HEADER_BYTES)
        from contextlib import nullcontext
        from .desktop_state import managed_instance_id, managed_state
        from .platform_files import FileLock

        d_state = managed_state(header)
        inst_id = managed_instance_id(header)
        live_model_config: Mapping[str, Any] | None = None
        live_env: dict[str, str] | None = None
        if d_state is not None:
            settings_file = d_state.root / "model-settings" / "settings.json"
            if settings_file.is_file() and not settings_file.is_symlink():
                from .desktop_model_settings import ModelSettingsStore

                ms = ModelSettingsStore(d_state.root)
                live_model_config = ms.read().get("model_config")
                live_env = {**ms.runtime_environment(), "MODPORT_DATA_ROOT": str(d_state.root)}
        ctrl_ctx = FileLock(d_state.root / f"control-{inst_id}.lock") if (d_state is not None and inst_id is not None) else nullcontext()
        with ctrl_ctx:
            rework_res = submit_rework_or_unblock(
                path,
                header["run_id"],
                target_ticket_ids=target_ticket_ids,
                instructions=instructions,
                reason="webui operator rework",
                resume_only=resume_only,
                model_config=live_model_config,
                operation_id=operation_id,
                additional_seconds=additional_seconds,
                additional_tokens=additional_tokens,
                additional_agent_assignments=additional_agent_assignments,
                unlimited_budget=unlimited_budget,
            )
            driver_kw = {"environment": live_env} if live_env is not None else {}
            driver_res = ensure_run_driver_active(path, header["run_id"], **driver_kw)
        with self._lock:
            self._cache.pop(identifier, None)
            self._evidence_cache.pop(identifier, None)
            self._live_cache.pop(identifier, None)
        return {
            "ok": True,
            "run_id": _safe(header["run_id"], 150),
            "reopen_epoch": self._metric(rework_res.get("reopen_epoch")),
            "applied_action": _safe(rework_res.get("applied_action"), 32),
            "target_displays": [_safe(x, 120) for x in (rework_res.get("target_displays") or ())],
            "driver_launched": bool(driver_res.get("driver_launched")),
            "driver_mode": _safe(driver_res.get("driver_mode"), 64),
            "run": self.get_run(identifier),
        }

    def list_runs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = [self._with_driver_health(self._get(identifier, path), path) for identifier, path in self._discover().items()]
            return sorted(rows, key=lambda r: (r["state"] in {"running", "waiting"}, r["created_at"]), reverse=True)

    def get_run(self, identifier: str) -> dict[str, Any]:
        with self._lock:
            path = self._discover().get(identifier)
            if path is None:
                raise KeyError(identifier)
            return self._with_driver_health(self._get(identifier, path), path)

    def read_invocation_detail(self, identifier: str, invocation_id: str) -> dict[str, Any]:
        from .invocation_details import read_invocation_detail

        with self._lock:
            path = self._discover().get(identifier)
            if path is None:
                raise KeyError(identifier)
            header = self._read_header(path)
            return read_invocation_detail(path, header["run_id"], invocation_id, web=True)

    def _summary(self, root: Path, ref: dict[str, Any]) -> str:
        relative = ref.get("path")
        if not isinstance(relative, str) or Path(relative).is_absolute():
            raise ProgressReadError("摘要引用路径无效")
        path = self._contained(root / relative)
        if not path.resolve().is_relative_to(root):
            raise ProgressReadError("摘要引用超出运行目录")
        descriptor = _fos.open(path, _fos.O_RDONLY | _fos.O_NONBLOCK | _fos.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ProgressReadError("摘要必须是普通文件")
            data = stream.read(65537)
        if len(data) > 65536:
            raise ProgressReadError("摘要文件超过 64 KiB")
        if ref.get("sha256") is not None and hashlib.sha256(data).hexdigest() != ref["sha256"]:
            raise ProgressReadError("摘要校验不一致")
        return _safe(data.decode("utf-8"), 1600)

    def get_step(self, identifier: str, step_id: str) -> dict[str, Any]:
        with self._lock:
            path = self._discover().get(identifier)
            if path is None:
                raise KeyError(identifier)
            run = self._get(identifier, path)
            for group in run["groups"]:
                for step in group["steps"]:
                    if step["id"] != step_id:
                        continue
                    if step["result"] in _GENERIC_RESULTS:
                        for ref in self._summary_refs.get(identifier, {}).get(step_id, []):
                            try:
                                summary = self._summary(path, ref)
                            except (OSError, ValueError, UnicodeError):
                                step["summary_error"] = "已有摘要不可用（引用无效、校验失败或文件过大）"
                                continue
                            if summary and summary.strip() != NO_FINAL_AGENT_MESSAGE:
                                step["result"] = summary
                                step.pop("summary_error", None)
                                break
                        if step["result"] == NO_FINAL_AGENT_MESSAGE:
                            step["result"] = "暂无结果"
                    return step
            raise KeyError(step_id)

    def get_evidence(self, identifier: str) -> dict[str, Any]:
        with self._lock:
            path = self._discover().get(identifier)
            if path is None:
                raise KeyError(identifier)
            header = self._read_header(path, max_bytes=_MAX_STATUS_HEADER_BYTES)
            cached = self._evidence_cache.get(identifier)
            if cached is not None and cached[1] == str(path) and cached[2].get("run_id") == header["run_id"] and time.monotonic() - cached[0] < 30:
                return deepcopy(cached[2])
            report = inspect_storage(path)
            if not report["compatible"]:
                raise ProgressReadError("运行数据库格式不兼容或已损坏。")
            snapshot = read_run_snapshot_readonly(path, header["run_id"])
            value = self._project_evidence_from_snapshot(path, header, snapshot)
            self._evidence_cache[identifier] = (time.monotonic(), str(path), value)
            return deepcopy(value)

    def get_live_agents(self, identifier: str) -> dict[str, Any]:
        with self._lock:
            path = self._discover().get(identifier)
            if path is None:
                raise KeyError(identifier)
            header = self._read_header(path, max_bytes=_MAX_STATUS_HEADER_BYTES)
            cached = self._live_cache.get(identifier)
            if cached is not None and time.monotonic() - cached[0] < 2.0:
                return deepcopy(cached[1])
        entries: list[dict[str, Any]] = []
        state_db = sdk_state_db_path(path)
        if state_db.is_file():
            try:
                with open_sdk_state_readonly(state_db) as conn:
                    rows = conn.execute(
                        "SELECT invocation_id, request_id, agent, state, session_id, created_at "
                        "FROM sdk_invocations WHERE run_id = ? ORDER BY created_at DESC LIMIT 32",
                        (header["run_id"],),
                    ).fetchall()
                for inv_id, req_id, agent, st, sess_id, created_at in rows:
                    entries.append({
                        "request_id": _safe(req_id or "", 180),
                        "invocation_id": _safe(inv_id, 64),
                        "agent": _safe(agent, 64),
                        "label": _LABELS.get(agent, _safe(agent, 64)),
                        "state": _safe(st, 32) or "unknown",
                        "created_at": self._finite_number(created_at),
                        "session_id": _safe(sess_id, 64) or None,
                        "working_goal": None,
                        "opencode": None,
                    })
            except Exception:
                pass
        terminal = {"succeeded", "failed", "cancelled", "dead"}
        result = {
            "run_id": _safe(header["run_id"], 150),
            "observed_at": time.time(),
            "watchdog": self._read_watchdog_health(path),
            "active_agents": [a for a in entries if a["state"] not in terminal],
            "recent_agents": [a for a in entries if a["state"] in terminal][:8],
            "incidents": [],
            "open_incident_count": 0,
            "historical_incident_count": 0,
        }
        with self._lock:
            self._live_cache[identifier] = (time.monotonic(), result)
        return deepcopy(result)

    @staticmethod
    def _task_view(task: dict[str, Any]) -> dict[str, Any]:
        attempts = task.get("attempts") or ()
        attempt = task.get("latest_attempt") if isinstance(task.get("latest_attempt"), dict) else (attempts[-1] if attempts else {})
        attempt = attempt if isinstance(attempt, dict) else {}
        command = attempt.get("command") if isinstance(attempt.get("command"), dict) else {}
        payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
        res = attempt.get("result") if isinstance(attempt.get("result"), dict) else {}
        val = res.get("value") if isinstance(res.get("value"), dict) else {}
        outputs = val.get("outputs") if isinstance(val.get("outputs"), dict) else {}
        refs = outputs.get("artifact_refs") if isinstance(outputs.get("artifact_refs"), dict) else {}
        kernel = attempt.get("kernel_snapshot") if isinstance(attempt.get("kernel_snapshot"), dict) else {}
        return {
            "task_id": _safe(task.get("task_id"), 256),
            "stage_id": _safe(payload.get("stage_id"), 128),
            "execution_state": _safe(attempt.get("state"), 64) or "unknown",
            "business_status": _safe(val.get("status"), 64) or "unknown",
            "error_code": _safe(val.get("error_code"), 128) or None,
            "detail": _safe(val.get("detail"), 1000) or None,
            "attempt_count": len(attempts) if isinstance(attempts, list) else None,
            "execution_id": _safe(command.get("execution_id"), 128) or None,
            "updated_at": ProgressStore._finite_number(kernel.get("updated_at")),
            "head": _safe(outputs.get("head"), 128) or None,
            "paths": [_safe(v, 256) for v in outputs.get("paths", [])[:20] if isinstance(v, str)] if isinstance(outputs.get("paths"), list) else [],
            "artifact_refs": {
                _safe(name, 128): {"path": _safe(ref.get("path"), 512) or None, "sha256": _safe(ref.get("sha256"), 128) or None}
                for name, ref in list(refs.items())[:16]
                if isinstance(name, str) and isinstance(ref, dict)
            },
        }

    def get_task(self, identifier: str, task_id: str) -> dict[str, Any]:
        if not isinstance(task_id, str) or not task_id or len(task_id) > 256:
            raise KeyError(task_id)
        with self._lock:
            path = self._discover().get(identifier)
            if path is None:
                raise KeyError(identifier)
            header = self._read_header(path, max_bytes=_MAX_STATUS_HEADER_BYTES)
            report = inspect_storage(path)
            if not report["compatible"]:
                raise ProgressReadError("运行数据库格式不兼容或已损坏。")
            snapshot = read_run_snapshot_readonly(path, header["run_id"])
            if snapshot.get("run_id") != header["run_id"]:
                raise ProgressReadError("SDK 任务详情身份不匹配。")
            task = (snapshot.get("tasks") or {}).get(task_id)
            if task is None:
                raise KeyError(task_id)
            return {
                "run_id": _safe(header["run_id"], 150),
                "task": self._task_view(task),
                "source": "dispatcher-sdk state.sqlite3",
                "observed_at": time.time(),
                "stale": False,
            }
