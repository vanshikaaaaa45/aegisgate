"""Model evaluation, latency/cost benchmarking, and prompt-regression scoring."""

from __future__ import annotations

import time
from typing import Any, Optional

from app.prompts import render_prompt_template
from app.providers import ProviderRouter


def score_case_output(
    output: str,
    *,
    expected_output: str = "",
    expected_keywords: Optional[list[str]] = None,
) -> tuple[bool, float, str]:
    """Score model output against expected keywords or expected output text."""
    text = (output or "").strip()
    low = text.lower()
    kws = [str(k).strip().lower() for k in (expected_keywords or []) if str(k).strip()]
    if kws:
        matched = sum(1 for k in kws if k in low)
        score = round(matched / len(kws), 4)
        passed = matched == len(kws)
        return passed, score, f"matched {matched}/{len(kws)} keyword(s)"
    exp = (expected_output or "").strip().lower()
    if exp:
        passed = exp in low
        return passed, (1.0 if passed else 0.0), ("exact_substring_match" if passed else "mismatch")
    passed = len(text) > 0
    return passed, (1.0 if passed else 0.0), ("non_empty" if passed else "empty_output")


async def run_model_evaluation(
    *,
    router: ProviderRouter,
    workspace_id: str,
    base_tenant: dict[str, Any],
    dataset: dict[str, Any],
    models: list[str],
    provider_overrides: dict[str, dict[str, Any]],
    prompt_content: Optional[str] = None,
    baseline_report: Optional[dict[str, Any]] = None,
) -> tuple[dict[str, Any], bool]:
    """Execute dataset cases across models and produce latency, cost, and quality benchmarks."""
    cases = list(dataset.get("cases") or [])
    model_summaries: list[dict[str, Any]] = []

    for model_id in models:
        latencies: list[float] = []
        costs: list[float] = []
        scores: list[float] = []
        pass_count = 0
        case_results: list[dict[str, Any]] = []

        for idx, case in enumerate(cases):
            raw_prompt = str(case.get("prompt") or "")
            if prompt_content:
                vars_map = dict(case.get("variables") or {})
                if "input" not in vars_map:
                    vars_map["input"] = raw_prompt
                try:
                    prompt_text = render_prompt_template(prompt_content, variables=vars_map)
                except ValueError:
                    prompt_text = raw_prompt
            else:
                prompt_text = raw_prompt

            t0 = time.perf_counter()
            try:
                res = await router.complete_with_fallback(
                    tenant={**base_tenant, "primary_model": model_id, "fallback_model": model_id, "fallback_chain": [model_id]},
                    requested_model=model_id,
                    messages=[{"role": "user", "content": prompt_text}],
                    temperature=0.1,
                    max_tokens=256,
                    provider_overrides=provider_overrides,
                    workspace_id=workspace_id,
                )
                lat_ms = round((time.perf_counter() - t0) * 1000, 2)
                cost = float(res.get("cost_usd") or 0.0)
                content = str(res.get("content") or "")
                passed, score, detail = score_case_output(
                    content,
                    expected_output=str(case.get("expected_output") or ""),
                    expected_keywords=case.get("expected_keywords"),
                )
                if passed:
                    pass_count += 1
                latencies.append(lat_ms)
                costs.append(cost)
                scores.append(score)
                case_results.append(
                    {
                        "case_index": idx,
                        "passed": passed,
                        "score": score,
                        "detail": detail,
                        "latency_ms": lat_ms,
                        "cost_usd": round(cost, 6),
                        "error": None,
                    }
                )
            except Exception as exc:
                lat_ms = round((time.perf_counter() - t0) * 1000, 2)
                latencies.append(lat_ms)
                costs.append(0.0)
                scores.append(0.0)
                case_results.append(
                    {
                        "case_index": idx,
                        "passed": False,
                        "score": 0.0,
                        "detail": "execution_error",
                        "latency_ms": lat_ms,
                        "cost_usd": 0.0,
                        "error": str(exc)[:200],
                    }
                )

        sorted_lats = sorted(latencies)
        p95_lat = sorted_lats[min(len(sorted_lats) - 1, int(0.95 * (len(sorted_lats) - 1)))] if sorted_lats else 0.0
        total_cases = len(cases)
        total_cost = round(sum(costs), 6)
        quality_pct = round((sum(scores) / total_cases) * 100.0, 2) if total_cases > 0 else 0.0
        model_summaries.append(
            {
                "model": model_id,
                "total_cases": total_cases,
                "pass_count": pass_count,
                "quality_score_pct": quality_pct,
                "avg_latency_ms": round(sum(latencies) / total_cases, 2) if total_cases > 0 else 0.0,
                "p95_latency_ms": round(p95_lat, 2),
                "total_cost_usd": total_cost,
                "avg_cost_usd": round(total_cost / total_cases, 6) if total_cases > 0 else 0.0,
                "cases": case_results,
            }
        )

    regression_detected = False
    if baseline_report and model_summaries:
        base_map = {m["model"]: float(m.get("quality_score_pct") or 0.0) for m in (baseline_report.get("models") or [])}
        for ms in model_summaries:
            prev_q = base_map.get(ms["model"])
            if prev_q is not None and (prev_q - float(ms["quality_score_pct"])) > 5.0:
                regression_detected = True

    return {"dataset_id": str(dataset.get("id") or ""), "dataset_name": dataset.get("name", ""), "models": model_summaries}, regression_detected
