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


class RevertRecommendationRequest(BaseModel):
    comment: str = Field(default="", max_length=500)


class ReconcileRequest(BaseModel):
    provider: Literal["openai", "groq", "ollama"] = "openai"
    window_days: int = Field(default=30, ge=1, le=365)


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

    async def revert(
        self,
        rec_id: str,
        comment: str = "",
        workspace_id: Optional[str] = None,
        actor_user_id: Optional[str] = None,
        actor_email: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        return self.repo.revert_recommendation_atomic(
            rec_id=rec_id,
            workspace_id=workspace_id or "",
            actor_user_id=actor_user_id,
            actor_email=actor_email,
            comment=comment,
        )


def compute_finops_intelligence(
    *,
    workspace_id: str,
    window_days: int,
    daily_rows: list[dict[str, Any]],
    model_rows: list[dict[str, Any]],
    reconciliations: list[dict[str, Any]],
    schedule_runs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute anomaly detection, cost forecasting, model comparison, and cache savings analytics."""
    import math
    from app.pricing import calculate_cost_usd

    spends = [float(r.get("spend_usd") or 0.0) for r in daily_rows]
    total_reqs = sum(int(r.get("requests") or 0) for r in daily_rows)
    total_spend = round(sum(spends), 6)
    sample_days = len(spends)

    # 1. Anomaly detection (latest day vs prior historical days)
    anomaly_detected = False
    z_score = 0.0
    ratio_to_mean = 1.0
    baseline_mean = 0.0
    today_spend = spends[-1] if spends else 0.0
    if len(spends) >= 4:
        prior = spends[:-1]
        baseline_mean = sum(prior) / len(prior)
        variance = sum((x - baseline_mean) ** 2 for x in prior) / len(prior)
        stddev = math.sqrt(variance)
        if stddev > 0:
            z_score = round((today_spend - baseline_mean) / stddev, 2)
        if baseline_mean > 0:
            ratio_to_mean = round(today_spend / baseline_mean, 2)
        if (stddev > 0 and z_score >= 2.0) or (baseline_mean > 0 and ratio_to_mean >= 2.5):
            anomaly_detected = True

    # 2. Cost forecasting (weighted recent daily average)
    daily_avg = round(total_spend / sample_days, 6) if sample_days > 0 else 0.0
    forecast_7d = round(daily_avg * 7.0, 4)
    forecast_30d = round(daily_avg * 30.0, 4)

    # 3. Model cost comparison & savings analysis
    model_comparison: list[dict[str, Any]] = []
    total_cache_hits = 0
    for row in model_rows:
        mod = str(row.get("model") or "")
        prov = str(row.get("provider") or "")
        reqs = int(row.get("requests") or 0)
        p_tok = int(row.get("prompt_tokens") or 0)
        c_tok = int(row.get("completion_tokens") or 0)
        cost = float(row.get("cost_usd") or 0.0)
        hits = int(row.get("cache_hits") or 0)
        total_cache_hits += hits
        alt_fast_cost = calculate_cost_usd("openai/gpt-oss-20b", p_tok, c_tok) if mod != "openai/gpt-oss-20b" else cost
        model_comparison.append(
            {
                "model": mod,
                "provider": prov,
                "requests": reqs,
                "tokens": p_tok + c_tok,
                "cost_usd": round(cost, 6),
                "avg_cost_per_request_usd": round(cost / reqs, 6) if reqs > 0 else 0.0,
                "cache_hits": hits,
                "potential_savings_vs_fast_usd": round(max(0.0, cost - alt_fast_cost), 6),
            }
        )

    # 4. Cache hit-rate and cost-savings analytics
    cache_misses = max(0, total_reqs - total_cache_hits)
    avg_miss_cost = (total_spend / cache_misses) if cache_misses > 0 else 0.0
    est_cache_savings = round(total_cache_hits * avg_miss_cost, 6)

    return {
        "workspace_id": workspace_id,
        "window_days": window_days,
        "total_requests": total_reqs,
        "total_spend_usd": total_spend,
        "anomaly": {
            "anomaly_detected": anomaly_detected,
            "today_spend_usd": round(today_spend, 6),
            "baseline_mean_usd": round(baseline_mean, 6),
            "z_score": z_score,
            "ratio_to_mean": ratio_to_mean,
            "sample_days": sample_days,
            "severity": "high" if z_score >= 3.0 or ratio_to_mean >= 3.0 else ("medium" if anomaly_detected else "normal"),
        },
        "forecast": {
            "is_forecast": True,
            "sample_days": sample_days,
            "daily_avg_usd": daily_avg,
            "forecast_7d_usd": forecast_7d,
            "forecast_30d_usd": forecast_30d,
        },
        "cache_analytics": {
            "cache_hits": total_cache_hits,
            "cache_misses": cache_misses,
            "cache_hit_rate_pct": round((total_cache_hits / total_reqs) * 100.0, 2) if total_reqs > 0 else 0.0,
            "avg_miss_cost_usd": round(avg_miss_cost, 6),
            "estimated_cache_savings_usd": est_cache_savings,
        },
        "model_comparison": model_comparison,
        "reconciliations": reconciliations,
        "schedule_runs": schedule_runs,
    }


async def reconcile_provider_costs(
    *,
    repo: TenantRepository,
    workspace_id: str,
    provider: str,
    window_days: int = 30,
    api_key: str = "",
    transport_fn: Optional[Callable[[str, dict[str, Any], dict[str, str]], Awaitable[dict[str, Any]]]] = None,
) -> dict[str, Any]:
    """Reconcile AegisGate recorded spend against provider billing API where supported."""
    aegis_spend = repo.get_provider_window_spend(workspace_id, provider, window_days=window_days)
    if provider != "openai":
        return repo.record_finops_reconciliation(
            workspace_id=workspace_id,
            provider=provider,
            window_days=window_days,
            status="unsupported",
            aegisgate_cost_usd=aegis_spend,
            provider_cost_usd=None,
            variance_usd=None,
            details={"reason": f"Provider '{provider}' does not expose a live cost reconciliation API."},
        )
    if not api_key.strip():
        return repo.record_finops_reconciliation(
            workspace_id=workspace_id,
            provider=provider,
            window_days=window_days,
            status="unconfigured",
            aegisgate_cost_usd=aegis_spend,
            provider_cost_usd=None,
            variance_usd=None,
            details={"reason": "No OpenAI API/Admin key configured for billing reconciliation."},
        )

    start_ts = int(time.time()) - (int(window_days) * 86400)
    url = f"https://api.openai.com/v1/organization/costs?start_time={start_ts}&limit=31"
    headers = {"Authorization": f"Bearer {api_key.strip()}"}
    try:
        if transport_fn is not None:
            payload = await transport_fn(url, {"start_time": start_ts}, headers)
        else:
            from app.url_guard import build_safe_async_client

            async with await build_safe_async_client(url, timeout=15.0) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code in (401, 403, 404):
                    return repo.record_finops_reconciliation(
                        workspace_id=workspace_id,
                        provider=provider,
                        window_days=window_days,
                        status="error",
                        aegisgate_cost_usd=aegis_spend,
                        provider_cost_usd=None,
                        variance_usd=None,
                        details={"http_status": resp.status_code, "reason": "OpenAI key lacks organization billing scope or endpoint unavailable."},
                    )
                resp.raise_for_status()
                payload = resp.json()

        total_provider = 0.0
        for bucket in payload.get("data") or []:
            for res in bucket.get("results") or []:
                amt = res.get("amount") or {}
                total_provider += float(amt.get("value") or 0.0)
        total_provider = round(total_provider, 6)
        variance = round(total_provider - aegis_spend, 6)
        return repo.record_finops_reconciliation(
            workspace_id=workspace_id,
            provider=provider,
            window_days=window_days,
            status="reconciled",
            aegisgate_cost_usd=aegis_spend,
            provider_cost_usd=total_provider,
            variance_usd=variance,
            details={"buckets": len(payload.get("data") or [])},
        )
    except Exception as exc:
        return repo.record_finops_reconciliation(
            workspace_id=workspace_id,
            provider=provider,
            window_days=window_days,
            status="error",
            aegisgate_cost_usd=aegis_spend,
            provider_cost_usd=None,
            variance_usd=None,
            details={"reason": str(exc)[:300]},
        )


async def run_scheduled_finops_once(runner: FinOpsRunner, workspace_id: Optional[str] = None) -> dict[str, Any]:
    """Run automated FinOps analysis across all or one workspace."""
    workspaces = [{"id": workspace_id}] if workspace_id else (
        runner.repo.list_active_workspaces() if hasattr(runner.repo, "list_active_workspaces") else []
    )
    total_created = 0
    for ws in workspaces:
        wid = str(ws["id"])
        tenants = runner.repo.list_tenants(workspace_id=wid)
        created_for_ws = 0
        for t in tenants:
            tid = str(t["id"])
            rec = await runner.analyze(tenant_id=tid, workspace_id=wid)
            if rec and not rec.get("deduplicated"):
                created_for_ws += 1
        total_created += created_for_ws
        if hasattr(runner.repo, "record_finops_schedule_run"):
            runner.repo.record_finops_schedule_run(
                workspace_id=wid,
                recommendations_created=created_for_ws,
                status="completed",
                details={"tenants_scanned": len(tenants)},
            )
    return {"workspaces_scanned": len(workspaces), "recommendations_created": total_created}


async def run_scheduled_finops_loop(runner: FinOpsRunner, interval_seconds: int) -> None:
    """Periodic advisory-locked FinOps analysis background loop."""
    if interval_seconds <= 0:
        return
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            lock_acquired = runner.repo.try_advisory_lock(8842102) if hasattr(runner.repo, "try_advisory_lock") else True
            if lock_acquired:
                await run_scheduled_finops_once(runner)
        except Exception as exc:
            logger.warning("Scheduled FinOps analysis failed: %s", exc)

