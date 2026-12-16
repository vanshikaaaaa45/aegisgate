"""Lightweight OpenTelemetry-compatible W3C traceparent + span collector for AegisGate."""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger("aegisgate.otel")


def parse_or_create_trace_id(traceparent: Optional[str]) -> tuple[str, str]:
    """Extract W3C trace_id and parent_span_id from traceparent, or generate a fresh 32-hex trace_id."""
    if isinstance(traceparent, str) and traceparent:
        parts = traceparent.strip().split("-")
        if len(parts) == 4 and len(parts[1]) == 32 and all(c in "0123456789abcdefABCDEF" for c in parts[1]):
            return parts[1].lower(), parts[2].lower()
    return secrets.token_hex(16), ""


@dataclass
class TraceContext:
    trace_id: str
    parent_span_id: str = ""
    root_span_id: str = field(default_factory=lambda: secrets.token_hex(8))
    spans: list[dict[str, Any]] = field(default_factory=list)

    def add_span(self, name: str, start_perf: float, *, status: str = "ok", attributes: Optional[dict[str, Any]] = None) -> None:
        duration_ms = round((time.perf_counter() - start_perf) * 1000, 3)
        self.spans.append(
            {
                "span_id": secrets.token_hex(8),
                "parent_span_id": self.root_span_id,
                "name": name,
                "duration_ms": duration_ms,
                "status": status,
                "attributes": attributes or {},
            }
        )

    def traceparent_header(self) -> str:
        return f"00-{self.trace_id}-{self.root_span_id}-01"


async def export_otlp_spans_best_effort(
    endpoint: str,
    trace_ctx: TraceContext,
    request_id: str,
) -> None:
    """Best-effort OTLP/HTTP JSON export when OTEL_EXPORTER_OTLP_ENDPOINT is configured."""
    target = (endpoint or "").strip().rstrip("/")
    if not target:
        return
    url = target if target.endswith("/v1/traces") else f"{target}/v1/traces"
    payload = {
        "resourceSpans": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "aegisgate"}}]},
                "scopeSpans": [
                    {
                        "scope": {"name": "aegisgate.gateway"},
                        "spans": [
                            {
                                "traceId": trace_ctx.trace_id,
                                "spanId": sp["span_id"],
                                "parentSpanId": sp["parent_span_id"],
                                "name": sp["name"],
                                "attributes": [{"key": "aegis.request_id", "value": {"stringValue": request_id}}],
                            }
                            for sp in trace_ctx.spans
                        ],
                    }
                ],
            }
        ]
    }
    try:
        from app.url_guard import build_safe_async_client

        async with await build_safe_async_client(url, timeout=2.0) as client:
            await client.post(url, json=payload)
    except Exception as exc:
        logger.debug("OTLP span export skipped/failed: %s", exc)
