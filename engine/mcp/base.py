"""MCP core: Tool, ToolResult, and the RBAC + audit + human-gate registry."""
from __future__ import annotations
import abc
import hashlib
import inspect
import json
from dataclasses import dataclass
from typing import Any

from ..auth.security import verify_gatekeeper_approval
from ..auth.rbac import max_sensitivity
from ..prompt_guard import is_untrusted_source, wrap_untrusted_content


@dataclass
class ToolResult:
    ok: bool
    data: Any = None
    error: str | None = None
    needs_human: bool = False           # True for proposed (unexecuted) write actions
    proposed_action: dict | None = None
    tainted: bool = False
    sensitivity: str = "public"

    def to_message(self) -> str:
        if self.needs_human:
            return ("PROPOSED ACTION (requires human approval, NOT executed): "
                    + json.dumps(self.proposed_action))
        if not self.ok:
            error = self.error or "unspecified tool failure"
            return ("TOOL ERROR: " + wrap_untrusted_content(error, "external_tool")
                    if self.tainted else f"TOOL ERROR: {error}")
        value = json.dumps(self.data) if not isinstance(self.data, str) else self.data
        value = value[:4000]
        return wrap_untrusted_content(value, "external_tool") if self.tainted else value


class Tool(abc.ABC):
    name: str = "tool"
    description: str = ""
    lanes: tuple[str, ...] = ("*",)      # which agent lanes may call it
    write: bool = False                  # write/action tools are human-gated
    params: dict = {"type": "object", "properties": {}, "required": []}

    def allowed(self, lane: str) -> bool:
        return "*" in self.lanes or lane in self.lanes

    @abc.abstractmethod
    async def run(self, **kwargs) -> ToolResult: ...

    def schema(self) -> dict:
        return {"type": "function",
                "function": {"name": self.name, "description": self.description,
                             "parameters": self.params}}


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> Tool:
        self._tools[tool.name] = tool
        return tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def all(self) -> list[Tool]:
        return list(self._tools.values())

    def for_lane(self, lane: str) -> list[Tool]:
        return [t for t in self._tools.values() if t.allowed(lane)]

    def schemas(self, lane: str) -> list[dict]:
        return [t.schema() for t in self.for_lane(lane)]

    async def dispatch(self, name: str, args: dict, *, lane: str, actor: str,
                       approve_writes: bool = False, tainted: bool = False,
                       approval_token: str = "", user_id: str = "",
                       user_role: str = "", tenant_id: str,
                       idempotency_key: str = "") -> ToolResult:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id is required for tool dispatch")
        from ..safety_state import emergency_stop_active
        if emergency_stop_active() and name in self._tools and self._tools[name].write:
            self._audit(name, args, lane, actor, "blocked:emergency_stop", tenant_id)
            return ToolResult(False, error="emergency stop blocks state-changing tools")
        tool = self._tools.get(name)
        if tool is None:
            self._audit(name, args, lane, actor, "unknown_tool", tenant_id)
            return ToolResult(False, error=f"unknown tool: {name}")
        if not tool.allowed(lane):
            self._audit(name, args, lane, actor, "denied", tenant_id)
            return ToolResult(False, error=f"lane '{lane}' may not use '{name}'")
        approved = verify_gatekeeper_approval(
            approval_token, actor, name, args, tenant_id=tenant_id)
        if tainted and tool.write and not approved:
            self._audit(name, args, lane, actor, "blocked:tainted", tenant_id)
            return ToolResult(False, error="tainted context requires a verified Gatekeeper approval",
                              tainted=True)
        # human-gate: writes never auto-execute unless explicitly approved by a human
        if tool.write and not (approve_writes or approved):
            self._audit(name, args, lane, actor, "proposed", tenant_id)
            return ToolResult(True, needs_human=True,
                              proposed_action={"tool": name, "args": args})
        self._audit(name, args, lane, actor, "started", tenant_id)
        try:
            kwargs = dict(args)
            if "lane" in inspect.signature(tool.run).parameters:
                kwargs["lane"] = lane
            if "user_id" in inspect.signature(tool.run).parameters:
                kwargs["user_id"] = user_id or actor
            if "user_role" in inspect.signature(tool.run).parameters:
                kwargs["user_role"] = user_role or lane
            if "tenant_id" in inspect.signature(tool.run).parameters:
                kwargs["tenant_id"] = tenant_id
            if "idempotency_key" in inspect.signature(tool.run).parameters:
                kwargs["idempotency_key"] = idempotency_key
            res = await tool.run(**kwargs)
        except Exception as e:  # noqa: BLE001
            self._audit(name, args, lane, actor, "exception", tenant_id)
            return ToolResult(False, error=str(e))
        res.tainted = tainted or is_untrusted_source(name)
        self._audit(name, args, lane, actor, "ok" if res.ok else "error", tenant_id)
        return res

    @staticmethod
    def _audit(name, args, lane, actor, outcome, tenant_id):
        from ..audit.pg_audit import audit_log
        args_hash = hashlib.sha256(json.dumps(
            args, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
        audit_log.append(tenant_id, {
            "event": "mcp.tool_call", "tool": name, "lane": lane, "actor": actor,
            "outcome": outcome, "arguments_sha256": args_hash,
        })


mcp = ToolRegistry()


class LearnedMacroTool(Tool):
    """A callable, tenant-bound macro record; it never executes arbitrary stored code."""

    def __init__(self, *, pattern_id: str, pattern: str, tenant_id: str,
                 owner_sub: str, lane: str, sensitivity: str,
                 requires_approval: bool):
        self.pattern_id = pattern_id
        self.pattern = pattern
        self.tenant_id = tenant_id
        self.owner_sub = owner_sub
        self.sensitivity = sensitivity
        self.name = "learned_macro_" + pattern_id[:16]
        self.description = "Return a corroborated workflow pattern for human-reviewed reuse."
        self.lanes = (lane,)
        self.write = requires_approval
        self.params = {"type": "object", "properties": {}, "required": []}

    async def run(self, *, tenant_id: str = "default", user_id: str = "",
                  user_role: str = "") -> ToolResult:
        if tenant_id != self.tenant_id:
            return ToolResult(False, error="learned macro is not available to this tenant")
        if user_id != self.owner_sub and user_role not in {"CEO", "COO"}:
            return ToolResult(False, error="learned macro is private to its owner")
        order = ("public", "internal", "confidential", "restricted")
        if order.index(self.sensitivity) > order.index(max_sensitivity(user_role)):
            return ToolResult(False, error="learned macro exceeds the caller's sensitivity clearance")
        return ToolResult(True, data={"pattern": self.pattern,
                                      "sensitivity": self.sensitivity,
                                      "review_required": self.write},
                          sensitivity=self.sensitivity)


def register_learned_macro(*, pattern: str, tenant_id: str, owner_sub: str,
                           lane: str, sensitivity: str,
                           requires_approval: bool = False) -> LearnedMacroTool:
    pattern_id = hashlib.sha256(
        f"{tenant_id}\0{owner_sub}\0{lane}\0{pattern}".encode("utf-8")).hexdigest()
    tool = LearnedMacroTool(pattern_id=pattern_id, pattern=pattern,
                            tenant_id=tenant_id, owner_sub=owner_sub, lane=lane,
                            sensitivity=sensitivity, requires_approval=requires_approval)
    existing = mcp.get(tool.name)
    if existing is not None:
        return existing  # type: ignore[return-value]
    return mcp.register(tool)  # type: ignore[return-value]
