"""Lean Research Closure state, audit, capsule, and report helpers."""

from __future__ import annotations

import json
import hashlib
import re
import subprocess
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .firewall import closure_mode_gate
from .io import file_lock, read_json, write_json_atomic, write_text_atomic
from .paths import FILE_TASK_JSON, get_current_task, get_developer, get_repo_root
from .task_utils import resolve_task_dir


CLOSURE_MODES = {"lean", "standard", "publication"}
HERMES_PHASES = {"planning", "ready", "running", "review", "blocked", "closed"}
VALIDATION_LEVELS = {"targeted", "basic", "standard"}
CONSTRAINT_FIELDS = {"excluded_platforms", "excluded_paths", "validation_level"}
RESEARCH_ROUTES = {"delivery", "execution", "exploration"}
RESEARCH_CHANGE_FIELDS = {
    "hypothesis",
    "model_architecture",
    "dataset",
    "split",
    "preprocessing",
    "objective_loss",
    "metric_definition",
    "baseline",
    "claim_scope",
}
RESEARCH_CHANGE_ALIASES = {
    "objective": "objective_loss",
    "loss": "objective_loss",
    "objective/loss": "objective_loss",
}
RESEARCH_ROUTE_LABELS = {
    "delivery": "delivery",
    "execution": "execution",
    "exploration": "exploration",
}
DECISION_SECTION_HEADINGS = {
    "decision": "Decision",
    "rationale": "Rationale",
    "evidence": "Evidence",
    "alternatives": "Alternatives",
    "failure conditions": "Failure Conditions",
    "original commitment": "Original Commitment",
    "failure evidence": "Failure Evidence",
    "failed attempts": "Failed Attempts",
}
PLAN_CHANGE_DECISION_SECTION_HEADINGS = {
    "decision": "Decision",
    "rationale": "Rationale",
    "evidence": "Evidence",
    "original commitment": "Original Commitment",
    "failure evidence": "Failure Evidence",
    "failed attempts": "Failed Attempts",
    "alternatives": "Alternatives",
    "failure conditions": "Failure Conditions",
}
PACKAGE_STATUSES = {
    "pending",
    "ready",
    "running",
    "review",
    "done",
    "blocked",
    "deferred",
    "waived",
}
DISPOSED_PACKAGE_STATUSES = {"done", "deferred", "waived"}
PLAN_ANCHOR_SCHEMA = "hermes-plan-anchor/v3"
LEGACY_PLAN_ANCHOR_SCHEMAS = {"hermes-plan-anchor/v1", "hermes-plan-anchor/v2"}
PLAN_DOCUMENT_NAMES = ("prd.md", "design.md", "implement.md")
PLAN_DRIFT_BLOCKER_PREFIX = "plan anchor drift:"
PENDING_PLAN_PROJECTION_FIELD = "pending_plan_projection"
NON_CONTRACT_PLAN_SECTION_HEADINGS = {
    "notes",
    "progress",
    "experiment log",
    "experiments",
    "run log",
    "results",
    "observations",
    "changelog",
    "status",
    "备注",
    "说明",
    "进度",
    "实验记录",
    "运行记录",
    "结果记录",
    "观察记录",
    "变更记录",
}
HIGH_RISK_FIELDS = {
    "closure_mode",
    "hypothesis",
    "model_architecture",
    "dataset",
    "split",
    "preprocessing",
    "objective",
    "loss",
    "objective_loss",
    "metric_definition",
    "baseline",
    "claim_scope",
    "in_scope",
    "out_of_scope",
    "max_repair_count",
    "plan_documents",
}
AMENDABLE_CLOSURE_FIELDS = {
    "closure_mode",
    "intent",
    "in_scope",
    "out_of_scope",
    "definition_of_done",
    "context_pins",
    "max_repair_count",
}
AMENDABLE_PACKAGE_FIELDS = {
    "title",
    "outcome",
    "done_when",
    "evidence_required",
    "depends_on",
}
EVENT_TYPES = {
    "plan_validated",
    "plan_anchor_initialized",
    "plan_drift_detected",
    "phase_changed",
    "package_started",
    "package_completed",
    "package_blocked",
    "plan_amended",
    "research_route_updated",
    "grill_completed",
    "repair_started",
    "task_closed",
    "task_archived",
    "lifecycle_reconciled",
}
MICROSTEP_RE = re.compile(
    r"^(?:read|open|inspect|view|modify (?:a )?file|edit (?:a )?file|"
    r"run (?:a |the )?(?:command|script)|check (?:the )?output|"
    r"读取(?:文件)?|打开(?:文件)?|查看(?:文件|输出)?|修改文件|运行(?:命令|脚本))(?:\b|$)",
    re.IGNORECASE,
)
PRD_DONE_HEADINGS = re.compile(
    r"^(?:definition of done|acceptance criteria|验收标准|完成定义|完成条件)\s*$",
    re.IGNORECASE,
)
VALIDATION_ONLY_RE = re.compile(
    r"^(?:(?:unit|integration|e2e|smoke|regression)\s+)?tests?\s+(?:pass|passes)|"
    r"^(?:lint|typecheck|type-check|build|format(?:ting)?)\s+(?:pass|passes)|"
    r"^(?:测试|单元测试|集成测试|回归测试|构建|类型检查|代码检查)(?:全部)?通过$",
    re.IGNORECASE,
)
IMPLEMENT_SECTION_RE = re.compile(
    r"^(?:work\s+packages?|implementation\s+units?|工作包|实施单元)\s*$",
    re.IGNORECASE,
)
IMPLEMENT_UNIT_RE = re.compile(
    r"^(?:(?:work\s+package|package|implementation\s+unit|WP)\s*#?\d*|工作包\s*\d*|实施单元\s*\d*)\s*[:：-]\s*(.+)$",
    re.IGNORECASE,
)
IMPLEMENT_OUTCOME_RE = re.compile(
    r"^(?:[-*]\s*)?(?:outcome|result|deliverable|产出|结果)\s*[:：]\s*(.+)$",
    re.IGNORECASE,
)
IMPLEMENT_DONE_RE = re.compile(
    r"^(?:[-*]\s*)?(?:done\s+when|acceptance|verification|完成条件|验收|验证)\s*[:：]\s*(.*)$",
    re.IGNORECASE,
)


class ClosureError(ValueError):
    """Raised for a user-correctable closure contract violation."""


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def default_repair_limit(mode: str) -> int:
    return 1 if mode == "lean" else 2


def is_closure_task(data: dict[str, Any] | None) -> bool:
    return bool(data) and (
        "closure_state" in data
        or "hermes_phase" in data
        or "work_packages" in data
    )


def closure_defaults(mode: str = "lean") -> dict[str, Any]:
    return {
        "hermes_phase": "planning",
        "closure_state": "open",
        "closure_mode": mode,
        "intent": "",
        "in_scope": [],
        "out_of_scope": [],
        "definition_of_done": [],
        "context_pins": [],
        "research_route": "delivery",
        "research_change_fields": [],
        "grill_completed": False,
        "decision_ref": None,
        "plan_change_ref": None,
        "constraints": {
            "excluded_platforms": [],
            "excluded_paths": [],
            "validation_level": "targeted",
        },
        "work_packages": [],
        "current_work_package": None,
        "next_action": None,
        "blockers": [],
        "repair_count": 0,
        "max_repair_count": default_repair_limit(mode),
        "plan_revision": 0,
        "state_revision": 0,
        "task_revision": 0,
        "hermes_revision": 0,
        "plan_anchor": None,
        "confirmed_dispatches": [],
    }


def ensure_closure_defaults(data: dict[str, Any], mode: str | None = None) -> None:
    selected_mode = mode or str(data.get("closure_mode") or "lean")
    if selected_mode not in CLOSURE_MODES:
        selected_mode = "lean"
    defaults = closure_defaults(selected_mode)
    # Revisions need legacy-aware defaults, so do not insert zeroes before
    # reading an older task that only has hermes_revision/task_revision.
    for key, value in defaults.items():
        if key in {"plan_revision", "state_revision", "task_revision", "hermes_revision"}:
            continue
        if key not in data:
            data[key] = deepcopy(value)
    constraints = data.get("constraints")
    if not isinstance(constraints, dict):
        data["constraints"] = deepcopy(defaults["constraints"])
    else:
        for key, value in defaults["constraints"].items():
            constraints.setdefault(key, deepcopy(value))
    data["closure_mode"] = selected_mode
    if not isinstance(data.get("max_repair_count"), int):
        data["max_repair_count"] = default_repair_limit(selected_mode)
    inherited_plan_revision = plan_revision(data)
    inherited_state_revision = state_revision(data)
    data.setdefault("plan_revision", inherited_plan_revision)
    data.setdefault("state_revision", inherited_state_revision)
    data.setdefault("task_revision", inherited_plan_revision)
    data.setdefault("hermes_revision", inherited_state_revision)


def _valid_revision(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def plan_revision(data: dict[str, Any]) -> int:
    """Read the plan revision while accepting pre-split task records."""
    for field in ("plan_revision", "task_revision", "hermes_revision"):
        value = data.get(field)
        if _valid_revision(value):
            assert isinstance(value, int)
            return value
    return 0


def state_revision(data: dict[str, Any]) -> int:
    """Read the mutable-state revision while accepting pre-split task records."""
    for field in ("state_revision", "hermes_revision", "plan_revision", "task_revision"):
        value = data.get(field)
        if _valid_revision(value):
            assert isinstance(value, int)
            return value
    return 0


def _plan_revision_snapshot(data: dict[str, Any], task_dir: Path) -> dict[str, Any]:
    anchor = data.get("plan_anchor")
    anchor_identity = (
        {
            key: anchor.get(key)
            for key in ("schema", "id", "hash", "projection")
        }
        if isinstance(anchor, dict)
        else anchor
    )
    return {
        "projection": plan_anchor_projection(data, task_dir),
        "plan_anchor": anchor_identity,
        "grill_completed": data.get("grill_completed") is True,
        "pending_plan_projection": data.get(PENDING_PLAN_PROJECTION_FIELD),
    }


def resolve_closure_task(
    task_ref: str | None,
    repo_root: Path | None = None,
) -> tuple[Path, dict[str, Any], Path]:
    root = repo_root or get_repo_root()
    resolved_ref = task_ref or get_current_task(root)
    if not resolved_ref:
        raise ClosureError("no task supplied and no active task is available")
    task_dir = resolve_task_dir(resolved_ref, root)
    task_json = task_dir / FILE_TASK_JSON
    if not task_dir.is_dir() or not task_json.is_file():
        raise ClosureError(f"task not found: {resolved_ref}")
    data = read_json(task_json)
    if not isinstance(data, dict):
        raise ClosureError(f"cannot read {task_json}")
    return task_dir, data, root


def task_state_lock(task_dir: Path):
    return file_lock(task_dir / "hermes" / ".task-state.lock")


def save_task(
    task_dir: Path,
    data: dict[str, Any],
    *,
    lock_held: bool = False,
) -> None:
    if not lock_held:
        with task_state_lock(task_dir):
            save_task(task_dir, data, lock_held=True)
        return
    current = read_json(task_dir / FILE_TASK_JSON)
    if not isinstance(current, dict):
        raise ClosureError("failed to read current task.json under task lock")
    expected_state_revision = state_revision(data)
    current_state_revision = state_revision(current)
    expected_plan_revision = plan_revision(data)
    current_plan_revision = plan_revision(current)
    if current_state_revision != expected_state_revision:
        raise ClosureError(
            "stale task revision: "
            f"expected state {expected_state_revision}, current {current_state_revision}"
        )
    if current_plan_revision != expected_plan_revision:
        raise ClosureError(
            "stale task revision: "
            f"expected plan {expected_plan_revision}, current {current_plan_revision}"
        )
    previous_revisions = {
        field: data.get(field)
        for field in ("plan_revision", "state_revision", "task_revision", "hermes_revision")
    }
    next_plan_revision = current_plan_revision + int(
        _plan_revision_snapshot(current, task_dir) != _plan_revision_snapshot(data, task_dir)
    )
    next_state_revision = current_state_revision + 1
    data["plan_revision"] = next_plan_revision
    data["state_revision"] = next_state_revision
    data["task_revision"] = next_plan_revision
    # Keep the old field as a state-change counter for legacy readers.
    data["hermes_revision"] = next_state_revision
    if not write_json_atomic(task_dir / FILE_TASK_JSON, data):
        for field, value in previous_revisions.items():
            if value is None:
                data.pop(field, None)
            else:
                data[field] = value
        raise ClosureError("failed to write task.json")


def append_event(
    task_dir: Path,
    event_type: str,
    *,
    actor: str,
    old_state: str = "",
    new_state: str = "",
    package_id: str | None = None,
    reason: str = "",
    evidence_refs: list[str] | None = None,
    extra: dict[str, Any] | None = None,
    lock_held: bool = False,
) -> dict[str, Any]:
    if event_type not in EVENT_TYPES:
        raise ClosureError(f"unsupported closure event: {event_type}")
    record: dict[str, Any] = {
        "event_id": f"evt-{uuid.uuid4().hex[:16]}",
        "event_type": event_type,
        "timestamp": now_utc(),
        "actor": actor or "unknown",
        "old_state": old_state,
        "new_state": new_state,
        "package_id": package_id,
        "reason": reason,
        "evidence_refs": list(evidence_refs or []),
    }
    if extra:
        record.update(extra)
    if not lock_held:
        with task_state_lock(task_dir):
            return append_event(
                task_dir,
                event_type,
                actor=actor,
                old_state=old_state,
                new_state=new_state,
                package_id=package_id,
                reason=reason,
                evidence_refs=evidence_refs,
                extra=extra,
                lock_held=True,
            )
    path = task_dir / "hermes" / "task-events.jsonl"
    try:
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
    except OSError as exc:
        raise ClosureError("failed to read task event log") from exc
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    if not write_text_atomic(path, existing + line):
        raise ClosureError("failed to write task event log")
    return record


def _save_task_with_events(
    task_dir: Path,
    data: dict[str, Any],
    events: list[dict[str, Any]],
) -> None:
    """Persist one semantic task update and its events, rolling back together."""
    with task_state_lock(task_dir):
        original = read_json(task_dir / FILE_TASK_JSON)
        if not isinstance(original, dict):
            raise ClosureError("cannot read task.json before semantic update")
        event_path = task_dir / "hermes" / "task-events.jsonl"
        event_state = "file" if event_path.is_file() else "other" if event_path.exists() else "missing"
        try:
            event_before = event_path.read_text(encoding="utf-8") if event_state == "file" else ""
        except OSError as exc:
            raise ClosureError("failed to read task event log before semantic update") from exc
        try:
            save_task(task_dir, data, lock_held=True)
            for event in events:
                payload = dict(event)
                event_type = str(payload.pop("event_type"))
                append_event(task_dir, event_type, lock_held=True, **payload)
        except Exception as exc:
            task_restored = write_json_atomic(task_dir / FILE_TASK_JSON, original)
            event_restored = True
            if event_state == "file":
                event_restored = write_text_atomic(event_path, event_before)
            elif event_state == "missing" and event_path.is_file():
                try:
                    event_path.unlink()
                except OSError:
                    event_restored = False
            data.clear()
            data.update(original)
            if not task_restored or not event_restored:
                raise ClosureError(
                    "semantic event failed and state rollback also failed; manual recovery required"
                ) from exc
            raise


def actor_name(root: Path, explicit: str | None = None) -> str:
    return explicit or get_developer(root) or "unknown"


def parse_prd_definition_of_done(prd_path: Path) -> list[str]:
    if not prd_path.is_file():
        return []
    try:
        lines = prd_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    in_section = False
    values: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if PRD_DONE_HEADINGS.match(heading):
                in_section = True
                continue
            if in_section:
                break
        if not in_section:
            continue
        match = re.match(r"^[-*]\s+\[[ xX]\]\s+(.+)$", stripped)
        if match:
            values.append(match.group(1).strip())
    return values


def is_microstep(value: str) -> bool:
    return bool(MICROSTEP_RE.search(value.strip()))


def is_validation_only(value: str) -> bool:
    return bool(VALIDATION_ONLY_RE.search(value.strip()))


def closure_constraints(data: dict[str, Any]) -> dict[str, Any]:
    """Return compatible, bounded closure constraints without mutating a task."""
    raw = data.get("constraints")
    constraints = raw if isinstance(raw, dict) else {}
    platforms = [
        item.casefold()
        for item in _string_list(constraints.get("excluded_platforms"))
    ]
    paths = _string_list(constraints.get("excluded_paths"))
    level = constraints.get("validation_level")
    return {
        "excluded_platforms": _dedupe(platforms),
        "excluded_paths": _dedupe(paths),
        "validation_level": level if level in VALIDATION_LEVELS else "targeted",
    }


def closure_gate_status(task_dir: Path, data: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Return the compact, actionable gates shown before work is dispatched."""
    phase = str(data.get("hermes_phase") or "planning")
    anchor = plan_anchor_status(data, task_dir)
    exploration_needs_grill = (
        research_route(data) == "exploration"
        and data.get("grill_completed") is not True
    )
    has_blockers = phase == "blocked" or bool(_string_list(data.get("blockers")))
    closed = phase == "closed" or data.get("closure_state") == "closed"
    if closed:
        return {
            "literature_research": {"status": "blocked", "unblock": "Reopen or create a new task before research."},
            "formal_execution": {"status": "blocked", "unblock": "Reopen or create a new task before execution."},
            "formal_review": {"status": "blocked", "unblock": "Reopen or create a new task before review."},
        }

    literature = {
        "status": "allowed",
        "unblock": "Use a scoped researcher dispatch and save only task research artifacts.",
    }
    if has_blockers:
        unblock = "Resolve the recorded blocker or record an approved closure amendment."
    elif exploration_needs_grill:
        unblock = "Complete the exploration grill, then run closure.py validate."
    elif anchor["status"] == "missing":
        unblock = "Run closure.py validate to create a plan anchor."
    elif anchor["status"] != "clean":
        unblock = "Record an approved closure.py amend, then run closure.py validate."
    elif phase == "planning":
        unblock = "Run closure.py validate to enter the ready phase."
    else:
        unblock = "Start or continue the current work package."
    formal_status = "allowed" if (
        anchor["status"] == "clean"
        and not exploration_needs_grill
        and not has_blockers
        and phase in {"ready", "running", "review"}
    ) else "blocked"
    execution_unblock = (
        "No unblock required; follow the current work package contract."
        if formal_status == "allowed"
        else unblock
    )
    review_unblock = (
        "No unblock required; bind review to the current artifacts and evidence."
        if formal_status == "allowed"
        else unblock
    )
    return {
        "literature_research": literature,
        "formal_execution": {"status": formal_status, "unblock": execution_unblock},
        "formal_review": {"status": formal_status, "unblock": review_unblock},
    }


def plan_anchor_status(
    data: dict[str, Any],
    task_dir: Path | None = None,
) -> dict[str, Any]:
    """Compare the current task contract with its last validated baseline."""
    anchor = data.get("plan_anchor")
    if anchor is None:
        return {"status": "missing", "id": None, "hash": None, "differences": []}
    if not isinstance(anchor, dict):
        return {
            "status": "invalid",
            "id": None,
            "hash": None,
            "differences": ["plan_anchor"],
        }
    anchor_id = anchor.get("id") if isinstance(anchor.get("id"), str) else None
    anchor_hash = anchor.get("hash") if isinstance(anchor.get("hash"), str) else None
    projection = anchor.get("projection")
    schema = anchor.get("schema")
    if (
        not anchor_id
        or not anchor_hash
        or not isinstance(projection, dict)
        or _plan_anchor_hash(projection) != anchor_hash
    ):
        return {
            "status": "invalid",
            "id": anchor_id,
            "hash": anchor_hash,
            "differences": ["plan_anchor"],
            "upgrade_required": False,
        }
    incomplete_current_schema = schema == PLAN_ANCHOR_SCHEMA and (
        "research_contract" not in projection
        or "max_repair_count" not in projection
    )
    if schema in LEGACY_PLAN_ANCHOR_SCHEMAS or incomplete_current_schema:
        current = plan_anchor_projection(data, task_dir)
        if schema == "hermes-plan-anchor/v2":
            current["plan_documents"] = _plan_document_hashes(
                task_dir,
                data.get("decision_ref"),
                data.get("plan_change_ref"),
                legacy_full_text=True,
            )
        if schema == "hermes-plan-anchor/v1":
            current.pop("plan_documents", None)
        if "research_contract" not in projection and not current.get("research_contract"):
            current.pop("research_contract", None)
        if "max_repair_count" not in projection:
            inferred_limit = default_repair_limit(str(projection.get("closure_mode") or "lean"))
            if current.get("max_repair_count") == inferred_limit:
                current.pop("max_repair_count", None)
        differences = _plan_anchor_differences(projection, current)
        return {
            "status": "clean" if not differences else "drifted",
            "id": anchor_id,
            "hash": anchor_hash,
            "differences": differences,
            "upgrade_required": True,
        }
    if (
        schema != PLAN_ANCHOR_SCHEMA
    ):
        return {
            "status": "invalid",
            "id": anchor_id,
            "hash": anchor_hash,
            "differences": ["plan_anchor"],
        }
    current = plan_anchor_projection(data, task_dir)
    if task_dir is None:
        current["plan_documents"] = deepcopy(projection.get("plan_documents", []))
    differences = _plan_anchor_differences(projection, current)
    return {
        "status": "clean" if not differences else "drifted",
        "id": anchor_id,
        "hash": anchor_hash,
        "differences": differences,
        "upgrade_required": False,
    }


def plan_anchor_projection(
    data: dict[str, Any],
    task_dir: Path | None = None,
) -> dict[str, Any]:
    """Return the semantic task contract, excluding derived execution state."""
    packages: list[dict[str, Any]] = []
    for index, raw in enumerate(data.get("work_packages") or [], start=1):
        if not isinstance(raw, dict):
            continue
        package = normalize_package(raw, index)
        packages.append(
            {
                "id": package["id"],
                "title": _normalize_contract_text(package["title"]),
                "outcome": _normalize_contract_text(package["outcome"]),
                "done_when": _normalized_contract_list(package["done_when"]),
                "evidence_required": _normalized_contract_list(package["evidence_required"]),
                "depends_on": _normalized_contract_list(package["depends_on"]),
            }
        )
    decision_ref = data.get("decision_ref")
    plan_change_ref = data.get("plan_change_ref")
    meta = data.get("meta")
    research_contract = meta.get("research_contract") if isinstance(meta, dict) else None
    return {
        "intent": _normalize_contract_text(data.get("intent")),
        "in_scope": _normalized_contract_list(data.get("in_scope")),
        "out_of_scope": _normalized_contract_list(data.get("out_of_scope")),
        "definition_of_done": _normalized_contract_list(data.get("definition_of_done")),
        "closure_mode": str(data.get("closure_mode") or "lean"),
        "max_repair_count": data.get("max_repair_count"),
        "constraints": closure_constraints(data),
        "research_contract": _normalize_contract_value(research_contract or {}),
        "research_route": research_route(data),
        "research_change_fields": _normalized_contract_list(_research_change_fields(data)),
        "decision_ref": decision_ref.strip() if isinstance(decision_ref, str) and decision_ref.strip() else None,
        "plan_change_ref": plan_change_ref.strip() if isinstance(plan_change_ref, str) and plan_change_ref.strip() else None,
        "plan_documents": _plan_document_hashes(task_dir, decision_ref, plan_change_ref),
        "work_packages": sorted(packages, key=lambda item: item["id"]),
    }


def create_plan_anchor(
    data: dict[str, Any],
    task_dir: Path | None = None,
    *,
    origin: str = "validated",
) -> dict[str, Any]:
    """Freeze the validated plan while keeping task.json as the live state."""
    projection = plan_anchor_projection(data, task_dir)
    digest = _plan_anchor_hash(projection)
    next_revision = plan_revision(data) + 1
    return {
        "schema": PLAN_ANCHOR_SCHEMA,
        "id": f"pa-{digest.removeprefix('sha256:')[:16]}",
        "hash": digest,
        "validated_at": now_utc(),
        "origin": origin,
        "source_revision": next_revision,
        "projection": projection,
    }


def _plan_anchor_hash(projection: dict[str, Any]) -> str:
    serialized = json.dumps(projection, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _normalized_contract_list(value: Any) -> list[str]:
    normalized = [_normalize_contract_text(item) for item in _string_list(value)]
    return sorted(_dedupe([item for item in normalized if item]))


def _normalize_contract_text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _normalize_contract_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): _normalize_contract_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, list):
        return [_normalize_contract_value(item) for item in value]
    if isinstance(value, str):
        return _normalize_contract_text(value)
    return deepcopy(value)


def _plan_document_hashes(
    task_dir: Path | None,
    *decision_refs: Any,
    legacy_full_text: bool = False,
) -> list[dict[str, Any]]:
    if task_dir is None:
        return []
    task_root = task_dir.resolve()
    refs: list[str] = list(PLAN_DOCUMENT_NAMES)
    for decision_ref in decision_refs:
        if isinstance(decision_ref, str) and decision_ref.strip():
            refs.append(decision_ref.strip())
    records: list[dict[str, Any]] = []
    root = get_repo_root(task_dir).resolve()
    for ref in _dedupe(refs):
        bases = [task_root, root] if not ref.startswith(".trellis/") else [root]
        resolved: Path | None = None
        for base in bases:
            candidate = (base / ref).resolve(strict=False)
            try:
                candidate.relative_to(root)
            except ValueError:
                continue
            if candidate.is_file():
                resolved = candidate
                break
        if resolved is None:
            if ref in PLAN_DOCUMENT_NAMES:
                records.append({"path": ref, "status": "missing", "hash": None})
            continue
        try:
            content = resolved.read_text(encoding="utf-8")
            try:
                path = resolved.relative_to(task_root).as_posix()
            except ValueError:
                path = resolved.relative_to(root).as_posix()
        except (OSError, UnicodeDecodeError, ValueError):
            records.append({"path": ref, "status": "unreadable", "hash": None})
            continue
        normalized = _normalize_plan_document(
            content,
            path=path,
            legacy_full_text=legacy_full_text,
        )
        records.append({
            "path": path,
            "status": "present",
            "hash": "sha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
        })
    return sorted(records, key=lambda item: str(item["path"]))


def _normalize_plan_document(
    content: str,
    *,
    path: str,
    legacy_full_text: bool = False,
) -> str:
    """Hash plan commitments while allowing append-only work notes."""
    lines = []
    excluded_section_level: int | None = None
    for raw in content.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.rstrip()
        if not legacy_full_text and path in PLAN_DOCUMENT_NAMES:
            heading = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
            if heading:
                level = len(line.lstrip()) - len(line.lstrip().lstrip("#"))
                if excluded_section_level is not None and level <= excluded_section_level:
                    excluded_section_level = None
                normalized_heading = " ".join(heading.group(1).casefold().split())
                if excluded_section_level is None and normalized_heading in NON_CONTRACT_PLAN_SECTION_HEADINGS:
                    excluded_section_level = level
            if excluded_section_level is not None:
                continue
        if excluded_section_level is not None:
            continue
        line = re.sub(r"^(\s*[-*+]\s*)\[[ xX]\]", r"\1[ ]", line)
        lines.append(line)
    return "\n".join(lines).strip() + "\n"


def _plan_anchor_differences(expected: dict[str, Any], current: dict[str, Any]) -> list[str]:
    differences: list[str] = []
    for field in (
        "intent",
        "in_scope",
        "out_of_scope",
        "definition_of_done",
        "closure_mode",
        "max_repair_count",
        "research_route",
        "research_change_fields",
        "decision_ref",
        "plan_change_ref",
        "plan_documents",
    ):
        if expected.get(field) != current.get(field):
            differences.append(field)
    differences.extend(
        _nested_contract_differences(
            "constraints",
            expected.get("constraints") or {},
            current.get("constraints") or {},
        )
    )
    differences.extend(
        _nested_contract_differences(
            "research_contract",
            expected.get("research_contract") or {},
            current.get("research_contract") or {},
        )
    )
    expected_packages = {
        str(item.get("id")): item
        for item in expected.get("work_packages") or []
        if isinstance(item, dict)
    }
    current_packages = {
        str(item.get("id")): item
        for item in current.get("work_packages") or []
        if isinstance(item, dict)
    }
    if set(expected_packages) != set(current_packages):
        differences.append("work_packages")
    for package_id in sorted(set(expected_packages) & set(current_packages)):
        for field in ("title", "outcome", "done_when", "evidence_required", "depends_on"):
            if expected_packages[package_id].get(field) != current_packages[package_id].get(field):
                differences.append(f"work_packages.{package_id}.{field}")
    return _dedupe(differences)


def _nested_contract_differences(prefix: str, expected: Any, current: Any) -> list[str]:
    if isinstance(expected, dict) and isinstance(current, dict):
        differences: list[str] = []
        for key in sorted(set(expected) | set(current)):
            child = f"{prefix}.{key}"
            if key not in expected or key not in current:
                differences.append(child)
            else:
                differences.extend(
                    _nested_contract_differences(child, expected[key], current[key])
                )
        return differences
    return [] if expected == current else [prefix]


def _pending_plan_projection_errors(
    task_dir: Path,
    data: dict[str, Any],
) -> list[str]:
    pending = data.get(PENDING_PLAN_PROJECTION_FIELD)
    if pending is None:
        return []
    if not isinstance(pending, dict):
        return ["pending approved plan projection is invalid"]
    differences = _plan_anchor_differences(
        pending,
        plan_anchor_projection(data, task_dir),
    )
    if not differences:
        return []
    return [
        "unapproved changes after plan amendment: " + ", ".join(differences[:3])
    ]


def _pending_grill_projection_errors(
    task_dir: Path,
    data: dict[str, Any],
    decision_ref: str,
) -> list[str]:
    pending = data.get(PENDING_PLAN_PROJECTION_FIELD)
    if pending is None:
        return []
    if not isinstance(pending, dict):
        return ["pending approved plan projection is invalid"]
    candidate = deepcopy(data)
    candidate["decision_ref"] = decision_ref
    current = plan_anchor_projection(candidate, task_dir)
    differences = _plan_anchor_differences(pending, current)
    unexpected = [
        item for item in differences if item not in {"decision_ref", "plan_documents"}
    ]
    if unexpected:
        return [
            "unapproved changes before research decision: "
            + ", ".join(unexpected[:3])
        ]
    if "plan_documents" in differences:
        expected_docs = {
            str(item.get("path")): item
            for item in pending.get("plan_documents") or []
            if isinstance(item, dict)
        }
        current_docs = {
            str(item.get("path")): item
            for item in current.get("plan_documents") or []
            if isinstance(item, dict)
        }
        changed_paths = {
            path
            for path in set(expected_docs) | set(current_docs)
            if expected_docs.get(path) != current_docs.get(path)
        }
        allowed_path = _plan_reference_path(task_dir, decision_ref)
        if allowed_path is None or changed_paths - {allowed_path}:
            return [
                "unapproved plan document changes before research decision: "
                + ", ".join(sorted(changed_paths)[:3])
            ]
    return []


def _set_pending_plan_projection(task_dir: Path, data: dict[str, Any]) -> None:
    data[PENDING_PLAN_PROJECTION_FIELD] = plan_anchor_projection(data, task_dir)


def _plan_reference_path(task_dir: Path, reference: str) -> str | None:
    root = get_repo_root(task_dir).resolve()
    task_root = task_dir.resolve()
    bases = [task_root, root] if not reference.startswith(".trellis/") else [root]
    for base in bases:
        candidate = (base / reference).resolve(strict=False)
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        if not candidate.is_file():
            continue
        try:
            return candidate.relative_to(task_root).as_posix()
        except ValueError:
            try:
                return candidate.relative_to(root).as_posix()
            except ValueError:
                return None
    return None


def _allowed_existing_drift_for_amend(field: str) -> set[str]:
    if field == "plan_documents":
        return {"plan_documents"}
    parts = field.split(".")
    if parts[0] == "work_packages" and len(parts) == 3:
        return {field}
    if parts[0] == "constraints" and len(parts) == 2:
        return {field}
    if len(parts) == 1 and field in {
        "intent",
        "in_scope",
        "out_of_scope",
        "definition_of_done",
        "closure_mode",
        "max_repair_count",
    }:
        return {field}
    research_parts = _research_field_parts(field)
    return {"research_contract." + ".".join(research_parts)} if research_parts else set()


def _require_clean_plan_anchor(task_dir: Path, data: dict[str, Any]) -> None:
    status = plan_anchor_status(data, task_dir)
    if status["status"] == "clean":
        return
    if status["status"] == "missing":
        raise ClosureError("validated plan anchor is missing; run closure.py validate before continuing")
    detail = ", ".join(status["differences"][:3]) or "plan contract"
    raise ClosureError(f"plan anchor drift detected ({detail}); record an approved closure.py amend")


def _clear_plan_anchor_blockers(data: dict[str, Any]) -> None:
    data["blockers"] = [
        item
        for item in _string_list(data.get("blockers"))
        if not item.startswith(PLAN_DRIFT_BLOCKER_PREFIX)
    ]


def research_route(data: dict[str, Any]) -> str:
    """Return the compatible route for a closure task without mutating it."""
    value = data.get("research_route")
    return value if value in RESEARCH_ROUTES else "delivery"


def research_route_rule(data: dict[str, Any]) -> str:
    route = research_route(data)
    if route == "exploration":
        return "Protocol or functional model change: record a completed grill before validate."
    if route == "execution":
        return "Frozen protocol: run seeds or pre-approved parameter search only."
    return "No protocol change: equivalent refactors and performance work stay delivery."


def research_route_summary(data: dict[str, Any]) -> str:
    route = research_route(data)
    changes = _compact_list(_research_change_fields(data), 3) or "-"
    grill = "complete" if data.get("grill_completed") is True else (
        "required" if route == "exploration" else "not required"
    )
    return (
        f"Route: {RESEARCH_ROUTE_LABELS[route]} | "
        f"Research changes: {changes} | Grill: {grill}"
    )


def skill_route_guidance(data: dict[str, Any]) -> str:
    """Return one compact, phase-aware skill and role routing hint."""
    phase = str(data.get("hermes_phase") or "planning")
    route = research_route(data)
    if phase == "planning":
        if route == "exploration" and data.get("grill_completed") is not True:
            return (
                "main leads a focused grill-me decision; planner may propose options, "
                "but cannot approve the research change"
            )
        return (
            "main analyzes intent, scope, done criteria and 1-4 outcome packages; "
            "brainstorm only for unresolved requirements"
        )
    if phase == "ready":
        return (
            "main starts the next package and dispatches by permission; "
            "do not preload unrelated skills"
        )
    if phase == "running":
        return (
            "coder uses before-dev for code work (TDD only when selected); "
            "runner records formal experiments with hermes-research"
        )
    if phase == "review":
        if data.get("current_work_package"):
            return (
                "runner verifies execution and reviewer checks independently; "
                "trellis-check is only for code work"
            )
        return (
            "reviewer:closure audits completion; main evaluates update-spec only "
            "for reviewed durable knowledge"
        )
    if phase == "blocked":
        return (
            "main separates technical failure from a negative research result; "
            "break-loop is only for repeated technical failure, handoff on pause"
        )
    if phase == "closed":
        return (
            "main coordinates finish-work; reviewer preserves closure independence "
            "and runner performs final validation/archive commands"
        )
    return "main routes only the skills justified by the current recorded state"


def _research_change_fields(data: dict[str, Any]) -> list[str]:
    raw = data.get("research_change_fields")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item.strip()]


def _normalize_research_change_fields(values: list[str]) -> list[str]:
    normalized = [RESEARCH_CHANGE_ALIASES.get(value.strip(), value.strip()) for value in values]
    invalid = sorted({value for value in normalized if value not in RESEARCH_CHANGE_FIELDS})
    if invalid:
        raise ClosureError(
            "unknown research change field: " + ", ".join(invalid)
        )
    return _dedupe(normalized)


def _short_title(value: str, index: int) -> str:
    compact = re.sub(r"\s+", " ", value).strip().rstrip("。.")
    if not compact:
        return f"Work package {index}"
    return compact if len(compact) <= 60 else compact[:57].rstrip() + "..."


def candidate_work_packages(
    intent: str,
    definition_of_done: list[str],
) -> list[dict[str, Any]]:
    criteria = [item.strip() for item in definition_of_done if item.strip()]
    outcome = intent.strip() or "Complete the task's observable result"
    return [
        {
            "id": "WP1",
            "title": _short_title(outcome, 1),
            "outcome": outcome,
            "done_when": criteria or [outcome],
            "evidence_required": [],
            "depends_on": [],
            "status": "pending",
            "evidence_refs": [],
            "blocker": None,
        }
    ]


def parse_implement_work_packages(
    implement_path: Path,
    definition_of_done: list[str],
) -> list[dict[str, Any]]:
    """Read explicit implementation units without treating every DoD item as a unit."""
    if not implement_path.is_file():
        return []
    try:
        lines = implement_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []

    units: list[dict[str, Any]] = []
    section_level: int | None = None
    current: dict[str, Any] | None = None
    collecting_done = False
    for line in lines:
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if heading:
            level = len(heading.group(1))
            text = heading.group(2).strip()
            if IMPLEMENT_SECTION_RE.match(text):
                section_level = level
                current = None
                collecting_done = False
                continue
            explicit = IMPLEMENT_UNIT_RE.match(text)
            if explicit or (section_level is not None and level > section_level):
                title = (explicit.group(1) if explicit else text).strip()
                current = {"title": title, "outcome": title, "done_when": []}
                units.append(current)
                collecting_done = False
                continue
            if section_level is not None and level <= section_level:
                section_level = None
            current = None
            collecting_done = False
            continue
        if current is None:
            continue
        outcome = IMPLEMENT_OUTCOME_RE.match(line.strip())
        if outcome:
            current["outcome"] = outcome.group(1).strip()
            collecting_done = False
            continue
        done = IMPLEMENT_DONE_RE.match(line.strip())
        if done:
            value = done.group(1).strip()
            if value:
                current["done_when"].append(value)
            collecting_done = True
            continue
        bullet = re.match(r"^\s*[-*]\s+(.+)$", line)
        if collecting_done and bullet:
            current["done_when"].append(bullet.group(1).strip())
        elif line.strip():
            collecting_done = False

    packages: list[dict[str, Any]] = []
    for index, unit in enumerate(units, start=1):
        outcome = str(unit["outcome"]).strip()
        if not outcome:
            continue
        packages.append(
            normalize_package(
                {
                    "id": f"WP{index}",
                    "title": _short_title(str(unit["title"]), index),
                    "outcome": outcome,
                    "done_when": _dedupe(unit["done_when"]) or [outcome],
                },
                index,
            )
        )
    if packages:
        known = " ".join(
            f"{item['title']} {item['outcome']} {' '.join(item['done_when'])}"
            for item in packages
        ).casefold()
        unmatched = [item for item in definition_of_done if item.casefold() not in known]
        if unmatched:
            packages[-1]["done_when"] = _dedupe([*packages[-1]["done_when"], *unmatched])
    return packages


def normalize_package(raw: dict[str, Any], index: int) -> dict[str, Any]:
    return {
        "id": str(raw.get("id") or f"WP{index}"),
        "title": str(raw.get("title") or f"Work package {index}"),
        "outcome": str(raw.get("outcome") or ""),
        "done_when": _string_list(raw.get("done_when")),
        "evidence_required": _string_list(raw.get("evidence_required")),
        "depends_on": _string_list(raw.get("depends_on")),
        "status": str(raw.get("status") or "pending"),
        "evidence_refs": _string_list(raw.get("evidence_refs")),
        "blocker": raw.get("blocker") if isinstance(raw.get("blocker"), str) else None,
    }


def plan_closure(
    task_dir: Path,
    data: dict[str, Any],
    *,
    intent: str | None = None,
    in_scope: list[str] | None = None,
    out_of_scope: list[str] | None = None,
    definition_of_done: list[str] | None = None,
    packages: list[dict[str, Any]] | None = None,
    context_pins: list[str] | None = None,
    mode: str | None = None,
    research_route_name: str | None = None,
    research_change_fields: list[str] | None = None,
) -> list[str]:
    old_phase = str(data.get("hermes_phase") or "planning")
    if data.get(PENDING_PLAN_PROJECTION_FIELD) is not None:
        raise ClosureError(
            "an approved amendment is pending validation; do not re-plan it"
        )
    if is_closure_task(data) and old_phase != "planning":
        raise ClosureError("validated or active plans must change through closure.py amend")
    ensure_closure_defaults(data, mode)
    if intent is not None:
        data["intent"] = intent.strip()
    if not str(data.get("intent") or "").strip():
        data["intent"] = str(data.get("description") or data.get("title") or "").strip()
    if in_scope is not None:
        data["in_scope"] = _dedupe(in_scope)
    if out_of_scope is not None:
        data["out_of_scope"] = _dedupe(out_of_scope)
    if definition_of_done is not None:
        data["definition_of_done"] = _dedupe(definition_of_done)
    if context_pins is not None:
        data["context_pins"] = _dedupe(context_pins)
    normalized_research_changes: list[str] | None = None
    if research_change_fields is not None:
        normalized_research_changes = _normalize_research_change_fields(
            research_change_fields
        )
        if normalized_research_changes:
            if research_route_name in {"delivery", "execution"}:
                raise ClosureError(
                    "research protocol changes require the exploration route"
                )
            if research_route_name is None:
                research_route_name = "exploration"
    if research_route_name is not None:
        if research_route_name not in RESEARCH_ROUTES:
            raise ClosureError("research route must be delivery, execution, or exploration")
        data["research_route"] = research_route_name
        data["grill_completed"] = False
        data["decision_ref"] = None
    if normalized_research_changes is not None:
        data["research_change_fields"] = normalized_research_changes
        data["grill_completed"] = False
        data["decision_ref"] = None
    if not _string_list(data.get("definition_of_done")):
        data["definition_of_done"] = parse_prd_definition_of_done(task_dir / "prd.md")

    selected = packages
    warnings: list[str] = []
    if selected is None and not isinstance(data.get("work_packages"), list):
        selected = []
    if selected is None and not data.get("work_packages"):
        selected = parse_implement_work_packages(
            task_dir / "implement.md",
            _string_list(data.get("definition_of_done")),
        )
        if not selected:
            selected = candidate_work_packages(
                str(data.get("intent") or ""),
                _string_list(data.get("definition_of_done")),
            )
            warnings.append(
                "No explicit work package or implementation unit found in implement.md; created one safe work package."
            )
    if selected is not None:
        data["work_packages"] = [normalize_package(item, i) for i, item in enumerate(selected, start=1)]

    _reset_incomplete_packages(data)
    data["status"] = "planning"
    data["hermes_phase"] = "planning"
    data["closure_state"] = "open"
    data["current_work_package"] = None
    data["next_action"] = "Run closure.py validate before starting work."
    if mode:
        data["max_repair_count"] = default_repair_limit(str(data["closure_mode"]))
    save_task(task_dir, data)
    count = len(data.get("work_packages") or [])
    if count >= 5:
        warnings.append(
            f"{count} work packages exceed the lean default; consider multiple Trellis tasks."
        )
    return warnings


def set_research_route(
    task_dir: Path,
    data: dict[str, Any],
    *,
    route: str | None,
    research_change_fields: list[str] | None,
    clear_research_changes: bool,
    actor: str,
) -> dict[str, Any]:
    """Record a planning-time research route without adding another workflow."""
    if route is None and research_change_fields is None and not clear_research_changes:
        raise ClosureError("set --route, --research-change, or --clear-research-changes")
    ensure_closure_defaults(data)
    if data.get(PENDING_PLAN_PROJECTION_FIELD) is not None:
        raise ClosureError(
            "an approved amendment is pending validation; change the route through amend"
        )
    if data.get("hermes_phase") != "planning":
        raise ClosureError("research route can only be marked during planning")
    if route is not None and route not in RESEARCH_ROUTES:
        raise ClosureError("research route must be delivery, execution, or exploration")
    if research_change_fields is not None and clear_research_changes:
        raise ClosureError("cannot combine --research-change with --clear-research-changes")

    before = {
        "research_route": research_route(data),
        "research_change_fields": _research_change_fields(data),
        "grill_completed": data.get("grill_completed") is True,
        "decision_ref": data.get("decision_ref"),
    }
    normalized_research_changes: list[str] | None = None
    if research_change_fields is not None:
        normalized_research_changes = _normalize_research_change_fields(
            research_change_fields
        )
    next_route = route if route is not None else research_route(data)
    next_fields = (
        normalized_research_changes
        if normalized_research_changes is not None
        else [] if clear_research_changes else _research_change_fields(data)
    )
    if next_fields and next_route in {"delivery", "execution"}:
        if route is not None:
            raise ClosureError("research protocol changes require the exploration route")
        next_route = "exploration"

    data["research_route"] = next_route
    data["research_change_fields"] = next_fields

    changed = before["research_route"] != research_route(data) or (
        before["research_change_fields"] != _research_change_fields(data)
    )
    if changed:
        data["grill_completed"] = False
        data["decision_ref"] = None
    data["next_action"] = closure_next_action(data)
    save_task(task_dir, data)
    after = {
        "research_route": research_route(data),
        "research_change_fields": _research_change_fields(data),
        "grill_completed": data.get("grill_completed") is True,
        "decision_ref": data.get("decision_ref"),
    }
    append_event(
        task_dir,
        "research_route_updated",
        actor=actor,
        old_state=json.dumps(before, ensure_ascii=False, separators=(",", ":")),
        new_state=json.dumps(after, ensure_ascii=False, separators=(",", ":")),
        reason="planning-time research route recorded",
    )
    return after


def mark_grill_complete(
    task_dir: Path,
    data: dict[str, Any],
    *,
    actor: str,
    decision_ref: str,
) -> None:
    ensure_closure_defaults(data)
    if data.get("hermes_phase") != "planning":
        raise ClosureError("grill completion can only be marked during planning")
    if research_route(data) != "exploration":
        raise ClosureError("grill completion is only required for exploration")
    if not _research_change_fields(data):
        raise ClosureError("exploration must record at least one research change field")
    normalized_ref, decision_errors = _validate_decision_ref(task_dir, decision_ref)
    if decision_errors:
        raise ClosureError("; ".join(decision_errors))
    pending_errors = _pending_grill_projection_errors(task_dir, data, normalized_ref)
    if pending_errors:
        raise ClosureError("; ".join(pending_errors))
    data["grill_completed"] = True
    data["decision_ref"] = normalized_ref
    data["next_action"] = closure_next_action(data)
    if data.get(PENDING_PLAN_PROJECTION_FIELD) is not None:
        _set_pending_plan_projection(task_dir, data)
    _save_task_with_events(
        task_dir,
        data,
        [{
            "event_type": "grill_completed",
            "actor": actor,
            "old_state": "pending",
            "new_state": "complete",
            "reason": "exploration grill completed",
            "extra": {"decision_ref": normalized_ref},
        }],
    )


def validate_closure(
    data: dict[str, Any],
    task_dir: Path | None = None,
    *,
    check_plan_anchor: bool = True,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    if data.get("closure_mode") not in CLOSURE_MODES:
        errors.append("closure_mode must be lean, standard, or publication")
    errors.extend(_validate_research_route(data))
    if research_route(data) == "exploration" and data.get("grill_completed") is True:
        decision_ref = data.get("decision_ref")
        if not isinstance(decision_ref, str) or not decision_ref.strip():
            warnings.append(
                "legacy completed grill has no decision_ref; record one at the next research amendment"
            )
        elif task_dir is not None:
            _, decision_errors = _validate_decision_ref(task_dir, decision_ref)
            errors.extend(decision_errors)
    phase = data.get("hermes_phase")
    closure_state = data.get("closure_state")
    if phase not in HERMES_PHASES:
        errors.append("hermes_phase is invalid")
    if closure_state not in {"open", "closed"}:
        errors.append("closure_state must be open or closed")
    # hermes_phase is authoritative for closure tasks. The legacy status field
    # remains an interoperability hint and must not send ready/running/review
    # work back through the legacy planning workflow.
    task_status = data.get("status")
    if task_status is not None and not isinstance(task_status, str):
        warnings.append("legacy task status is not a string; hermes_phase remains authoritative")
    if phase == "closed" and closure_state != "closed":
        errors.append("closed phase requires closure_state=closed")
    if phase != "closed" and closure_state == "closed":
        errors.append("closure_state=closed requires hermes_phase=closed")
    if phase in {"planning", "ready", "closed"} and data.get("current_work_package") is not None:
        errors.append(f"hermes_phase {phase} cannot have a current work package")
    current_id = data.get("current_work_package")
    current_package = next(
        (
            package for package in data.get("work_packages") or []
            if isinstance(package, dict) and package.get("id") == current_id
        ),
        None,
    )
    if current_id is not None and current_package is None:
        errors.append(f"current_work_package references unknown package {current_id}")
    expected_current_status = {
        "running": "running",
        "review": "review",
        "blocked": "blocked",
    }.get(str(phase))
    if phase == "running" and current_package is None and not any(
        isinstance(package, dict) and package.get("status") in {"pending", "ready"}
        for package in data.get("work_packages") or []
    ):
        errors.append("running phase without a current package requires pending or ready work")
    if current_package is not None and expected_current_status:
        if current_package.get("status") != expected_current_status:
            errors.append(
                f"current package status {current_package.get('status')} conflicts with hermes_phase {phase}"
            )
    for field in ("repair_count", "max_repair_count"):
        value = data.get(field)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            errors.append(f"{field} must be a non-negative integer")
    for field in ("plan_revision", "state_revision"):
        if field in data and not _valid_revision(data.get(field)):
            errors.append(f"{field} must be a non-negative integer")
    if "task_revision" in data and data.get("task_revision") != plan_revision(data):
        errors.append("task_revision must equal plan_revision")
    if (
        "state_revision" in data
        and "hermes_revision" in data
        and data.get("state_revision") != data.get("hermes_revision")
    ):
        errors.append("state_revision must equal hermes_revision")
    if "hermes_revision" in data and not _valid_revision(data.get("hermes_revision")):
        errors.append("hermes_revision must be a non-negative integer")
    if not str(data.get("intent") or "").strip():
        errors.append("intent is required")
    if not _string_list(data.get("definition_of_done")):
        errors.append("definition_of_done is required")
    if _string_list(data.get("blockers")):
        errors.append("unresolved blockers must be resolved before validation")
    if check_plan_anchor and phase != "planning":
        anchor = plan_anchor_status(data, task_dir)
        if anchor["status"] == "missing":
            errors.append("validated plan anchor is missing; run closure.py validate")
        elif anchor["status"] != "clean":
            changed = ", ".join(anchor["differences"][:3]) or "plan contract"
            errors.append(f"plan anchor drift detected: {changed}; use closure.py amend")

    raw_pins = data.get("context_pins")
    pins = _string_list(raw_pins)
    if isinstance(raw_pins, list) and len(pins) != len(raw_pins):
        errors.append("context_pins must be an array of non-empty strings")
    if len(pins) > 3:
        errors.append("context_pins supports at most 3 entries")
    raw_constraints = data.get("constraints")
    if raw_constraints is not None and not isinstance(raw_constraints, dict):
        errors.append("constraints must be an object")
    elif isinstance(raw_constraints, dict):
        unknown_constraints = sorted(set(raw_constraints) - CONSTRAINT_FIELDS)
        if unknown_constraints:
            errors.append("constraints contains unsupported fields: " + ", ".join(unknown_constraints))
        for field in ("excluded_platforms", "excluded_paths"):
            value = raw_constraints.get(field, [])
            if not isinstance(value, list) or len(_string_list(value)) != len(value):
                errors.append(f"constraints.{field} must be an array of non-empty strings")
        for path in _string_list(raw_constraints.get("excluded_paths")):
            normalized = path.replace("\\", "/")
            if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized) or ".." in Path(normalized).parts:
                errors.append("constraints.excluded_paths must use repository-relative patterns")
                break
        level = raw_constraints.get("validation_level", "targeted")
        if level not in VALIDATION_LEVELS:
            errors.append("constraints.validation_level must be targeted, basic, or standard")

    packages = data.get("work_packages")
    if not isinstance(packages, list) or not packages:
        errors.append("at least one work package is required")
        packages = []
    if len(packages) >= 5:
        warnings.append("5 or more work packages: consider splitting into multiple Trellis tasks")

    ids: list[str] = []
    normalized_packages: list[dict[str, Any]] = []
    for index, raw in enumerate(packages, start=1):
        if not isinstance(raw, dict):
            errors.append(f"WP{index} must be an object")
            continue
        package = normalize_package(raw, index)
        normalized_packages.append(package)
        package_id = package["id"]
        if not package_id:
            errors.append(f"WP{index} id is required")
        elif package_id in ids:
            errors.append(f"duplicate work package id: {package_id}")
        ids.append(package_id)
        if not package["outcome"].strip():
            errors.append(f"{package_id}: outcome is required")
        if not package["title"].strip():
            errors.append(f"{package_id}: title is required")
        if not package["done_when"]:
            errors.append(f"{package_id}: done_when is required")
        if package["status"] not in PACKAGE_STATUSES:
            errors.append(f"{package_id}: invalid status {package['status']}")
        if is_microstep(package["outcome"]):
            errors.append(f"{package_id}: outcome describes a microstep, not an observable result")
        if is_validation_only(package["outcome"]):
            errors.append(f"{package_id}: validation belongs in done_when, not a separate package")

    id_set = set(ids)
    graph: dict[str, list[str]] = {}
    for package in normalized_packages:
        package_id = package["id"]
        deps = package["depends_on"]
        graph[package_id] = deps
        for dependency in deps:
            if dependency not in id_set:
                errors.append(f"{package_id}: unknown dependency {dependency}")
            if dependency == package_id:
                errors.append(f"{package_id}: package cannot depend on itself")
    if _has_dependency_cycle(graph):
        errors.append("work package dependencies contain a cycle")

    in_scope = _string_list(data.get("in_scope"))
    out_scope = _string_list(data.get("out_of_scope"))
    for package in normalized_packages:
        text = f"{package['title']} {package['outcome']}".casefold()
        for excluded in out_scope:
            excluded_text = excluded.casefold().strip()
            if excluded_text and _scope_phrase_in_text(excluded_text, text) and not any(
                _scope_phrase_in_text(excluded_text, item.casefold()) for item in in_scope
            ):
                errors.append(f"{package['id']}: conflicts with out_of_scope item '{excluded}'")
    return _dedupe(errors), _dedupe(warnings)


def _validate_research_route(data: dict[str, Any]) -> list[str]:
    """Validate optional route state while accepting older closure task files."""
    route_present = "research_route" in data
    related_present = any(
        field in data for field in ("research_change_fields", "grill_completed")
    )
    if not route_present and not related_present:
        return []

    errors: list[str] = []
    route = data.get("research_route")
    if route not in RESEARCH_ROUTES:
        return ["research_route must be delivery, execution, or exploration"]
    raw_fields = data.get("research_change_fields")
    if not isinstance(raw_fields, list) or any(
        not isinstance(item, str) or not item.strip() for item in raw_fields
    ):
        errors.append("research_change_fields must be an array of non-empty strings")
        fields: list[str] = []
    else:
        fields = _dedupe(raw_fields)
        invalid = sorted(set(fields) - RESEARCH_CHANGE_FIELDS)
        if invalid:
            errors.append(
                "research_change_fields contains unsupported fields: "
                + ", ".join(invalid)
            )
    grill_completed = data.get("grill_completed")
    if not isinstance(grill_completed, bool):
        errors.append("grill_completed must be a boolean")
    if route == "exploration":
        if not fields:
            errors.append("exploration requires at least one research change field")
        if grill_completed is not True:
            errors.append("exploration requires a completed grill before validation")
    elif fields:
        errors.append("research protocol changes require the exploration route")
    if "model_architecture" in fields and route != "exploration":
        errors.append("model_architecture changes require the exploration route")
    return errors


def validate_and_ready(
    task_dir: Path,
    data: dict[str, Any],
    *,
    actor: str,
) -> tuple[list[str], list[str]]:
    ensure_closure_defaults(data)
    if data.get("closure_state") == "closed":
        return ["closed tasks must be reopened through closure.py plan"], []
    previous_anchor = plan_anchor_status(data, task_dir)
    pending_present = data.get(PENDING_PLAN_PROJECTION_FIELD) is not None
    pending_errors = _pending_plan_projection_errors(task_dir, data)
    if previous_anchor["status"] == "invalid":
        return ["plan anchor is invalid; restore it before validation"], []
    if previous_anchor["status"] == "drifted" and not pending_present:
        changed = ", ".join(previous_anchor["differences"][:3]) or "plan contract"
        return [f"plan anchor drift detected: {changed}; use closure.py amend"], []
    if pending_errors:
        return pending_errors, []
    errors, warnings = validate_closure(data, task_dir, check_plan_anchor=False)
    if errors:
        return errors, warnings
    old_phase = str(data.get("hermes_phase") or "planning")
    anchor_created = old_phase == "planning" or previous_anchor["status"] == "missing"
    if anchor_created:
        data.pop(PENDING_PLAN_PROJECTION_FIELD, None)
        data["plan_anchor"] = create_plan_anchor(data, task_dir)
        _clear_plan_anchor_blockers(data)
    _refresh_ready_packages(data)
    data["hermes_phase"] = "ready"
    data["status"] = "in_progress"
    data["next_action"] = closure_next_action(data)
    events: list[dict[str, Any]] = []
    if old_phase != "ready":
        events.append({
            "event_type": "phase_changed",
            "actor": actor,
            "old_state": old_phase,
            "new_state": "ready",
            "reason": "closure plan validated",
        })
    if anchor_created:
        anchor = data["plan_anchor"]
        events.append({
            "event_type": "plan_validated",
            "actor": actor,
            "old_state": previous_anchor["hash"] or "none",
            "new_state": anchor["hash"],
            "reason": "closure plan validated and anchored",
            "extra": {
                "plan_anchor_id": anchor["id"],
                "source_revision": anchor["source_revision"],
                "plan_anchor": anchor,
            },
        })
    _save_task_with_events(task_dir, data, events)
    return [], warnings


def package_by_id(data: dict[str, Any], package_id: str) -> dict[str, Any]:
    for package in data.get("work_packages") or []:
        if isinstance(package, dict) and package.get("id") == package_id:
            return package
    raise ClosureError(f"unknown work package: {package_id}")


def next_ready_package_id(data: dict[str, Any]) -> str | None:
    """Return the next dependency-ready package without persisting state."""
    _refresh_ready_packages(data)
    package = next(
        (
            item for item in data.get("work_packages") or []
            if isinstance(item, dict) and item.get("status") == "ready"
        ),
        None,
    )
    return str(package.get("id")) if package else None


def start_package(
    task_dir: Path,
    data: dict[str, Any],
    package_id: str | None,
    *,
    actor: str,
    reason: str = "",
) -> dict[str, Any]:
    ensure_closure_defaults(data)
    errors, _ = validate_closure(data, task_dir)
    if errors:
        raise ClosureError("plan is not valid: " + "; ".join(errors))
    if data.get("hermes_phase") == "planning":
        raise ClosureError("run closure.py validate before starting a package")
    current = data.get("current_work_package")
    if current:
        current_package = package_by_id(data, str(current))
        if current_package.get("status") in {"running", "review", "blocked"}:
            raise ClosureError(f"{current} is still {current_package.get('status')}")
    _refresh_ready_packages(data)
    if package_id:
        package = package_by_id(data, package_id)
    else:
        package = next(
            (item for item in data.get("work_packages") or [] if item.get("status") == "ready"),
            None,
        )
        if package is None:
            raise ClosureError("no ready work package")
    if package.get("status") != "ready":
        raise ClosureError(f"{package.get('id')} is not ready")
    old_phase = str(data.get("hermes_phase") or "ready")
    package["status"] = "running"
    package["blocker"] = None
    data["current_work_package"] = package["id"]
    data["hermes_phase"] = "running"
    data["status"] = "in_progress"
    data["next_action"] = closure_next_action(data)
    save_task(task_dir, data)
    if old_phase != "running":
        append_event(
            task_dir,
            "phase_changed",
            actor=actor,
            old_state=old_phase,
            new_state="running",
            package_id=package["id"],
            reason=reason or "work package started",
        )
    append_event(
        task_dir,
        "package_started",
        actor=actor,
        old_state="ready",
        new_state="running",
        package_id=package["id"],
        reason=reason,
    )
    return package


def check_package(
    task_dir: Path,
    data: dict[str, Any],
    package_id: str | None,
    *,
    actor: str,
) -> dict[str, Any]:
    _require_clean_plan_anchor(task_dir, data)
    resolved = package_id or str(data.get("current_work_package") or "")
    if not resolved:
        raise ClosureError("no current work package")
    package = package_by_id(data, resolved)
    if package.get("status") != "running":
        raise ClosureError(f"{resolved} must be running before review")
    dispatch_blockers = _string_list(package.get("dispatch_blockers"))
    if dispatch_blockers:
        raise ClosureError(
            f"{resolved} has unresolved dispatch blockers: {', '.join(dispatch_blockers)}"
        )
    old_phase = str(data.get("hermes_phase") or "running")
    package["status"] = "review"
    data["current_work_package"] = resolved
    data["hermes_phase"] = "review"
    data["status"] = "in_progress"
    data["next_action"] = closure_next_action(data)
    save_task(task_dir, data)
    append_event(
        task_dir,
        "phase_changed",
        actor=actor,
        old_state=old_phase,
        new_state="review",
        package_id=resolved,
        reason="work package entered review",
    )
    return package


def complete_package(
    task_dir: Path,
    data: dict[str, Any],
    package_id: str | None,
    *,
    actor: str,
    evidence_refs: list[str] | None = None,
    disposition: str = "done",
    reason: str = "",
) -> dict[str, Any]:
    _require_clean_plan_anchor(task_dir, data)
    if disposition not in DISPOSED_PACKAGE_STATUSES:
        raise ClosureError("disposition must be done, deferred, or waived")
    resolved = package_id or str(data.get("current_work_package") or "")
    if not resolved:
        raise ClosureError("no current work package")
    package = package_by_id(data, resolved)
    old_status = str(package.get("status") or "")
    if old_status in DISPOSED_PACKAGE_STATUSES:
        return package
    current_id = data.get("current_work_package")
    if current_id and current_id != resolved:
        raise ClosureError(f"{current_id} is still the current work package")
    dispatch_blockers = _string_list(package.get("dispatch_blockers"))
    if dispatch_blockers:
        raise ClosureError(
            f"{resolved} has unresolved dispatch blockers: {', '.join(dispatch_blockers)}"
        )
    refs = _dedupe([*package.get("evidence_refs", []), *(evidence_refs or [])])
    if disposition == "done":
        if old_status != "review":
            raise ClosureError(f"{resolved} must be in review before done")
        if not refs:
            raise ClosureError(f"{resolved} requires validation evidence before done")
        invalid_refs = _invalid_evidence_refs(task_dir, refs)
        if invalid_refs:
            raise ClosureError(
                f"{resolved} evidence refs must be existing repository files or evidence ledger ids: "
                + ", ".join(invalid_refs)
            )
        missing_required = _missing_required_evidence(task_dir, package, refs)
        if missing_required:
            raise ClosureError(
                f"{resolved} is missing required evidence: " + ", ".join(missing_required)
            )
    elif not reason.strip():
        raise ClosureError(f"{disposition} requires a reason")
    if disposition == "done":
        _validate_blank_bootstrap_completion(task_dir, data, resolved)
    package["status"] = disposition
    package["evidence_refs"] = refs
    package["blocker"] = None
    data["current_work_package"] = None
    data["blockers"] = [
        item for item in _string_list(data.get("blockers"))
        if resolved not in item
    ]
    _refresh_ready_packages(data)
    if all(
        item.get("status") in DISPOSED_PACKAGE_STATUSES
        for item in data.get("work_packages") or []
    ):
        data["hermes_phase"] = "review"
        data["next_action"] = closure_next_action(data)
    else:
        data["hermes_phase"] = "running"
        data["next_action"] = closure_next_action(data)
    data["status"] = "in_progress"
    save_task(task_dir, data)
    new_phase = str(data.get("hermes_phase") or "running")
    old_phase = "review"
    append_event(
        task_dir,
        "package_completed",
        actor=actor,
        old_state=old_status,
        new_state=disposition,
        package_id=resolved,
        reason=reason,
        evidence_refs=refs,
    )
    if new_phase != old_phase:
        append_event(
            task_dir,
            "phase_changed",
            actor=actor,
            old_state=old_phase,
            new_state=new_phase,
            package_id=resolved,
            reason="work package disposed",
        )
    return package


def block_package(
    task_dir: Path,
    data: dict[str, Any],
    package_id: str | None,
    *,
    actor: str,
    reason: str,
) -> dict[str, Any]:
    resolved = package_id or str(data.get("current_work_package") or "")
    if not resolved:
        raise ClosureError("no current work package")
    if not reason.strip():
        raise ClosureError("block reason is required")
    package = package_by_id(data, resolved)
    old_phase = str(data.get("hermes_phase") or "running")
    old_status = str(package.get("status") or "")
    if old_status in DISPOSED_PACKAGE_STATUSES:
        raise ClosureError("completed packages cannot be blocked")
    package["status"] = "blocked"
    package["blocker"] = reason.strip()
    data["current_work_package"] = resolved
    blocker = f"{resolved}: {reason.strip()}"
    data["blockers"] = _dedupe([*_string_list(data.get("blockers")), blocker])
    data["hermes_phase"] = "blocked"
    data["status"] = "in_progress"
    data["next_action"] = f"Resolve blocker for {resolved}; do not widen task scope."
    save_task(task_dir, data)
    append_event(
        task_dir,
        "package_blocked",
        actor=actor,
        old_state=old_status,
        new_state="blocked",
        package_id=resolved,
        reason=reason,
    )
    if old_phase != "blocked":
        append_event(
            task_dir,
            "phase_changed",
            actor=actor,
            old_state=old_phase,
            new_state="blocked",
            package_id=resolved,
            reason=reason,
        )
    write_handoff(task_dir, data, get_repo_root(task_dir))
    return package


def audit_closure(
    task_dir: Path,
    data: dict[str, Any],
    *,
    write_report: bool = False,
) -> dict[str, Any]:
    gaps: list[dict[str, Any]] = []
    warnings: list[str] = []
    anchor = plan_anchor_status(data, task_dir)
    if anchor["status"] == "missing":
        gaps.append(_gap(None, "validated plan anchor", "运行 closure.py validate 固定当前计划"))
    elif anchor["status"] != "clean":
        changed = ", ".join(anchor["differences"][:3]) or "plan contract"
        gaps.append(
            _gap(
                None,
                f"plan anchor drift: {changed}",
                "记录经批准的 closure.py amend，再重新 validate",
            )
        )
    errors, _ = validate_closure(data, task_dir, check_plan_anchor=False)
    for error in errors:
        gaps.append(_gap(None, error, "修正 task.json closure plan 后重新 validate"))
    packages = [item for item in data.get("work_packages") or [] if isinstance(item, dict)]
    if data.get("hermes_phase") == "planning":
        gaps.append(_gap(None, "validated closure plan", "运行 closure.py validate"))
    if data.get("hermes_phase") == "blocked":
        gaps.append(_gap(None, "blocked closure phase", "解决阻塞或取得人工批准"))
    for package in packages:
        package_id = str(package.get("id") or "")
        status = package.get("status")
        dispatch_blockers = _string_list(package.get("dispatch_blockers"))
        if dispatch_blockers:
            gaps.append(
                _gap(
                    package_id,
                    f"dispatch blockers: {', '.join(dispatch_blockers)}",
                    "supersede or resolve the blocked dispatch",
                )
            )
        if status not in DISPOSED_PACKAGE_STATUSES:
            gaps.append(_gap(package_id, f"package status is {status}", "完成、defer 或 waive 该工作包"))
        if status == "done":
            evidence_refs = _string_list(package.get("evidence_refs"))
            invalid_refs = _invalid_evidence_refs(task_dir, evidence_refs)
            if not evidence_refs:
                gaps.append(_gap(package_id, "validation evidence", "登记基础验证 evidence_refs"))
            elif invalid_refs:
                gaps.append(
                    _gap(
                        package_id,
                        "invalid evidence refs: " + ", ".join(invalid_refs),
                        "使用已有仓库文件或 evidence ledger id 重新登记证据",
                    )
                )
            missing_required = _missing_required_evidence(task_dir, package, evidence_refs)
            if missing_required:
                gaps.append(
                    _gap(
                        package_id,
                        "required evidence: " + ", ".join(missing_required),
                        "补齐 evidence_required 对应引用",
                    )
                )
    gaps.extend(_blank_bootstrap_gaps(task_dir, data))

    done_clauses = {
        clause.casefold().strip()
        for package in packages
        if package.get("status") == "done"
        for clause in _string_list(package.get("done_when"))
    }
    for item in _string_list(data.get("definition_of_done")):
        normalized = item.casefold().strip()
        if normalized and not any(
            normalized == clause or normalized in clause or clause in normalized
            for clause in done_clauses
        ):
            gaps.append(_gap(None, item, "由已完成工作包覆盖并登记验证证据"))

    blockers = _string_list(data.get("blockers"))
    for blocker in blockers:
        gaps.append(_gap(None, blocker, "解决 blocker 或经批准调整计划"))

    mode = str(data.get("closure_mode") or "lean")
    runtime_errors, runtime_warnings = closure_mode_gate(
        get_repo_root(task_dir),
        mode,
        task_id=str(data.get("id") or task_dir.name),
    )
    for error in runtime_errors:
        gaps.append(_gap(None, "context firewall", error))
    warnings.extend(runtime_warnings)
    gaps.extend(_dispatch_gaps(task_dir, mode))
    if mode in {"standard", "publication"}:
        gaps.extend(_standard_gaps(task_dir))
    if mode == "publication":
        gaps.extend(_publication_gaps(task_dir))

    gaps = _dedupe_gaps(gaps)
    if not gaps and write_report:
        write_closure_report(task_dir, data)
    if not gaps and not (task_dir / "closure-report.md").is_file() and write_report:
        gaps.append(_gap(None, "closure-report.md", "生成简短 closure report"))

    status = "all_met" if not gaps else "blocked" if blockers or data.get("hermes_phase") == "blocked" else "has_gaps"
    return {"status": status, "gaps": gaps, "mode": mode, "warnings": warnings}


def record_closure_audit_attempt(
    task_dir: Path,
    data: dict[str, Any],
    result: dict[str, Any],
    *,
    command: str,
) -> None:
    """Record a bounded receipt so Stop does not repeat a rejected close loop."""
    path = task_dir / "hermes" / "last-closure-audit.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    gaps = [item for item in result.get("gaps") or [] if isinstance(item, dict)]
    if not write_json_atomic(path, {
        "schema": "hermes-closure-audit/v1",
        "command": command,
        "status": result.get("status"),
        "plan_revision": plan_revision(data),
        "state_revision": state_revision(data),
        "runtime_revision": closure_runtime_revision(task_dir),
        "gap_count": len(gaps),
        "gaps": [
            {
                "work_package": item.get("work_package"),
                "missing": item.get("missing"),
                "next_action": item.get("next_action"),
            }
            for item in gaps[:3]
        ],
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }):
        raise ClosureError("cannot record the closure audit receipt")


def closure_runtime_revision(task_dir: Path) -> str:
    """Hash structured records plus local work that can invalidate an audit."""
    digest = hashlib.sha256()
    repo_root = get_repo_root(task_dir)
    receipt_path = task_dir / "hermes" / "last-closure-audit.json"
    paths = sorted((task_dir / "hermes" / "dispatches").glob("*.dispatch.json"))
    paths.extend([
        task_dir / "hermes" / "worker_records.jsonl",
        task_dir / "hermes" / "run_manifest.jsonl",
    ])

    for directory in (
        task_dir / "research",
        task_dir / "hermes" / "research",
        task_dir / "hermes" / "reviews",
    ):
        if directory.is_dir():
            paths.extend(sorted(path for path in directory.rglob("*") if path.is_file()))

    try:
        status = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=repo_root,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            capture_output=True,
            check=False,
        )
    except OSError:
        status = None
    if status is not None and status.returncode == 0:
        for entry in status.stdout.split("\0"):
            if not entry:
                continue
            raw_path = entry[3:] if len(entry) >= 3 and entry[2] == " " else entry
            normalized = raw_path.replace("\\", "/").removeprefix("./")
            if not normalized or normalized.startswith(".trellis/.runtime/"):
                continue
            candidate = repo_root / normalized
            if candidate == receipt_path:
                continue
            paths.append(candidate)

    seen: set[str] = set()
    for path in paths:
        try:
            relative = path.relative_to(repo_root).as_posix()
        except ValueError:
            continue
        if relative in seen or path == receipt_path:
            continue
        seen.add(relative)
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        try:
            stat = path.stat()
        except OSError:
            digest.update(b"missing")
            digest.update(b"\0")
            continue
        digest.update(f"{stat.st_size}:{stat.st_mtime_ns}".encode("ascii"))
        digest.update(b"\0")
        if stat.st_size <= 1024 * 1024:
            try:
                digest.update(path.read_bytes())
            except OSError:
                digest.update(b"unreadable")
        digest.update(b"\0")
    return digest.hexdigest()


def _is_blank_bootstrap(data: dict[str, Any]) -> bool:
    meta = data.get("meta")
    return (
        isinstance(meta, dict)
        and meta.get("hermes_bootstrap_kind") == "blank"
        and str(data.get("id") or "") == "00-bootstrap-guidelines"
    )


def _project_context_has_content(path: Path) -> bool:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        value = line.strip()
        if not value or value.startswith("#") or value.startswith("<!--"):
            continue
        if re.match(r"^-\s+[^:]+:\s*$", value):
            continue
        return True
    return False


def _first_planned_task(task_dir: Path) -> Path | None:
    for candidate in sorted(task_dir.parent.iterdir()):
        if not candidate.is_dir() or candidate.name in {"archive", task_dir.name}:
            continue
        data = read_json(candidate / FILE_TASK_JSON)
        if not isinstance(data, dict):
            continue
        intent = str(data.get("intent") or "").strip()
        done_when = _string_list(data.get("definition_of_done"))
        packages = data.get("work_packages")
        if intent and intent.casefold() != "tbd" and done_when and all(
            item.casefold() != "tbd" for item in done_when
        ) and isinstance(packages, list) and packages:
            return candidate
    return None


def _blank_bootstrap_gaps(task_dir: Path, data: dict[str, Any]) -> list[dict[str, Any]]:
    if not _is_blank_bootstrap(data):
        return []
    packages = {str(item.get("id")): item for item in data.get("work_packages") or [] if isinstance(item, dict)}
    gaps: list[dict[str, Any]] = []
    wp1 = packages.get("WP1")
    if wp1 and wp1.get("status") == "done":
        missing = [
            name
            for name in ("BACKGROUND.md", "RESEARCH_PLAN.md", "CONSTRAINTS.md")
            if not _project_context_has_content(task_dir.parent.parent / "project" / name)
        ]
        if missing:
            gaps.append(_gap("WP1", "project contract: " + ", ".join(missing), "填写已确认事实后重新登记 WP1"))
    wp2 = packages.get("WP2")
    if wp2 and wp2.get("status") == "done" and _first_planned_task(task_dir) is None:
        gaps.append(_gap("WP2", "planned first task", "创建首个任务并填写 intent、definition_of_done 和 work_packages"))
    return gaps


def _validate_blank_bootstrap_completion(task_dir: Path, data: dict[str, Any], package_id: str) -> None:
    if not _is_blank_bootstrap(data):
        return
    if package_id == "WP1":
        missing = [
            name
            for name in ("BACKGROUND.md", "RESEARCH_PLAN.md", "CONSTRAINTS.md")
            if not _project_context_has_content(task_dir.parent.parent / "project" / name)
        ]
        if missing:
            raise ClosureError("WP1 requires confirmed project context in: " + ", ".join(missing))
    elif package_id == "WP2" and _first_planned_task(task_dir) is None:
        raise ClosureError("WP2 requires a first task with intent, definition_of_done, and work_packages")


def _evidence_ledger_ids(task_dir: Path) -> set[str]:
    return {
        str(item.get("id")).strip()
        for item in _read_jsonl_values(task_dir / "hermes" / "evidence_ledger.jsonl")
        if isinstance(item.get("id"), str) and str(item.get("id")).strip()
    }


def _repository_evidence_ref(task_dir: Path, reference: str) -> str | None:
    normalized = reference.replace("\\", "/").strip()
    if (
        not normalized
        or normalized.startswith("/")
        or re.match(r"^[A-Za-z]:/", normalized)
        or ".." in Path(normalized).parts
    ):
        return None
    root = get_repo_root(task_dir).resolve()
    try:
        candidate = (root / normalized).resolve(strict=True)
        relative = candidate.relative_to(root)
    except (OSError, ValueError):
        return None
    if not candidate.is_file():
        return None
    return relative.as_posix()


def _invalid_evidence_refs(task_dir: Path, refs: list[str]) -> list[str]:
    ledger_ids = _evidence_ledger_ids(task_dir)
    invalid: list[str] = []
    for reference in refs:
        normalized = reference.strip()
        if normalized in ledger_ids or _repository_evidence_ref(task_dir, normalized):
            continue
        invalid.append(reference)
    return _dedupe(invalid)


def _missing_required_evidence(
    task_dir: Path,
    package: dict[str, Any],
    refs: list[str],
) -> list[str]:
    required = _string_list(package.get("evidence_required"))
    if not required:
        return []
    valid_refs = [ref for ref in refs if ref not in _invalid_evidence_refs(task_dir, refs)]
    if len(valid_refs) < len(required):
        return ["sufficient evidence refs"]
    file_refs = {
        normalized
        for ref in valid_refs
        if (normalized := _repository_evidence_ref(task_dir, ref)) is not None
    }
    missing: list[str] = []
    for requirement in required:
        required_file = _repository_evidence_ref(task_dir, requirement)
        if required_file is not None and required_file not in file_refs:
            missing.append(requirement)
    return _dedupe(missing)


def repair_closure(
    task_dir: Path,
    data: dict[str, Any],
    *,
    actor: str,
) -> dict[str, Any]:
    ensure_closure_defaults(data)
    before = audit_closure(task_dir, data, write_report=False)
    anchor = plan_anchor_status(data, task_dir)
    if anchor["status"] != "clean":
        return before
    if before["status"] == "all_met":
        return before
    has_package_gap = any(gap.get("package") for gap in before.get("gaps") or [])
    if before["status"] == "blocked" and not has_package_gap:
        data["hermes_phase"] = "blocked"
        data["status"] = "in_progress"
        data["next_action"] = "Resolve the recorded blocker or obtain required human approval."
        save_task(task_dir, data)
        write_handoff(task_dir, data, get_repo_root(task_dir))
        return before
    count = int(data.get("repair_count") or 0)
    limit = int(data.get("max_repair_count") or default_repair_limit(str(data.get("closure_mode"))))
    if count >= limit:
        return _block_repair_limit(task_dir, data, actor, before, count, limit)
    data["repair_count"] = count + 1
    old_phase = str(data.get("hermes_phase") or "review")
    repair_package = _prepare_repair_package(data, before)
    if repair_package and repair_package.get("status") == "running":
        data["hermes_phase"] = "running"
    elif repair_package and repair_package.get("status") == "review":
        data["hermes_phase"] = "review"
    else:
        data["hermes_phase"] = "review"
    data["status"] = "in_progress"
    repair_gap = next(
        (
            gap for gap in before.get("gaps") or []
            if repair_package and gap.get("package") == repair_package.get("id")
        ),
        before["gaps"][0] if before.get("gaps") else None,
    )
    data["next_action"] = str(repair_gap["action"]) if repair_gap else "Re-run audit."
    save_task(task_dir, data)
    append_event(
        task_dir,
        "repair_started",
        actor=actor,
        old_state=old_phase,
        new_state=str(data["hermes_phase"]),
        package_id=str(repair_package.get("id")) if repair_package else None,
        reason="; ".join(str(item["missing"]) for item in before["gaps"][:3]),
    )
    after = audit_closure(task_dir, data, write_report=True)
    return after


def amend_plan(
    task_dir: Path,
    data: dict[str, Any],
    *,
    field: str,
    new_value: Any,
    reason: str,
    actor: str,
    affected_packages: list[str] | None = None,
    approved_by: str | None = None,
    decision_ref: str | None = None,
) -> dict[str, Any]:
    if not field or not reason.strip():
        raise ClosureError("field and change reason are required")
    _validate_amend_field(data, field)
    for package_id in affected_packages or []:
        package_by_id(data, package_id)
    root_field = field.split(".", 1)[0]
    risk_field = field.split(".")[-1]
    research_parts = _research_field_parts(field)
    research_change = next(
        (part for part in research_parts if part in RESEARCH_CHANGE_FIELDS),
        None,
    )
    plan_document_change = field == "plan_documents"
    if plan_document_change and new_value != "current":
        raise ClosureError("plan_documents amendment value must be current")
    high_risk = (
        root_field in HIGH_RISK_FIELDS
        or risk_field in HIGH_RISK_FIELDS
        or research_change is not None
    )
    anchor = plan_anchor_status(data, task_dir)
    anchored = anchor["status"] != "missing"
    pending_present = data.get(PENDING_PLAN_PROJECTION_FIELD) is not None
    pending_errors = _pending_plan_projection_errors(task_dir, data)
    if pending_errors:
        raise ClosureError("; ".join(pending_errors))
    if anchor["status"] == "invalid":
        raise ClosureError("plan anchor is invalid; restore it before amending")
    if anchor["status"] == "drifted" and not pending_present:
        allowed_drift = _allowed_existing_drift_for_amend(field)
        unexpected_drift = [
            item for item in anchor["differences"] if item not in allowed_drift
        ]
        if unexpected_drift:
            raise ClosureError(
                "amendment contains unrelated plan drift: "
                + ", ".join(unexpected_drift[:3])
            )
    acceptance_change = _is_acceptance_amendment(field)
    requires_human_approval = high_risk or (
        anchored and (acceptance_change or plan_document_change)
    )
    requires_decision_ref = anchored and (
        high_risk or acceptance_change or plan_document_change
    )
    normalized_decision_ref: str | None = None
    decision_errors: list[str] = []
    if decision_ref:
        normalized_decision_ref, decision_errors = _validate_decision_ref(
            task_dir,
            decision_ref,
            require_plan_change_context=requires_decision_ref,
        )
    elif requires_decision_ref:
        decision_errors = [
            f"approved plan change requires --decision-ref: {field}"
        ]
    old_phase = str(data.get("hermes_phase") or "planning")
    old_value = _read_change_value(data, field)
    incomplete_ids = [
        str(package.get("id"))
        for package in data.get("work_packages") or []
        if isinstance(package, dict)
        and package.get("status") not in DISPOSED_PACKAGE_STATUSES
        and package.get("id")
    ]
    semantic_ids = list(affected_packages or [])
    if not semantic_ids and field.startswith("work_packages."):
        semantic_ids = [field.split(".", 2)[1]]
    affected_ids = _dedupe([*semantic_ids, *incomplete_ids])
    human_approved = str(approved_by or "").casefold() in {"human", "root", "human/root"}
    approval_complete = human_approved and not decision_errors
    previous_route = research_route(data)
    previous_changes = _research_change_fields(data)
    requires_independent_task = (
        research_change == "model_architecture" and approval_complete
    )
    applied = not requires_human_approval or approval_complete
    if requires_independent_task:
        applied = False
        data["research_route"] = "exploration"
        data["research_change_fields"] = _dedupe(
            [*previous_changes, "model_architecture"]
        )
        blocker = "model architecture requires an independent exploration task"
        data["blockers"] = _dedupe([*_string_list(data.get("blockers")), blocker])
        data["closure_state"] = "open"
        data["hermes_phase"] = "blocked"
        data["status"] = "in_progress"
        data["next_action"] = (
            "Create a new exploration task for the model architecture change and "
            "complete its grill before validation."
        )
    elif applied:
        if requires_decision_ref:
            data["plan_change_ref"] = normalized_decision_ref
        if not plan_document_change:
            _write_change_value(data, field, new_value)
        _reset_incomplete_packages(data)
        _clear_plan_anchor_blockers(data)
        data["closure_state"] = "open"
        data["hermes_phase"] = "planning"
        data["status"] = "planning"
        if research_change is not None:
            data["decision_ref"] = None
            data["grill_completed"] = False
            data["research_route"] = "exploration"
            data["research_change_fields"] = _dedupe(
                [*_research_change_fields(data), research_change]
            )
            data["next_action"] = closure_next_action(data)
        else:
            data["next_action"] = "Run closure.py validate after the plan amendment."
        approval_blocker = f"high-risk plan change requires human approval: {field}"
        acceptance_blocker = f"approved plan change requires human approval: {field}"
        decision_blocker = f"approved plan change requires decision record: {field}"
        data["blockers"] = [
            item for item in _string_list(data.get("blockers"))
            if item not in {approval_blocker, acceptance_blocker, decision_blocker}
            and item != f"approved plan change requires --decision-ref: {field}"
        ]
        if field == "closure_mode" and str(new_value) in CLOSURE_MODES:
            data["max_repair_count"] = default_repair_limit(str(new_value))
        if field == "max_repair_count":
            data["blockers"] = [
                item for item in _string_list(data.get("blockers"))
                if not item.startswith("repair limit reached")
            ]
        if anchored:
            _set_pending_plan_projection(task_dir, data)
    else:
        blockers: list[str] = []
        if requires_human_approval and not human_approved:
            prefix = "high-risk" if high_risk else "approved"
            blockers.append(f"{prefix} plan change requires human approval: {field}")
        if decision_errors:
            blockers.extend(decision_errors)
        data["blockers"] = _dedupe([*_string_list(data.get("blockers")), *blockers])
        data["hermes_phase"] = "blocked"
        data["status"] = "in_progress"
        data["next_action"] = f"Record the decision evidence and obtain human approval for {field} before applying the amendment."
    events: list[dict[str, Any]] = [{
        "event_type": "plan_amended",
        "actor": actor,
        "old_state": json.dumps(old_value, ensure_ascii=False, separators=(",", ":")),
        "new_state": json.dumps(new_value, ensure_ascii=False, separators=(",", ":")),
        "reason": reason,
        "extra": {
            "affected_packages": affected_ids,
            "field": field,
            "approval_requirement": "human" if requires_human_approval else "none",
            "decision_requirement": "required" if requires_decision_ref else "none",
            "approved_by": approved_by,
            "applied": applied,
            "research_change": research_change,
            "decision_ref": normalized_decision_ref,
            "acceptance_change": acceptance_change,
            "plan_anchor_differences": anchor["differences"],
            "previous_plan_anchor_id": anchor["id"],
            "previous_plan_anchor_hash": anchor["hash"],
            "proposed_plan_documents": (
                _plan_document_hashes(task_dir, normalized_decision_ref)
                if plan_document_change
                else None
            ),
            "pending_projection_hash": (
                _plan_anchor_hash(data[PENDING_PLAN_PROJECTION_FIELD])
                if isinstance(data.get(PENDING_PLAN_PROJECTION_FIELD), dict)
                else None
            ),
        },
    }]
    if requires_independent_task:
        events.append({
            "event_type": "research_route_updated",
            "actor": actor,
            "old_state": json.dumps(
                {
                    "research_route": previous_route,
                    "research_change_fields": previous_changes,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            "new_state": json.dumps(
                {
                    "research_route": data["research_route"],
                    "research_change_fields": data["research_change_fields"],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            "reason": "model architecture change requires an independent exploration task",
        })
    new_phase = str(data.get("hermes_phase") or old_phase)
    if new_phase != old_phase:
        events.append({
            "event_type": "phase_changed",
            "actor": actor,
            "old_state": old_phase,
            "new_state": new_phase,
            "reason": f"plan amendment: {field}",
        })
    _save_task_with_events(task_dir, data, events)
    if not applied:
        write_handoff(task_dir, data, get_repo_root(task_dir))
    if requires_independent_task:
        raise ClosureError(
            "model architecture requires an independent exploration task; "
            "create a new task and plan it as exploration"
        )
    if requires_human_approval and not human_approved:
        prefix = "high-risk change" if high_risk else "approved plan change"
        raise ClosureError(f"{prefix} {field} requires --approved-by human/root")
    if decision_errors:
        raise ClosureError("; ".join(decision_errors))
    return {"field": field, "old_value": old_value, "new_value": new_value, "high_risk": high_risk}


def close_task(
    task_dir: Path,
    data: dict[str, Any],
    *,
    actor: str,
) -> dict[str, Any]:
    with task_state_lock(task_dir):
        current = read_json(task_dir / FILE_TASK_JSON)
        if not isinstance(current, dict):
            raise ClosureError("cannot read task.json while closing")
        if state_revision(current) != state_revision(data):
            raise ClosureError("task changed while close was being prepared; rerun audit")
        if current.get("closure_state") == "closed" and current.get("hermes_phase") == "closed":
            data.clear()
            data.update(current)
            return audit_closure(task_dir, data, write_report=True)
        result = audit_closure(task_dir, current, write_report=True)
        if result["status"] != "all_met":
            return result
        old_phase = str(current.get("hermes_phase") or "review")
        original = deepcopy(current)
        closed = deepcopy(current)
        closed["hermes_phase"] = "closed"
        closed["closure_state"] = "closed"
        closed["status"] = "completed"
        closed["completedAt"] = datetime.now().strftime("%Y-%m-%d")
        closed["current_work_package"] = None
        closed["next_action"] = "Archive the closed Trellis task when ready."
        save_task(task_dir, closed, lock_held=True)
        try:
            append_event(
                task_dir,
                "task_closed",
                actor=actor,
                old_state=old_phase,
                new_state="closed",
                reason="closure audit passed",
                lock_held=True,
            )
        except ClosureError:
            if not write_json_atomic(task_dir / FILE_TASK_JSON, original):
                raise ClosureError(
                    "task close event failed and task rollback also failed; manual recovery required"
                )
            data.clear()
            data.update(original)
            raise
        data.clear()
        data.update(closed)
    try:
        write_handoff(task_dir, data, get_repo_root(task_dir))
    except OSError:
        pass
    return {
        "status": "all_met",
        "gaps": [],
        "mode": data.get("closure_mode"),
        "warnings": result.get("warnings") or [],
    }


def _dispatch_gaps(task_dir: Path, mode: str) -> list[dict[str, Any]]:
    dispatch_dir = task_dir / "hermes" / "dispatches"
    if not dispatch_dir.is_dir():
        return []
    gaps: list[dict[str, Any]] = []
    unfinished = {"created", "validated", "running", "result_returned", "rewrite_required"}
    for path in sorted(dispatch_dir.glob("*.dispatch.json")):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            gaps.append(_gap(None, "invalid dispatch state", "修复或移除损坏的派发记录"))
            continue
        job_id = str(value.get("job_id") or path.name.removesuffix(".dispatch.json"))
        status = value.get("status")
        if status in unfinished:
            gaps.append(_gap(value.get("work_package"), f"unconfirmed dispatch {job_id}", "确认或处置派发结果"))
        if status in {"blocked", "failed"}:
            gaps.append(_gap(value.get("work_package"), f"blocked dispatch {job_id}", "修复派发或取得所需人工处置"))
    return gaps


def build_capsule(task_dir: Path, data: dict[str, Any], root: Path | None = None) -> str:
    current_id = data.get("current_work_package")
    current = None
    if current_id:
        try:
            current = package_by_id(data, str(current_id))
        except ClosureError:
            current = None
    scope = _compact_list(_string_list(data.get("in_scope")), 2, 52)
    excluded = _compact_list(_string_list(data.get("out_of_scope")), 2, 52)
    blockers = _compact_list(_string_list(data.get("blockers")), 2, 65)
    constraints = closure_constraints(data)
    anchor = plan_anchor_status(data, task_dir)
    gates = closure_gate_status(task_dir, data)
    anchor_label = anchor["id"] or "unvalidated"
    anchor_state = anchor["status"]
    pending_approvals = pending_approval_summaries(task_dir, data)
    head = [
        "Task: " + _clip(
            f"{data.get('id') or task_dir.name} | {data.get('title') or task_dir.name}",
            82,
        ),
        f"Intent: {_clip(str(data.get('intent') or data.get('description') or ''), 92)}",
        f"Scope: {scope or '-'} | Out: {excluded or '-'}",
        f"Mode/Phase: {data.get('closure_mode', 'lean')} / {data.get('hermes_phase', 'planning')}",
    ]
    optional: list[str] = []
    if pending_approvals:
        pending = pending_approvals[0]
        requirements = "+".join(pending["requirements"])
        optional.append(
            "Pending approval: "
            + f"{pending['field']} @ r{pending['task_revision']}; {requirements}; "
            + _clip(pending["recovery_condition"], 90)
        )
    optional.extend([
        f"Plan anchor: {anchor_label} / {anchor_state}",
        "Gates: literature " + gates["literature_research"]["status"]
        + "; execution " + gates["formal_execution"]["status"]
        + "; review " + gates["formal_review"]["status"],
        "Gate unblock: " + _clip(gates["formal_execution"]["unblock"], 90),
        _clip(research_route_summary(data), 110),
        "Route rule: " + _clip(research_route_rule(data), 90),
        f"Verify: {constraints['validation_level']} | Excluded: {_compact_list(constraints['excluded_platforms'], 2, 50) or '-'}",
    ])
    tail = [
        "Definition: " + _compact_list(_string_list(data.get("definition_of_done")), 2, 88),
        "Current: " + _clip(
            f"{current_id or '-'}" + (f" - {current.get('outcome') or ''}" if current else ""),
            82,
        ),
    ]
    if current:
        tail.append("Done when: " + _compact_list(_string_list(current.get("done_when")), 3, 92))
    decision_ref = data.get("decision_ref")
    if isinstance(decision_ref, str) and decision_ref.strip():
        optional.append("Decision ref: " + _clip(decision_ref.strip(), 80))
    tail.append(f"Next: {_clip(closure_next_action(data), 82)}")
    tail.append(f"Blockers: {blockers or '-'}")
    refs = _context_refs(task_dir, data, root or get_repo_root())[:3]
    if refs:
        tail.append("Refs: " + _clip(", ".join(_clip(ref, 52) for ref in refs), 118))
    lines = [*head, *tail]
    for line in optional:
        candidate = [*head, line, *lines[len(head):]]
        if len("\n".join(candidate)) <= 1000:
            lines = candidate
            head.append(line)
    return "\n".join(lines)


def pending_approval_summaries(task_dir: Path, data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return unresolved approval requirements from the latest amendment per field.

    The event log is historical evidence, while task.json remains authoritative.
    Looking only at the latest amendment for each field prevents an old rejected
    proposal from remaining visible after the same change was later approved.
    """
    latest_by_field: dict[str, dict[str, Any]] = {}
    for event in _read_jsonl_values(task_dir / "hermes" / "task-events.jsonl"):
        if event.get("event_type") != "plan_amended":
            continue
        field = event.get("field")
        if isinstance(field, str) and field.strip():
            latest_by_field[field] = event

    revision = plan_revision(data)
    pending: list[dict[str, Any]] = []
    for event in latest_by_field.values():
        if event.get("applied") is not False:
            continue
        approval_required = event.get("approval_requirement") == "human"
        approval_granted = str(event.get("approved_by") or "").casefold() in {
            "human",
            "root",
            "human/root",
        }
        decision_required = event.get("decision_requirement") == "required"
        if "decision_requirement" not in event:
            field = str(event.get("field") or "")
            decision_required = any(
                f"requires --decision-ref: {field}" in str(blocker)
                for blocker in _string_list(data.get("blockers"))
            )
        decision_recorded = isinstance(event.get("decision_ref"), str) and bool(
            str(event.get("decision_ref")).strip()
        )
        needs_human = approval_required and not approval_granted
        needs_decision = decision_required and not decision_recorded
        if not needs_human and not needs_decision:
            continue
        requirements: list[str] = []
        if needs_decision:
            requirements.append("decision record")
        if needs_human:
            requirements.append("human approval")
        recovery = "Add " + " and ".join(requirements) + ", then rerun amend."
        pending.append(
            {
                "field": str(event["field"]),
                "task_revision": revision,
                "requirements": requirements,
                "requires_decision_record": needs_decision,
                "requires_human_approval": needs_human,
                "recovery_condition": recovery,
            }
        )
    return pending


def closure_timeline(
    task_dir: Path,
    data: dict[str, Any],
    *,
    limit: int = 12,
) -> dict[str, Any]:
    """Return a short replay index without exposing raw logs or event payloads."""
    if limit < 1:
        raise ClosureError("timeline limit must be at least 1")
    entries: list[dict[str, Any]] = []
    event_labels = {
        "plan_validated": "plan validated",
        "plan_anchor_initialized": "plan anchor initialized",
        "plan_drift_detected": "plan drift detected",
        "phase_changed": "phase changed",
        "package_started": "package started",
        "package_completed": "package completed",
        "package_blocked": "package blocked",
        "plan_amended": "plan amendment recorded",
        "research_route_updated": "research route updated",
        "grill_completed": "exploration decision recorded",
        "repair_started": "bounded repair started",
        "task_closed": "task closed",
        "task_archived": "task archived",
        "lifecycle_reconciled": "lifecycle reconciled",
    }
    dispatch_labels = {
        "dispatch_validated": "dispatch validated",
        "dispatch_started": "dispatch started",
        "result_confirmed": "result confirmed",
        "result_rejected": "result rejected",
    }
    for event in _read_jsonl_tail_values(
        task_dir / "hermes" / "task-events.jsonl",
        limit,
    ):
        event_type = event.get("event_type")
        timestamp = event.get("timestamp")
        if not isinstance(event_type, str) or not isinstance(timestamp, str):
            continue
        summary = event_labels.get(event_type, "closure event recorded")
        field = event.get("field")
        if isinstance(field, str) and field.strip():
            summary += f": {field.strip()}"
        entries.append(
            {
                "timestamp": timestamp,
                "source": "task",
                "event": event_type,
                "package_id": event.get("package_id") if isinstance(event.get("package_id"), str) else None,
                "summary": summary,
            }
        )
    for event in _read_jsonl_tail_values(
        task_dir / "hermes" / "dispatch_audit.jsonl",
        limit,
    ):
        event_name = event.get("event")
        timestamp = event.get("timestamp")
        if not isinstance(event_name, str) or not isinstance(timestamp, str):
            continue
        entries.append(
            {
                "timestamp": timestamp,
                "source": "dispatch",
                "event": event_name,
                "job_id": event.get("job_id") if isinstance(event.get("job_id"), str) else None,
                "summary": dispatch_labels.get(event_name, "dispatch audit recorded"),
            }
        )
    entries.sort(key=lambda item: (str(item["timestamp"]), str(item["source"]), str(item["event"])))
    return {
        "task_id": data.get("id") or task_dir.name,
        "plan_revision": plan_revision(data),
        "state_revision": state_revision(data),
        "task_revision": plan_revision(data),
        "hermes_revision": state_revision(data),
        "entries": entries[-min(limit, 100):],
    }


def format_closure_timeline(value: dict[str, Any]) -> str:
    lines = [
        f"Timeline: {value.get('task_id')} @ plan r{value.get('plan_revision', value.get('task_revision', 0))}",
    ]
    entries = value.get("entries") if isinstance(value.get("entries"), list) else []
    if not entries:
        lines.append("- no recorded closure events")
        return "\n".join(lines)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        subject = entry.get("package_id") or entry.get("job_id")
        suffix = f" [{subject}]" if subject else ""
        lines.append(
            f"- {entry.get('timestamp')} {entry.get('source')}:{entry.get('event')}{suffix}: "
            f"{entry.get('summary')}"
        )
    return "\n".join(lines)


def write_handoff(
    task_dir: Path,
    data: dict[str, Any],
    root: Path | None = None,
    *,
    additional_changed_files: list[str] | None = None,
) -> Path:
    plan_revision_text = str(plan_revision(data))
    state_revision_text = str(state_revision(data))
    packages = [item for item in data.get("work_packages") or [] if isinstance(item, dict)]
    completed = [str(item.get("id")) for item in packages if item.get("status") == "done"]
    evidence = _dedupe([
        ref
        for item in packages
        for ref in _string_list(item.get("evidence_refs"))
    ])
    changed, integrity_warnings = _task_changed_file_records(task_dir, data)
    changed = _dedupe([*changed, *(additional_changed_files or [])])[:20]
    failed_attempts = _recent_event_reasons(task_dir, {"package_blocked", "repair_started"})
    anchor = plan_anchor_status(data, task_dir)
    content = "\n".join(
        [
            "# Task Handoff",
            "",
            "## Plan Revision",
            plan_revision_text,
            "",
            "## State Revision",
            state_revision_text,
            "",
            "## Task Revision",
            state_revision_text,
            "",
            "## Current Goal",
            str(data.get("intent") or data.get("title") or "-"),
            "",
            "## Plan Anchor",
            f"{anchor['id'] or '-'} ({anchor['status']})",
            "",
            "## Definition of Done",
            _markdown_items(_string_list(data.get("definition_of_done"))),
            "",
            "## Current Phase",
            str(data.get("hermes_phase") or "-"),
            "",
            "## Current Package",
            str(data.get("current_work_package") or "-"),
            "",
            "## Completed Packages",
            _markdown_items(completed),
            "",
            "## Files Changed",
            _markdown_items(changed),
            "",
            "## Integrity Warnings",
            _markdown_items(integrity_warnings),
            "",
            "## Artifacts/Evidence",
            _markdown_items(evidence),
            "",
            "## Failed Attempts",
            _markdown_items(failed_attempts),
            "",
            "## Blockers",
            _markdown_items(_string_list(data.get("blockers"))),
            "",
            "## Next Action",
            closure_next_action(data),
            "",
            "## Do Not Do",
            "- Do not widen scope or change research contracts without an approved amend event.",
            "",
        ]
    )
    path = task_dir / "HANDOFF.md"
    if not write_text_atomic(path, content):
        raise ClosureError("cannot write HANDOFF.md")
    return path
def write_closure_report(task_dir: Path, data: dict[str, Any]) -> Path:
    packages = [item for item in data.get("work_packages") or [] if isinstance(item, dict)]
    results = [
        f"- {item.get('id')}: {item.get('status')} - {item.get('outcome')}"
        for item in packages
    ]
    evidence = _dedupe([
        ref
        for item in packages
        for ref in _string_list(item.get("evidence_refs"))
    ])
    deferred = [
        f"{item.get('id')}: {item.get('status')} - {item.get('blocker') or 'recorded disposition'}"
        for item in packages
        if item.get("status") in {"deferred", "waived"}
    ]
    content = "\n".join(
        [
            "# Closure Report",
            "",
            "## Intent",
            str(data.get("intent") or "-"),
            "",
            "## Scope",
            _markdown_items(_string_list(data.get("in_scope"))),
            "",
            "## Definition of Done",
            _markdown_items(_string_list(data.get("definition_of_done"))),
            "",
            "## Work Package Results",
            "\n".join(results) if results else "- None",
            "",
            "## Evidence and Artifacts",
            _markdown_items(evidence),
            "",
            "## Deferred or Waived Work",
            _markdown_items(deferred),
            "",
            "## Open Limitations",
            _markdown_items(_string_list(data.get("blockers"))) if data.get("blockers") else "- None recorded",
            "",
            "## Final Verdict",
            "Closure audit passed." if not data.get("blockers") else "Blocked pending listed limitations.",
            "",
            "## Reproduction / Validation Commands",
            "- See evidence_refs and Hermes run_manifest.jsonl where applicable.",
            "",
        ]
    )
    path = task_dir / "closure-report.md"
    path.write_text(content, encoding="utf-8")
    return path


def format_audit_yaml(result: dict[str, Any]) -> str:
    lines = [f"status: {result['status']}", f"mode: {result['mode']}"]
    warnings = _string_list(result.get("warnings"))
    if warnings:
        lines.append("warnings:")
        for warning in warnings:
            lines.append(f"  - {_yaml_scalar(warning)}")
    gaps = result.get("gaps") or []
    if not gaps:
        lines.append("gaps: []")
        return "\n".join(lines)
    lines.append("gaps:")
    for gap in gaps:
        lines.append(f"  - package: {gap.get('package') or 'task'}")
        lines.append(f"    missing: {_yaml_scalar(str(gap.get('missing') or ''))}")
        lines.append(f"    action: {_yaml_scalar(str(gap.get('action') or ''))}")
    return "\n".join(lines)


def _standard_gaps(task_dir: Path) -> list[dict[str, Any]]:
    hermes = task_dir / "hermes"
    run_records = _read_jsonl_values(hermes / "run_manifest.jsonl")
    artifact_records = _read_jsonl_values(hermes / "artifact_ledger.jsonl")
    evidence_records = _read_jsonl_values(hermes / "evidence_ledger.jsonl")
    claim_records = _read_jsonl_values(hermes / "claim_ledger.jsonl")
    compare_records = _read_jsonl_values(hermes / "compare.jsonl")
    gaps: list[dict[str, Any]] = []
    if not run_records or not any(item.get("exit_code") == 0 for item in run_records):
        gaps.append(_gap(None, "successful run manifest", "登记至少一次成功运行"))
    if not artifact_records or not all(_valid_artifact_hash(item.get("hash")) for item in artifact_records):
        gaps.append(_gap(None, "artifact hash", "登记产物路径与 hash"))
    has_metrics = bool(compare_records) or any(isinstance(item.get("metrics"), dict) and item.get("metrics") for item in run_records)
    if not has_metrics:
        gaps.append(_gap(None, "metrics", "在 run manifest 或 compare 中登记指标"))
    if not evidence_records:
        gaps.append(_gap(None, "evidence", "登记可追溯 evidence"))
    if not claim_records:
        gaps.append(_gap(None, "claim limitations", "登记结果适用范围和限制"))
    elif any(not str(item.get("limits") or "").strip() for item in claim_records):
        gaps.append(_gap(None, "claim limitations", "为每个 claim 记录限制"))
    return gaps


def _publication_gaps(task_dir: Path) -> list[dict[str, Any]]:
    hermes = task_dir / "hermes"
    compare_records = _read_jsonl_values(hermes / "compare.jsonl")
    claim_records = _read_jsonl_values(hermes / "claim_ledger.jsonl")
    approval_records = _read_jsonl_values(hermes / "approval_records.jsonl")
    evidence_ids = {
        str(item.get("id")) for item in _read_jsonl_values(hermes / "evidence_ledger.jsonl") if item.get("id")
    }
    claim_ids = {str(item.get("id")) for item in claim_records if item.get("id")}
    gaps: list[dict[str, Any]] = []
    quality_ok = bool(compare_records) and all(
        item.get("passed") is True
        and isinstance(item.get("sample_count"), int)
        and (item.get("variance") is not None or item.get("confidence_interval") is not None)
        and bool(_string_list(item.get("evidence_refs")))
        and all(ref in evidence_ids for ref in _string_list(item.get("evidence_refs")))
        and bool(_string_list(item.get("claim_refs")))
        and all(ref in claim_ids for ref in _string_list(item.get("claim_refs")))
        for item in compare_records
    )
    if not quality_ok:
        gaps.append(_gap(None, "statistical compare quality gate", "补齐通过的 compare、样本数和方差或置信区间"))
    for claim in claim_records:
        claim_id = str(claim.get("id") or "claim")
        refs = _string_list(claim.get("evidence_ids"))
        if not refs or any(ref not in evidence_ids for ref in refs):
            gaps.append(_gap(None, f"claim {claim_id} evidence refs", "补齐有效证据引用"))
        approved = any(
            item.get("claim_id") == claim.get("id")
            and item.get("decision") == "approved"
            and str(item.get("approver") or "").casefold() in {"human", "root", "human/root"}
            for item in approval_records
        )
        if not approved:
            gaps.append(_gap(None, f"claim {claim_id} human approval", "由 human/root 完成 claim disposition"))
    if not claim_records:
        gaps.append(_gap(None, "claim disposition", "登记并处置 publication claim"))
    for filename in ("STATE.md", "CLAIMS.md"):
        if not (task_dir / filename).is_file() and not (hermes / filename).is_file():
            gaps.append(_gap(None, filename, f"更新 {filename}"))
    return gaps


def _block_repair_limit(
    task_dir: Path,
    data: dict[str, Any],
    actor: str,
    audit: dict[str, Any],
    count: int,
    limit: int,
) -> dict[str, Any]:
    blocker = f"repair limit reached ({count}/{limit})"
    data["blockers"] = _dedupe([*_string_list(data.get("blockers")), blocker])
    old_phase = str(data.get("hermes_phase") or "running")
    data["hermes_phase"] = "blocked"
    data["status"] = "in_progress"
    data["next_action"] = "Human review is required before another repair or scope change."
    current_id = data.get("current_work_package")
    if current_id:
        current = package_by_id(data, str(current_id))
        if current.get("status") not in DISPOSED_PACKAGE_STATUSES:
            current["status"] = "blocked"
            current["blocker"] = blocker
    save_task(task_dir, data)
    if old_phase != "blocked":
        append_event(
            task_dir,
            "phase_changed",
            actor=actor,
            old_state=old_phase,
            new_state="blocked",
            reason=blocker,
        )
    write_handoff(task_dir, data, get_repo_root(task_dir))
    return {**audit, "status": "blocked"}


def _prepare_repair_package(
    data: dict[str, Any],
    audit: dict[str, Any],
) -> dict[str, Any] | None:
    """Open only the first incomplete package named by the audit."""
    package_id = next(
        (
            str(gap.get("package"))
            for gap in audit.get("gaps") or []
            if gap.get("package")
        ),
        None,
    )
    if not package_id:
        return None
    package = package_by_id(data, package_id)
    status = str(package.get("status") or "pending")
    if status in DISPOSED_PACKAGE_STATUSES:
        return package
    if status == "blocked":
        package["status"] = "pending"
        package["blocker"] = None
        data["blockers"] = [
            item for item in _string_list(data.get("blockers"))
            if not item.startswith(f"{package_id}:")
        ]
    _refresh_ready_packages(data)
    if package.get("status") == "ready":
        package["status"] = "running"
    if package.get("status") in {"running", "review"}:
        data["current_work_package"] = package_id
    return package


def _reset_incomplete_packages(data: dict[str, Any]) -> None:
    reset_ids: set[str] = set()
    for package in data.get("work_packages") or []:
        if not isinstance(package, dict) or package.get("status") in DISPOSED_PACKAGE_STATUSES:
            continue
        package["status"] = "pending"
        package["blocker"] = None
        reset_ids.add(str(package.get("id") or ""))
    data["current_work_package"] = None
    data["blockers"] = [
        item for item in _string_list(data.get("blockers"))
        if not any(item.startswith(f"{package_id}:") for package_id in reset_ids if package_id)
    ]


def _refresh_ready_packages(data: dict[str, Any]) -> None:
    packages = [item for item in data.get("work_packages") or [] if isinstance(item, dict)]
    status_by_id = {str(item.get("id")): item.get("status") for item in packages}
    for package in packages:
        if package.get("status") not in {"pending", "ready"}:
            continue
        dependencies = _string_list(package.get("depends_on"))
        package["status"] = "ready" if all(
            status_by_id.get(dep) in {"done", "waived"} for dep in dependencies
        ) else "pending"


def _next_package_action(data: dict[str, Any]) -> str:
    for package in data.get("work_packages") or []:
        if package.get("status") == "ready":
            return f"Start {package.get('id')}: {package.get('outcome')}"
    return "Resolve dependencies or run closure.py audit."


def closure_next_action(data: dict[str, Any]) -> str:
    """Return the one valid next action for the authoritative Hermes phase."""
    phase = str(data.get("hermes_phase") or "planning")
    if phase != "planning":
        anchor = plan_anchor_status(data)
        if anchor["status"] in {"drifted", "invalid"}:
            return "Plan anchor drift detected; record an approved closure.py amend before continuing."
    if phase == "planning":
        if research_route(data) == "exploration":
            if not _research_change_fields(data):
                return "Record research changes with closure.py route before validate."
            if data.get("grill_completed") is not True:
                return "Record the completed grill with closure.py grill --complete --decision-ref <path>."
        if not str(data.get("intent") or "").strip():
            return "Set intent with closure.py plan."
        if not _string_list(data.get("definition_of_done")):
            return "Set definition_of_done with closure.py plan."
        if not isinstance(data.get("work_packages"), list) or not data.get("work_packages"):
            return "Add an explicit work package or run closure.py plan to create one safe package."
        return "Run closure.py validate."
    if phase == "ready":
        package_id = next_ready_package_id(data)
        return (
            f"Start {package_id} with closure.py package-start."
            if package_id
            else "Resolve package dependencies before starting work."
        )
    current = data.get("current_work_package")
    if phase == "running":
        if current:
            return f"Complete {current} outcome, then run closure.py package-check."
        package_id = next_ready_package_id(data)
        return (
            f"Start {package_id} with closure.py package-start."
            if package_id
            else "Run closure.py audit."
        )
    if phase == "review":
        if current:
            return f"Record directed validation evidence for {current}, then run closure.py package-done."
        return "Run closure.py audit."
    if phase == "blocked":
        return "Resolve the recorded blocker or record an approved closure amendment."
    if phase == "closed":
        return "Archive the closed Trellis task when ready."
    return "Inspect hermes_phase before continuing."


def _has_dependency_cycle(graph: dict[str, list[str]]) -> bool:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for dependency in graph.get(node, []):
            if dependency in graph and visit(dependency):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    return any(visit(node) for node in graph)


def _scope_phrase_in_text(phrase: str, text: str) -> bool:
    if re.fullmatch(r"[a-z0-9_.-]+", phrase):
        return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text) is not None
    return phrase in text


def _read_change_value(data: dict[str, Any], field: str) -> Any:
    parts = field.split(".")
    if parts[0] == "work_packages" and len(parts) == 3:
        return package_by_id(data, parts[1]).get(parts[2])
    if len(parts) == 1 and parts[0] in AMENDABLE_CLOSURE_FIELDS:
        return data.get(field)
    if parts[:1] == ["constraints"] and len(parts) == 2:
        constraints = data.get("constraints")
        return constraints.get(parts[1]) if isinstance(constraints, dict) else None
    meta = data.get("meta")
    if not isinstance(meta, dict):
        return None
    current: Any = meta.get("research_contract")
    if not isinstance(current, dict):
        return None
    research_parts = _research_field_parts(field)
    for part in research_parts[:-1]:
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current.get(research_parts[-1]) if isinstance(current, dict) else None


def _write_change_value(data: dict[str, Any], field: str, value: Any) -> None:
    parts = field.split(".")
    if parts[0] == "work_packages" and len(parts) == 3:
        package = package_by_id(data, parts[1])
        if package.get("status") in DISPOSED_PACKAGE_STATUSES:
            raise ClosureError("repair/amend cannot rewrite a disposed package")
        _validate_package_amend_value(parts[2], value)
        package[parts[2]] = value
        return
    if len(parts) == 1 and parts[0] in AMENDABLE_CLOSURE_FIELDS:
        _validate_closure_amend_value(parts[0], value)
        data[parts[0]] = value
        return
    if parts[:1] == ["constraints"] and len(parts) == 2:
        _validate_constraint_amend_value(parts[1], value)
        constraints = data.setdefault("constraints", {})
        if not isinstance(constraints, dict):
            raise ClosureError("constraints must be an object before amending it")
        constraints[parts[1]] = value
        return
    meta = data.setdefault("meta", {})
    if not isinstance(meta, dict):
        raise ClosureError("task.meta must be an object before amending research fields")
    current = meta.setdefault("research_contract", {})
    if not isinstance(current, dict):
        raise ClosureError("task.meta.research_contract must be an object")
    research_parts = _research_field_parts(field)
    for part in research_parts[:-1]:
        current = current.setdefault(part, {})
        if not isinstance(current, dict):
            raise ClosureError(f"cannot set nested field: {field}")
    current[research_parts[-1]] = value


def _validate_amend_field(data: dict[str, Any], field: str) -> None:
    parts = field.split(".")
    if any(not part for part in parts):
        raise ClosureError("amend field path is invalid")
    if field == "plan_documents":
        return
    if parts[0] == "work_packages":
        if len(parts) != 3 or parts[2] not in AMENDABLE_PACKAGE_FIELDS:
            raise ClosureError("only package title, outcome, done_when, evidence_required, or depends_on may be amended")
        package_by_id(data, parts[1])
        return
    if len(parts) == 1 and field in data and field not in AMENDABLE_CLOSURE_FIELDS:
        raise ClosureError(f"task state field cannot be amended directly: {field}")
    if parts[:1] == ["constraints"]:
        if len(parts) != 2 or parts[1] not in CONSTRAINT_FIELDS:
            raise ClosureError("only constraints.excluded_platforms, constraints.excluded_paths, or constraints.validation_level may be amended")
        return
    if not _research_field_parts(field):
        raise ClosureError("research amend field path is invalid")


def _is_acceptance_amendment(field: str) -> bool:
    if field in {"intent", "definition_of_done"}:
        return True
    parts = field.split(".")
    return (
        len(parts) == 3
        and parts[0] == "work_packages"
        and parts[2] in {"outcome", "done_when", "evidence_required"}
    )


def _research_field_parts(field: str) -> list[str]:
    parts = field.split(".")
    if parts[:2] == ["meta", "research_contract"]:
        return parts[2:]
    if parts[:1] == ["research_contract"]:
        return parts[1:]
    return parts


def _validate_closure_amend_value(field: str, value: Any) -> None:
    if field == "closure_mode" and value not in CLOSURE_MODES:
        raise ClosureError("closure_mode must be lean, standard, or publication")
    if field in {"intent"} and not isinstance(value, str):
        raise ClosureError(f"{field} must be a string")
    if field in {"in_scope", "out_of_scope", "definition_of_done", "context_pins"} and not (
        isinstance(value, list) and all(isinstance(item, str) for item in value)
    ):
        raise ClosureError(f"{field} must be an array of strings")
    if field == "context_pins" and len(value) > 3:
        raise ClosureError("context_pins supports at most 3 entries")
    if field == "max_repair_count" and (
        not isinstance(value, int) or isinstance(value, bool) or value < 0
    ):
        raise ClosureError("max_repair_count must be a non-negative integer")


def _validate_package_amend_value(field: str, value: Any) -> None:
    if field in {"title", "outcome"} and not isinstance(value, str):
        raise ClosureError(f"package {field} must be a string")
    if field in {"done_when", "evidence_required", "depends_on"} and not (
        isinstance(value, list) and all(isinstance(item, str) for item in value)
    ):
        raise ClosureError(f"package {field} must be an array of strings")


def _validate_constraint_amend_value(field: str, value: Any) -> None:
    if field in {"excluded_platforms", "excluded_paths"} and not (
        isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)
    ):
        raise ClosureError(f"constraints.{field} must be an array of non-empty strings")
    if field == "excluded_paths":
        for item in value:
            normalized = item.replace("\\", "/")
            if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized) or ".." in Path(normalized).parts:
                raise ClosureError("constraints.excluded_paths must use repository-relative patterns")
    if field == "validation_level" and value not in VALIDATION_LEVELS:
        raise ClosureError("constraints.validation_level must be targeted, basic, or standard")


def _context_refs(task_dir: Path, data: dict[str, Any], root: Path) -> list[str]:
    refs = _string_list(data.get("context_pins"))
    for filename in ("implement.jsonl", "check.jsonl"):
        for item in _read_jsonl_values(task_dir / filename):
            value = item.get("file")
            if isinstance(value, str) and value.strip():
                refs.append(value.strip())
    refs.extend(_string_list(data.get("relatedFiles")))
    return _dedupe(refs)


def _validate_decision_ref(
    task_dir: Path,
    reference: str,
    *,
    require_plan_change_context: bool = False,
) -> tuple[str, list[str]]:
    normalized = reference.replace("\\", "/").strip()
    if (
        not normalized
        or normalized.startswith("/")
        or re.match(r"^[A-Za-z]:/", normalized)
        or ".." in Path(normalized).parts
    ):
        return normalized, ["decision_ref must be repository- or task-relative"]

    root = get_repo_root(task_dir).resolve()
    bases = [root] if normalized.startswith(".trellis/") else [task_dir, root]
    resolved: Path | None = None
    for base in bases:
        candidate = (base / normalized).resolve(strict=False)
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        if candidate.is_file():
            resolved = candidate
            break
    if resolved is None:
        return normalized, [f"decision_ref does not exist inside the repository: {normalized}"]

    try:
        content = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return normalized, [f"decision_ref is not readable text: {normalized}"]

    required = (
        PLAN_CHANGE_DECISION_SECTION_HEADINGS
        if require_plan_change_context
        else {
            key: value
            for key, value in DECISION_SECTION_HEADINGS.items()
            if key in {"decision", "rationale", "evidence", "alternatives", "failure conditions"}
        }
    )
    required_sections = set(required.values())
    headings = list(re.finditer(r"(?mi)^#{1,6}\s+(.+?)\s*$", content))
    present: set[str] = set()
    empty: list[str] = []
    for index, match in enumerate(headings):
        key = match.group(1).strip().casefold()
        canonical = DECISION_SECTION_HEADINGS.get(key)
        if canonical is None or canonical not in required_sections:
            continue
        present.add(canonical)
        end = headings[index + 1].start() if index + 1 < len(headings) else len(content)
        if not content[match.end():end].strip():
            empty.append(canonical)
    missing = [
        canonical
        for canonical in required.values()
        if canonical not in present
    ]
    errors: list[str] = []
    if missing:
        errors.append("decision record is missing sections: " + ", ".join(missing))
    if empty:
        errors.append("decision record has empty sections: " + ", ".join(empty))
    return normalized, errors


def _read_jsonl_values(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    values: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and "_example" not in value:
            values.append(value)
    return values


def _read_jsonl_tail_values(path: Path, limit: int) -> list[dict[str, Any]]:
    """Read only the newest valid JSONL records needed for a compact view."""
    if limit < 1 or not path.is_file():
        return []
    values: list[dict[str, Any]] = []
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            position = handle.tell()
            partial = b""
            while position > 0 and len(values) < limit:
                chunk_size = min(8192, position)
                position -= chunk_size
                handle.seek(position)
                partial = handle.read(chunk_size) + partial
                lines = partial.split(b"\n")
                partial = lines[0]
                for line in reversed(lines[1:]):
                    value = _jsonl_line_value(line)
                    if value is not None:
                        values.append(value)
                    if len(values) >= limit:
                        break
            if len(values) < limit:
                value = _jsonl_line_value(partial)
                if value is not None:
                    values.append(value)
    except OSError:
        return []
    values.reverse()
    return values


def _jsonl_line_value(line: bytes) -> dict[str, Any] | None:
    if not line.strip():
        return None
    try:
        value = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict) or "_example" in value:
        return None
    return value


def _valid_artifact_hash(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", value.strip()) is not None


def _recent_event_reasons(task_dir: Path, types: set[str]) -> list[str]:
    return [
        str(item.get("reason"))
        for item in _read_jsonl_values(task_dir / "hermes" / "task-events.jsonl")[-20:]
        if item.get("event_type") in types and item.get("reason")
    ][-5:]


def _task_changed_files(task_dir: Path, data: dict[str, Any]) -> list[str]:
    """Return only files from successful dispatches confirmed by task state."""
    return _task_changed_file_records(task_dir, data)[0]


def _task_changed_file_records(task_dir: Path, data: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return verified changed files and compact warnings for rejected result records."""
    files: list[str] = []
    integrity_warnings: list[str] = []
    confirmed = set(_string_list(data.get("confirmed_dispatches")))
    current_state_revision = state_revision(data)
    for result_path in sorted((task_dir / "hermes" / "dispatches").glob("*.result.json")):
        value = read_json(result_path)
        if not isinstance(value, dict):
            continue
        job_id = result_path.name.removesuffix(".result.json")
        if value.get("job_id") != job_id or job_id not in confirmed:
            continue
        dispatch = read_json(task_dir / "hermes" / "dispatches" / f"{job_id}.dispatch.json")
        confirmed_revision = dispatch.get("confirmed_state_revision", dispatch.get("confirmed_revision")) if isinstance(dispatch, dict) else None
        dispatch_plan_revision = (
            plan_revision(dispatch)
            if isinstance(dispatch, dict)
            else 0
        )
        if (
            not isinstance(dispatch, dict)
            or dispatch.get("job_id") != job_id
            or dispatch.get("status") != "confirmed"
            or value.get("status") != "success"
            or value.get("confirmed") is not True
            or value.get("task_revision") != dispatch_plan_revision
            or not isinstance(confirmed_revision, int)
            or isinstance(confirmed_revision, bool)
            or confirmed_revision > current_state_revision
        ):
            continue
        expected_hash = dispatch.get("result_sha256")
        actual_hash = _result_sha256(value)
        if not isinstance(expected_hash, str) or expected_hash != actual_hash:
            integrity_warnings.append(f"{job_id}: confirmed result integrity check failed")
            continue
        for raw_path in _string_list(value.get("changed_files")):
            normalized = raw_path.replace("\\", "/").removeprefix("./")
            if (
                normalized
                and not normalized.startswith("/")
                and not re.match(r"^[A-Za-z]:/", normalized)
                and ".." not in Path(normalized).parts
            ):
                files.append(normalized)
    return _dedupe(files)[:20], _dedupe(integrity_warnings)[:5]


def _result_sha256(value: dict[str, Any]) -> str:
    payload = {key: item for key, item in value.items() if key != "audit"}
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(serialized.encode('utf-8')).hexdigest()}"


def _gap(package: str | None, missing: str, action: str) -> dict[str, Any]:
    return {"package": package, "missing": missing, "action": action}


def _dedupe_gaps(gaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, Any, Any]] = set()
    result: list[dict[str, Any]] = []
    for gap in gaps:
        key = (gap.get("package"), gap.get("missing"), gap.get("action"))
        if key not in seen:
            seen.add(key)
            result.append(gap)
    return result


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if isinstance(item, str) and item.strip()]


def _dedupe(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value).strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _clip(value: str, limit: int) -> str:
    compact = re.sub(r"\s+", " ", value).strip()
    return compact if len(compact) <= limit else compact[: max(0, limit - 3)].rstrip() + "..."


def _compact_list(values: list[str], limit: int, char_limit: int = 180) -> str:
    return _clip("; ".join(values[:limit]), char_limit)


def _markdown_items(values: list[str]) -> str:
    return "\n".join(f"- {item}" for item in values) if values else "- None"


def _yaml_scalar(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)
