"""Deterministic, idempotent lifecycle reconciliation for Hermes tasks."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from typing import Any

from .closure import (
    ClosureError,
    DISPOSED_PACKAGE_STATUSES,
    append_event,
    closure_next_action,
    create_plan_anchor,
    is_closure_task,
    plan_anchor_status,
    plan_revision,
    save_task,
    state_revision,
    task_state_lock,
)
from .config import get_task_lifecycle_enabled
from .io import read_json, write_json_atomic
from .paths import FILE_TASK_JSON, get_developer, get_repo_root


ACTIVE_PACKAGE_STATUSES = {"running", "review", "blocked"}
ANCHOR_HISTORY_EVENTS = {
    "plan_validated",
    "plan_anchor_initialized",
    "plan_drift_detected",
}


def reconcile_task_lifecycle(
    task_dir: Path,
    data: dict[str, Any],
    *,
    root: Path | None = None,
    actor: str | None = None,
    reason: str = "lifecycle boundary",
    force: bool = False,
    initialize_legacy_anchor: bool = True,
) -> dict[str, Any]:
    """Repair only state that can be derived from the current task record.

    This function never accepts evidence, disposes a package, approves a claim,
    or closes a task. It is safe to call at every lifecycle boundary.
    """
    repo_root = root or get_repo_root(task_dir)
    if not force and not get_task_lifecycle_enabled(repo_root):
        return _result(data, changed_fields=[], issues=[], enabled=False)
    if not is_closure_task(data):
        return _result(data, changed_fields=[], issues=[], compatibility=True)

    with task_state_lock(task_dir):
        current = read_json(task_dir / FILE_TASK_JSON)
        if not isinstance(current, dict):
            raise ClosureError("cannot read task.json while reconciling lifecycle")
        if not is_closure_task(current):
            data.clear()
            data.update(current)
            return _result(data, changed_fields=[], issues=[], compatibility=True)

        original = deepcopy(current)
        changed_fields, issues = _reconcile_in_memory(
            current,
            task_dir=task_dir,
            initialize_legacy_anchor=initialize_legacy_anchor,
        )
        if not changed_fields:
            data.clear()
            data.update(current)
            return _result(data, changed_fields=[], issues=issues)

        old_phase = str(original.get("hermes_phase") or "planning")
        new_phase = str(current.get("hermes_phase") or "planning")
        save_task(task_dir, current, lock_held=True)
        event_type = "lifecycle_reconciled"
        if any(issue.startswith("plan anchor drift:") for issue in issues):
            event_type = "plan_drift_detected"
        elif any(
            issue in {"legacy plan anchor initialized", "legacy plan anchor upgraded"}
            for issue in issues
        ):
            event_type = "plan_anchor_initialized"
        event_extra: dict[str, Any] = {
            "changed_fields": changed_fields,
            "issues": issues,
        }
        if event_type == "plan_anchor_initialized":
            event_extra["plan_anchor"] = current.get("plan_anchor")
        try:
            append_event(
                task_dir,
                event_type,
                actor=actor or get_developer(repo_root) or "hermes/lifecycle",
                old_state=old_phase,
                new_state=new_phase,
                package_id=_package_id(current.get("current_work_package")),
                reason=reason,
                extra=event_extra,
                lock_held=True,
            )
        except ClosureError:
            if not write_json_atomic(task_dir / FILE_TASK_JSON, original):
                raise ClosureError(
                    "lifecycle event failed and task rollback also failed; manual recovery required"
                )
            data.clear()
            data.update(original)
            raise

        data.clear()
        data.update(current)
        return _result(data, changed_fields=changed_fields, issues=issues)


def _reconcile_in_memory(
    data: dict[str, Any],
    *,
    task_dir: Path,
    initialize_legacy_anchor: bool,
) -> tuple[list[str], list[str]]:
    before = deepcopy(data)
    issues: list[str] = []
    packages = [item for item in data.get("work_packages") or [] if isinstance(item, dict)]
    package_by_id = {
        str(item.get("id")): item
        for item in packages
        if isinstance(item.get("id"), str) and item.get("id")
    }
    active = [item for item in packages if item.get("status") in ACTIVE_PACKAGE_STATUSES]
    current_id = _package_id(data.get("current_work_package"))
    current = package_by_id.get(current_id) if current_id else None

    anchor = plan_anchor_status(data, task_dir)
    phase_before_reconcile = str(data.get("hermes_phase") or "planning")
    if (
        initialize_legacy_anchor
        and anchor["status"] == "missing"
        and phase_before_reconcile not in {"planning", "closed"}
    ):
        history_state = _anchor_history_state(task_dir)
        if history_state == "none":
            data["plan_anchor"] = create_plan_anchor(
                data,
                task_dir,
                origin="legacy_migration",
            )
            issues.append("legacy plan anchor initialized")
            anchor = plan_anchor_status(data, task_dir)
        else:
            detail = (
                "plan anchor is missing after prior validation"
                if history_state == "anchored"
                else "plan anchor history is unreadable"
            )
            _block_for_plan_integrity(data, current, detail)
            issues.append(detail)
    elif (
        initialize_legacy_anchor
        and anchor.get("upgrade_required") is True
        and anchor["status"] == "clean"
    ):
        data["plan_anchor"] = create_plan_anchor(
            data,
            task_dir,
            origin="schema_upgrade",
        )
        issues.append("legacy plan anchor upgraded")
        anchor = plan_anchor_status(data, task_dir)
    if anchor["status"] in {"drifted", "invalid"} and phase_before_reconcile not in {"planning", "closed"}:
        changed = ", ".join(anchor["differences"][:3]) or "plan contract"
        blocker = f"plan anchor drift: {changed}"
        if current is not None and current.get("status") not in DISPOSED_PACKAGE_STATUSES:
            current["status"] = "blocked"
            current["blocker"] = blocker
        data["blockers"] = _dedupe([*_string_list(data.get("blockers")), blocker])
        data["hermes_phase"] = "blocked"
        data["status"] = "in_progress"
        data["next_action"] = "Record an approved closure.py amend before continuing the task."
        issues.append(blocker)

    structural_change = False
    if current_id and (current is None or current.get("status") not in ACTIVE_PACKAGE_STATUSES):
        data["current_work_package"] = None
        current_id = None
        current = None
        structural_change = True
        issues.append("cleared invalid current_work_package")
    if current is None and len(active) == 1:
        current = active[0]
        current_id = str(current.get("id"))
        data["current_work_package"] = current_id
        structural_change = True
    elif len(active) > 1:
        issues.append("multiple active work packages require explicit human resolution")

    closed_markers = (
        data.get("closure_state") == "closed",
        data.get("hermes_phase") == "closed",
    )
    if closed_markers[0] != closed_markers[1]:
        data["closure_state"] = "open"
        data["hermes_phase"] = "review"
        data["status"] = "in_progress"
        data["current_work_package"] = None
        structural_change = True
        issues.append("inconsistent closed markers were reopened instead of auto-closing")
    elif all(closed_markers):
        if _has_task_closed_event(task_dir):
            data["status"] = "completed"
            data["current_work_package"] = None
        else:
            _block_for_plan_integrity(
                data,
                None,
                "closed markers lack task_closed event",
                phase="blocked",
                next_action="Run closure.py audit and closure.py close to record the verified closure.",
                blocker_prefix="closure integrity",
            )
            issues.append("closed markers were reopened because task_closed event is missing")
    else:
        blocked_packages = [item for item in packages if item.get("status") == "blocked"]
        blockers = _string_list(data.get("blockers"))
        phase = str(data.get("hermes_phase") or "planning")
        if blocked_packages or blockers:
            expected_phase = "blocked"
        elif current and current.get("status") == "review":
            expected_phase = "review"
        elif current and current.get("status") == "running":
            expected_phase = "running"
        elif packages and all(
            item.get("status") in DISPOSED_PACKAGE_STATUSES for item in packages
        ):
            expected_phase = "review"
        elif phase == "planning":
            expected_phase = "planning"
        elif phase == "ready":
            expected_phase = "ready"
        else:
            expected_phase = "running"
        if phase != expected_phase:
            data["hermes_phase"] = expected_phase
            structural_change = True

        expected_status = "planning" if data.get("hermes_phase") == "planning" else "in_progress"
        if data.get("status") != expected_status:
            data["status"] = expected_status
            structural_change = True

    expected_action = closure_next_action(data)
    current_action = data.get("next_action")
    if structural_change or not isinstance(current_action, str) or not current_action.strip():
        data["next_action"] = expected_action

    changed_fields = sorted(
        key for key in set(before) | set(data) if before.get(key) != data.get(key)
    )
    return changed_fields, issues


def _result(
    data: dict[str, Any],
    *,
    changed_fields: list[str],
    issues: list[str],
    enabled: bool = True,
    compatibility: bool = False,
) -> dict[str, Any]:
    return {
        "enabled": enabled,
        "compatibility": compatibility,
        "changed": bool(changed_fields),
        "changed_fields": changed_fields,
        "issues": issues,
        "plan_revision": plan_revision(data),
        "state_revision": state_revision(data),
        "task_revision": plan_revision(data),
        "hermes_revision": state_revision(data),
        "hermes_phase": data.get("hermes_phase"),
        "current_work_package": data.get("current_work_package"),
        "next_action": data.get("next_action"),
    }


def _package_id(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _anchor_history_state(task_dir: Path) -> str:
    """Distinguish a pre-anchor task from a lost modern anchor."""
    path = task_dir / "hermes" / "task-events.jsonl"
    if not path.exists():
        return "none"
    try:
        events = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, json.JSONDecodeError):
        return "unreadable"
    return (
        "anchored"
        if any(
            isinstance(event, dict)
            and event.get("event_type") in ANCHOR_HISTORY_EVENTS
            for event in events
        )
        else "none"
    )


def _has_task_closed_event(task_dir: Path) -> bool:
    path = task_dir / "hermes" / "task-events.jsonl"
    try:
        return any(
            isinstance(event, dict)
            and event.get("event_type") == "task_closed"
            and event.get("new_state") == "closed"
            for event in (
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
        )
    except (OSError, json.JSONDecodeError):
        return False


def _block_for_plan_integrity(
    data: dict[str, Any],
    current: dict[str, Any] | None,
    detail: str,
    *,
    phase: str = "blocked",
    next_action: str = "Restore the plan record or record an approved closure.py amend before continuing.",
    blocker_prefix: str = "plan anchor drift",
) -> None:
    blocker = f"{blocker_prefix}: {detail}"
    if current is not None and current.get("status") not in DISPOSED_PACKAGE_STATUSES:
        current["status"] = "blocked"
        current["blocker"] = blocker
    data["blockers"] = _dedupe([*_string_list(data.get("blockers")), blocker])
    data["closure_state"] = "open"
    data["hermes_phase"] = phase
    data["status"] = "in_progress"
    data["next_action"] = next_action
