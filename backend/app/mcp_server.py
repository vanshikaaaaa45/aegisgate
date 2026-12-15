"""FastMCP telemetry server & client exposing AegisGate metrics to the FinOps agent."""

import json
import logging
import sys
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP

from app.providers import ProviderRouter
from app.tenants_repo import TenantRepository

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("aegisgate.mcp")


def _validate_scope(
    repo: TenantRepository, workspace_id: str, tenant_id: str = ""
) -> tuple[str, Optional[str], Optional[str]]:
    """Require a non-empty workspace_id and verify tenant_id belongs to it if provided."""
    ws = (workspace_id or "").strip()
    if not ws:
        return "", None, json.dumps({"error": "workspace_id is required"})
    tid = (tenant_id or "").strip() or None
    if tid and not repo.get_tenant(tid, workspace_id=ws):
        return ws, tid, json.dumps({"error": "tenant_id does not belong to workspace_id"})
    return ws, tid, None


def build_aegis_mcp_server(repo: TenantRepository, router: ProviderRouter) -> FastMCP:
    """Create FastMCP server exposing 5 gateway telemetry & health tools."""
    mcp = FastMCP("aegisgate-finops-mcp")

    @mcp.tool()
    def list_tenants_overview(workspace_id: str) -> str:
        """List registered gateway tenant applications and their active routing policies (workspace-scoped)."""
        ws, _, err = _validate_scope(repo, workspace_id)
        if err:
            return err
        tenants = repo.list_tenants(workspace_id=ws)
        return json.dumps({"count": len(tenants), "tenants": tenants}, ensure_ascii=False)

    @mcp.tool()
    def get_tenant_spend(workspace_id: str, tenant_id: str = "") -> str:
        """Return token spend, USD cost, latency, and per-model breakdown for a tenant or workspace."""
        ws, tid, err = _validate_scope(repo, workspace_id, tenant_id)
        if err:
            return err
        summary = repo.get_analytics_summary(tenant_id=tid, workspace_id=ws)
        return json.dumps(summary, ensure_ascii=False, default=str)

    @mcp.tool()
    def get_provider_health(workspace_id: str) -> str:
        """Inspect circuit-breaker states (CLOSED/OPEN/HALF_OPEN) and failure counts across LLM providers."""
        ws, _, err = _validate_scope(repo, workspace_id)
        if err:
            return err
        circuits = router.get_health_snapshot(workspace_id=ws)
        return json.dumps({"circuits": circuits}, ensure_ascii=False)

    @mcp.tool()
    def get_guardrail_blocks(workspace_id: str, tenant_id: str = "", limit: int = 20) -> str:
        """Fetch recent prompt-injection blocks and PII redactions recorded by AegisGate Guardrails."""
        ws, tid, err = _validate_scope(repo, workspace_id, tenant_id)
        if err:
            return err
        events = repo.list_guardrail_events(tenant_id=tid, workspace_id=ws, limit=limit)
        return json.dumps({"count": len(events), "events": events}, ensure_ascii=False)

    @mcp.tool()
    def get_cache_stats(workspace_id: str, tenant_id: str = "", limit: int = 20) -> str:
        """Fetch recent request telemetry including semantic cache hit/miss and latency metrics."""
        ws, tid, err = _validate_scope(repo, workspace_id, tenant_id)
        if err:
            return err
        summary = repo.get_analytics_summary(tenant_id=tid, workspace_id=ws)
        recent = repo.get_recent_requests(tenant_id=tid, workspace_id=ws, limit=limit)
        return json.dumps(
            {
                "cache_hit_rate_pct": summary.get("cache_hit_rate_pct", 0.0),
                "cache_hits": summary.get("cache_hits", 0),
                "total_requests": summary.get("total_requests", 0),
                "recent_requests": recent,
            },
            ensure_ascii=False,
        )

    return mcp


class AegisMCPClient:
    """In-process FastMCP client used by the LangGraph FinOps & Policy Optimization Agent."""

    def __init__(self, server: FastMCP) -> None:
        self._server = server

    @staticmethod
    def _parse(raw: Any) -> dict[str, Any]:
        if isinstance(raw, tuple) and len(raw) == 2:
            content_list, structured = raw
            if isinstance(structured, dict) and isinstance(structured.get("result"), str):
                try:
                    return json.loads(structured["result"])
                except json.JSONDecodeError:
                    pass
            raw = content_list
        if hasattr(raw, "content"):
            raw = raw.content
        if isinstance(raw, list) and raw:
            txt = getattr(raw[0], "text", None) or str(raw[0])
            try:
                return json.loads(txt)
            except json.JSONDecodeError:
                return {"raw": txt}
        return {"raw": str(raw)}

    async def list_tools(self) -> list[dict[str, Any]]:
        tools = await self._server.list_tools()
        return [
            {"name": t.name, "description": t.description or "", "input_schema": t.inputSchema}
            for t in tools
        ]

    async def call_tool(self, name: str, arguments: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        raw = await self._server.call_tool(name, arguments or {})
        return self._parse(raw)

