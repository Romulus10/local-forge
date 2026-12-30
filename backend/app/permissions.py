"""Tiered tool permissions, environment sanitization, and HITL approval gate."""
from __future__ import annotations

import asyncio
import os
import uuid
from enum import Enum
from typing import Any, Awaitable, Callable


class PermissionTier(str, Enum):
    READ_ONLY = "read_only"
    WORKSPACE_WRITE = "workspace_write"
    SYSTEM_EXEC = "system_exec"
    LAN_NETWORK = "lan_network"


# Default tier mapping for built-in tools.
TOOL_TIERS: dict[str, PermissionTier] = {
    "list_files": PermissionTier.READ_ONLY,
    "read_file": PermissionTier.READ_ONLY,
    "search_code": PermissionTier.READ_ONLY,
    "finish_task": PermissionTier.READ_ONLY,
    "send_inbox_report": PermissionTier.READ_ONLY,
    "parse_document": PermissionTier.READ_ONLY,
    "search_knowledge_base": PermissionTier.READ_ONLY,
    "spawn_subagent": PermissionTier.READ_ONLY,
    "replace_in_file": PermissionTier.WORKSPACE_WRITE,
    "write_file": PermissionTier.WORKSPACE_WRITE,
    "run_command": PermissionTier.SYSTEM_EXEC,
    "lan_http_fetch": PermissionTier.LAN_NETWORK,
}

# Environment variable prefixes/substrings stripped from subprocesses
_SENSITIVE_ENV_MARKERS = ("API_KEY", "SECRET", "TOKEN", "PASSWORD", "PRIVATE_KEY", "CREDENTIAL")

VALID_APPROVAL_POLICIES = ("off", "interactive_only", "always")
_APPROVAL_POLICY_KEY = "approval_policy"


def sanitized_subprocess_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of the environment with sensitive credential variables removed."""
    source = base_env if base_env is not None else os.environ
    cleaned: dict[str, str] = {}
    for k, v in source.items():
        upper = k.upper()
        if any(marker in upper for marker in _SENSITIVE_ENV_MARKERS):
            continue
        cleaned[k] = v
    return cleaned


def get_tool_tier(tool_name: str, custom_tiers: dict[str, PermissionTier] | None = None) -> PermissionTier:
    if custom_tiers and tool_name in custom_tiers:
        return custom_tiers[tool_name]
    return TOOL_TIERS.get(tool_name, PermissionTier.SYSTEM_EXEC)


def get_approval_policy() -> str:
    """Read the persisted HITL approval policy ('off', 'interactive_only', 'always')."""
    from .db import get_conn

    try:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT value FROM settings_kv WHERE key = ?", (_APPROVAL_POLICY_KEY,)
            ).fetchone()
        if row and row["value"] in VALID_APPROVAL_POLICIES:
            return str(row["value"])
    except Exception:
        pass
    return "off"


def set_approval_policy(policy: str) -> str:
    """Validate and persist the HITL approval policy."""
    from .db import get_conn

    normalized = (policy or "").strip().lower()
    if normalized not in VALID_APPROVAL_POLICIES:
        raise ValueError(f"Invalid approval policy '{policy}'. Expected one of {VALID_APPROVAL_POLICIES}.")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings_kv (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_APPROVAL_POLICY_KEY, normalized),
        )
    return normalized


def requires_approval(
    tool_name: str,
    is_interactive: bool,
    custom_tiers: dict[str, PermissionTier] | None = None,
) -> bool:
    """Return True if executing tool_name requires HITL approval under the active policy."""
    policy = get_approval_policy()
    if policy == "off":
        return False
    tier = get_tool_tier(tool_name, custom_tiers)
    if tier not in (PermissionTier.SYSTEM_EXEC, PermissionTier.LAN_NETWORK):
        return False
    if policy == "always":
        return True
    return is_interactive


class ApprovalManager:
    """Manages pending Human-in-the-Loop (HITL) tool approval requests."""

    def __init__(self) -> None:
        self._pending: dict[str, asyncio.Future[bool]] = {}
        self._metadata: dict[str, dict[str, Any]] = {}
        self._broadcasters: dict[str, Callable[[dict[str, Any]], Awaitable[None]]] = {}

    def list_pending(self) -> list[dict[str, Any]]:
        return [
            {"approval_id": aid, **meta}
            for aid, meta in self._metadata.items()
            if aid in self._pending and not self._pending[aid].done()
        ]

    def reset(self) -> None:
        """Cancel and clear all pending approvals (primarily for test isolation)."""
        for fut in self._pending.values():
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        self._metadata.clear()
        self._broadcasters.clear()

    async def request_approval(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        tier: PermissionTier,
        broadcaster: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        timeout_seconds: float = 120.0,
        context: dict[str, Any] | None = None,
    ) -> bool:
        approval_id = str(uuid.uuid4())
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        self._pending[approval_id] = fut
        meta = {
            "tool_name": tool_name,
            "arguments": arguments,
            "tier": tier.value,
            **(context or {}),
        }
        self._metadata[approval_id] = meta
        if broadcaster is not None:
            self._broadcasters[approval_id] = broadcaster
            await broadcaster({"type": "approval_requested", "data": {"approval_id": approval_id, **meta}})
        approved_result = False
        try:
            approved_result = await asyncio.wait_for(fut, timeout=timeout_seconds)
            return approved_result
        except asyncio.TimeoutError:
            approved_result = False
            return False
        finally:
            self._pending.pop(approval_id, None)
            self._metadata.pop(approval_id, None)
            cb = self._broadcasters.pop(approval_id, None)
            if cb is not None:
                try:
                    await cb({
                        "type": "approval_resolved",
                        "data": {"approval_id": approval_id, "approved": approved_result},
                    })
                except Exception:
                    pass

    def resolve(self, approval_id: str, approved: bool) -> bool:
        fut = self._pending.get(approval_id)
        if fut is None or fut.done():
            return False
        fut.set_result(bool(approved))
        return True


approval_manager = ApprovalManager()
