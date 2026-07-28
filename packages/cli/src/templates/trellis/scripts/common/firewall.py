"""Runtime capability and heartbeat checks for the Agent Context Firewall."""

from __future__ import annotations

import json
import os
import hashlib
import hmac
import re
import secrets
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .io import write_json_atomic


SUPPORTED_PLATFORMS = {"claude", "codex"}
FIREWALL_HEARTBEAT_TTL_SECONDS = 15 * 60
CLAUDE_AGENT_OUTPUT_REPLACEMENT_MIN_VERSION = "2.1.121"


def _version_tuple(value: str | None) -> tuple[int, int, int] | None:
    if not isinstance(value, str):
        return None
    match = re.search(r"(?:^|\s)(\d+)\.(\d+)\.(\d+)(?:\s|$)", value.strip())
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def claude_agent_output_replacement_status() -> dict[str, Any]:
    """Report whether Claude can replace a built-in Agent result."""
    raw_version = ""
    try:
        detected = subprocess.run(
            ["claude", "--version"],
            capture_output=True,
            check=False,
            encoding="utf-8",
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        detected = None
    if detected is not None and detected.returncode == 0:
        raw_version = (detected.stdout or detected.stderr or "").strip()
    parsed = _version_tuple(raw_version)
    minimum = _version_tuple(CLAUDE_AGENT_OUTPUT_REPLACEMENT_MIN_VERSION)
    supported = parsed is not None and minimum is not None and parsed >= minimum
    return {
        "supported": supported,
        "version": ".".join(str(part) for part in parsed) if parsed is not None else None,
        "minimum_version": CLAUDE_AGENT_OUTPUT_REPLACEMENT_MIN_VERSION,
        "source": "command" if parsed is not None else None,
    }


def hooks_disabled() -> bool:
    return (
        os.environ.get("TRELLIS_HOOKS") == "0"
        or os.environ.get("TRELLIS_DISABLE_HOOKS") == "1"
    )


def heartbeat_root(repo_root: Path) -> Path:
    return repo_root / ".trellis" / ".runtime" / "context-firewall"


def record_firewall_heartbeat(
    repo_root: Path,
    platform: str,
    mechanism: str,
    *,
    task_id: str | None = None,
    job_id: str | None = None,
    session_id: str | None = None,
) -> bool:
    if platform not in SUPPORTED_PLATFORMS or mechanism != "hooks":
        return False
    if mechanism == "hooks" and hooks_disabled():
        return False
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    payload = {
        "platform": platform,
        "mechanism": mechanism,
        "task_id": task_id,
        "job_id": job_id,
        "session_id": session_id,
        "timestamp": timestamp,
        "pid": os.getpid(),
        "nonce": secrets.token_hex(12),
    }
    if platform == "claude":
        payload["agent_output_replacement"] = claude_agent_output_replacement_status()
    payload["signature"] = _sign_heartbeat(repo_root, payload)
    identity = hashlib.sha256(
        f"{platform}:{mechanism}:{task_id or '-'}:{job_id or '-'}:{session_id or '-'}".encode()
    ).hexdigest()[:20]
    return write_json_atomic(
        heartbeat_root(repo_root) / f"{platform}-{mechanism}-{identity}.json",
        payload,
    )


def firewall_health(
    repo_root: Path,
    *,
    platform: str | None = None,
    mechanism: str | None = None,
    task_id: str | None = None,
    job_id: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    active: list[dict[str, str]] = []
    disabled = hooks_disabled()
    required_platform = platform
    required_mechanism = mechanism
    for path in heartbeat_root(repo_root).glob("*.json"):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            timestamp = _parse_timestamp(value.get("timestamp"))
        except (OSError, json.JSONDecodeError, AttributeError):
            continue
        record_platform = value.get("platform")
        record_mechanism = value.get("mechanism")
        if record_platform not in SUPPORTED_PLATFORMS or record_mechanism != "hooks":
            continue
        age = (now - timestamp).total_seconds() if timestamp is not None else None
        if timestamp is None or age is None or age < -5 or age > _heartbeat_ttl():
            continue
        if record_mechanism == "hooks" and disabled:
            continue
        if not _verify_heartbeat(repo_root, value):
            continue
        if required_platform is not None and record_platform != required_platform:
            continue
        if required_mechanism is not None and record_mechanism != required_mechanism:
            continue
        if task_id is not None and value.get("task_id") != task_id:
            continue
        if job_id is not None and value.get("job_id") != job_id:
            continue
        if session_id is not None and value.get("session_id") != session_id:
            continue
        active.append({
            "platform": str(record_platform),
            "mechanism": str(record_mechanism),
            "task_id": str(value.get("task_id") or ""),
            "job_id": str(value.get("job_id") or ""),
        })

    deduped = [
        dict(pair)
        for pair in {
            (item["platform"], item["mechanism"], item["task_id"], item["job_id"]): item
            for item in active
        }.values()
    ]
    needs_claude_capability = (
        required_platform == "claude"
        or os.environ.get("TRELLIS_PLATFORM", "").casefold() == "claude"
        or any(item["platform"] == "claude" for item in deduped)
    )
    claude_capability = (
        claude_agent_output_replacement_status()
        if needs_claude_capability
        else {
            "supported": False,
            "version": None,
            "minimum_version": CLAUDE_AGENT_OUTPUT_REPLACEMENT_MIN_VERSION,
            "source": None,
        }
    )
    hard_gate_active = any(
        item["platform"] != "claude" or claude_capability["supported"]
        for item in deduped
    )
    return {
        "hooks_disabled": disabled,
        "active": sorted(deduped, key=lambda item: (item["platform"], item["mechanism"])),
        "hard_gate": hard_gate_active,
        "advisory_signals": {
            "hooks_env": os.environ.get("TRELLIS_HOOKS_ACTIVE") == "1",
            "claude_agent_output_replacement": claude_capability,
        },
    }


def closure_mode_gate(
    repo_root: Path,
    mode: str,
    *,
    platform: str | None = None,
    mechanism: str | None = None,
    task_id: str | None = None,
    job_id: str | None = None,
    session_id: str | None = None,
) -> tuple[list[str], list[str]]:
    health = firewall_health(
        repo_root,
        platform=platform,
        mechanism=mechanism,
        task_id=task_id,
        job_id=job_id,
        session_id=session_id,
    )
    if health["hard_gate"]:
        return [], []
    claude_capability = health["advisory_signals"]["claude_agent_output_replacement"]
    if platform == "claude" and not claude_capability["supported"]:
        detected = claude_capability.get("version") or "unknown"
        required = claude_capability["minimum_version"]
        return [], [
            f"Claude Code {detected} cannot replace built-in Agent output; update to {required} or newer."
        ]
    return [], [
        "No active context-firewall hook was detected; use the validated dispatch and Result Envelope protocol."
    ]


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _heartbeat_ttl() -> int:
    raw = os.environ.get("TRELLIS_CONTEXT_FIREWALL_HEARTBEAT_TTL", "")
    try:
        parsed = int(raw)
    except ValueError:
        return FIREWALL_HEARTBEAT_TTL_SECONDS
    return parsed if parsed > 0 else FIREWALL_HEARTBEAT_TTL_SECONDS


def _heartbeat_key_path(repo_root: Path) -> Path:
    return heartbeat_root(repo_root) / ".heartbeat.key"


def _heartbeat_key(repo_root: Path) -> bytes:
    path = _heartbeat_key_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(path, flags, 0o600)
        except FileExistsError:
            return path.read_bytes()
        value = secrets.token_bytes(32)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        return value


def _heartbeat_message(value: dict[str, Any]) -> bytes:
    unsigned = {key: item for key, item in value.items() if key != "signature"}
    return json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sign_heartbeat(repo_root: Path, value: dict[str, Any]) -> str:
    return hmac.new(_heartbeat_key(repo_root), _heartbeat_message(value), hashlib.sha256).hexdigest()


def _verify_heartbeat(repo_root: Path, value: dict[str, Any]) -> bool:
    signature = value.get("signature")
    if not isinstance(signature, str):
        return False
    try:
        expected = _sign_heartbeat(repo_root, value)
    except OSError:
        return False
    return hmac.compare_digest(signature, expected)
