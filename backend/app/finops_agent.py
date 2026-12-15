"""LangGraph FinOps advisor: gathers telemetry, proposes a routing policy, waits for approval.

Reliability is the observed gateway success rate, not a judgement of answer quality.
Savings figures are rule-of-thumb estimates, not measurements.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any, Awaitable, Callable, Literal, Optional, TypedDict

from langchain_groq import ChatGroq
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from app.config import Settings, get_settings
from app.mcp_server import AegisMCPClient, build_aegis_mcp_server
from app.providers import ProviderRouter
from app.tenants_repo import TenantRepository

logger = logging.getLogger("aegisgate.finops")


class FinOpsPolicyProposal(BaseModel):
    summary: str = Field(..., description="Concise FinOps & reliability recommendation grounded in telemetry")
    projected_savings_pct: float = Field(ge=0.0, le=90.0)
    quality_score: float = Field(ge=0.0, le=1.0)
    routing_mode: Literal["auto", "quality", "cost"] = "cost"
    cache_threshold: float = Field(ge=0.70, le=0.98, default=0.86)


class AnalyzeRequest(BaseModel):
    tenant_id: Optional[str] = None


class ApproveRecommendationRequest(BaseModel):
    decision: Literal["approved", "rejected"]
    comment: str = Field(default="", max_length=500)


class FinOpsState(TypedDict, total=False):
    thread_id: str
    tenant_id: Optional[str]
    workspace_id: Optional[str]
    telemetry: dict[str, Any]
    mcp_tool_calls: list[dict[str, Any]]
    quality_score: float
    evidence: dict[str, Any]
    before_policy: dict[str, Any]
    summary: str
    projected_savings_pct: float
    proposed_policy: dict[str, Any]
    recommendation_id: str
    status: str


def _heuristic_finops_proposal(
    telemetry: dict[str, Any],
    reliability_rate: float,
    target_tenant: Optional[dict[str, Any]] = None,
    similarity_enabled: bool = False,
) -> tuple[FinOpsPolicyProposal, dict[str, Any]]:
    spend = telemetry.get("spend", {})
    cache = telemetry.get("cache", {})
    guard = telemetry.get("guardrails", {})
    health = telemetry.get("health", {})
    tenants = telemetry.get("tenants", {}).get("tenants", [])

    total_req = int(spend.get("total_requests") or 0)
    total_cost = float(spend.get("total_cost_usd") or 0.0)
    cache_pct = float(cache.get("cache_hit_rate_pct") or 0.0)
    blocked = int(guard.get("count") or 0)
    open_circuits = [c for c in health.get("circuits", []) if c.get("circuit_state") == "OPEN"]

    target_t = target_tenant if target_tenant is not None else (tenants[0] if tenants else {})
    cur_mode = target_t.get("routing_mode", "auto")
    cur_thresh = float(target_t.get("cache_threshold", 0.90))
    fallback_model = str(target_t.get("fallback_model") or "openai/gpt-oss-20b")
    by_model = spend.get("by_model") or []

    # Compute honest data-derived savings estimate from historical per-model token usage
    assumed_shift_share = 0.50
    projected_savings_usd: Optional[float] = None
    assumptions: list[str] = [
        f"Assumes {int(assumed_shift_share * 100)}% of non-fallback traffic shifts to '{fallback_model}' using registry token rates.",
        "All figures are estimates derived from historical telemetry, not measured post-change savings.",
    ]

    def _compute_shift_savings() -> tuple[float, float]:
        if not by_model or total_cost <= 0:
            return 0.0, 0.0
        from app.pricing import calculate_cost_usd
        from app.model_registry import resolve_model_spec

        if resolve_model_spec(fallback_model) is None:
            return 0.0, 0.0
        saved_usd = 0.0
        for row in by_model:
            mod = str(row.get("model") or "")
            row_cost = float(row.get("cost_usd") or 0.0)
            row_tok = int(row.get("tokens") or 0)
            if mod and mod != fallback_model and row_cost > 0 and row_tok > 0:
                # Approximate 60/40 input/output split when only total tokens are summarized
                p_tok = int(row_tok * 0.6)
                c_tok = max(0, row_tok - p_tok)
                alt_cost = calculate_cost_usd(fallback_model, p_tok, c_tok)
                if alt_cost < row_cost:
                    saved_usd += (row_cost - alt_cost) * assumed_shift_share
        saved_usd = round(max(0.0, saved_usd), 6)
        pct = round(min(90.0, (saved_usd / total_cost) * 100.0), 1) if total_cost > 0 else 0.0
        return saved_usd, pct

    if total_req == 0:
        next_thresh = cur_thresh
        next_mode = cur_mode if cur_mode in ("auto", "quality", "cost") else "auto"
        savings = 0.0
        methodology = "insufficient_traffic"
        reason = (
            "Insufficient gateway telemetry (0 requests recorded). Keeping current policy "
            f"(routing_mode='{next_mode}', cache_threshold={next_thresh}) with no savings estimate."
        )
    elif total_req < 50:
        next_thresh = max(0.84, round(cur_thresh - 0.05, 2)) if (similarity_enabled and cache_pct < 35.0) else cur_thresh
        next_mode = "cost" if (cache_pct < 35.0 and reliability_rate >= 0.85) else "auto"
        _, derived_pct = _compute_shift_savings()
        savings = derived_pct if derived_pct > 0 else (15.0 if (next_mode == "cost" and cur_mode != "cost") else 0.0)
        projected_savings_usd = None  # withheld below 50 requests
        methodology = "insufficient_sample_under_50_requests"
        reason = (
            f"Observed {total_req} request(s) (< 50-request minimum for dollar savings estimate; "
            f"${total_cost:.4f} historical spend, {cache_pct:.1f}% cache hit rate). "
            f"Proposing routing_mode='{next_mode}', cache_threshold={next_thresh} (estimate only)."
        )
    else:
        next_thresh = max(0.84, round(cur_thresh - 0.05, 2)) if (similarity_enabled and cache_pct < 35.0) else cur_thresh
        next_mode = "cost" if (cache_pct < 35.0 and reliability_rate >= 0.85) else "auto"
        saved_usd, derived_pct = _compute_shift_savings()
        projected_savings_usd = saved_usd
        savings = derived_pct
        methodology = "historical_per_model_token_estimate"
        reason = (
            f"Observed {total_req} request(s) (${total_cost:.4f} historical spend, {cache_pct:.1f}% cache hit rate). "
            f"Estimated saving: ~${saved_usd:.4f} (~{savings:.1f}%) assuming {int(assumed_shift_share * 100)}% "
            f"traffic shift to '{fallback_model}' (estimate, not measured)."
        )

    evidence = {
        "total_requests": total_req,
        "observed_cost_usd": round(total_cost, 6),
        "historical_spend_usd": round(total_cost, 6),
        "projected_savings_usd": projected_savings_usd,
        "assumed_traffic_shift_share": assumed_shift_share,
        "assumptions": assumptions,
        "insufficient_sample": total_req < 50,
        "is_estimate": True,
        "cache_hit_rate_pct": round(cache_pct, 2),
        "observed_success_rate": round(reliability_rate, 4) if total_req else None,
        "guardrail_events": blocked,
        "open_circuits": len(open_circuits),
        "methodology": methodology,
        "note": "reliability_rate reflects observed gateway success rate, not semantic answer quality",
    }
    proposal = FinOpsPolicyProposal(
        summary=reason,
        projected_savings_pct=savings,
        quality_score=reliability_rate if total_req else 0.0,
        routing_mode=next_mode,  # type: ignore[arg-type]
        cache_threshold=next_thresh,
    )
    return proposal, evidence


def _redact_telemetry(telemetry: dict[str, Any]) -> dict[str, Any]:
    """Drop prompt text and error strings before telemetry is sent to an external model."""
    private = {"prompt_preview", "redacted_preview", "error_message"}

    def _clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: _clean(v) for k, v in value.items() if k not in private}
        if isinstance(value, list):
            return [_clean(v) for v in value]
        return value

    return _clean(telemetry)


class FinOpsRunner:
    """Orchestrates MCP telemetry collection, policy proposal, and human approval."""

    def __init__(
        self,
        *,
        repo: TenantRepository,
        router: ProviderRouter,
        settings: Optional[Settings] = None,
        llm_fn: Optional[Callable[[dict[str, Any]], Awaitable[FinOpsPolicyProposal]]] = None,
    ) -> None:
        self.repo = repo
        self.router = router
        self.settings = settings or get_settings()
        self.llm_fn = llm_fn
        self.mcp_server = build_aegis_mcp_server(repo=repo, router=router)
        self.mcp_client = AegisMCPClient(self.mcp_server)
        self.graph = self._compile_graph()

    def _compile_graph(self):
        async def inspect_telemetry_node(state: FinOpsState) -> dict[str, Any]:
            tid = state.get("tenant_id") or ""
            ws_id = state.get("workspace_id") or ""
            if not tid:
                # Choose ONE application up front so evidence and policy refer to the same one.
                tenants = self.repo.list_tenants(workspace_id=ws_id or None)
                if tenants:
                    def _usage(t: dict[str, Any]) -> tuple[float, int]:
                        s = self.repo.get_analytics_summary(tenant_id=str(t["id"]), workspace_id=ws_id or None)
                        return float(s.get("total_cost_usd") or 0), int(s.get("total_requests") or 0)

                    tid = str(max(tenants, key=_usage)["id"])
            calls = [
                ("list_tenants_overview", {"workspace_id": ws_id}),
                ("get_tenant_spend", {"tenant_id": tid, "workspace_id": ws_id}),
                ("get_provider_health", {"workspace_id": ws_id}),
                ("get_guardrail_blocks", {"tenant_id": tid, "workspace_id": ws_id, "limit": 20}),
                ("get_cache_stats", {"tenant_id": tid, "workspace_id": ws_id, "limit": 20}),
            ]

            async def _run_tool(name: str, args: dict[str, Any]):
                t0 = time.perf_counter()
                res = await self.mcp_client.call_tool(name, args)
                ms = round((time.perf_counter() - t0) * 1000, 2)
                return name, res, {"tool": name, "arguments": args, "latency_ms": ms}

            results = await asyncio.gather(*[_run_tool(n, a) for n, a in calls])
            key_map = {
                "list_tenants_overview": "tenants",
                "get_tenant_spend": "spend",
                "get_provider_health": "health",
                "get_guardrail_blocks": "guardrails",
                "get_cache_stats": "cache",
            }
            telemetry: dict[str, Any] = {}
            traces: list[dict[str, Any]] = []
            for name, res, tr in results:
                telemetry[key_map[name]] = res
                traces.append(tr)

            return {"tenant_id": tid or None, "telemetry": telemetry, "mcp_tool_calls": traces}

        async def judge_quality_node(state: FinOpsState) -> dict[str, Any]:
            telemetry = state.get("telemetry", {})
            recent = telemetry.get("cache", {}).get("recent_requests", [])
            failed = sum(1 for r in recent if r.get("status") == "error")
            total = len(recent)
            base_score = 0.0 if total == 0 else round(1.0 - failed / total, 2)
            return {"quality_score": base_score}

        async def propose_policy_node(state: FinOpsState) -> dict[str, Any]:
            telemetry = state.get("telemetry", {})
            q_score = float(state.get("quality_score") or 0.0)
            tenants_list = telemetry.get("tenants", {}).get("tenants", [])
            target_t = next((t for t in tenants_list if str(t["id"]) == str(state.get("tenant_id"))), None)
            target_tid = str(target_t["id"]) if target_t else state.get("tenant_id")
            before_policy = (
                {
                    "tenant_id": target_tid,
                    "routing_mode": target_t.get("routing_mode"),
                    "cache_threshold": target_t.get("cache_threshold"),
                }
                if target_t
                else {}
            )

            similarity = self.settings.cache_similarity_enabled
            proposal, evidence = _heuristic_finops_proposal(
                telemetry, q_score, target_tenant=target_t, similarity_enabled=similarity
            )
            advice: Optional[FinOpsPolicyProposal] = None
            if self.llm_fn is not None:
                advice = await self.llm_fn(telemetry)
                evidence["methodology"] = "injected_advisor"
            elif self.settings.groq_api_key.strip() and evidence["total_requests"] > 0:
                try:
                    llm = ChatGroq(
                        model=self.settings.default_primary_model,
                        api_key=self.settings.groq_api_key.strip(),
                        temperature=0.1,
                    ).with_structured_output(FinOpsPolicyProposal)
                    advice = await llm.ainvoke(
                        [
                            (
                                "system",
                                "You are AegisGate's FinOps Optimization Agent. Analyze gateway spend, cache hit rate, "
                                "provider circuit health, and guardrail blocks. Propose realistic routing_mode and cache_threshold.",
                            ),
                            ("user", json.dumps(_redact_telemetry(telemetry), default=str)[:10000]),
                        ]
                    )
                    evidence["methodology"] = "groq_llm_advice_with_heuristic_estimates"
                except Exception as exc:
                    logger.warning("Groq FinOps synthesis failed, using heuristic: %s", exc)
                    evidence["llm_error"] = "LLM advisor unavailable; heuristic used"
            if advice is not None:
                # The model may advise on policy and wording. Numbers shown as evidence
                # (savings, reliability) stay computed from telemetry.
                proposal = proposal.model_copy(
                    update={
                        "summary": advice.summary,
                        "routing_mode": advice.routing_mode,
                        "cache_threshold": advice.cache_threshold if similarity else proposal.cache_threshold,
                    }
                )

            proposed_policy = {
                "tenant_id": target_tid,
                "routing_mode": proposal.routing_mode,
                "cache_threshold": proposal.cache_threshold,
            }
            saved = self.repo.save_recommendation(
                thread_id=state["thread_id"],
                tenant_id=target_tid,
                workspace_id=state.get("workspace_id"),
                summary=proposal.summary,
                projected_savings_pct=proposal.projected_savings_pct,
                quality_score=proposal.quality_score,
                proposed_policy=proposed_policy,
                evidence=evidence,
                before_policy=before_policy,
            )
            return {
                "tenant_id": target_tid,
                "summary": proposal.summary,
                "projected_savings_pct": proposal.projected_savings_pct,
                "quality_score": proposal.quality_score,
                "evidence": evidence,
                "before_policy": before_policy,
                "proposed_policy": proposed_policy,
                "recommendation_id": str(saved["id"]),
                "status": "awaiting_approval",
            }

        wf = StateGraph(FinOpsState)
        wf.add_node("inspect_telemetry", inspect_telemetry_node)
        wf.add_node("judge_quality", judge_quality_node)
        wf.add_node("propose_policy", propose_policy_node)

        wf.add_edge(START, "inspect_telemetry")
        wf.add_edge("inspect_telemetry", "judge_quality")
        wf.add_edge("judge_quality", "propose_policy")
        wf.add_edge("propose_policy", END)

        # Human-in-the-loop is database-backed: the graph ends once the proposal is stored as
        # 'awaiting_approval'. Approval is a separate transaction (see resolve), so pending
        # recommendations survive restarts without a durable LangGraph checkpointer.
        return wf.compile()

    async def analyze(self, tenant_id: Optional[str] = None, workspace_id: Optional[str] = None) -> dict[str, Any]:
        if tenant_id and hasattr(self.repo, "find_pending_recommendation"):
            existing = self.repo.find_pending_recommendation(workspace_id, tenant_id)
            if existing and int((existing.get("evidence") or {}).get("total_requests") or 0) > 0:
                existing["mcp_tool_calls"] = []
                existing["deduplicated"] = True
                return existing
        thread_id = f"finops-{uuid.uuid4().hex[:14]}"
        config = {"configurable": {"thread_id": thread_id}}
        out = await self.graph.ainvoke(
            {"thread_id": thread_id, "tenant_id": tenant_id, "workspace_id": workspace_id},
            config=config,
        )
        rec = self.repo.get_recommendation(out["recommendation_id"], workspace_id=workspace_id) or {}
        rec["mcp_tool_calls"] = out.get("mcp_tool_calls", [])
        return rec

    async def resolve(
        self,
        rec_id: str,
        req: ApproveRecommendationRequest,
        workspace_id: Optional[str] = None,
        actor_user_id: Optional[str] = None,
        actor_email: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        return self.repo.approve_recommendation_atomic(
            rec_id=rec_id,
            workspace_id=workspace_id or "",
            decision=req.decision,
            human_comment=req.comment,
            actor_user_id=actor_user_id,
            actor_email=actor_email,
        )

