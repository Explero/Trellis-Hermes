"""Deterministic Hermes dispatch and result-envelope firewall."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from .closure import (
    ClosureError,
    closure_gate_status,
    closure_constraints,
    is_closure_task,
    now_utc,
    package_by_id,
    plan_anchor_status,
    plan_revision,
    save_task,
    state_revision,
    task_state_lock,
    write_handoff,
)
from .firewall import closure_mode_gate, record_firewall_heartbeat
from .io import path_has_symlink, read_json, write_json_atomic
from .roles import RoleProfileError, normalize_role_profile


DISPATCH_SCHEMA = "hermes-dispatch/v1"
RESULT_SCHEMA = "hermes-result/v1"
RUNTIME_BINDING_CONTRACT_VERSION = "hermes-runtime-binding/v2"
MAX_REFS = 3
MAX_DISPATCH_BODY_CHARS = 2000
MAX_CONCLUSION_CHARS = 1200
MAX_RAW_RESULT_CHARS = 16000
MAX_RESULT_LINES = 80
MAX_INVALID_RESULTS = 2
EXECUTION_ROLES = {"coder", "runner"}
TASK_LEVEL_ROLES = {"planner", "researcher", "reviewer"}
INDEPENDENT_REVIEWER_PROFILES = {"closure", "safety"}
TERMINAL_DISPATCH_STATUSES = {
    "confirmed",
    "failed",
    "blocked",
    "superseded",
    "stale",
}
DISPATCH_STATUSES = {
    "created",
    "validated",
    "running",
    "result_returned",
    "rewrite_required",
    *TERMINAL_DISPATCH_STATUSES,
}
DISPATCH_TRANSITIONS: dict[str, dict[str | None, str]] = {
    "validate": {None: "validated", "created": "validated"},
    "start": {"validated": "running"},
    "result_success": {
        "validated": "confirmed",
        "running": "confirmed",
        "result_returned": "confirmed",
        "rewrite_required": "confirmed",
    },
    "result_failure": {
        "validated": "failed",
        "running": "failed",
        "result_returned": "failed",
        "rewrite_required": "failed",
    },
    "result_blocked": {
        "validated": "blocked",
        "running": "blocked",
        "result_returned": "blocked",
        "rewrite_required": "blocked",
    },
    "result_rejected": {
        "validated": "rewrite_required",
        "running": "rewrite_required",
        "result_returned": "rewrite_required",
        "rewrite_required": "rewrite_required",
    },
    "result_rejected_final": {
        "validated": "blocked",
        "running": "blocked",
        "result_returned": "blocked",
        "rewrite_required": "blocked",
    },
    "mark_stale": {
        "created": "stale",
        "validated": "stale",
        "running": "stale",
        "result_returned": "stale",
        "rewrite_required": "stale",
    },
    "supersede": {
        "created": "superseded",
        "validated": "superseded",
        "running": "superseded",
        "result_returned": "superseded",
        "rewrite_required": "superseded",
        "failed": "superseded",
        "blocked": "superseded",
        "stale": "superseded",
        "superseded": "superseded",
    },
}
PROJECT_CONTEXT_FILES = {
    "background": ".trellis/project/BACKGROUND.md",
    "research_plan": ".trellis/project/RESEARCH_PLAN.md",
    "constraints": ".trellis/project/CONSTRAINTS.md",
}
PROJECT_CONTEXT_BY_ROLE_PROFILE = {
    "planner": {
        "research_design": ("background", "research_plan", "constraints"),
        "task_planning": ("background", "constraints"),
        "root_cause": ("constraints",),
        "method_selection": ("background", "research_plan", "constraints"),
    },
    "researcher": {
        "literature": ("background", "research_plan"),
        "codebase": ("background", "constraints"),
        "external_docs": ("constraints",),
        "prior_art": ("background", "research_plan"),
    },
    "coder": {
        "implementation": ("constraints",),
        "tests": ("constraints",),
        "configuration": ("constraints",),
        "repair": ("constraints",),
    },
    "runner": {
        "experiment": ("research_plan", "constraints"),
        "test": ("constraints",),
        "build": ("constraints",),
        "validation": ("research_plan", "constraints"),
    },
    "reviewer": {
        "quality": ("constraints",),
        "evidence": ("research_plan", "constraints"),
        "claim": ("research_plan", "constraints"),
        "safety": ("constraints",),
        "closure": ("constraints",),
        "statistics": ("research_plan", "constraints"),
    },
}
AGENT_ROLE_ALIASES = {
    "hermes-planner": "planner",
    "hermes-researcher": "researcher",
    "hermes-coder": "coder",
    "hermes-runner": "runner",
    "hermes-reviewer": "reviewer",
    "hermes-scientist": "planner",
    "hermes-literature": "researcher",
    "hermes-evaluator": "reviewer",
    "hermes-claim-reviewer": "reviewer",
    "trellis-implement": "coder",
    "trellis-check": "reviewer",
    "trellis-research": "researcher",
}
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
CODEX_AGENT_TASK_NAME_RE = re.compile(
    r"^hermes_(planner|researcher|coder|runner|reviewer)_([a-f0-9]{16})$"
)
ABSOLUTE_USER_PATH_RE = re.compile(
    r"(?i)(?:^|[\s\"'])/(?:home|users)/[^/\s]+/|(?:^|[\s\"'])[A-Z]:[\\/]Users[\\/][^\\/\s]+"
)
SECRET_PATTERNS = (
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[opusr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{16,}=*"),
    re.compile(r"(?i)\bauthorization\s*:\s*(?:basic|bearer|token)\s+[^\s,;]{8,}"),
    re.compile(r"(?i)\b(?:api[_ -]?key|access[_ -]?token|password|passwd|secret)\s*[:=]\s*[^\s,;]{8,}"),
    re.compile(r"(?i)https?://[^\s/:]+:[^\s/@]+@"),
)
TRACE_USER_PATH_RE = re.compile(
    r"(?i)(^|[\s\"'])(?:/(?:home|users)/[^/\s\"']+(?:/[^\s\"']*)*|[A-Z]:[\\/]Users[\\/][^\\/\s\"']+(?:[\\/][^\s\"']*)*)"
)
TRACE_FEATURES = (
    ("full_diff", re.compile(r"(?m)^(?:diff --git |@@\s+-\d|\+\+\+\s+|---\s+)")),
    ("patch", re.compile(r"(?m)^\*\*\* (?:Begin|End) Patch$")),
    ("search_process", re.compile(r"(?i)(?:tool_call|search process|searched for|grep output|rg output|glob output)")),
    ("stack_trace", re.compile(r"(?m)^\s*(?:Traceback \(most recent call last\):|at \S+ \([^\n]+:\d+:\d+\))")),
)
RESULT_FIELDS = {
    "schema",
    "schema_version",
    "job_id",
    "plan_revision",
    "state_revision",
    "task_revision",
    "role",
    "profile",
    "parent_job_id",
    "status",
    "conclusion",
    "uncertainties",
    "changed_files",
    "evidence_refs",
    "artifact_refs",
    "run_refs",
    "verification",
    "risks",
    "risk_flags",
    "next_action",
    "review_judgment",
    "decision_requests",
}


class DispatchError(ValueError):
    """A dispatch or result failed a deterministic firewall check."""

    def __init__(self, code: str, message: str, details: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.details = list(details or [])


def transition_dispatch(
    dispatch: dict[str, Any],
    event: str,
    *,
    result_status: str | None = None,
    reason: str | None = None,
) -> str:
    """Apply the only allowed dispatch-status transition."""
    current = dispatch.get("status")
    if current is not None and not isinstance(current, str):
        raise DispatchError("invalid_dispatch_status", "dispatch status is invalid")
    if current is not None and current not in DISPATCH_STATUSES:
        raise DispatchError("invalid_dispatch_status", f"unknown dispatch status {current}")
    transition_event = event
    if event == "result_confirmed":
        transition_event = {
            "success": "result_success",
            "failure": "result_failure",
            "blocked": "result_blocked",
        }.get(str(result_status or ""), "")
        if not transition_event:
            raise DispatchError("invalid_result_status", "result status is invalid")
    elif event == "result_rejected" and result_status == "blocked":
        transition_event = "result_rejected_final"
    transitions = DISPATCH_TRANSITIONS.get(transition_event)
    if transitions is None:
        raise DispatchError("invalid_dispatch_transition", f"unknown dispatch event {event}")
    target = transitions.get(current)
    if target is None:
        if event == "start":
            code = "dispatch_not_launchable"
        elif event == "supersede" and current == "confirmed":
            code = "confirmed_dispatch"
        elif event.startswith("result") or event == "mark_stale":
            code = "dispatch_not_accepting_result"
        else:
            code = "invalid_dispatch_transition"
        raise DispatchError(
            code,
            f"dispatch event {event} is not allowed from {current or 'missing'}",
        )

    dispatch["status"] = target
    if target in TERMINAL_DISPATCH_STATUSES:
        dispatch["finished_at"] = dispatch.get("finished_at") or now_utc()
        if reason:
            dispatch["terminal_reason"] = reason
    return target


def dispatch_dir(task_dir: Path) -> Path:
    return task_dir / "hermes" / "dispatches"


def dispatch_path(task_dir: Path, job_id: str) -> Path:
    _validate_job_id(job_id)
    return dispatch_dir(task_dir) / f"{job_id}.dispatch.json"


def result_path(task_dir: Path, job_id: str) -> Path:
    _validate_job_id(job_id)
    return dispatch_dir(task_dir) / f"{job_id}.result.json"


def _write_task_runtime_json(task_dir: Path, path: Path, value: dict[str, Any]) -> None:
    if task_dir.is_symlink() or path_has_symlink(path, task_dir):
        raise DispatchError("symlink_path", "Hermes dispatch path crosses a symlink")
    if not write_json_atomic(path, value):
        raise DispatchError("write_failed", f"cannot write {path.name}")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def raw_trace_path(repo_root: Path, task_dir: Path, job_id: str) -> Path:
    task_key = hashlib.sha256(str(task_dir.resolve()).encode("utf-8")).hexdigest()[:12]
    return (
        repo_root
        / ".trellis"
        / ".runtime"
        / "hermes-traces"
        / task_key
        / f"{job_id}.raw.jsonl"
    )


def create_dispatch(
    task_dir: Path,
    task: dict[str, Any],
    spec: dict[str, Any],
    repo_root: Path,
) -> tuple[dict[str, Any], list[str]]:
    if not is_closure_task(task):
        raise DispatchError("not_hermes_task", "dispatch is available only for Hermes closure tasks")
    task_plan_revision = _plan_revision(task)
    task_state_revision = _state_revision(task)
    anchor = plan_anchor_status(task, task_dir)
    objective = _required_text(spec.get("objective"), "objective")
    _check_sensitive_text(objective, "objective")
    try:
        normalized = normalize_role_profile(
            spec.get("role"),
            spec.get("profile"),
            context=objective,
            for_write=True,
        )
    except RoleProfileError as exc:
        raise DispatchError("invalid_role_profile", str(exc)) from exc
    if not normalized.dispatchable or normalized.role is None or normalized.profile is None:
        raise DispatchError("invalid_role_profile", "role is not dispatchable")

    role = normalized.role
    profile = normalized.profile
    if anchor["status"] in {"drifted", "invalid"} and role not in {"planner", "researcher"}:
        changed = ", ".join(anchor["differences"][:3]) or "plan contract"
        raise DispatchError("plan_drift", f"plan anchor drift detected: {changed}; record an approved amendment")
    _validate_dispatch_gate(task_dir, task, role)
    if anchor["status"] == "missing" and (
        task.get("hermes_phase") != "planning"
        or role not in {"planner", "researcher"}
    ):
        raise DispatchError(
            "plan_not_validated",
            "formal execution or review requires closure.py validate and a plan anchor",
        )
    work_package = _normalize_optional_text(spec.get("work_package"))
    parent_job_id = _normalize_optional_text(spec.get("parent_job_id"))
    constraints = closure_constraints(task)
    allowed_files = _normalize_patterns(spec.get("allowed_files"), "allowed_files")
    forbidden_files = _normalize_patterns(spec.get("forbidden_files"), "forbidden_files")
    handoff_writer = _is_handoff_writer(
        task_dir,
        repo_root,
        role,
        profile,
        work_package,
        allowed_files,
    )
    _validate_handoff_file_boundary(task_dir, repo_root, allowed_files, handoff_writer)
    _validate_role_write_scope(task_dir, repo_root, role, allowed_files)
    _validate_work_package(task, role, work_package, allow_task_handoff=handoff_writer)
    merged_refs, explicit_refs, automatic_refs = _merged_dispatch_refs(
        task,
        spec.get("refs"),
        task_dir,
        repo_root,
        role,
        profile,
    )
    refs = _normalize_refs(
        task_dir,
        repo_root,
        merged_refs,
        role,
    )
    if role == "coder" and not allowed_files:
        raise DispatchError("missing_allowed_files", "coder dispatch requires allowed_files")
    if not forbidden_files:
        forbidden_files = [".env", "**/.env", "**/*secret*", "**/*credential*"]
    forbidden_files = list(dict.fromkeys([
        *forbidden_files,
        *_normalize_patterns(constraints["excluded_paths"], "constraints.excluded_paths"),
    ]))

    requested_job_id = _normalize_optional_text(spec.get("job_id"))
    job_id = requested_job_id or _generated_job_id(
        task_dir.name,
        task_plan_revision,
        task_state_revision,
        role,
        profile,
        work_package,
        parent_job_id,
        objective,
    )
    _validate_job_id(job_id)
    path = dispatch_path(task_dir, job_id)
    if path.exists():
        raise DispatchError("duplicate_job", f"dispatch already exists for {job_id}")
    _validate_parent_job(
        task_dir,
        task,
        repo_root,
        job_id=job_id,
        role=role,
        profile=profile,
        work_package=work_package,
        parent_job_id=parent_job_id,
    )

    mode = str(task.get("closure_mode") or "lean")
    gate_errors, gate_warnings = closure_mode_gate(
        repo_root,
        mode,
        task_id=str(task.get("id") or task_dir.name),
    )
    if gate_errors:
        gate_warnings.extend(
            f"{message}; dispatch creation is allowed, but execution and close remain blocked"
            for message in gate_errors
        )
    platform = str(spec.get("platform") or "auto").casefold()
    if platform not in {"auto", "claude", "codex"}:
        raise DispatchError("unsupported_platform", "platform must be claude or codex")
    if platform in constraints["excluded_platforms"]:
        raise DispatchError("excluded_platform", f"{platform} is excluded by task constraints")
    blind_review = role == "reviewer" and spec.get("blind_review") is not False
    created_at = now_utc()
    dispatch: dict[str, Any] = {
        "schema": DISPATCH_SCHEMA,
        "schema_version": DISPATCH_SCHEMA,
        "job_id": job_id,
        "task_id": str(task.get("id") or task_dir.name),
        "task_path": _repo_relative(task_dir, repo_root),
        "plan_revision": task_plan_revision,
        "state_revision": task_state_revision,
        "task_revision": task_plan_revision,
        "hermes_revision": task_state_revision,
        "plan_anchor_id": anchor["id"],
        "plan_anchor_hash": anchor["hash"],
        "closure_mode": mode,
        "constraints": constraints,
        "role": role,
        "profile": profile,
        "work_package": work_package,
        "parent_job_id": parent_job_id,
        "handoff_writer": handoff_writer,
        "objective": objective,
        "explicit_refs": explicit_refs,
        "automatic_refs": automatic_refs,
        "allowed_refs": refs,
        "refs": refs,
        "allowed_files": allowed_files,
        "forbidden": forbidden_files,
        "forbidden_files": forbidden_files,
        "output_contract": {
            "schema": RESULT_SCHEMA,
            "conclusion_max_chars": MAX_CONCLUSION_CHARS,
            "uncertainties_required": True,
        },
        "worktree_id": str(spec.get("worktree_id") or "main"),
        "heartbeat_interval": str(spec.get("heartbeat_interval") or "5m"),
        "timeout_at": str(spec.get("timeout_at") or _default_timeout()),
        "risk_flags": _string_list(spec.get("risk_flags")),
        "human_gate": str(spec.get("human_gate") or "external human/root approval only"),
        "blind_review": blind_review,
        "platform": platform,
        "invalid_result_attempts": 0,
        "created_at": created_at,
        "created_by": str(spec.get("created_by") or task.get("assignee") or task.get("creator") or "unknown"),
        "validated_at": created_at,
    }
    transition_dispatch(dispatch, "validate")
    _validate_dispatch_payload(dispatch)
    body = build_canonical_prompt(dispatch)
    dispatch["body"] = body
    dispatch["audit"] = _dispatch_audit(dispatch)
    with task_state_lock(task_dir):
        current = read_json(task_dir / "task.json")
        if not isinstance(current, dict):
            raise DispatchError("state_confirmation_failed", "cannot reload task state")
        if path.exists():
            raise DispatchError("duplicate_job", f"dispatch already exists for {job_id}")
        validate_dispatch(task_dir, current, dispatch, repo_root)
        _append_worker_task_card(task_dir, dispatch)
        _append_dispatch_audit(task_dir, dispatch, "dispatch_validated", "allowed", {
            **_dispatch_body_metrics(dispatch, body),
            "ref_count": len(refs),
            "explicit_ref_count": len(explicit_refs),
            "automatic_ref_count": len(automatic_refs),
        })
        # The dispatch file is the readiness marker. Stable record IDs make a
        # retry converge if either append succeeds before this final write.
        _write_task_runtime_json(task_dir, path, dispatch)
    return dispatch, gate_warnings


def load_dispatch(task_dir: Path, job_id: str) -> dict[str, Any]:
    path = dispatch_path(task_dir, job_id)
    if task_dir.is_symlink() or path_has_symlink(path, task_dir):
        raise DispatchError("symlink_path", "dispatch path crosses a symlink")
    value = read_json(path)
    if not isinstance(value, dict):
        raise DispatchError("missing_dispatch", f"missing dispatch for {job_id}")
    return value


def role_for_agent_type(agent_type: str | None) -> str | None:
    if not isinstance(agent_type, str):
        return None
    task_name = parse_canonical_agent_task_name(agent_type)
    if task_name is not None:
        return task_name[0]
    normalized = agent_type.rsplit(":", 1)[-1].strip().casefold().replace("_", "-")
    return AGENT_ROLE_ALIASES.get(normalized)


def canonical_agent_task_name(dispatch: dict[str, Any]) -> str:
    """Return a stable Codex task name using only host-supported characters."""
    role = str(dispatch.get("role") or "")
    job_id = str(dispatch.get("job_id") or "")
    if role not in {"planner", "researcher", "coder", "runner", "reviewer"}:
        raise DispatchError("role_mismatch", "dispatch role cannot be represented as an agent task name")
    _validate_job_id(job_id)
    token = hashlib.sha256(f"{role}\0{job_id}".encode("utf-8")).hexdigest()[:16]
    return f"hermes_{role}_{token}"


def parse_canonical_agent_task_name(value: str | None) -> tuple[str, str] | None:
    if not isinstance(value, str):
        return None
    match = CODEX_AGENT_TASK_NAME_RE.fullmatch(value.strip())
    if match is None:
        return None
    return match.group(1), match.group(2)


def load_dispatch_for_agent_task_name(task_dir: Path, task_name: str) -> dict[str, Any]:
    """Resolve the opaque Codex task name through its persisted dispatch mapping."""
    if parse_canonical_agent_task_name(task_name) is None:
        raise DispatchError("agent_binding_missing", "Codex task name is not canonical")
    matches: list[dict[str, Any]] = []
    for path in dispatch_dir(task_dir).glob("*.dispatch.json"):
        value = read_json(path)
        if not isinstance(value, dict):
            continue
        mapped_name = value.get("agent_task_name") or canonical_agent_task_name(value)
        if mapped_name == task_name:
            matches.append(value)
    if len(matches) != 1:
        raise DispatchError("agent_binding_ambiguous", "Codex task name does not map to exactly one dispatch")
    return matches[0]


def canonical_codex_spawn_input(dispatch: dict[str, Any]) -> dict[str, str]:
    """Build the exact Codex 0.145 spawn_agent input surface."""
    return {
        "task_name": canonical_agent_task_name(dispatch),
        "message": build_canonical_prompt(dispatch),
        "fork_turns": "none",
    }


def bind_runtime_agent(
    task_dir: Path,
    task: dict[str, Any],
    repo_root: Path,
    *,
    agent_type: str | None,
    agent_id: str,
    host_session_id: str | None,
    child_session_id: str | None,
    platform: str | None = None,
    job_id: str | None = None,
    agent_task_name: str | None = None,
    tool_call_id: str | None = None,
) -> dict[str, Any]:
    role = role_for_agent_type(agent_type) if agent_type else None
    task_name_identity = parse_canonical_agent_task_name(agent_task_name)
    if task_name_identity is not None:
        task_name_role, _ = task_name_identity
        if role is not None and role != task_name_role:
            raise DispatchError("agent_binding_mismatch", "agent role does not match its task name")
        role = task_name_role
    if not agent_id:
        raise DispatchError("non_hermes_agent", "agent is not a Hermes dispatch target")
    codex_default_agent = (
        platform == "codex"
        and isinstance(agent_type, str)
        and agent_type.strip().casefold() == "default"
    )
    if agent_type and role is None and not codex_default_agent:
        raise DispatchError("non_hermes_agent", "agent is not a Hermes dispatch target")
    if not child_session_id:
        raise DispatchError("agent_binding_missing", "agent launch is missing its child session")
    normalized_tool_call_id = _normalize_optional_text(tool_call_id)
    with task_state_lock(task_dir):
        current_task = read_json(task_dir / "task.json")
        if not isinstance(current_task, dict):
            raise DispatchError("agent_binding_missing", "task state is unavailable during agent binding")
        matches: list[dict[str, Any]] = []
        for path in dispatch_dir(task_dir).glob("*.dispatch.json"):
            value = read_json(path)
            if not isinstance(value, dict):
                continue
            if job_id and value.get("job_id") != job_id:
                continue
            if task_name_identity is not None and value.get("agent_task_name") != agent_task_name:
                continue
            if value.get("agent_id") == agent_id:
                if value.get("status") != "running":
                    continue
                matches.append(value)
                continue
            if value.get("status") != "running":
                continue
            if platform and value.get("platform") != platform:
                continue
            if role is not None and value.get("role") != role:
                continue
            if value.get("agent_id"):
                continue
            if (
                not job_id
                and platform != "codex"
                and host_session_id is not None
                and value.get("host_session_id") != host_session_id
            ):
                continue
            matches.append(value)
        if not matches:
            raise DispatchError(
                "agent_binding_missing",
                "agent launch does not match a running dispatch reservation",
            )
        if len(matches) != 1:
            raise DispatchError(
                "agent_binding_ambiguous",
                "agent could not be bound to exactly one running dispatch",
            )
        dispatch = matches[0]
        validate_dispatch(task_dir, current_task, dispatch, repo_root)
        if dispatch.get("status") in TERMINAL_DISPATCH_STATUSES:
            raise DispatchError("dispatch_not_launchable", "terminal dispatch cannot bind an agent")
        bound_host_session = dispatch.get("host_session_id")
        if not isinstance(bound_host_session, str) or not bound_host_session:
            raise DispatchError("agent_binding_missing", "dispatch reservation has no parent host session")
        if host_session_id and bound_host_session != host_session_id:
            raise DispatchError("agent_binding_mismatch", "agent parent host session does not match dispatch")
        existing_child_session = dispatch.get("child_session_id")
        if existing_child_session and existing_child_session != child_session_id:
            raise DispatchError("agent_binding_mismatch", "agent child session does not match dispatch")
        existing_agent_id = dispatch.get("agent_id")
        existing_binding_call_id = _normalize_optional_text(dispatch.get("binding_tool_call_id"))
        if existing_agent_id:
            if existing_agent_id != agent_id:
                raise DispatchError("dispatch_already_bound", "dispatch is already bound to another agent")
            if existing_binding_call_id:
                if normalized_tool_call_id != existing_binding_call_id:
                    raise DispatchError(
                        "dispatch_already_bound",
                        "agent binding retry does not match the original tool call",
                    )
            elif dispatch.get("binding_without_tool_call_id") is True:
                raise DispatchError(
                    "dispatch_already_bound",
                    "agent binding without a tool call id cannot be retried",
                )
            else:
                raise DispatchError("dispatch_already_bound", "dispatch binding has no retry identity")
            return dispatch
        if dispatch.get("agent_bound_at") or int(dispatch.get("binding_count") or 0) > 0:
            raise DispatchError("dispatch_already_bound", "dispatch has already recorded an agent binding")
        dispatch["agent_id"] = agent_id
        if agent_type:
            dispatch["agent_type"] = agent_type
        if task_name_identity is not None and agent_task_name:
            dispatch["agent_task_name"] = agent_task_name
        dispatch["host_session_id"] = bound_host_session
        dispatch["child_session_id"] = child_session_id
        dispatch["bound_plan_revision"] = _dispatch_plan_revision(dispatch)
        dispatch["bound_state_revision"] = _state_revision(current_task)
        dispatch["binding_tool_call_id"] = normalized_tool_call_id
        dispatch["binding_without_tool_call_id"] = normalized_tool_call_id is None
        dispatch["binding_count"] = 1
        dispatch["agent_bound_at"] = now_utc()
        _write_task_runtime_json(
            task_dir,
            dispatch_path(task_dir, str(dispatch["job_id"])),
            dispatch,
        )
        task.clear()
        task.update(current_task)
    return dispatch


def bind_claude_agent(
    task_dir: Path,
    task: dict[str, Any],
    repo_root: Path,
    *,
    agent_type: str,
    agent_id: str,
    session_id: str | None,
) -> dict[str, Any]:
    """Compatibility wrapper for older hook imports."""
    return bind_runtime_agent(
        task_dir,
        task,
        repo_root,
        agent_type=agent_type,
        agent_id=agent_id,
        host_session_id=session_id,
        child_session_id=session_id,
        platform="claude",
    )


def load_dispatch_for_agent(task_dir: Path, agent_id: str) -> dict[str, Any]:
    matches: list[dict[str, Any]] = []
    for path in dispatch_dir(task_dir).glob("*.dispatch.json"):
        value = read_json(path)
        if isinstance(value, dict) and value.get("agent_id") == agent_id:
            matches.append(value)
    if len(matches) != 1:
        raise DispatchError("agent_binding_missing", "agent_id is not bound to one dispatch")
    return matches[0]


def validate_agent_binding(
    dispatch: dict[str, Any],
    *,
    agent_id: str | None,
    agent_type: str | None,
    child_session_id: str | None,
    task: dict[str, Any] | None = None,
) -> None:
    if not agent_id or dispatch.get("agent_id") != agent_id:
        raise DispatchError("agent_binding_mismatch", "agent_id does not match dispatch")
    if agent_type:
        task_name = parse_canonical_agent_task_name(agent_type)
        if task_name is not None and agent_type != dispatch.get("agent_task_name"):
            raise DispatchError("agent_binding_mismatch", "agent task name does not match dispatch")
        if dispatch.get("platform") == "codex" and agent_type.casefold() == str(
            dispatch.get("codex_agent_type") or "default"
        ).casefold():
            pass
        else:
            role = role_for_agent_type(agent_type)
            if role is None or role != dispatch.get("role"):
                raise DispatchError("agent_binding_mismatch", "agent role does not match dispatch")
    bound_session = dispatch.get("child_session_id")
    if not bound_session:
        raise DispatchError("agent_binding_missing", "agent child session is not bound yet")
    if not child_session_id or bound_session != child_session_id:
        raise DispatchError("agent_binding_mismatch", "agent child session does not match dispatch")
    bound_plan_revision = dispatch.get("bound_plan_revision")
    if bound_plan_revision is not None and bound_plan_revision != _dispatch_plan_revision(dispatch):
        raise DispatchError("agent_binding_mismatch", "agent plan revision does not match dispatch")
    if task is not None and _dispatch_plan_revision(dispatch) != _plan_revision(task):
        raise DispatchError("stale_dispatch", "agent dispatch does not match the current approved plan")


def validate_parent_agent_binding(
    dispatch: dict[str, Any],
    *,
    agent_id: str | None,
    agent_type: str | None,
    host_session_id: str | None,
) -> None:
    """Validate a parent-side completion event without conflating session ids."""
    if not agent_id or dispatch.get("agent_id") != agent_id:
        raise DispatchError("agent_binding_mismatch", "agent_id does not match dispatch")
    if not host_session_id or dispatch.get("host_session_id") != host_session_id:
        raise DispatchError("agent_binding_mismatch", "agent parent host session does not match dispatch")
    if agent_type:
        role = role_for_agent_type(agent_type)
        if role is None or role != dispatch.get("role"):
            raise DispatchError("agent_binding_mismatch", "agent role does not match dispatch")


def validate_dispatch(
    task_dir: Path,
    task: dict[str, Any],
    dispatch: dict[str, Any],
    repo_root: Path,
    *,
    before_execution: bool = True,
) -> list[str]:
    errors: list[str] = []
    try:
        _validate_dispatch_payload(dispatch)
    except DispatchError as exc:
        errors.append(exc.code)
    if dispatch.get("schema") != DISPATCH_SCHEMA or dispatch.get("schema_version") != DISPATCH_SCHEMA:
        errors.append("schema_version")
    try:
        _validate_job_id(dispatch.get("job_id"))
    except DispatchError:
        errors.append("job_id")
    if dispatch.get("task_id") != str(task.get("id") or task_dir.name):
        errors.append("task_id")
    dispatch_role = str(dispatch.get("role") or "")
    anchor = plan_anchor_status(task, task_dir)
    if anchor["status"] in {"drifted", "invalid"} and dispatch_role not in {"planner", "researcher"}:
        changed = ", ".join(anchor["differences"][:3]) or "plan contract"
        raise DispatchError("plan_drift", f"plan anchor drift detected: {changed}; record an approved amendment")
    try:
        _validate_dispatch_gate(task_dir, task, dispatch_role)
    except DispatchError as exc:
        errors.append(exc.code)
    dispatch_plan_revision = _dispatch_plan_revision(dispatch)
    if before_execution and dispatch_plan_revision != _plan_revision(task):
        raise DispatchError(
            "stale_dispatch",
            "dispatch plan revision does not match the current approved plan",
            [
                f"dispatch_plan_revision={dispatch_plan_revision}",
                f"current_plan_revision={_plan_revision(task)}",
            ],
        )
    if dispatch.get("task_revision") != dispatch_plan_revision:
        errors.append("task_revision")
    if "plan_revision" in dispatch and dispatch.get("plan_revision") != dispatch_plan_revision:
        errors.append("plan_revision")
    if "state_revision" in dispatch and dispatch.get("state_revision") != _dispatch_state_revision(dispatch):
        errors.append("state_revision")
    if before_execution and anchor["status"] == "missing" and (
        task.get("hermes_phase") != "planning"
        or dispatch.get("role") not in {"planner", "researcher"}
    ):
        raise DispatchError(
            "plan_not_validated",
            "formal execution or review requires closure.py validate and a plan anchor",
        )
    if anchor["status"] == "clean" and (
        dispatch.get("plan_anchor_id") != anchor["id"]
        or dispatch.get("plan_anchor_hash") != anchor["hash"]
    ):
        raise DispatchError("stale_dispatch", "dispatch plan anchor does not match the approved plan")
    try:
        parent_job_id = _normalize_optional_text(dispatch.get("parent_job_id"))
        if dispatch.get("parent_job_id") != parent_job_id:
            errors.append("parent_job_id")
        _validate_parent_job(
            task_dir,
            task,
            repo_root,
            job_id=str(dispatch.get("job_id") or ""),
            role=str(dispatch.get("role") or ""),
            profile=str(dispatch.get("profile") or ""),
            work_package=_normalize_optional_text(dispatch.get("work_package")),
            parent_job_id=parent_job_id,
        )
    except DispatchError as exc:
        errors.append(exc.code)
    if dispatch.get("allowed_refs") != dispatch.get("refs"):
        errors.append("allowed_refs")
    if dispatch.get("forbidden") != dispatch.get("forbidden_files"):
        errors.append("forbidden")
    if dispatch.get("constraints") != closure_constraints(task):
        errors.append("constraints")
    try:
        normalized = normalize_role_profile(
            dispatch.get("role"),
            dispatch.get("profile"),
            context=str(dispatch.get("objective") or ""),
            for_write=True,
        )
        if normalized.role != dispatch.get("role") or normalized.profile != dispatch.get("profile"):
            errors.append("role_profile")
    except RoleProfileError:
        errors.append("role_profile")
    try:
        handoff_writer = _is_handoff_writer(
            task_dir,
            repo_root,
            str(dispatch.get("role") or ""),
            str(dispatch.get("profile") or ""),
            dispatch.get("work_package"),
            _string_list(dispatch.get("allowed_files")),
        )
        if dispatch.get("handoff_writer") is not handoff_writer:
            errors.append("handoff_writer")
        _validate_handoff_file_boundary(
            task_dir,
            repo_root,
            _string_list(dispatch.get("allowed_files")),
            handoff_writer,
        )
        _validate_role_write_scope(
            task_dir,
            repo_root,
            str(dispatch.get("role") or ""),
            _string_list(dispatch.get("allowed_files")),
        )
        _validate_work_package(
            task,
            str(dispatch.get("role") or ""),
            dispatch.get("work_package"),
            allow_task_handoff=handoff_writer,
        )
    except DispatchError as exc:
        errors.append(exc.code)
    try:
        explicit_source = dispatch.get("explicit_refs", dispatch.get("refs"))
        expected_merged_refs, expected_explicit_refs, expected_automatic_refs = _merged_dispatch_refs(
            task,
            explicit_source,
            task_dir,
            repo_root,
            str(dispatch.get("role") or ""),
            str(dispatch.get("profile") or ""),
        )
        expected_refs = _normalize_refs(
            task_dir,
            repo_root,
            expected_merged_refs,
            str(dispatch.get("role") or ""),
        )
        if expected_refs != dispatch.get("refs"):
            errors.append("refs")
        if "explicit_refs" in dispatch and dispatch.get("explicit_refs") != expected_explicit_refs:
            errors.append("explicit_refs")
        if "automatic_refs" in dispatch and dispatch.get("automatic_refs") != expected_automatic_refs:
            errors.append("automatic_refs")
    except DispatchError as exc:
        errors.append(exc.code)
    if _is_legacy_dispatch(dispatch):
        body = dispatch.get("body")
        if not isinstance(body, str) or not body.strip():
            errors.append("body")
        else:
            try:
                _check_sensitive_text(body, "dispatch body")
                if ABSOLUTE_USER_PATH_RE.search(body):
                    errors.append("absolute_user_path")
            except DispatchError as exc:
                errors.append(exc.code)
    else:
        try:
            expected_body = build_canonical_prompt({**dispatch, "body": None, "audit": None})
            if dispatch.get("body") != expected_body:
                errors.append("body_not_canonical")
        except DispatchError as exc:
            errors.append(exc.code)
    if errors:
        raise DispatchError("invalid_dispatch", "dispatch validation failed", sorted(set(errors)))
    return []


def prepare_dispatch_for_agent(
    task_dir: Path,
    task: dict[str, Any],
    repo_root: Path,
    job_id: str,
    *,
    platform: str,
    role: str | None = None,
    hook_active: bool = True,
    host_session_id: str | None = None,
    tool_call_id: str | None = None,
) -> dict[str, Any]:
    if hook_active and not host_session_id:
        raise DispatchError("agent_binding_missing", "agent launch is missing its host session")
    current = read_json(task_dir / "task.json")
    if not isinstance(current, dict):
        raise DispatchError("missing_task", "task state is unavailable")
    mode = str(current.get("closure_mode") or "lean")
    task_id = str(current.get("id") or task_dir.name)
    if hook_active:
        record_firewall_heartbeat(
            repo_root,
            platform,
            "hooks",
            task_id=task_id,
            job_id=job_id,
            session_id=host_session_id,
        )
    gate_errors, _ = closure_mode_gate(
        repo_root,
        mode,
        platform=platform,
        mechanism="hooks" if hook_active else None,
        task_id=task_id,
        job_id=job_id,
        session_id=host_session_id if hook_active else None,
    )
    if gate_errors:
        raise DispatchError("firewall_unavailable", gate_errors[0], gate_errors)
    normalized_tool_call_id = _normalize_optional_text(tool_call_id)
    with task_state_lock(task_dir):
        current = read_json(task_dir / "task.json")
        if not isinstance(current, dict):
            raise DispatchError("missing_task", "task state is unavailable")
        dispatch = load_dispatch(task_dir, job_id)
        validate_dispatch(task_dir, current, dispatch, repo_root)
        launch_status = str(dispatch.get("status") or "")
        if launch_status not in {"validated", "running"}:
            raise DispatchError(
                "dispatch_not_launchable",
                f"dispatch status {launch_status or 'unknown'} cannot be launched",
            )
        if launch_status == "running":
            if dispatch.get("agent_id"):
                raise DispatchError(
                    "dispatch_already_bound",
                    "running dispatch is already bound to an agent",
                )
            existing_platform = dispatch.get("platform")
            if existing_platform and existing_platform != platform:
                raise DispatchError(
                    "dispatch_platform_mismatch",
                    "running dispatch is reserved for another platform",
                )
            existing_host_session = dispatch.get("host_session_id")
            if not hook_active:
                raise DispatchError(
                    "dispatch_already_running",
                    "dispatch is already reserved for agent launch",
                )
            if existing_host_session and existing_host_session != host_session_id:
                raise DispatchError(
                    "agent_binding_mismatch",
                    "running dispatch is reserved for another host session",
                )
            if existing_host_session:
                existing_tool_call_id = _normalize_optional_text(
                    dispatch.get("launch_tool_call_id"),
                )
                if (
                    existing_tool_call_id
                    and normalized_tool_call_id == existing_tool_call_id
                ):
                    task.clear()
                    task.update(current)
                    return dispatch
                if dispatch.get("launch_without_tool_call_id") is True:
                    raise DispatchError(
                        "dispatch_already_running",
                        "dispatch launch without a tool call id cannot be retried",
                    )
                raise DispatchError(
                    "dispatch_already_running",
                    "dispatch launch retry does not match the original tool call",
                )
            if dispatch.get("started_via") != "cli" or dispatch.get("host_attached_at"):
                raise DispatchError(
                    "dispatch_already_running",
                    "running dispatch cannot attach another host session",
                )
        if platform in closure_constraints(current)["excluded_platforms"]:
            raise DispatchError("excluded_platform", f"{platform} is excluded by task constraints")
        if role and dispatch.get("role") != role:
            raise DispatchError("role_mismatch", "Agent role does not match validated dispatch")
        if platform == "codex":
            for candidate_path in dispatch_dir(task_dir).glob("*.dispatch.json"):
                candidate = read_json(candidate_path)
                if not isinstance(candidate, dict) or candidate.get("job_id") == job_id:
                    continue
                if (
                    candidate.get("platform") == "codex"
                    and candidate.get("status") == "running"
                    and not candidate.get("agent_id")
                    and candidate.get("codex_agent_type", "default") == "default"
                ):
                    raise DispatchError(
                        "agent_binding_ambiguous",
                        "another unbound Codex default-agent reservation is already running",
                    )
        if launch_status == "validated":
            transition_dispatch(dispatch, "start")
            dispatch["started_via"] = "hook" if hook_active else "cli"
            dispatch["launch_count"] = 1
            dispatch["started_at"] = now_utc()
        else:
            dispatch["host_attached_at"] = now_utc()
        dispatch["platform"] = platform
        dispatch["host_session_id"] = host_session_id
        dispatch["launch_tool_call_id"] = normalized_tool_call_id
        dispatch["launch_without_tool_call_id"] = normalized_tool_call_id is None
        if platform == "codex":
            dispatch["agent_task_name"] = canonical_agent_task_name(dispatch)
            dispatch["codex_agent_type"] = "default"
            dispatch["runtime_binding_contract"] = RUNTIME_BINDING_CONTRACT_VERSION
        dispatch["launch_plan_revision"] = _dispatch_plan_revision(dispatch)
        dispatch["launch_state_revision"] = _state_revision(current)
        _write_task_runtime_json(task_dir, dispatch_path(task_dir, job_id), dispatch)
        _append_dispatch_audit(task_dir, dispatch, "dispatch_started" if launch_status == "validated" else "dispatch_host_attached", "allowed", {
            **_dispatch_body_metrics(dispatch, str(dispatch.get("body") or "")),
            "ref_count": len(dispatch.get("refs") or []),
            "explicit_ref_count": len(dispatch.get("explicit_refs") or []),
            "automatic_ref_count": len(dispatch.get("automatic_refs") or []),
            "tool_call_id_present": normalized_tool_call_id is not None,
        })
        task.clear()
        task.update(current)
    return dispatch


def build_canonical_prompt(dispatch: dict[str, Any]) -> str:
    refs = _string_list(dispatch.get("refs"))
    raw_constraints = dispatch.get("constraints")
    constraints: dict[str, Any] = raw_constraints if isinstance(raw_constraints, dict) else {}
    verification_level = constraints.get("validation_level", "targeted")
    excluded_platforms = _string_list(constraints.get("excluded_platforms"))
    excluded_paths = _string_list(constraints.get("excluded_paths"))
    lines = [
        "Hermes Agent Context Firewall dispatch",
        f"job_id: {dispatch.get('job_id')}",
        f"task: {dispatch.get('task_path')} @ plan revision {_dispatch_plan_revision(dispatch)}",
        "plan_anchor: " + (
            f"{dispatch.get('plan_anchor_id')} @ {dispatch.get('plan_anchor_hash')}"
            if dispatch.get("plan_anchor_id") and dispatch.get("plan_anchor_hash")
            else "legacy-unanchored"
        ),
        f"role: {dispatch.get('role')}:{dispatch.get('profile')}",
        f"work_package: {dispatch.get('work_package') or 'null'}",
        f"parent_job_id: {dispatch.get('parent_job_id') or 'null'}",
        f"objective: {dispatch.get('objective')}",
        "refs: " + (", ".join(refs) if refs else "none"),
        "allowed_files: " + (", ".join(_string_list(dispatch.get("allowed_files"))) or "none"),
        "forbidden_files: " + (", ".join(_string_list(dispatch.get("forbidden_files"))) or "none"),
        "verification_level: " + str(verification_level),
        "excluded_platforms: " + (", ".join(excluded_platforms) or "none"),
        "excluded_paths: " + (", ".join(excluded_paths) or "none"),
        "Read only these refs unless the objective names a deterministic ledger check.",
        "For targeted verification, run only the current work package's directed check and record basic evidence; do not claim completion from chat.",
        "Do not include logs, diffs, search history, tool traces, secrets, or absolute user paths.",
        "Return exactly one JSON object with: schema, job_id, task_revision, role, profile, parent_job_id when present, status(success|failure|blocked), conclusion, evidence_refs, artifact_refs, changed_files, verification, risks, uncertainties, next_action.",
        (
            f"Use schema=\"{RESULT_SCHEMA}\", job_id=\"{dispatch.get('job_id')}\", "
            f"task_revision={dispatch.get('task_revision')}, role=\"{dispatch.get('role')}\", "
            f"profile=\"{dispatch.get('profile')}\"."
        ),
        "verification may contain only status, run_refs, and commands; run_refs and commands are arrays of strings.",
        "evidence_refs, artifact_refs, and verification.run_refs contain existing ledger IDs only; use [] when none are registered. Put repository-relative file paths only in changed_files.",
        f"conclusion must be <= {MAX_CONCLUSION_CHARS} characters; uncertainties is required.",
    ]
    if dispatch.get("blind_review"):
        lines.append("Blind review: do not read coder/runner explanations or worker result prose; judge current artifacts and ledgers only.")
    if dispatch.get("role") == "researcher":
        lines.append(
            "Researcher writes are limited to allowed_files under this task's research/ or hermes/research/ directories; do not modify code, runs, results, claims, approvals, or task state."
        )
    if dispatch.get("handoff_writer"):
        lines.append(
            "Handoff writer: run closure.py handoff for this task. Do not edit task state or other files; report HANDOFF.md as the only changed file."
        )
    body = "\n".join(lines)
    _check_sensitive_text(body, "dispatch body")
    if ABSOLUTE_USER_PATH_RE.search(body):
        raise DispatchError("absolute_user_path", "dispatch body contains an absolute user path")
    metrics = _dispatch_body_metrics(dispatch, body)
    if metrics["readable_body_chars"] > MAX_DISPATCH_BODY_CHARS:
        raise DispatchError(
            "dispatch_too_long",
            f"dispatch objective exceeds {MAX_DISPATCH_BODY_CHARS} characters",
            _dispatch_metric_details(metrics),
        )
    return body


def accept_result_text(
    task_dir: Path,
    task: dict[str, Any],
    repo_root: Path,
    job_id: str,
    raw_text: str,
    result_call_id: str | None = None,
) -> dict[str, Any]:
    dispatch = load_dispatch(task_dir, job_id)
    _store_raw_trace(repo_root, task_dir, job_id, raw_text, "agent_result")
    error: DispatchError | None = None
    invalid_result = False
    sanitized: dict[str, Any] | None = None
    try:
        with task_state_lock(task_dir):
            current = read_json(task_dir / "task.json")
            current_dispatch = read_json(dispatch_path(task_dir, job_id))
            if not isinstance(current, dict) or not isinstance(current_dispatch, dict):
                raise DispatchError("state_confirmation_failed", "cannot reload result state")
            dispatch = current_dispatch
            stored = load_sanitized_result(task_dir, job_id)
            normalized_result_call_id = _normalize_optional_text(result_call_id)
            stored_result_call_id = _normalize_optional_text(
                (stored or {}).get("result_call_id") or dispatch.get("result_call_id"),
            )
            store_result_call_id = bool(
                stored is not None
                and normalized_result_call_id
                and not _normalize_optional_text(stored.get("result_call_id"))
            )
            if (
                normalized_result_call_id
                and stored_result_call_id
                and normalized_result_call_id != stored_result_call_id
            ):
                raise DispatchError(
                    "result_call_mismatch",
                    "result retry does not match the original result call",
                )
            current_status = str(dispatch.get("status") or "")
            terminal_recovery = False
            if current_status in {"confirmed", "failed"}:
                if stored is None:
                    raise DispatchError(
                        "dispatch_not_accepting_result",
                        "terminal dispatch has no registered result to retry",
                    )
                try:
                    result = validate_result_envelope(
                        task_dir,
                        current,
                        dispatch,
                        raw_text,
                        repo_root,
                    )
                except DispatchError as exc:
                    raise DispatchError(
                        "result_conflict",
                        "a validated result is already stored for this job",
                    ) from exc
                candidate = _sanitized_result(dispatch, result, raw_text)
                if _result_identity(stored) != _result_identity(candidate):
                    raise DispatchError(
                        "result_conflict",
                        "a different validated result is already stored for this job",
                    )
                if _task_confirms_dispatch(current, dispatch):
                    task.clear()
                    task.update(current)
                    return stored
                sanitized = stored
                terminal_recovery = True
            if current_status in TERMINAL_DISPATCH_STATUSES:
                if not terminal_recovery:
                    raise DispatchError(
                        "dispatch_not_accepting_result",
                        f"dispatch status {current_status} cannot accept a result",
                    )
            if not terminal_recovery:
                try:
                    result = validate_result_envelope(
                        task_dir,
                        current,
                        dispatch,
                        raw_text,
                        repo_root,
                    )
                except DispatchError as exc:
                    if stored is not None:
                        raise DispatchError(
                            "result_conflict",
                            "a validated result is already stored for this job",
                        ) from exc
                    invalid_result = True
                    raise
                candidate = _sanitized_result(dispatch, result, raw_text)
                if stored is not None and _result_identity(stored) != _result_identity(candidate):
                    raise DispatchError(
                        "result_conflict",
                        "a different validated result is already stored for this job",
                    )
                sanitized = stored or candidate
            if sanitized is None:
                raise DispatchError(
                    "state_confirmation_failed",
                    "result validation produced no sanitized envelope",
                )
            if normalized_result_call_id:
                sanitized["result_call_id"] = normalized_result_call_id

            already_confirmed = _task_confirms_dispatch(current, dispatch)
            if not already_confirmed:
                validate_dispatch(task_dir, current, dispatch, repo_root)
                if stored is None or store_result_call_id:
                    _write_task_runtime_json(task_dir, result_path(task_dir, job_id), sanitized)
                _append_worker_result(task_dir, dispatch, sanitized)
                updated_task = deepcopy(current)
                _apply_result_state(updated_task, dispatch, sanitized)
                save_task(task_dir, updated_task, lock_held=True)
                current = updated_task
            else:
                if stored is None or store_result_call_id:
                    _write_task_runtime_json(task_dir, result_path(task_dir, job_id), sanitized)
                _append_worker_result(task_dir, dispatch, sanitized)

            if dispatch.get("handoff_writer") and sanitized["status"] == "success":
                write_handoff(
                    task_dir,
                    current,
                    repo_root,
                    additional_changed_files=_string_list(sanitized.get("changed_files")),
                )

            confirmed_revision = dispatch.get("confirmed_state_revision")
            if not isinstance(confirmed_revision, int) or isinstance(confirmed_revision, bool):
                confirmed_revision = _state_revision(current)
            if not terminal_recovery:
                transition_dispatch(
                    dispatch,
                    "result_confirmed",
                    result_status=str(sanitized["status"]),
                )
            dispatch["confirmed_state_revision"] = confirmed_revision
            dispatch["confirmed_revision"] = confirmed_revision
            dispatch["confirmed_at"] = dispatch.get("confirmed_at") or now_utc()
            dispatch["result_sha256"] = _result_identity(sanitized)
            if normalized_result_call_id:
                dispatch["result_call_id"] = normalized_result_call_id
                dispatch["result_without_call_id"] = False
            elif "result_without_call_id" not in dispatch:
                dispatch["result_without_call_id"] = True
            _write_task_runtime_json(task_dir, dispatch_path(task_dir, job_id), dispatch)
            _append_dispatch_audit(
                task_dir,
                dispatch,
                "result_confirmed",
                "allowed",
                {
                    **sanitized["audit"]["metrics"],
                    "result_sha256": _result_identity(sanitized),
                },
            )
            task.clear()
            task.update(current)
    except DispatchError as exc:
        error = exc
    except (ClosureError, OSError) as exc:
        raise DispatchError(
            "state_confirmation_failed",
            "result convergence failed and can be retried safely",
        ) from exc

    if error is not None:
        if error.code in {"stale_dispatch", "missing_dispatch"}:
            try:
                mark_dispatch_stale(task_dir, job_id, error.code)
            except DispatchError:
                pass
        elif invalid_result:
            _record_invalid_result(task_dir, task, dispatch, error)
        raise error
    if sanitized is None:
        raise DispatchError("state_confirmation_failed", "result convergence produced no stored result")
    return sanitized


def _result_identity(result: dict[str, Any]) -> str:
    """Return the semantic result hash, excluding recovery-only audit metadata."""
    return _stable_hash(result, {"audit", "result_call_id"})


def dispatch_result_converged(task: dict[str, Any], dispatch: dict[str, Any]) -> bool:
    """Return whether the validated result is reflected in task/package state."""
    return _task_confirms_dispatch(task, dispatch)


def _task_confirms_dispatch(task: dict[str, Any], dispatch: dict[str, Any]) -> bool:
    job_id = str(dispatch.get("job_id"))
    if job_id in _string_list(task.get("confirmed_dispatches")):
        return True
    package_id = dispatch.get("work_package")
    if not package_id:
        return False
    try:
        package = package_by_id(task, str(package_id))
    except ClosureError:
        return False
    return job_id in _string_list(package.get("confirmed_dispatches"))


def validate_result_envelope(
    task_dir: Path,
    task: dict[str, Any],
    dispatch: dict[str, Any],
    raw_text: str,
    repo_root: Path,
) -> dict[str, Any]:
    if len(raw_text) > MAX_RAW_RESULT_CHARS:
        raise DispatchError("result_too_long", "result exceeds the raw envelope limit")
    if len(raw_text.splitlines()) > MAX_RESULT_LINES:
        raise DispatchError("long_log", "result contains too many lines")
    _check_sensitive_text(raw_text, "result")
    if ABSOLUTE_USER_PATH_RE.search(raw_text):
        raise DispatchError("absolute_user_path", "result contains an absolute user path")
    for code, pattern in TRACE_FEATURES:
        if pattern.search(raw_text):
            raise DispatchError(code, f"result contains forbidden {code} content")
    if _looks_like_log(raw_text):
        raise DispatchError("long_log", "result resembles a log stream")
    try:
        value = json.loads(raw_text.strip())
    except json.JSONDecodeError as exc:
        raise DispatchError("invalid_json", "result must be exactly one JSON object") from exc
    if not isinstance(value, dict):
        raise DispatchError("invalid_json", "result must be a JSON object")
    unknown = sorted(set(value) - RESULT_FIELDS)
    if unknown:
        raise DispatchError("unknown_result_fields", "result contains unsupported fields", unknown)
    required = {
        "schema",
        "job_id",
        "task_revision",
        "role",
        "profile",
        "status",
        "conclusion",
        "uncertainties",
        "changed_files",
        "evidence_refs",
        "artifact_refs",
        "verification",
        "risks",
        "next_action",
    }
    missing = sorted(required - set(value))
    if missing:
        raise DispatchError("missing_result_fields", "result is missing required fields", missing)
    if value.get("job_id") != dispatch.get("job_id"):
        raise DispatchError("job_mismatch", "result job_id does not match dispatch")
    if value.get("schema") != RESULT_SCHEMA:
        raise DispatchError("result_schema_mismatch", "result schema does not match the canonical envelope")
    if value.get("task_revision") != dispatch.get("task_revision", dispatch.get("hermes_revision")):
        raise DispatchError("result_revision_mismatch", "result task_revision does not match dispatch")
    if "plan_revision" in value and value.get("plan_revision") != _dispatch_plan_revision(dispatch):
        raise DispatchError("result_revision_mismatch", "result plan_revision does not match dispatch")
    if "state_revision" in value and value.get("state_revision") != _dispatch_state_revision(dispatch):
        raise DispatchError("result_revision_mismatch", "result state_revision does not match dispatch")
    if value.get("role") != dispatch.get("role") or value.get("profile") != dispatch.get("profile"):
        raise DispatchError("result_role_mismatch", "result role/profile does not match dispatch")
    result_parent_job_id = _normalize_optional_text(value.get("parent_job_id"))
    dispatch_parent_job_id = _normalize_optional_text(dispatch.get("parent_job_id"))
    if "parent_job_id" in value and result_parent_job_id != dispatch_parent_job_id:
        raise DispatchError("result_parent_mismatch", "result parent_job_id does not match dispatch")
    if value.get("status") not in {"success", "failure", "blocked"}:
        raise DispatchError("invalid_result_status", "status must be success, failure, or blocked")
    conclusion = _required_text(value.get("conclusion"), "conclusion")
    if len(conclusion) > MAX_CONCLUSION_CHARS:
        raise DispatchError("conclusion_too_long", "conclusion exceeds 1200 characters")
    if _looks_like_log(conclusion):
        raise DispatchError("long_log", "conclusion resembles a log stream")
    for code, pattern in TRACE_FEATURES:
        if pattern.search(conclusion):
            raise DispatchError(code, f"conclusion contains forbidden {code} content")
    uncertainties = _bounded_string_list(value.get("uncertainties"), "uncertainties", 12, 300)
    changed_files = _bounded_string_list(value.get("changed_files"), "changed_files", 30, 240)
    evidence_refs = _bounded_string_list(value.get("evidence_refs"), "evidence_refs", 30, 160)
    artifact_refs = _bounded_string_list(value.get("artifact_refs", []), "artifact_refs", 30, 160)
    verification = value.get("verification")
    if not isinstance(verification, dict):
        raise DispatchError("invalid_result_field", "verification must be an object")
    _validate_dispatch_payload(verification)
    run_refs = _bounded_string_list(
        verification.get("run_refs", value.get("run_refs", [])),
        "verification.run_refs",
        30,
        160,
    )
    risk_flags = _bounded_string_list(value.get("risks"), "risks", 12, 300)
    decision_requests = _bounded_string_list(value.get("decision_requests", []), "decision_requests", 12, 300)
    next_action = _normalize_optional_text(value.get("next_action")) or "Confirm the result against current task state."
    if len(next_action) > 300:
        raise DispatchError("next_action_too_long", "next_action exceeds 300 characters")
    for path in changed_files:
        _validate_relative_path(path, "changed_files")
    if not _changes_allowed(changed_files, dispatch):
        raise DispatchError("unauthorized_changes", "changed_files violate dispatch permissions")
    role = str(dispatch.get("role") or "")
    profile = str(dispatch.get("profile") or "")
    if role == "runner" and evidence_refs:
        raise DispatchError("runner_evidence_forbidden", "runner results cannot accept evidence_refs")
    _validate_fact_refs(task_dir, role, value.get("status"), evidence_refs, artifact_refs, run_refs)
    judgment = value.get("review_judgment")
    if role == "reviewer" and profile in {"evidence", "claim"}:
        if not isinstance(judgment, dict) or judgment.get("state") not in {
            "proposed",
            "needs_changes",
            "insufficient",
        }:
            raise DispatchError(
                "review_authority_violation",
                "evidence/claim review requires a proposed review_judgment",
            )
    if _contains_close_or_approval_authority(value):
        raise DispatchError(
            "decision_authority_violation",
            "agent results cannot close tasks or create human approval",
        )
    return {
        "schema": RESULT_SCHEMA,
        "schema_version": RESULT_SCHEMA,
        "job_id": value["job_id"],
        "plan_revision": _dispatch_plan_revision(dispatch),
        "state_revision": _dispatch_state_revision(dispatch),
        "task_revision": value["task_revision"],
        "role": value["role"],
        "profile": value["profile"],
        "parent_job_id": dispatch_parent_job_id,
        "status": value["status"],
        "conclusion": conclusion,
        "uncertainties": uncertainties,
        "changed_files": changed_files,
        "evidence_refs": evidence_refs,
        "artifact_refs": artifact_refs,
        "run_refs": run_refs,
        "verification": {**verification, "run_refs": run_refs},
        "risks": risk_flags,
        "risk_flags": risk_flags,
        "next_action": next_action,
        "review_judgment": judgment,
        "decision_requests": decision_requests,
    }


def load_sanitized_result(task_dir: Path, job_id: str) -> dict[str, Any] | None:
    path = result_path(task_dir, job_id)
    if task_dir.is_symlink() or path_has_symlink(path, task_dir):
        raise DispatchError("symlink_path", "result path crosses a symlink")
    value = read_json(path)
    return value if isinstance(value, dict) else None


def sanitized_summary(task_dir: Path, job_id: str) -> dict[str, Any]:
    dispatch = load_dispatch(task_dir, job_id)
    result = load_sanitized_result(task_dir, job_id)
    if result is not None:
        return {
            field: result.get(field)
            for field in (
                "schema",
                "job_id",
                "plan_revision",
                "state_revision",
                "task_revision",
                "role",
                "profile",
                "parent_job_id",
                "status",
                "conclusion",
                "uncertainties",
                "changed_files",
                "evidence_refs",
                "artifact_refs",
                "run_refs",
                "verification",
                "risks",
                "risk_flags",
                "next_action",
                "decision_requests",
            )
        }
    status = str(dispatch.get("status") or "unknown")
    attempts = int(dispatch.get("invalid_result_attempts") or 0)
    state_summaries = {
        "created": ("Dispatch is created and has not started.", "not_started", "Run the validated dispatch."),
        "validated": ("Dispatch is validated and has not started.", "not_started", "Run the validated dispatch."),
        "running": ("Agent is running; no result envelope has been returned.", "pending", "Wait for the bounded agent result."),
        "result_returned": ("Result envelope was returned and is awaiting apply.", "pending_apply", "Apply the validated result."),
        "rewrite_required": ("Result envelope was rejected by the context firewall.", "invalid", "Rewrite the result as the required JSON envelope."),
        "blocked": ("Dispatch is blocked after invalid or exhausted result handling.", "blocked", "Resolve or supersede the blocked dispatch."),
        "failed": ("Dispatch execution failed.", "failed", "Inspect the referenced failure record and decide whether to repair."),
        "stale": ("Dispatch is stale because the approved plan changed.", "stale", "Create a new dispatch from the current plan."),
        "superseded": ("Dispatch was superseded by a replacement.", "superseded", "Use the replacement dispatch."),
    }
    conclusion, verification_status, default_next = state_summaries.get(
        status,
        ("Dispatch has no accepted result envelope.", "unknown", "Inspect the dispatch state."),
    )
    invalid_result = status in {"rewrite_required", "blocked"} and attempts > 0
    return {
        "schema": RESULT_SCHEMA,
        "job_id": job_id,
        "plan_revision": _dispatch_plan_revision(dispatch),
        "state_revision": _dispatch_state_revision(dispatch),
        "task_revision": _dispatch_plan_revision(dispatch),
        "role": dispatch.get("role"),
        "profile": dispatch.get("profile"),
        "parent_job_id": dispatch.get("parent_job_id"),
        "status": status,
        "conclusion": conclusion,
        "uncertainties": [f"invalid_result_attempts={attempts}"] if attempts else [],
        "changed_files": [],
        "evidence_refs": [],
        "artifact_refs": [],
        "run_refs": [],
        "verification": {"status": verification_status, "run_refs": []},
        "risks": ["invalid_result_envelope"] if invalid_result else [],
        "risk_flags": ["invalid_result_envelope"] if invalid_result else [],
        "next_action": str(dispatch.get("next_action") or default_next),
        "decision_requests": [],
    }


def list_dispatches(task_dir: Path) -> list[dict[str, Any]]:
    values: list[dict[str, Any]] = []
    for path in sorted(dispatch_dir(task_dir).glob("*.dispatch.json")):
        value = read_json(path)
        if not isinstance(value, dict):
            values.append({"job_id": path.name.removesuffix(".dispatch.json"), "status": "invalid"})
            continue
        values.append({
            "job_id": value.get("job_id"),
            "role": value.get("role"),
            "profile": value.get("profile"),
            "work_package": value.get("work_package"),
            "parent_job_id": value.get("parent_job_id"),
            "plan_revision": _dispatch_plan_revision(value),
            "state_revision": _dispatch_state_revision(value),
            "hermes_revision": value.get("hermes_revision"),
            "status": value.get("status"),
            "invalid_result_attempts": value.get("invalid_result_attempts", 0),
        })
    return values


def supersede_dispatch(
    task_dir: Path,
    task: dict[str, Any],
    repo_root: Path,
    job_id: str,
    *,
    reason: str,
    replacement_job_id: str | None = None,
) -> dict[str, Any]:
    if not reason.strip():
        raise DispatchError("missing_reason", "supersede requires a reason")
    with task_state_lock(task_dir):
        current = read_json(task_dir / "task.json")
        dispatch = read_json(dispatch_path(task_dir, job_id))
        if not isinstance(current, dict) or not isinstance(dispatch, dict):
            raise DispatchError("state_confirmation_failed", "cannot reload supersede state")
        if dispatch.get("status") == "superseded":
            return dispatch
        if (
            load_sanitized_result(task_dir, job_id) is not None
            and not _task_confirms_dispatch(current, dispatch)
        ):
            raise DispatchError(
                "result_pending_convergence",
                "stored dispatch result must converge before supersede",
            )
        replacement: dict[str, Any] | None = None
        if replacement_job_id:
            replacement = load_dispatch(task_dir, replacement_job_id)
            validate_dispatch(task_dir, current, replacement, repo_root, before_execution=False)
            if replacement.get("work_package") != dispatch.get("work_package"):
                raise DispatchError("replacement_mismatch", "replacement must target the same work package")
            if replacement.get("role") != dispatch.get("role"):
                raise DispatchError("replacement_mismatch", "replacement must use the same role")
        updated = deepcopy(current)
        package_id = dispatch.get("work_package")
        if package_id:
            package = package_by_id(updated, str(package_id))
            package["dispatch_blockers"] = [
                item for item in _string_list(package.get("dispatch_blockers")) if item != job_id
            ]
            if package.get("status") == "blocked" and package.get("blocker") == f"dispatch {job_id} blocked":
                restored = str(package.pop("dispatch_blocked_from_status", "running"))
                package["status"] = restored if restored in {"running", "review"} else "running"
                package["blocker"] = None
        transition_dispatch(dispatch, "supersede", reason=reason.strip())
        dispatch["superseded_at"] = now_utc()
        dispatch["supersede_reason"] = reason.strip()
        dispatch["replacement_job_id"] = replacement_job_id
        updated["next_action"] = (
            f"Continue with replacement dispatch {replacement_job_id}."
            if replacement_job_id
            else f"Create a replacement for superseded dispatch {job_id}."
        )
        save_task(task_dir, updated, lock_held=True)
        task.clear()
        task.update(updated)
        if replacement is not None:
            replacement["plan_revision"] = _plan_revision(task)
            replacement["state_revision"] = _state_revision(task)
            replacement["task_revision"] = _plan_revision(task)
            replacement["hermes_revision"] = _state_revision(task)
            replacement["body"] = build_canonical_prompt(replacement)
            replacement["audit"] = _dispatch_audit(replacement)
            _write_task_runtime_json(
                task_dir,
                dispatch_path(task_dir, str(replacement["job_id"])),
                replacement,
            )
        _write_task_runtime_json(task_dir, dispatch_path(task_dir, job_id), dispatch)
    _append_dispatch_audit(
        task_dir,
        dispatch,
        "dispatch_superseded",
        "recorded",
        {"replacement_job_id": replacement_job_id or "", "reason": reason.strip()},
    )
    return dispatch


def result_json_schema() -> dict[str, Any]:
    string_array = {"type": "array", "items": {"type": "string"}}
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "Hermes Result Envelope",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "schema",
            "job_id",
            "task_revision",
            "role",
            "profile",
            "status",
            "conclusion",
            "uncertainties",
            "changed_files",
            "evidence_refs",
            "artifact_refs",
            "verification",
            "risks",
            "next_action",
        ],
        "properties": {
            "schema": {"type": "string", "const": RESULT_SCHEMA},
            "schema_version": {"type": "string", "const": RESULT_SCHEMA},
            "job_id": {"type": "string", "pattern": JOB_ID_RE.pattern},
            "plan_revision": {"type": "integer", "minimum": 0},
            "state_revision": {"type": "integer", "minimum": 0},
            "task_revision": {"type": "integer", "minimum": 0},
            "role": {"type": "string", "enum": ["planner", "researcher", "coder", "runner", "reviewer"]},
            "profile": {"type": "string"},
            "parent_job_id": {"type": ["string", "null"], "pattern": JOB_ID_RE.pattern},
            "status": {"type": "string", "enum": ["success", "failure", "blocked"]},
            "conclusion": {"type": "string", "maxLength": MAX_CONCLUSION_CHARS},
            "uncertainties": string_array,
            "changed_files": string_array,
            "evidence_refs": string_array,
            "artifact_refs": string_array,
            "run_refs": string_array,
            "risk_flags": string_array,
            "verification": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "status": {"type": "string"},
                    "run_refs": string_array,
                    "commands": string_array,
                },
            },
            "risks": string_array,
            "next_action": {"type": "string", "maxLength": 300},
            "review_judgment": {"type": ["object", "null"]},
            "decision_requests": string_array,
        },
    }


def _dispatch_audit(dispatch: dict[str, Any]) -> dict[str, Any]:
    body = str(dispatch.get("body") or "")
    return {
        "checks": {
            "schema": "pass",
            "revision": "pass",
            "role_profile": "pass",
            "work_package": "pass",
            "parent_job": "pass",
            "refs": "pass",
            "sensitive_content": "pass",
            "absolute_user_path": "pass",
            "length": "pass",
        },
        "metrics": {
            **_dispatch_body_metrics(dispatch, body),
            "ref_count": len(dispatch.get("refs") or []),
            "explicit_ref_count": len(dispatch.get("explicit_refs") or []),
            "automatic_ref_count": len(dispatch.get("automatic_refs") or []),
            "allowed_file_patterns": len(dispatch.get("allowed_files") or []),
            "forbidden_file_patterns": len(dispatch.get("forbidden_files") or []),
            "has_parent_job": dispatch.get("parent_job_id") is not None,
        },
        "dispatch_sha256": _stable_hash(dispatch, {"audit"}),
    }


def _dispatch_body_metrics(dispatch: dict[str, Any], body: str) -> dict[str, int]:
    """Expose only safe lengths so structured context never consumes objective budget."""
    objective_chars = len(str(dispatch.get("objective") or ""))
    refs_chars = sum(len(item) for item in _string_list(dispatch.get("refs")))
    allowed_files_chars = sum(len(item) for item in _string_list(dispatch.get("allowed_files")))
    forbidden_files_chars = sum(len(item) for item in _string_list(dispatch.get("forbidden_files")))
    structured_chars = refs_chars + allowed_files_chars + forbidden_files_chars
    return {
        "body_chars": len(body),
        "readable_body_chars": objective_chars,
        "objective_chars": objective_chars,
        "refs_chars": refs_chars,
        "allowed_files_chars": allowed_files_chars,
        "forbidden_files_chars": forbidden_files_chars,
        "fixed_protocol_chars": max(0, len(body) - objective_chars - structured_chars),
    }


def _dispatch_metric_details(metrics: dict[str, int]) -> list[str]:
    return [f"{field}={metrics[field]}" for field in (
        "readable_body_chars",
        "objective_chars",
        "refs_chars",
        "allowed_files_chars",
        "forbidden_files_chars",
        "fixed_protocol_chars",
        "body_chars",
    )]


def record_dispatch_rejection(
    task_dir: Path,
    task: dict[str, Any],
    spec: dict[str, Any],
    error: DispatchError,
) -> None:
    """Append a metadata-only rejection audit without persisting unsafe input."""
    raw_job_id = spec.get("job_id")
    job_id_text = raw_job_id.strip() if isinstance(raw_job_id, str) and raw_job_id.strip() else None
    job_id_hash = (
        hashlib.sha256(job_id_text.encode("utf-8")).hexdigest()[:16]
        if job_id_text is not None
        else None
    )
    metrics: dict[str, Any] = _dispatch_body_metrics(
        {
            "objective": spec.get("objective"),
            "refs": spec.get("refs"),
            "allowed_files": spec.get("allowed_files"),
            "forbidden_files": spec.get("forbidden_files"),
        },
        "",
    )
    metrics.update({
        "ref_count": len(_string_list(spec.get("refs"))),
        "explicit_ref_count": len(_string_list(spec.get("refs"))),
        "automatic_ref_count": 0,
        "allowed_file_patterns": len(_string_list(spec.get("allowed_files"))),
        "forbidden_file_patterns": len(_string_list(spec.get("forbidden_files"))),
        "error_code": error.code if re.fullmatch(r"[a-z_]+", error.code) else "rejected",
    })
    source = f"dispatch_rejected:{job_id_hash or 'unknown'}:{now_utc()}"
    _append_jsonl(task_dir / "hermes" / "dispatch_audit.jsonl", {
        "type": "dispatch_audit",
        "id": f"da-{hashlib.sha256(source.encode()).hexdigest()[:16]}",
        "timestamp": now_utc(),
        "job_id": None,
        "job_id_hash": job_id_hash,
        "plan_revision": _plan_revision(task),
        "state_revision": _state_revision(task),
        "task_revision": _plan_revision(task),
        "hermes_revision": _state_revision(task),
        "event": "dispatch_rejected",
        "decision": "blocked",
        "metrics": metrics,
    })


def _sanitized_result(
    dispatch: dict[str, Any],
    result: dict[str, Any],
    raw_text: str,
) -> dict[str, Any]:
    sanitized = dict(result)
    sanitized["schema"] = RESULT_SCHEMA
    sanitized["plan_revision"] = _dispatch_plan_revision(dispatch)
    sanitized["state_revision"] = _dispatch_state_revision(dispatch)
    sanitized["task_revision"] = _dispatch_plan_revision(dispatch)
    sanitized["dispatch_revision"] = _dispatch_plan_revision(dispatch)
    sanitized["dispatch_state_revision"] = _dispatch_state_revision(dispatch)
    sanitized["role"] = dispatch.get("role")
    sanitized["profile"] = dispatch.get("profile")
    sanitized["parent_job_id"] = dispatch.get("parent_job_id")
    sanitized["work_package"] = dispatch.get("work_package")
    verification = dict(result.get("verification") or {})
    verification["run_refs"] = list(result.get("run_refs") or [])
    verification.setdefault(
        "status",
        "passed" if result.get("status") == "success" and result.get("run_refs") else "not_recorded",
    )
    sanitized["verification"] = verification
    sanitized["risks"] = list(result.get("risk_flags") or [])
    sanitized["confirmed"] = True
    sanitized["audit"] = {
        "checks": {
            "json": "pass",
            "schema": "pass",
            "length": "pass",
            "trace_filter": "pass",
            "sensitive_content": "pass",
            "permissions": "pass",
            "fact_authority": "pass",
        },
        "metrics": {
            "raw_chars": len(raw_text),
            "conclusion_chars": len(result["conclusion"]),
            "uncertainty_count": len(result["uncertainties"]),
            "changed_file_count": len(result["changed_files"]),
            "evidence_ref_count": len(result["evidence_refs"]),
            "artifact_ref_count": len(result["artifact_refs"]),
            "run_ref_count": len(result["run_refs"]),
        },
        "raw_trace_stored": True,
    }
    sanitized["audit"]["result_sha256"] = _stable_hash(sanitized, {"audit"})
    return sanitized


def _record_invalid_result(
    task_dir: Path,
    task: dict[str, Any],
    dispatch: dict[str, Any],
    error: DispatchError,
) -> None:
    with task_state_lock(task_dir):
        current_task = read_json(task_dir / "task.json")
        current_dispatch = read_json(dispatch_path(task_dir, str(dispatch["job_id"])))
        if not isinstance(current_task, dict) or not isinstance(current_dispatch, dict):
            raise DispatchError("state_confirmation_failed", "cannot reload invalid-result state")
        # An invalid envelope can finish validation just before a sibling process
        # confirms a valid result. Never let that delayed rejection undo confirmed work.
        if (
            load_sanitized_result(task_dir, str(dispatch["job_id"])) is not None
            or _task_confirms_dispatch(current_task, current_dispatch)
        ):
            _append_dispatch_audit(task_dir, current_dispatch, "result_rejected", "ignored", {
                "error_code": error.code,
                "reason": "result_already_confirmed",
            })
            return
        if current_dispatch.get("status") in TERMINAL_DISPATCH_STATUSES:
            _append_dispatch_audit(task_dir, current_dispatch, "result_rejected", "ignored", {
                "error_code": error.code,
                "reason": "dispatch_terminal",
            })
            return
        attempts = int(current_dispatch.get("invalid_result_attempts") or 0) + 1
        current_dispatch["invalid_result_attempts"] = attempts
        current_dispatch["last_result_error"] = error.code
        current_dispatch["last_result_error_at"] = now_utc()
        if attempts >= MAX_INVALID_RESULTS:
            transition_dispatch(
                current_dispatch,
                "result_rejected",
                result_status="blocked",
                reason="invalid_result_limit",
            )
            current_dispatch["next_action"] = "Create a replacement dispatch after resolving the result-envelope failure."
            updated = deepcopy(current_task)
            package_id = current_dispatch.get("work_package")
            if package_id:
                package = package_by_id(updated, str(package_id))
                blockers = _string_list(package.get("dispatch_blockers"))
                if current_dispatch["job_id"] not in blockers:
                    blockers.append(current_dispatch["job_id"])
                package["dispatch_blockers"] = blockers
                if package.get("status") not in {"done", "deferred", "waived", "blocked"}:
                    package["dispatch_blocked_from_status"] = package.get("status")
                    package["status"] = "blocked"
                    package["blocker"] = f"dispatch {current_dispatch['job_id']} blocked"
            updated["next_action"] = f"Resolve blocked dispatch {current_dispatch['job_id']}; do not complete the package from chat output."
            save_task(task_dir, updated, lock_held=True)
            task.clear()
            task.update(updated)
        else:
            transition_dispatch(current_dispatch, "result_rejected")
            current_dispatch["next_action"] = "Return only the required JSON result envelope."
        dispatch.clear()
        dispatch.update(current_dispatch)
        _write_task_runtime_json(
            task_dir,
            dispatch_path(task_dir, str(dispatch["job_id"])),
            dispatch,
        )
        _append_dispatch_audit(task_dir, dispatch, "result_rejected", "blocked", {
            "invalid_attempt": attempts,
            "error_code": error.code,
        })


def _apply_result_state(
    task: dict[str, Any],
    dispatch: dict[str, Any],
    result: dict[str, Any],
) -> None:
    job_id = str(dispatch["job_id"])
    task_confirmed = _string_list(task.get("confirmed_dispatches"))
    if job_id not in task_confirmed:
        task_confirmed.append(job_id)
    task["confirmed_dispatches"] = task_confirmed
    package_id = dispatch.get("work_package")
    if package_id:
        package = package_by_id(task, str(package_id))
        completed = _string_list(package.get("confirmed_dispatches"))
        if job_id not in completed:
            completed.append(job_id)
        package["confirmed_dispatches"] = completed
        package["dispatch_blockers"] = [
            item for item in _string_list(package.get("dispatch_blockers")) if item != job_id
        ]
    if result["status"] == "success":
        if dispatch.get("role") == "coder":
            task["next_action"] = f"Review confirmed coder result {job_id}, then run package-check."
        elif dispatch.get("role") == "runner":
            task["next_action"] = f"Review run records for {job_id}; evidence must come from ledgers, not runner success."
        elif dispatch.get("role") == "reviewer":
            task["next_action"] = f"Resolve reviewer judgment from {job_id} against current artifacts and ledgers."
        else:
            task["next_action"] = f"Confirm {job_id} against current task state before the next dispatch."
    else:
        if package_id:
            package = package_by_id(task, str(package_id))
            blockers = _string_list(package.get("dispatch_blockers"))
            if job_id not in blockers:
                blockers.append(job_id)
            package["dispatch_blockers"] = blockers
            if package.get("status") not in {"done", "deferred", "waived", "blocked"}:
                package["dispatch_blocked_from_status"] = package.get("status")
                package["status"] = "blocked"
                package["blocker"] = f"dispatch {job_id} blocked"
        task["next_action"] = f"Resolve failed dispatch {job_id}; keep the current package open."


def _apply_failed_execution_state(
    task_dir: Path,
    task: dict[str, Any],
    dispatch: dict[str, Any],
    message: str,
) -> None:
    updated = deepcopy(task)
    updated["next_action"] = f"Resolve failed dispatch {dispatch['job_id']}: {message}"
    package_id = dispatch.get("work_package")
    if package_id:
        package = package_by_id(updated, str(package_id))
        blockers = _string_list(package.get("dispatch_blockers"))
        if dispatch["job_id"] not in blockers:
            blockers.append(dispatch["job_id"])
        package["dispatch_blockers"] = blockers
        if package.get("status") not in {"done", "deferred", "waived", "blocked"}:
            package["dispatch_blocked_from_status"] = package.get("status")
            package["status"] = "blocked"
            package["blocker"] = f"dispatch {dispatch['job_id']} blocked"
    save_task(task_dir, updated)
    task.clear()
    task.update(updated)


def _append_worker_task_card(task_dir: Path, dispatch: dict[str, Any]) -> None:
    record = {
        "type": "task_card",
        "id": f"tc-{dispatch['job_id']}",
        "timestamp": dispatch["created_at"],
        "job_id": dispatch["job_id"],
        "role": dispatch["role"],
        "profile": dispatch["profile"],
        "objective": dispatch["objective"],
        "work_package": dispatch["work_package"],
        "parent_job_id": dispatch["parent_job_id"],
        "plan_revision": _dispatch_plan_revision(dispatch),
        "state_revision": _dispatch_state_revision(dispatch),
        "task_revision": _dispatch_plan_revision(dispatch),
        "hermes_revision": dispatch["hermes_revision"],
        "worktree_id": dispatch["worktree_id"],
        "status": "queued",
        "allowed_files": dispatch["allowed_files"],
        "forbidden_files": dispatch["forbidden_files"],
        "heartbeat_interval": dispatch["heartbeat_interval"],
        "timeout_at": dispatch["timeout_at"],
        "checkpoint": "not-started",
        "resume_from": "validated dispatch",
        "record_uri": f"{dispatch['task_path']}/hermes/worker_records.jsonl",
        "evidence_refs": [],
        "risk_flags": dispatch["risk_flags"],
    }
    _append_jsonl(task_dir / "hermes" / "worker_records.jsonl", record)


def _append_worker_result(
    task_dir: Path,
    dispatch: dict[str, Any],
    result: dict[str, Any],
) -> None:
    worker_path = task_dir / "hermes" / "worker_records.jsonl"
    checkpoint = {
        "type": "checkpoint",
        "id": f"cp-{dispatch['job_id']}",
        "timestamp": now_utc(),
        "job_id": dispatch["job_id"],
        "parent_job_id": dispatch.get("parent_job_id"),
        "checkpoint": "result-envelope-validated",
        "resume_from": "sanitized result",
        "evidence_refs": result["evidence_refs"],
        "open_items": result["uncertainties"],
    }
    _append_jsonl(worker_path, checkpoint)
    record = {
        "type": "result",
        "id": f"rs-{dispatch['job_id']}",
        "timestamp": now_utc(),
        "job_id": dispatch["job_id"],
        "parent_job_id": dispatch.get("parent_job_id"),
        "status": "done" if result["status"] == "success" else result["status"],
        "summary": result["conclusion"],
        "uncertainties": result["uncertainties"],
        "changed_files": result["changed_files"],
        "evidence_refs": result["evidence_refs"],
        "artifact_refs": result["artifact_refs"],
        "run_refs": result["run_refs"],
        "risk_flags": result["risk_flags"],
        "handoff": result["next_action"],
        "work_package": dispatch["work_package"],
        "plan_revision": _dispatch_plan_revision(dispatch),
        "state_revision": _dispatch_state_revision(dispatch),
        "task_revision": _dispatch_plan_revision(dispatch),
        "dispatch_revision": _dispatch_plan_revision(dispatch),
        "dispatch_state_revision": _dispatch_state_revision(dispatch),
    }
    _append_jsonl(worker_path, record)


def _append_dispatch_audit(
    task_dir: Path,
    dispatch: dict[str, Any],
    event: str,
    decision: str,
    metrics: dict[str, Any],
) -> None:
    timestamp = now_utc()
    stable_events = {"dispatch_validated", "result_confirmed"}
    audit_source = (
        f"{event}:{dispatch.get('job_id')}"
        if event in stable_events
        else f"{event}:{dispatch.get('job_id')}:{timestamp}"
    )
    record = {
        "type": "dispatch_audit",
        "id": f"da-{hashlib.sha256(audit_source.encode()).hexdigest()[:16]}",
        "timestamp": timestamp,
        "job_id": dispatch.get("job_id"),
        "plan_revision": _dispatch_plan_revision(dispatch),
        "state_revision": _dispatch_state_revision(dispatch),
        "task_revision": _dispatch_plan_revision(dispatch),
        "hermes_revision": dispatch.get("hermes_revision"),
        "event": event,
        "decision": decision,
        "metrics": metrics,
    }
    _append_jsonl(task_dir / "hermes" / "dispatch_audit.jsonl", record)


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    task_dir = path.parent.parent
    if task_dir.is_symlink() or path_has_symlink(path, task_dir):
        raise DispatchError("symlink_path", "Hermes record path crosses a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    record_id = record.get("id")
    if isinstance(record_id, str) and record_id in _jsonl_ids(path):
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    os.chmod(path, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _store_raw_trace(
    repo_root: Path,
    task_dir: Path,
    job_id: str,
    raw_text: str,
    source: str,
) -> None:
    path = raw_trace_path(repo_root, task_dir, job_id)
    if path_has_symlink(path, repo_root):
        raise DispatchError("symlink_path", "raw trace path crosses a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    stored_text, redacted = _redact_sensitive_trace(raw_text)
    record = {
        "timestamp": now_utc(),
        "source": source,
        "chars": len(raw_text),
        "sha256": hashlib.sha256(raw_text.encode("utf-8", errors="replace")).hexdigest(),
        "raw": stored_text,
        "redacted": redacted,
    }
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    os.chmod(path, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _redact_sensitive_trace(text: str) -> tuple[str, bool]:
    redacted = text
    for pattern in SECRET_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    redacted = TRACE_USER_PATH_RE.sub(
        lambda match: f"{match.group(1)}[REDACTED_PATH]",
        redacted,
    )
    for name, value in os.environ.items():
        if not re.search(r"(?i)(?:token|secret|password|passwd|api[_-]?key|private[_-]?key)", name):
            continue
        if len(value) >= 8:
            redacted = redacted.replace(value, "[REDACTED_ENV]")
    return redacted, redacted != text


def mark_dispatch_stale(
    task_dir: Path,
    job_id: str,
    reason: str,
) -> dict[str, Any]:
    """Terminally retire an out-of-date dispatch without touching task work."""
    with task_state_lock(task_dir):
        dispatch = read_json(dispatch_path(task_dir, job_id))
        if not isinstance(dispatch, dict):
            raise DispatchError("missing_dispatch", f"missing dispatch for {job_id}")
        if dispatch.get("status") in TERMINAL_DISPATCH_STATUSES:
            return dispatch
        transition_dispatch(dispatch, "mark_stale", reason=reason)
        _write_task_runtime_json(
            task_dir,
            dispatch_path(task_dir, str(dispatch["job_id"])),
            dispatch,
        )
        _append_dispatch_audit(
            task_dir,
            dispatch,
            "dispatch_stale",
            "recorded",
            {"reason": reason},
        )
    return dispatch


def _is_handoff_writer(
    task_dir: Path,
    repo_root: Path,
    role: str,
    profile: str,
    work_package: Any,
    allowed_files: list[str],
) -> bool:
    expected = f"{_repo_relative(task_dir, repo_root)}/HANDOFF.md"
    return (
        role == "coder"
        and profile == "configuration"
        and _normalize_optional_text(work_package) is None
        and allowed_files == [expected]
    )


def _validate_handoff_file_boundary(
    task_dir: Path,
    repo_root: Path,
    allowed_files: list[str],
    handoff_writer: bool,
) -> None:
    expected = f"{_repo_relative(task_dir, repo_root)}/HANDOFF.md"
    if any(_path_matches(expected, pattern) for pattern in allowed_files) and not handoff_writer:
        raise DispatchError(
            "handoff_path_reserved",
            "HANDOFF.md is reserved for the dedicated coder:configuration handoff dispatch",
        )


def _validate_role_write_scope(
    task_dir: Path,
    repo_root: Path,
    role: str,
    allowed_files: list[str],
) -> None:
    if role == "coder" or not allowed_files:
        return
    task_ref = _repo_relative(task_dir, repo_root)
    roots = {
        "planner": [f"{task_ref}/hermes/analysis"],
        "researcher": [f"{task_ref}/research", f"{task_ref}/hermes/research"],
        "reviewer": [f"{task_ref}/hermes/reviews"],
        "runner": [],
    }.get(role, [])
    invalid = [
        pattern
        for pattern in allowed_files
        if not any(pattern.startswith(root + "/") for root in roots)
    ]
    if invalid:
        detail = (
            "researcher allowed_files may only target task research artifacts"
            if role == "researcher"
            else f"{role} allowed_files may only target its task-scoped record directory"
        )
        raise DispatchError(
            "role_write_scope",
            detail,
            invalid,
        )


def _validate_dispatch_gate(
    task_dir: Path,
    task: dict[str, Any],
    role: str,
) -> None:
    """Apply the same phase gate during creation, validation, and execution."""
    gates = closure_gate_status(task_dir, task)
    closed = (
        task.get("closure_state") == "closed"
        or task.get("hermes_phase") == "closed"
        or task.get("status") == "completed"
    )
    if closed:
        raise DispatchError(
            "task_closed",
            gates["formal_execution"]["unblock"],
        )
    if role in {"planner", "researcher"}:
        gate_name = "literature_research" if role == "researcher" else None
    elif role == "reviewer":
        gate_name = "formal_review"
    else:
        gate_name = "formal_execution"
    if gate_name is None or gates[gate_name]["status"] == "allowed":
        return
    if plan_anchor_status(task, task_dir)["status"] == "missing":
        raise DispatchError(
            "plan_not_validated",
            "formal execution or review requires closure.py validate and a plan anchor",
        )
    raise DispatchError(
        "dispatch_gate_blocked",
        f"{gate_name} is blocked: {gates[gate_name]['unblock']}",
    )


def _validate_parent_job(
    task_dir: Path,
    task: dict[str, Any],
    repo_root: Path,
    *,
    job_id: str,
    role: str,
    profile: str,
    work_package: str | None,
    parent_job_id: str | None,
) -> None:
    """Bind formal review work to one existing job in the same package."""
    requires_parent = role == "reviewer" and profile not in INDEPENDENT_REVIEWER_PROFILES
    if role == "runner" and profile in {"test", "build"}:
        requires_parent = True
    if role == "runner" and profile == "validation" and parent_job_id is None:
        dispatch_dir = task_dir / "hermes" / "dispatches"
        for candidate_path in dispatch_dir.glob("*.dispatch.json"):
            try:
                candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if (
                isinstance(candidate, dict)
                and candidate.get("role") == "coder"
                and candidate.get("work_package") == work_package
                and candidate.get("status") != "superseded"
            ):
                requires_parent = True
                break
    if parent_job_id is None:
        if requires_parent:
            raise DispatchError(
                "missing_parent_job",
                f"{role}:{profile} dispatch requires parent_job_id for the work being checked",
            )
        return
    _validate_job_id(parent_job_id)
    if parent_job_id == job_id:
        raise DispatchError("parent_job_self_reference", "parent_job_id cannot equal job_id")
    parent = load_dispatch(task_dir, parent_job_id)
    if parent.get("job_id") != parent_job_id:
        raise DispatchError("parent_job_invalid", "parent dispatch job_id does not match its record")
    expected_task_id = str(task.get("id") or task_dir.name)
    if parent.get("task_id") != expected_task_id:
        raise DispatchError("parent_job_task_mismatch", "parent dispatch belongs to a different task")
    if parent.get("task_path") != _repo_relative(task_dir, repo_root):
        raise DispatchError("parent_job_task_mismatch", "parent dispatch path does not match this task")
    try:
        parent_work_package = _normalize_optional_text(parent.get("work_package"))
    except DispatchError as exc:
        raise DispatchError("parent_job_invalid", "parent dispatch has an invalid work_package") from exc
    if parent_work_package != work_package:
        raise DispatchError(
            "parent_job_work_package_mismatch",
            "parent dispatch must use the same work_package",
        )


def _validate_work_package(
    task: dict[str, Any],
    role: str,
    work_package: Any,
    *,
    allow_task_handoff: bool = False,
) -> None:
    current = task.get("current_work_package")
    normalized = _normalize_optional_text(work_package)
    if role in EXECUTION_ROLES and not allow_task_handoff:
        if not normalized:
            raise DispatchError("missing_work_package", f"{role} dispatch requires work_package")
        if normalized != current:
            raise DispatchError("work_package_mismatch", "execution dispatch must bind the current work package")
    elif normalized is not None:
        if current is not None and normalized != current:
            raise DispatchError("work_package_mismatch", "dispatch work_package is not current")
    if normalized is not None:
        try:
            package_by_id(task, normalized)
        except ClosureError as exc:
            raise DispatchError("unknown_work_package", str(exc)) from exc


def _normalize_refs(
    task_dir: Path,
    repo_root: Path,
    value: Any,
    role: str,
) -> list[str]:
    refs = _string_list(value)
    if len(refs) > MAX_REFS:
        raise DispatchError(
            "too_many_refs",
            f"dispatch supports at most {MAX_REFS} refs",
            [
                f"explicit_refs={len(refs)} (normalized input)",
                "automatic_refs=0 (normalization)",
                f"max_refs={MAX_REFS}",
            ],
        )
    normalized: list[str] = []
    task_relative_root = _repo_relative(task_dir, repo_root)
    for raw in refs:
        _check_sensitive_text(raw, "ref")
        candidate = raw.replace("\\", "/").strip()
        if candidate.startswith("/") or re.match(r"^[A-Za-z]:/", candidate):
            raise DispatchError("absolute_user_path", "absolute refs are not allowed")
        if candidate.startswith("./"):
            candidate = candidate[2:]
        if "/" not in candidate and (task_dir / candidate).is_file():
            candidate = f"{task_relative_root}/{candidate}"
        resolved = (repo_root / candidate).resolve(strict=False)
        try:
            relative = resolved.relative_to(repo_root.resolve()).as_posix()
        except ValueError as exc:
            raise DispatchError("ref_out_of_bounds", "ref leaves the repository") from exc
        if any(part == ".." for part in Path(candidate).parts) or not resolved.is_file():
            raise DispatchError("invalid_ref", f"ref is not a readable repository file: {raw}")
        lowered = relative.casefold()
        if _sensitive_path(lowered):
            raise DispatchError("sensitive_ref", "sensitive files cannot be dispatch refs")
        if role == "reviewer" and any(
            marker in lowered
            for marker in ("worker_records.jsonl", ".raw.jsonl", ".result.json", "handoff.md")
        ):
            raise DispatchError("blind_review_ref", "blind review cannot reference worker explanations")
        if relative not in normalized:
            normalized.append(relative)
    return normalized


def _merged_dispatch_refs(
    task: dict[str, Any],
    value: Any,
    task_dir: Path,
    repo_root: Path,
    role: str,
    profile: str,
) -> tuple[list[str], list[str], list[str]]:
    """Keep explicit CLI refs first, then fill spare slots with task and project context."""
    pins = _string_list(task.get("context_pins"))
    requested = _string_list(value)
    explicit: list[str] = []
    normalized_seen: set[str] = set()
    for raw in requested:
        normalized = _normalize_refs(task_dir, repo_root, [raw], role)[0]
        if normalized in normalized_seen:
            continue
        normalized_seen.add(normalized)
        explicit.append(raw)
    if len(explicit) > MAX_REFS:
        raise DispatchError(
            "too_many_refs",
            f"dispatch supports at most {MAX_REFS} refs",
            [
                f"explicit_refs={len(explicit)} (dispatch.refs={len(requested)})",
                f"automatic_refs=0 (remaining_slots=0; task.context_pins={len(pins)}, project_context=0)",
                f"max_refs={MAX_REFS}",
            ],
        )

    automatic: list[str] = []
    automatic_candidates = list(pins)
    role_profiles = PROJECT_CONTEXT_BY_ROLE_PROFILE.get(role, {})
    for context_key in role_profiles.get(profile, ()):
        project_ref = PROJECT_CONTEXT_FILES[context_key]
        if (repo_root / project_ref).is_file():
            automatic_candidates.append(project_ref)
    for candidate in automatic_candidates:
        if len(explicit) + len(automatic) >= MAX_REFS:
            break
        normalized = _normalize_refs(task_dir, repo_root, [candidate], role)[0]
        if normalized in normalized_seen:
            continue
        normalized_seen.add(normalized)
        automatic.append(candidate)
    return [*explicit, *automatic], explicit, automatic


def _normalize_patterns(value: Any, field: str) -> list[str]:
    patterns = _string_list(value)
    if len(patterns) > 60:
        raise DispatchError("too_many_patterns", f"{field} has too many entries")
    result: list[str] = []
    for pattern in patterns:
        normalized = pattern.replace("\\", "/").strip()
        if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized):
            raise DispatchError("absolute_user_path", f"{field} cannot contain absolute paths")
        if ".." in Path(normalized).parts or not normalized:
            raise DispatchError("invalid_path_pattern", f"invalid {field} entry")
        while normalized.startswith("./"):
            normalized = normalized[2:]
        if normalized not in result:
            result.append(normalized)
    return result


def _validate_fact_refs(
    task_dir: Path,
    role: str,
    status: Any,
    evidence_refs: list[str],
    artifact_refs: list[str],
    run_refs: list[str],
) -> None:
    evidence_ids = _jsonl_ids(task_dir / "hermes" / "evidence_ledger.jsonl")
    artifact_ids = _jsonl_ids(task_dir / "hermes" / "artifact_ledger.jsonl")
    run_index = _jsonl_index(task_dir / "hermes" / "run_manifest.jsonl")
    run_ids = set(run_index)
    if any(ref not in evidence_ids for ref in evidence_refs):
        raise DispatchError("unknown_evidence_ref", "evidence_refs must already exist in the evidence ledger")
    if any(ref not in artifact_ids for ref in artifact_refs):
        raise DispatchError("unknown_artifact_ref", "artifact_refs must already exist in the artifact ledger")
    if any(ref not in run_ids for ref in run_refs):
        raise DispatchError("unknown_run_ref", "run_refs must already exist in the run manifest")
    if role == "runner" and status == "success" and not run_refs:
        raise DispatchError("missing_run_ref", "runner success requires an existing run_ref")
    if role == "runner" and status == "success" and any(
        run_index[ref].get("exit_code") != 0
        or str(run_index[ref].get("status") or "success").casefold() in {"failed", "failure", "blocked"}
        for ref in run_refs
    ):
        raise DispatchError("failed_run_ref", "runner success requires run_refs with exit_code=0")


def _jsonl_ids(path: Path) -> set[str]:
    return set(_jsonl_index(path))


def _jsonl_index(path: Path) -> dict[str, dict[str, Any]]:
    values: dict[str, dict[str, Any]] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and isinstance(value.get("id"), str):
            values[value["id"]] = value
    return values


def _changes_allowed(changed_files: list[str], dispatch: dict[str, Any]) -> bool:
    allowed = _string_list(dispatch.get("allowed_files"))
    forbidden = _string_list(dispatch.get("forbidden_files"))
    if not changed_files:
        return True
    for file_path in changed_files:
        if forbidden and any(_path_matches(file_path, pattern) for pattern in forbidden):
            return False
        if not allowed or not any(_path_matches(file_path, pattern) for pattern in allowed):
            return False
    return True


def _path_matches(path: str, pattern: str) -> bool:
    return fnmatchcase(path, pattern) or Path(path).match(pattern)


def _contains_close_or_approval_authority(value: dict[str, Any]) -> bool:
    forbidden_keys = {"closure_state", "hermes_phase", "task_status", "approval", "approved_by"}
    if forbidden_keys.intersection(value):
        return True
    judgment = value.get("review_judgment")
    if isinstance(judgment, dict):
        state = str(judgment.get("state") or "").casefold()
        if state in {"approved", "accepted", "closed", "completed"}:
            return True
    return False


def _looks_like_log(raw_text: str) -> bool:
    log_lines = 0
    pattern = re.compile(r"(?i)^\s*(?:\d{4}-\d{2}-\d{2}[T ][0-9:.+-]+\s+)?(?:DEBUG|INFO|WARN(?:ING)?|ERROR|TRACE)\b")
    for line in raw_text.splitlines():
        if pattern.search(line):
            log_lines += 1
    return log_lines >= 6


def _check_sensitive_text(text: str, field: str) -> None:
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            raise DispatchError("sensitive_content", f"{field} contains sensitive content")
    for name, value in os.environ.items():
        if not re.search(r"(?i)(?:token|secret|password|passwd|api[_-]?key|private[_-]?key)", name):
            continue
        if len(value) >= 8 and value in text:
            raise DispatchError("environment_secret", f"{field} contains the value of a sensitive environment variable")


def _validate_dispatch_payload(value: dict[str, Any]) -> None:
    list_limits = {
        "refs": MAX_REFS,
        "explicit_refs": MAX_REFS,
        "automatic_refs": MAX_REFS,
        "allowed_files": 60,
        "forbidden_files": 60,
        "risk_flags": 12,
    }
    per_field_chars = {
        # The canonical prompt performs the 2k readable-objective check and
        # returns segmented metrics. Keep this structural guard higher so it
        # does not hide that diagnostic behind a generic field-size error.
        "objective": MAX_RAW_RESULT_CHARS,
        "human_gate": 300,
        "worktree_id": 120,
        "heartbeat_interval": 40,
        "timeout_at": 80,
    }
    for key, item in value.items():
        if key in {"body", "audit"} or item is None:
            continue
        if isinstance(item, str):
            limit = per_field_chars.get(key, 500)
            if len(item) > limit:
                raise DispatchError("dispatch_field_too_long", f"{key} exceeds {limit} characters")
            _check_sensitive_text(item, key)
            if ABSOLUTE_USER_PATH_RE.search(item):
                raise DispatchError("absolute_user_path", f"{key} contains an absolute user path")
        elif isinstance(item, list):
            limit = list_limits.get(key, 60)
            if len(item) > limit:
                raise DispatchError("dispatch_field_too_large", f"{key} exceeds {limit} entries")
            for entry in item:
                if not isinstance(entry, str) or len(entry) > 300:
                    raise DispatchError("invalid_dispatch_field", f"{key} entries must be short strings")
                _check_sensitive_text(entry, key)
                if ABSOLUTE_USER_PATH_RE.search(entry):
                    raise DispatchError("absolute_user_path", f"{key} contains an absolute user path")
        elif isinstance(item, dict):
            _validate_dispatch_payload(item)


def _sensitive_path(value: str) -> bool:
    name = Path(value).name.casefold()
    return (
        name == ".env"
        or name.startswith(".env.")
        or any(marker in name for marker in ("credential", "private_key", "id_rsa", "id_ed25519"))
    )


def _validate_relative_path(value: str, field: str) -> None:
    normalized = value.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized):
        raise DispatchError("absolute_user_path", f"{field} must use repository-relative paths")
    if ".." in Path(normalized).parts or not normalized:
        raise DispatchError("path_out_of_bounds", f"{field} contains an invalid path")
    if _sensitive_path(normalized.casefold()):
        raise DispatchError("sensitive_path", f"{field} contains a sensitive path")


def _bounded_string_list(value: Any, field: str, count: int, chars: int) -> list[str]:
    if not isinstance(value, list):
        raise DispatchError("invalid_result_field", f"{field} must be an array of strings")
    result = _string_list(value)
    if len(result) != len(value):
        raise DispatchError("invalid_result_field", f"{field} must contain non-empty strings")
    if len(result) > count or any(len(item) > chars for item in result):
        raise DispatchError("result_field_too_long", f"{field} exceeds its bounded size")
    return result


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DispatchError("missing_field", f"{field} is required")
    return value.strip()


def _normalize_optional_text(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise DispatchError("invalid_field", "optional text fields must be strings or null")
    stripped = value.strip()
    return stripped or None


def _validate_job_id(value: Any) -> None:
    if not isinstance(value, str) or JOB_ID_RE.fullmatch(value) is None:
        raise DispatchError("invalid_job_id", "job_id must use 1-80 letters, digits, dot, underscore, or dash")


def _generated_job_id(
    task_name: str,
    plan_revision_value: int,
    state_revision_value: int,
    role: str,
    profile: str,
    work_package: str | None,
    parent_job_id: str | None,
    objective: str,
) -> str:
    payload = json.dumps(
        [
            task_name,
            plan_revision_value,
            state_revision_value,
            role,
            profile,
            work_package,
            parent_job_id,
            objective,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    return f"job-{role}-{digest}"


def _plan_revision(task: dict[str, Any]) -> int:
    value = plan_revision(task)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise DispatchError("invalid_revision", "task plan_revision must be a non-negative integer")
    return value


def _state_revision(task: dict[str, Any]) -> int:
    value = state_revision(task)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise DispatchError("invalid_revision", "task hermes_revision must be a non-negative integer")
    return value


def _dispatch_plan_revision(dispatch: dict[str, Any]) -> int:
    for field in ("plan_revision", "task_revision", "hermes_revision"):
        value = dispatch.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    raise DispatchError("invalid_revision", "dispatch plan_revision must be a non-negative integer")


def _dispatch_state_revision(dispatch: dict[str, Any]) -> int:
    for field in ("state_revision", "hermes_revision", "plan_revision", "task_revision"):
        value = dispatch.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    raise DispatchError("invalid_revision", "dispatch hermes_revision must be a non-negative integer")


def _is_legacy_dispatch(dispatch: dict[str, Any]) -> bool:
    """Identify pre-split packets whose stored prompt cannot be regenerated byte-for-byte."""
    return "plan_revision" not in dispatch or "state_revision" not in dispatch


def _default_timeout() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")


def _repo_relative(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError as exc:
        raise DispatchError("path_out_of_bounds", "task directory is outside the repository") from exc


def _stable_hash(value: dict[str, Any], omitted: set[str]) -> str:
    payload = {key: item for key, item in value.items() if key not in omitted}
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(serialized.encode('utf-8')).hexdigest()}"


def _codex_capability_errors(codex_bin: str, repo_root: Path) -> list[str]:
    try:
        result = subprocess.run(
            [codex_bin, "exec", "--help"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ["codex executable is unavailable"]
    output = f"{result.stdout}\n{result.stderr}"
    if result.returncode != 0:
        return ["codex exec is unavailable"]
    missing = [flag for flag in ("--output-schema", "--json", "-o") if flag not in output]
    return [f"codex exec is missing required capability {flag}" for flag in missing]
