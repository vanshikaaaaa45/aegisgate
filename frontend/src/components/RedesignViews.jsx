import { useEffect, useState } from 'react';
import {
  Activity, AlertTriangle, ArrowRight, CheckCircle2, Copy, Cpu, Database,
  DollarSign, GitBranch, KeyRound, Play, RefreshCw, RotateCcw, Save,
  Search, ShieldAlert, ShieldCheck, X, Zap,
} from 'lucide-react';
import { DistributionBars, MultiSeriesAreaChart } from './Charts';
import { OnboardingBanner } from './AuthOnboarding';

export function ConfirmModal({ open, title, message, confirmLabel = 'Confirm', danger = true, onConfirm, onCancel }) {
  if (!open) return null;
  return (
    <div className="modal-backdrop" onClick={onCancel}>
      <div className="modal-card" onClick={(e) => e.stopPropagation()}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <strong style={{ fontSize: 15 }}>{title}</strong>
          <button className="btn btn-ghost" style={{ padding: 4 }} onClick={onCancel}><X size={16} /></button>
        </div>
        <p style={{ fontSize: 13, color: 'var(--muted)' }}>{message}</p>
        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 4 }}>
          <button className="btn" onClick={onCancel}>Cancel</button>
          <button className={`btn ${danger ? 'btn-danger' : 'btn-primary'}`} onClick={onConfirm}>{confirmLabel}</button>
        </div>
      </div>
    </div>
  );
}

export function RequestTraceDrawer({ log, onClose }) {
  const [showRaw, setShowRaw] = useState(false);
  if (!log) return null;

  const isSuccess = log.status === 'success';
  const isBlocked = log.status === 'blocked';
  const isCache = Boolean(log.cache_hit);
  const totalTok = Number(log.prompt_tokens || 0) + Number(log.completion_tokens || 0);

  const stages = [
    { name: '1. Auth & Quota Check', status: 'PASSED', tone: 'pill-green', note: 'Tenant key verified' },
    {
      name: '2. Security Guardrails',
      status: String(log.guardrail_status || 'passed').toUpperCase(),
      tone: isBlocked ? 'pill-red' : log.guardrail_status === 'redacted' ? 'pill-amber' : 'pill-green',
      note: isBlocked ? 'Blocked prompt injection' : log.guardrail_status === 'redacted' ? 'PII masked before LLM' : 'No threats detected',
    },
    {
      name: '3. Response Cache',
      status: isBlocked ? 'SKIPPED' : isCache ? 'CACHE HIT ($0)' : 'CACHE MISS',
      tone: isCache ? 'pill-green' : 'pill-blue',
      note: isCache ? 'Served from response cache' : 'Forwarded to router',
    },
    {
      name: '4. Routing & Provider',
      status: isBlocked ? 'SKIPPED' : `${log.provider} · ${log.model_used}`,
      tone: isSuccess ? 'pill-green' : 'pill-red',
      note: `Latency: ${log.latency_ms} ms`,
    },
  ];

  return (
    <div className="drawer-backdrop" onClick={onClose}>
      <div className="drawer-panel" onClick={(e) => e.stopPropagation()}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <strong style={{ fontSize: 15 }}>Request Trace</strong>
              <span className={`pill ${isSuccess ? 'pill-green' : 'pill-red'}`}>{String(log.status).toUpperCase()}</span>
            </div>
            <div className="mono" style={{ fontSize: 11, color: 'var(--muted)', marginTop: 2 }}>{log.id}</div>
          </div>
          <div style={{ display: 'flex', gap: 6 }}>
            <button className="btn" onClick={() => navigator.clipboard?.writeText(JSON.stringify(log, null, 2))}><Copy size={12} /> Copy JSON</button>
            <button className="btn btn-ghost" onClick={onClose}><X size={16} /></button>
          </div>
        </div>

        {/* Execution Waterfall */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <span className="field-label">Execution Waterfall</span>
          {stages.map((s) => (
            <div className="waterfall-step" key={s.name}>
              <div>
                <div style={{ fontSize: 12.5, fontWeight: 600 }}>{s.name}</div>
                <div style={{ fontSize: 11, color: 'var(--muted)' }}>{s.note}</div>
              </div>
              <span className={`pill ${s.tone}`}>{s.status}</span>
            </div>
          ))}
        </div>

        {/* Telemetry Metadata */}
        <div className="grid-2">
          <div className="surface" style={{ padding: 12 }}>
            <div className="kpi-label">Model Requested → Used</div>
            <div className="mono" style={{ fontSize: 12, marginTop: 4 }}>{log.model_requested} → {log.model_used}</div>
            {log.routing_reason && (
              <div className="mono" style={{ fontSize: 11, color: 'var(--muted)', marginTop: 4 }}>
                Route: {log.routing_reason}{log.fallback_reason ? ` · Fallback: ${log.fallback_reason}` : ''}
              </div>
            )}
          </div>
          <div className="surface" style={{ padding: 12 }}>
            <div className="kpi-label">Tokens & Cost (Est. vs Actual)</div>
            <div className="mono" style={{ fontSize: 12, marginTop: 4 }}>
              {totalTok} tok ({log.prompt_tokens}/{log.completion_tokens}) · Est ${Number(log.estimated_cost_usd ?? log.cost_usd ?? 0).toFixed(6)} → Actual ${Number(log.cost_usd || 0).toFixed(6)}
            </div>
            <div className="mono" style={{ fontSize: 11, color: 'var(--muted)', marginTop: 4 }}>
              Source: {log.cost_source || 'estimated'}{log.price_known === false ? ' · unpriced (local)' : ''}{log.possible_duplicate ? ' · possible duplicate' : ''}
            </div>
            {log.trace_id && (
              <div className="mono" style={{ fontSize: 11, color: 'var(--cyan)', marginTop: 4 }}>
                OTel Trace ID: {log.trace_id}
              </div>
            )}
          </div>
        </div>

        {Array.isArray(log.trace_spans) && log.trace_spans.length > 0 && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            <span className="field-label">OpenTelemetry Spans ({log.trace_spans.length})</span>
            {log.trace_spans.map((sp) => (
              <div className="waterfall-step" key={sp.span_id || sp.name}>
                <span className="mono" style={{ fontSize: 12 }}>{sp.name}</span>
                <span className="pill pill-cyan mono">{sp.duration_ms}ms</span>
              </div>
            ))}
          </div>
        )}

        {Array.isArray(log.attempts) && log.attempts.length > 0 && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            <span className="field-label">Provider Attempts ({log.attempts.length})</span>
            {log.attempts.map((a) => (
              <div className="waterfall-step" key={`${a.attempt_number}-${a.provider}-${a.model}`}>
                <div>
                  <div className="mono" style={{ fontSize: 12, fontWeight: 600 }}>
                    #{a.attempt_number} {a.provider}/{a.model}
                  </div>
                  {(a.error_class || a.error_message) && (
                    <div style={{ fontSize: 11, color: 'var(--muted)' }}>
                      {a.error_class}{a.error_message ? `: ${a.error_message}` : ''}
                    </div>
                  )}
                </div>
                <span className={`pill ${a.outcome === 'success' ? 'pill-green' : a.outcome === 'skipped' ? 'pill-amber' : 'pill-red'}`}>
                  {a.outcome} · {a.latency_ms}ms
                </span>
              </div>
            ))}
          </div>
        )}

        {log.error_message && (
          <div className="pill pill-red" style={{ borderRadius: 8, padding: 10 }}>
            Error: {log.error_message}
          </div>
        )}

        <div>
          <span className="field-label">Sanitized Prompt Preview</span>
          <div className="code-box mono" style={{ whiteSpace: 'pre-wrap' }}>{log.prompt_preview || '(empty)'}</div>
        </div>

        <button className="btn btn-ghost" style={{ alignSelf: 'flex-start' }} onClick={() => setShowRaw(!showRaw)}>
          {showRaw ? 'Hide Raw Payload' : 'Inspect Raw JSON'}
        </button>
        {showRaw && <pre className="code-box mono">{JSON.stringify(log, null, 2)}</pre>}
      </div>
    </div>
  );
}

export function RedesignedDashboard({
  summary, timeseries, circuits, tenants, recentReqs, alerts, onNavigate, onSelectLog, onSimulate, onTestProvider,
}) {
  const [usageMode, setUsageMode] = useState('requests');
  const [windowFilter, setWindowFilter] = useState('all');
  const p = timeseries?.latency_percentiles || {};
  const series = timeseries?.series || [];
  const filteredSeries = windowFilter === 'recent' ? series.slice(-6) : series;

  const totalTok = Number(timeseries?.total_tokens ?? summary?.total_tokens ?? 0);
  const inTok = Number(timeseries?.total_prompt_tokens ?? summary?.total_prompt_tokens ?? 0);
  const outTok = Number(timeseries?.total_completion_tokens ?? summary?.total_completion_tokens ?? 0);

  return (
    <>
      <div className="page-intro">
        <div>
          <h1 className="page-h1">Infrastructure Control Centre</h1>
          <p className="page-sub">Live gateway telemetry, provider circuit health, response cache efficiency, and threat posture.</p>
        </div>
        <div className="seg-group">
          {[['all', 'All Recorded'], ['recent', 'Latest Window']].map(([id, lbl]) => (
            <button key={id} className={`seg-btn ${windowFilter === id ? 'active' : ''}`} onClick={() => setWindowFilter(id)}>
              {lbl}
            </button>
          ))}
        </div>
      </div>

      <OnboardingBanner tenants={tenants} summary={summary} circuits={circuits} onNavigate={onNavigate} onSimulate={onSimulate} />

      {/* Asymmetric Hero Bento: 62% Chart Canvas + 38% Clickable KPI Matrix */}
      <div className="bento-hero">
        <div className="surface" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
            <div>
              <strong style={{ fontSize: 14 }}>Gateway Traffic & Cache Efficiency</strong>
              <div style={{ display: 'flex', gap: 8, marginTop: 4, flexWrap: 'wrap' }}>
                <span className="pill pill-blue">P50 {p.p50_ms ?? 0}ms</span>
                <span className="pill pill-cyan">P95 {p.p95_ms ?? 0}ms</span>
                <span className="pill pill-green">{totalTok.toLocaleString()} tokens</span>
              </div>
            </div>
            <div className="seg-group">
              {[['requests', 'Requests'], ['cost', 'Cost'], ['tokens', 'Tokens']].map(([k, lbl]) => (
                <button key={k} className={`seg-btn ${usageMode === k ? 'active' : ''}`} onClick={() => setUsageMode(k)}>{lbl}</button>
              ))}
            </div>
          </div>
          <MultiSeriesAreaChart data={filteredSeries} mode={usageMode} height={200} />
        </div>

        <div className="bento-2x2">
          <button className="kpi-tile" onClick={() => onNavigate('logs')}>
            <div className="kpi-tile-head"><span>Total Requests</span><Activity size={13} /></div>
            <div className="kpi-tile-val">{summary?.total_requests ?? 0}</div>
            <div className="kpi-tile-foot"><span>View request explorer</span><ArrowRight size={12} /></div>
          </button>

          <button className="kpi-tile" onClick={() => onNavigate('cost')}>
            <div className="kpi-tile-head"><span>Estimated Spend</span><DollarSign size={13} /></div>
            <div className="kpi-tile-val" style={{ color: 'var(--cyan)' }}>${Number(summary?.total_cost_usd || 0).toFixed(5)}</div>
            <div className="kpi-tile-foot"><span>Open FinOps breakdown</span><ArrowRight size={12} /></div>
          </button>

          <button className="kpi-tile" onClick={() => onNavigate('cache')}>
            <div className="kpi-tile-head"><span>Cache Hit Rate</span><Database size={13} /></div>
            <div className="kpi-tile-val" style={{ color: 'var(--success)' }}>{summary?.cache_hit_rate_pct ?? 0}%</div>
            <div className="kpi-tile-foot"><span>Manage Redis cache</span><ArrowRight size={12} /></div>
          </button>

          <button className="kpi-tile" onClick={() => onNavigate('security')}>
            <div className="kpi-tile-head"><span>Blocked Threats</span><ShieldAlert size={13} /></div>
            <div className="kpi-tile-val" style={{ color: (summary?.blocked_requests || 0) > 0 ? 'var(--error)' : 'var(--success)' }}>
              {summary?.blocked_requests ?? 0}
            </div>
            <div className="kpi-tile-foot"><span>Inspect Security Center</span><ArrowRight size={12} /></div>
          </button>
        </div>
      </div>

      {/* 3-Column Operational Band */}
      <div className="op-band">
        <div className="surface" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <strong style={{ fontSize: 13.5 }}>Provider Circuit Health</strong>
            <button className="btn btn-ghost" style={{ padding: '2px 8px' }} onClick={() => onNavigate('models')}>Console →</button>
          </div>
          {circuits.map((c) => (
            <div
              key={c.target}
              onClick={() => onTestProvider(c.target)}
              style={{
                display: 'flex', justifyContent: 'space-between', alignItems: 'center',
                padding: '9px 11px', background: 'var(--elevated)', border: '1px solid var(--border)',
                borderRadius: 8, cursor: 'pointer',
              }}
              title="Click to test provider connection"
            >
              <span className="mono" style={{ fontSize: 12 }}>
                <span className={`dot ${c.circuit_state === 'CLOSED' ? 'dot-green' : 'dot-red'}`} style={{ marginRight: 8 }} />
                {c.target}
              </span>
              <span className={`pill ${c.circuit_state === 'CLOSED' ? 'pill-green' : 'pill-red'}`}>
                {c.circuit_state === 'CLOSED' ? 'HEALTHY' : c.circuit_state}
              </span>
            </div>
          ))}
        </div>

        <div className="surface" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <strong style={{ fontSize: 13.5 }}>Model & Token Mix</strong>
            <span className="mono" style={{ fontSize: 11, color: 'var(--muted)' }}>In {inTok} · Out {outTok}</span>
          </div>
          <DistributionBars items={(timeseries?.by_model || []).slice(0, 3)} labelKey="model" valueKey="requests" />
        </div>

        <div className="surface" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <strong style={{ fontSize: 13.5 }}>Alerts & Quick Actions</strong>
            <span className={`pill ${alerts.length > 0 ? 'pill-red' : 'pill-green'}`}>{alerts.length} active</span>
          </div>
          {alerts.slice(0, 2).map((a) => (
            <div key={a.id} onClick={() => onNavigate('alerts')} style={{ fontSize: 11.5, padding: '7px 10px', borderRadius: 7, background: 'rgba(239,68,68,0.1)', border: '1px solid rgba(239,68,68,0.3)', cursor: 'pointer' }}>
              <AlertTriangle size={11} style={{ marginRight: 6, verticalAlign: -1 }} />{a.title}
            </div>
          ))}
          <button className="quick-row" onClick={() => onNavigate('routing')}><span><GitBranch size={12} style={{ marginRight: 7, verticalAlign: -1 }} />Edit Routing & Fallback</span><span>→</span></button>
          <button className="quick-row" onClick={() => onNavigate('playground')}><span><Play size={12} style={{ marginRight: 7, verticalAlign: -1 }} />Test in Playground</span><span>→</span></button>
          <button className="quick-row" onClick={() => onNavigate('finops')}><span><Zap size={12} style={{ marginRight: 7, verticalAlign: -1 }} />Run AI FinOps Advisor</span><span>→</span></button>
        </div>
      </div>

      {/* Live Gateway Activity Stream */}
      <div className="surface">
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
          <div>
            <strong style={{ fontSize: 14 }}>Recent Gateway Activity</strong>
            <span className="kpi-sub" style={{ marginLeft: 10 }}>Click any request to inspect execution waterfall</span>
          </div>
          <button className="btn" onClick={() => onNavigate('logs')}>Open Request Explorer →</button>
        </div>
        {recentReqs.length === 0 ? (
          <div className="empty-state">No requests recorded yet. Click <strong>Simulate Live Traffic</strong> above or send a request in Playground.</div>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table className="table table-clickable">
              <thead><tr><th>Status</th><th>Provider / Model</th><th>Guardrail</th><th>Cache</th><th>Tokens</th><th>Cost</th><th>Latency</th></tr></thead>
              <tbody>
                {recentReqs.slice(0, 6).map((r) => (
                  <tr key={r.id} onClick={() => onSelectLog(r)}>
                    <td><span className={`pill ${r.status === 'success' ? 'pill-green' : 'pill-red'}`}>{r.status === 'success' ? '200' : '400'}</span></td>
                    <td className="mono">{r.provider} · {r.model_used}</td>
                    <td><span className={`pill ${r.guardrail_status === 'passed' ? 'pill-green' : r.guardrail_status === 'redacted' ? 'pill-amber' : 'pill-red'}`}>{r.guardrail_status}</span></td>
                    <td><span className={`pill ${r.cache_hit ? 'pill-green' : 'pill-blue'}`}>{r.cache_hit ? 'HIT $0' : 'MISS'}</span></td>
                    <td className="mono">{Number(r.prompt_tokens || 0) + Number(r.completion_tokens || 0)}</td>
                    <td className="mono">${Number(r.cost_usd || 0).toFixed(5)}</td>
                    <td className="mono">{r.latency_ms}ms</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </>
  );
}

export function RedesignedRequestLogs({ recentReqs, onSelectLog, onRefresh }) {
  const [query, setQuery] = useState('');
  const [statusFilter, setStatusFilter] = useState('all');
  const [cacheFilter, setCacheFilter] = useState('all');
  const [providerFilter, setProviderFilter] = useState('all');

  const providers = Array.from(new Set(recentReqs.map((r) => r.provider).filter(Boolean)));
  const filtered = recentReqs.filter((r) => {
    if (statusFilter !== 'all' && r.status !== statusFilter) return false;
    if (cacheFilter === 'hit' && !r.cache_hit) return false;
    if (cacheFilter === 'miss' && r.cache_hit) return false;
    if (providerFilter !== 'all' && r.provider !== providerFilter) return false;
    const q = query.trim().toLowerCase();
    if (!q) return true;
    return (
      String(r.model_used).toLowerCase().includes(q) ||
      String(r.provider).toLowerCase().includes(q) ||
      String(r.id).toLowerCase().includes(q) ||
      String(r.prompt_preview || '').toLowerCase().includes(q)
    );
  });

  return (
    <>
      <div className="page-intro">
        <div>
          <h1 className="page-h1">Request Explorer & Traces</h1>
          <p className="page-sub">Searchable gateway log stream with guardrail, response cache, token, and latency phase inspection.</p>
        </div>
        <button className="btn" onClick={onRefresh}><RefreshCw size={12} /> Refresh Logs</button>
      </div>

      {/* Datadog-style Faceted Filter Bar */}
      <div className="filter-bar">
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flex: 1, minWidth: 240 }}>
          <Search size={14} color="#94a3b8" />
          <input className="input" placeholder="Search model, provider, request ID, or prompt..." value={query} onChange={(e) => setQuery(e.target.value)} />
        </div>
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
          <div className="seg-group">
            {[['all', 'All'], ['success', '200 OK'], ['blocked', '400 Blocked'], ['error', '5xx']].map(([k, lbl]) => (
              <button key={k} className={`seg-btn ${statusFilter === k ? 'active' : ''}`} onClick={() => setStatusFilter(k)}>{lbl}</button>
            ))}
          </div>
          <div className="seg-group">
            {[['all', 'Any Cache'], ['hit', 'Cache Hit'], ['miss', 'Miss']].map(([k, lbl]) => (
              <button key={k} className={`seg-btn ${cacheFilter === k ? 'active' : ''}`} onClick={() => setCacheFilter(k)}>{lbl}</button>
            ))}
          </div>
          <select className="select" style={{ width: 150 }} value={providerFilter} onChange={(e) => setProviderFilter(e.target.value)}>
            <option value="all">All Providers</option>
            {providers.map((p) => <option key={p} value={p}>{p}</option>)}
          </select>
        </div>
      </div>

      {/* Latency & Status Strip */}
      {filtered.length > 0 && (
        <div className="surface" style={{ padding: '12px 16px' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, color: 'var(--muted)', marginBottom: 6 }}>
            <span>Showing {filtered.length} of {recentReqs.length} requests</span>
            <span className="mono">Green: Cache Hit · Indigo: LLM Call · Red: Blocked/Error</span>
          </div>
          <div style={{ display: 'flex', alignItems: 'flex-end', gap: 3, height: 34 }}>
            {filtered.slice(0, 40).reverse().map((r) => (
              <div
                key={r.id}
                onClick={() => onSelectLog(r)}
                style={{
                  flex: 1, cursor: 'pointer', borderRadius: 2,
                  height: `${Math.min(100, Math.max(20, Math.round(Number(r.latency_ms || 8) / 2.5)))}%`,
                  background: r.status === 'success' ? (r.cache_hit ? '#10b981' : '#6366f1') : '#ef4444',
                }}
                title={`${r.provider} · ${r.model_used} (${r.latency_ms}ms)`}
              />
            ))}
          </div>
        </div>
      )}

      <div className="surface" style={{ padding: 0, overflow: 'hidden' }}>
        {filtered.length === 0 ? (
          <div className="empty-state" style={{ margin: 16 }}>No requests match the active filters.</div>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table className="table table-clickable">
              <thead>
                <tr><th>Time</th><th>Status</th><th>Request ID</th><th>Provider / Model</th><th>Guardrail</th><th>Cache</th><th>Tokens</th><th>Cost</th><th>Latency</th><th>Phases</th></tr>
              </thead>
              <tbody>
                {filtered.map((r) => (
                  <tr key={r.id} onClick={() => onSelectLog(r)}>
                    <td className="mono" style={{ fontSize: 11, color: 'var(--muted)' }}>{String(r.created_at || '').slice(11, 19) || 'live'}</td>
                    <td><span className={`pill ${r.status === 'success' ? 'pill-green' : 'pill-red'}`}>{r.status === 'success' ? '200' : '400'}</span></td>
                    <td className="mono">{String(r.id).slice(0, 8)}</td>
                    <td className="mono">{r.provider} · {r.model_used}</td>
                    <td><span className={`pill ${r.guardrail_status === 'passed' ? 'pill-green' : r.guardrail_status === 'redacted' ? 'pill-amber' : 'pill-red'}`}>{r.guardrail_status}</span></td>
                    <td>{r.cache_hit ? <span className="pill pill-green">HIT ($0)</span> : <span className="mono" style={{ color: 'var(--muted)' }}>MISS</span>}</td>
                    <td className="mono">{Number(r.prompt_tokens || 0) + Number(r.completion_tokens || 0)}</td>
                    <td className="mono">${Number(r.cost_usd || 0).toFixed(5)}</td>
                    <td className="mono">{r.latency_ms}ms</td>
                    <td>
                      <div className="timing-bar">
                        <div style={{ width: '20%', background: '#10b981' }} />
                        <div style={{ width: r.cache_hit ? '80%' : '25%', background: '#6366f1' }} />
                        {!r.cache_hit && <div style={{ width: '55%', background: '#f59e0b' }} />}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </>
  );
}

export function RedesignedRoutingFallback({ tenants, circuits, apiKey, onUpdatePolicy, onCreateDemoApp, onRefresh }) {
  const [selectedId, setSelectedId] = useState(tenants[0]?.id || '');
  const active = tenants.find((t) => t.id === selectedId) || tenants[0];

  const [mode, setMode] = useState('auto');
  const [primary, setPrimary] = useState('openai/gpt-oss-120b');
  const [fallback, setFallback] = useState('openai/gpt-oss-20b');
  const [thresh, setThresh] = useState(0.9);
  const [rpm, setRpm] = useState(60);
  const [budget, setBudget] = useState(10);
  const [saving, setSaving] = useState(false);

  // Live Policy Tester
  const [testPrompt, setTestPrompt] = useState('Architect a resilient multi-region API gateway.');
  const [simFail, setSimFail] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testOut, setTestOut] = useState(null);

  useEffect(() => {
    if (active) {
      setSelectedId(active.id);
      setMode(active.routing_mode || 'auto');
      setPrimary(active.primary_model || 'openai/gpt-oss-120b');
      setFallback(active.fallback_model || 'openai/gpt-oss-20b');
      setThresh(Number(active.cache_threshold ?? 0.9));
      setRpm(Number(active.rpm_limit ?? 60));
      setBudget(Number(active.daily_budget_usd ?? 10));
    }
  }, [active?.id, active?.routing_mode, active?.primary_model, active?.fallback_model, active?.cache_threshold]);

  async function savePolicy() {
    if (!active) return;
    setSaving(true);
    try {
      await onUpdatePolicy(active.id, {
        routing_mode: mode,
        primary_model: primary,
        fallback_model: fallback,
        cache_threshold: Number(thresh),
        rpm_limit: Number(rpm),
        daily_budget_usd: Number(budget),
      });
    } finally {
      setSaving(false);
    }
  }

  async function runPolicyTest() {
    if (!apiKey) return;
    setTesting(true);
    setTestOut(null);
    try {
      const res = await fetch('/v1/chat/completions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-API-Key': apiKey },
        body: JSON.stringify({
          model: 'auto',
          messages: [{ role: 'user', content: testPrompt }],
          temperature: 0.9, // bypass cache so routing executes live
        }),
      });
      const data = await res.json();
      setTestOut({ ok: res.ok, status: res.status, data });
      await onRefresh();
    } finally {
      setTesting(false);
    }
  }

  const strategies = [
    ['auto', 'Auto (Smart)', 'Routes complex prompts to primary, simple prompts to fast tier.'],
    ['cost', 'Cost Optimized', 'Ranks healthy candidates by lowest registry token cost.'],
    ['quality', 'Max Quality', 'Always routes to highest-capability primary model first.'],
    ['latency', 'Latency-Aware', 'Selects the healthy model with lowest observed EMA latency.'],
    ['weighted', 'Weighted Split', 'Distributes traffic across models by configured weights.'],
    ['task', 'Task-Based', 'Classifies summarization, coding, reasoning, and general tasks.'],
  ];

  return (
    <>
      <div className="page-intro">
        <div>
          <h1 className="page-h1">Interactive Routing & Fallback Policy</h1>
          <p className="page-sub">Configure per-application model selection, response cache thresholds, circuit breakers, and test failover live.</p>
        </div>
        {!active && <button className="btn btn-primary" onClick={onCreateDemoApp}>+ Create Demo Application</button>}
      </div>

      <div className="policy-split">
        {/* Left: Interactive Policy Editor */}
        <div className="surface" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <strong style={{ fontSize: 14 }}>Policy Configuration</strong>
            {active && (
              <select className="select" style={{ width: 200 }} value={active.id} onChange={(e) => setSelectedId(e.target.value)}>
                {tenants.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
              </select>
            )}
          </div>

          {!active ? (
            <div className="empty-state">Create an application first to configure routing rules.</div>
          ) : (
            <>
              <div>
                <label className="field-label">Routing Strategy</label>
                <div className="grid-3">
                  {strategies.map(([k, title, desc]) => (
                    <button key={k} type="button" className={`strategy-card ${mode === k ? 'active' : ''}`} onClick={() => setMode(k)}>
                      <strong style={{ fontSize: 12.5 }}>{title}</strong>
                      <span style={{ fontSize: 11, color: 'var(--muted)' }}>{desc}</span>
                    </button>
                  ))}
                </div>
              </div>

              <div className="grid-2">
                <div>
                  <label className="field-label">Primary Model</label>
                  <select className="select" value={primary} onChange={(e) => setPrimary(e.target.value)}>
                    <option value="openai/gpt-oss-120b">groq · openai/gpt-oss-120b</option>
                    <option value="openai/gpt-oss-20b">groq · openai/gpt-oss-20b</option>
                    <option value="gpt-4o-mini">openai · gpt-4o-mini</option>
                  </select>
                </div>
                <div>
                  <label className="field-label">Fallback Model (On Failure / 429)</label>
                  <select className="select" value={fallback} onChange={(e) => setFallback(e.target.value)}>
                    <option value="openai/gpt-oss-20b">groq · openai/gpt-oss-20b</option>
                    <option value="gpt-4o-mini">openai · gpt-4o-mini</option>
                    <option value="ollama/llama3.1:8b">ollama · llama3.1:8b</option>
                  </select>
                </div>
              </div>

              <div className="grid-3">
                <div>
                  <label className="field-label">Cache Threshold ({thresh})</label>
                  <input type="range" min="0.50" max="0.99" step="0.01" value={thresh} onChange={(e) => setThresh(Number(e.target.value))} style={{ width: '100%' }} />
                </div>
                <div>
                  <label className="field-label">RPM Limit</label>
                  <input className="input" type="number" value={rpm} onChange={(e) => setRpm(e.target.value)} />
                </div>
                <div>
                  <label className="field-label">Daily Budget ($)</label>
                  <input className="input" type="number" step="0.5" value={budget} onChange={(e) => setBudget(e.target.value)} />
                </div>
              </div>

              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
                <button className="btn" onClick={() => { setMode(active.routing_mode); setPrimary(active.primary_model); setFallback(active.fallback_model); setThresh(active.cache_threshold); }}>
                  <RotateCcw size={12} /> Reset
                </button>
                <button className="btn btn-primary" disabled={saving} onClick={savePolicy}>
                  <Save size={12} /> {saving ? 'Saving...' : 'Save Policy'}
                </button>
              </div>
            </>
          )}
        </div>

        {/* Right: Live Pipeline & Policy Tester */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <div className="canvas-grid" style={{ display: 'flex', flexDirection: 'column', gap: 8, alignItems: 'center' }}>
            <div className="node-card blue" style={{ width: '100%', display: 'flex', justifyContent: 'space-between' }}>
              <span><strong>1. Strategy:</strong> <span className="mono">{mode.toUpperCase()}</span></span>
              <span className="pill pill-blue">Cache ≥ {thresh}</span>
            </div>
            <div style={{ color: 'var(--muted)' }}>↓</div>
            <div className="node-card green" style={{ width: '100%', display: 'flex', justifyContent: 'space-between' }}>
              <span><strong>2. Primary:</strong> <span className="mono">{primary}</span></span>
              <span className="pill pill-green">CIRCUIT CLOSED</span>
            </div>
            <div style={{ color: 'var(--muted)' }}>↓ (on timeout / 5xx / 429)</div>
            <div className="node-card amber" style={{ width: '100%', display: 'flex', justifyContent: 'space-between' }}>
              <span><strong>3. Fallback:</strong> <span className="mono">{fallback}</span></span>
              <span className="pill pill-amber">AUTO-FAILOVER</span>
            </div>
          </div>

          <div className="surface" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <strong style={{ fontSize: 13.5 }}>Live Policy & Failover Tester</strong>
            <input className="input" value={testPrompt} onChange={(e) => setTestPrompt(e.target.value)} />
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
              <label style={{ fontSize: 12, display: 'flex', alignItems: 'center', gap: 6, color: 'var(--warning)' }}>
                <input type="checkbox" checked={simFail} onChange={(e) => setSimFail(e.target.checked)} />
                Simulate Primary Provider Failure
              </label>
              <button className="btn btn-primary" disabled={testing || !apiKey} onClick={runPolicyTest}>
                <Play size={12} /> {testing ? 'Testing...' : 'Run Live Test'}
              </button>
            </div>
            {!apiKey && <div className="kpi-sub">Select or create a demo key to run live policy tests.</div>}
            {testOut && (
              <div className="code-box mono" style={{ fontSize: 11.5 }}>
                {JSON.stringify({ status: testOut.status, model_used: testOut.data?.model, aegis: testOut.data?.aegis }, null, 2)}
              </div>
            )}
          </div>
        </div>
      </div>
    </>
  );
}

