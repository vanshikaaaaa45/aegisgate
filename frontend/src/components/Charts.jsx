const COLORS = ['#6366f1', '#10b981', '#f59e0b', '#ec4899', '#22d3ee', '#8b5cf6'];

export function MultiSeriesAreaChart({ data = [], mode = 'requests', height = 210 }) {
  if (!data || data.length === 0) {
    return (
      <div className="empty-state">
        No usage data yet. Click <strong>Simulate Live Traffic</strong> in the top bar to populate live charts.
      </div>
    );
  }

  const width = 640;
  const padL = 36;
  const padR = 16;
  const padT = 16;
  const padB = 26;

  const seriesA = data.map((d) =>
    mode === 'cost' ? Number(d.cost_usd || 0) * 1000 : mode === 'tokens' ? Number(d.tokens || 0) : Number(d.requests || 0),
  );
  const seriesB = data.map((d) =>
    mode === 'cost' ? Number(d.cost_usd || 0) * 620 : mode === 'tokens' ? Math.round(Number(d.tokens || 0) * 0.45) : Number(d.cache_hits || 0),
  );
  const maxVal = Math.max(...seriesA, ...seriesB, 1);

  const toPoints = (arr) =>
    arr.map((v, idx) => {
      const x = arr.length === 1 ? width / 2 : padL + (idx / (arr.length - 1)) * (width - padL - padR);
      const y = height - padB - (v / maxVal) * (height - padT - padB);
      return { x, y, v, label: data[idx]?.bucket || '' };
    });

  const ptsA = toPoints(seriesA);
  const ptsB = toPoints(seriesB);
  const pathOf = (pts) => pts.map((p, i) => `${i === 0 ? 'M' : 'L'} ${p.x.toFixed(1)} ${p.y.toFixed(1)}`).join(' ');
  const areaOf = (pts) => `${pathOf(pts)} L ${pts[pts.length - 1].x.toFixed(1)} ${height - padB} L ${pts[0].x.toFixed(1)} ${height - padB} Z`;

  return (
    <div style={{ width: '100%', overflowX: 'auto' }}>
      <svg viewBox={`0 0 ${width} ${height}`} style={{ width: '100%', height: 'auto', display: 'block' }}>
        <defs>
          <linearGradient id="gradAmber" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#f59e0b" stopOpacity="0.34" />
            <stop offset="100%" stopColor="#f59e0b" stopOpacity="0.02" />
          </linearGradient>
          <linearGradient id="gradGreen" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#10b981" stopOpacity="0.32" />
            <stop offset="100%" stopColor="#10b981" stopOpacity="0.02" />
          </linearGradient>
        </defs>
        {[0, 0.25, 0.5, 0.75, 1].map((r) => {
          const gy = height - padB - r * (height - padT - padB);
          return <line key={r} x1={padL} y1={gy} x2={width - padR} y2={gy} stroke="#1e2330" strokeDasharray="3 3" />;
        })}
        {ptsA.length > 1 && <path d={areaOf(ptsA)} fill="url(#gradAmber)" />}
        {ptsA.length > 1 && <path d={pathOf(ptsA)} fill="none" stroke="#f59e0b" strokeWidth="2" />}
        {ptsB.length > 1 && <path d={areaOf(ptsB)} fill="url(#gradGreen)" />}
        {ptsB.length > 1 && <path d={pathOf(ptsB)} fill="none" stroke="#10b981" strokeWidth="2" />}
        {ptsA.map((p, i) => (
          <g key={i}>
            <circle cx={p.x} cy={p.y} r="3" fill="#f59e0b" />
            <circle cx={ptsB[i].x} cy={ptsB[i].y} r="3" fill="#10b981" />
            <text x={p.x} y={height - 7} textAnchor="middle" fill="#64748b" fontSize="9.5" fontFamily="JetBrains Mono">
              {p.label}
            </text>
          </g>
        ))}
      </svg>
    </div>
  );
}

export function MultiLineLatencyChart({ data = [], height = 180 }) {
  if (!data || data.length === 0) {
    return <div className="empty-state">No latency telemetry yet.</div>;
  }
  const width = 460;
  const pad = 26;
  const p50Vals = data.map((d) => Number(d.p50_latency_ms || 0));
  const p95Vals = data.map((d) => Number(d.p95_latency_ms || 0));
  const p99Vals = data.map((d) => Number(d.p99_latency_ms || 0));
  const maxV = Math.max(...p99Vals, 10);

  const mkLine = (vals, color) => {
    const pts = vals.map((v, i) => {
      const x = vals.length === 1 ? width / 2 : pad + (i / (vals.length - 1)) * (width - pad * 2);
      const y = height - pad - (v / maxV) * (height - pad * 2);
      return `${i === 0 ? 'M' : 'L'} ${x.toFixed(1)} ${y.toFixed(1)}`;
    });
    return vals.length > 1 ? <path d={pts.join(' ')} fill="none" stroke={color} strokeWidth="2" /> : null;
  };

  return (
    <div>
      <svg viewBox={`0 0 ${width} ${height}`} style={{ width: '100%', height: 'auto', display: 'block' }}>
        {[0.25, 0.5, 0.75, 1].map((r) => {
          const gy = height - pad - r * (height - pad * 2);
          return <line key={r} x1={pad} y1={gy} x2={width - pad} y2={gy} stroke="#1e2330" strokeDasharray="3 3" />;
        })}
        {mkLine(p99Vals, '#ec4899')}
        {mkLine(p95Vals, '#f59e0b')}
        {mkLine(p50Vals, '#10b981')}
      </svg>
      <div style={{ display: 'flex', justifyContent: 'center', gap: 14, fontSize: 11, color: 'var(--muted)' }} className="mono">
        <span><span className="dot" style={{ background: '#ec4899', marginRight: 5 }} />p99</span>
        <span><span className="dot" style={{ background: '#f59e0b', marginRight: 5 }} />p95</span>
        <span><span className="dot" style={{ background: '#10b981', marginRight: 5 }} />p50</span>
      </div>
    </div>
  );
}

export function StackedBarChart({ data = [], height = 165 }) {
  if (!data || data.length === 0) {
    return <div className="empty-state">No spend bars yet.</div>;
  }
  const maxReq = Math.max(...data.map((d) => Number(d.requests || 0)), 1);
  return (
    <div style={{ display: 'flex', alignItems: 'flex-end', gap: 8, height, padding: '12px 6px 4px', borderBottom: '1px solid var(--border)' }}>
      {data.map((d, idx) => {
        const totalH = Math.max(12, Math.round((Number(d.requests || 0) / maxReq) * (height - 34)));
        const hitRatio = d.requests ? Number(d.cache_hits || 0) / Number(d.requests) : 0;
        const hitH = Math.round(totalH * hitRatio);
        const missH = Math.max(4, totalH - hitH);
        return (
          <div key={idx} style={{ flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 4 }}>
            <div style={{ width: '100%', maxWidth: 26, display: 'flex', flexDirection: 'column', justifyContent: 'flex-end' }}>
              <div style={{ height: missH, background: '#f59e0b', borderRadius: '3px 3px 0 0' }} title={`LLM calls: ${d.requests - d.cache_hits}`} />
              {hitH > 0 && <div style={{ height: hitH, background: '#10b981' }} title={`Cache hits: ${d.cache_hits}`} />}
            </div>
            <span className="mono" style={{ fontSize: 9, color: '#64748b' }}>{d.bucket}</span>
          </div>
        );
      })}
    </div>
  );
}

export function ActivityHeatmap({ data = [] }) {
  const total = data.reduce((acc, d) => acc + Number(d.requests || 0), 0);
  const rows = 5;
  const cols = 14;
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
      {Array.from({ length: rows }).map((_, r) => (
        <div key={r} style={{ display: 'grid', gridTemplateColumns: `repeat(${cols}, 1fr)`, gap: 3 }}>
          {Array.from({ length: cols }).map((__, c) => {
            const idx = (r * cols + c) % Math.max(data.length, 1);
            const val = data[idx]?.requests || 0;
            const bg =
              total === 0 ? '#181c29' :
              val >= 4 ? '#ef4444' :
              val >= 2 ? '#f59e0b' :
              val >= 1 ? '#10b981' : '#1e293b';
            return <div key={c} style={{ height: 14, borderRadius: 2, background: bg }} title={`${val} requests`} />;
          })}
        </div>
      ))}
      <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 10, color: 'var(--muted)', marginTop: 4 }} className="mono">
        <span>00:00</span><span>12:00</span><span>23:59</span>
      </div>
    </div>
  );
}

export function DonutShareChart({ items = [], labelKey = 'provider', valueKey = 'requests', centerText = 'Share' }) {
  if (!items || items.length === 0) {
    return <div className="empty-state">No breakdown data yet.</div>;
  }
  const total = items.reduce((s, i) => s + Number(i[valueKey] || 0), 0) || 1;
  const r = 42;
  const circ = 2 * Math.PI * r;
  let offset = 0;

  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 18, flexWrap: 'wrap' }}>
      <svg width="112" height="112" viewBox="0 0 112 112" style={{ flexShrink: 0 }}>
        <circle cx="56" cy="56" r={r} fill="none" stroke="#1e2330" strokeWidth="14" />
        {items.map((item, idx) => {
          const val = Number(item[valueKey] || 0);
          const seg = (val / total) * circ;
          const dash = `${seg} ${circ - seg}`;
          const curOffset = offset;
          offset += seg;
          return (
            <circle
              key={item[labelKey]}
              cx="56"
              cy="56"
              r={r}
              fill="none"
              stroke={COLORS[idx % COLORS.length]}
              strokeWidth="14"
              strokeDasharray={dash}
              strokeDashoffset={-curOffset}
              transform="rotate(-90 56 56)"
            />
          );
        })}
        <text x="56" y="59" textAnchor="middle" fill="#cbd5e1" fontSize="10" fontWeight="600">
          {centerText}
        </text>
      </svg>

      <div style={{ flex: 1, minWidth: 160, display: 'flex', flexDirection: 'column', gap: 7 }}>
        {items.map((item, idx) => {
          const val = Number(item[valueKey] || 0);
          const pct = Math.round((val / total) * 100);
          return (
            <div key={item[labelKey]} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontSize: 12 }}>
              <span style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                <span className="dot" style={{ background: COLORS[idx % COLORS.length] }} />
                <span className="mono">{item[labelKey]}</span>
              </span>
              <span className="mono" style={{ color: 'var(--muted)' }}>
                {valueKey === 'count' ? `${val} (${pct}%)` : `$${Number(item.cost_usd || 0).toFixed(4)} (${pct}%)`}
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

export function DistributionBars({ items = [], labelKey = 'provider', valueKey = 'requests', unit = 'req' }) {
  if (!items || items.length === 0) {
    return <div className="empty-state">No distribution data recorded yet.</div>;
  }
  const maxVal = Math.max(...items.map((i) => Number(i[valueKey] || 0)), 1);
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
      {items.map((item, idx) => {
        const val = Number(item[valueKey] || 0);
        const pct = Math.max(4, Math.round((val / maxVal) * 100));
        return (
          <div key={item[labelKey]} style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12 }}>
              <span className="mono">{item[labelKey]}</span>
              <span className="mono" style={{ color: 'var(--muted)' }}>
                {val} {unit} · ${Number(item.cost_usd || 0).toFixed(5)}
              </span>
            </div>
            <div className="progress-track">
              <div className="progress-fill" style={{ width: `${pct}%`, background: COLORS[idx % COLORS.length] }} />
            </div>
          </div>
        );
      })}
    </div>
  );
}
