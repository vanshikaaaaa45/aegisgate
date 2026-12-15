import {
  Activity, ArrowRight, Check, Code2, Cpu, DollarSign, GitBranch,
  Lock, ShieldCheck, Zap,
} from 'lucide-react';

export default function LandingPage({ onEnterConsole, onOpenDocs }) {
  const pillars = [
    { icon: Cpu, title: 'Unified Access', desc: 'One OpenAI-compatible API across Groq, OpenAI, and self-hosted Ollama / vLLM.' },
    { icon: GitBranch, title: 'Smart Routing', desc: 'Complexity-aware routing (auto, cost, quality) with deterministic fallback rules.' },
    { icon: Zap, title: 'Reliability & Failover', desc: 'Automatic retries, timeouts, and per-provider circuit breakers.' },
    { icon: Lock, title: 'Inline Security', desc: 'Prompt-injection blocking, PII redaction, sliding-window RPM & budget caps.' },
    { icon: DollarSign, title: 'Cost Intelligence', desc: 'Redis response caching ($0 hits) + LangGraph FinOps Advisor with HITL approval.' },
    { icon: Activity, title: 'Observability', desc: 'P50/P95/P99 latency, token tracking, trace drawers & Prometheus /metrics.' },
  ];

  const tiers = [
    { name: 'Developer', price: '$0', desc: 'For side projects & local testing', features: ['3 Applications', 'Redis Response Cache', 'Prompt-Injection Guardrails', 'Playground & Logs'] },
    { name: 'Team Pro', price: '$49/mo', desc: 'For production AI teams', highlight: true, features: ['Unlimited Applications', 'Circuit-Breaker Failover', 'LangGraph FinOps Advisor', 'Prometheus /metrics & Alerts'] },
    { name: 'Enterprise', price: 'Custom', desc: 'Self-hosted VPC & compliance', features: ['Dedicated FastMCP Tools', 'Custom Guardrail Policies', 'Audit Logs & RBAC', 'SLA & Priority Support'] },
  ];

  return (
    <div className="landing-wrap">
      <nav className="landing-nav">
        <div className="brand">
          <div className="brand-badge"><ShieldCheck size={18} /></div>
          <div>
            <div className="brand-title">AegisGate</div>
            <div className="brand-sub mono">LLM Infrastructure Platform</div>
          </div>
        </div>
        <div style={{ display: 'flex', gap: 18, alignItems: 'center', fontSize: 13, color: 'var(--muted)' }}>
          <a href="#features" style={{ color: 'inherit', textDecoration: 'none' }}>Features</a>
          <a href="#pricing" style={{ color: 'inherit', textDecoration: 'none' }}>Pricing</a>
          <button className="btn btn-ghost" onClick={onOpenDocs}>Documentation</button>
          <button className="btn btn-primary" onClick={onEnterConsole}>
            Get Started <ArrowRight size={13} />
          </button>
        </div>
      </nav>

      <section className="landing-hero">
        <div className="pill pill-blue" style={{ marginBottom: 16 }}>
          Secure & Scalable LLM Infrastructure
        </div>
        <h1 className="landing-h1">
          One Gateway. Every LLM.<br />
          <span style={{ color: 'var(--primary-hi)' }}>Total Control.</span>
        </h1>
        <p className="landing-sub">
          Manage, secure, and optimize your LLM infrastructure through one unified API. Enforce prompt-injection
          guardrails, response caching, circuit-breaker failover, and autonomous FinOps with human sign-off.
        </p>
        <div style={{ display: 'flex', justifyContent: 'center', gap: 12, flexWrap: 'wrap', marginBottom: 38 }}>
          <button className="btn btn-primary" style={{ padding: '10px 20px', fontSize: 13.5, borderRadius: 999 }} onClick={onEnterConsole}>
            Get Started <ArrowRight size={14} />
          </button>
          <button className="btn btn-white" style={{ padding: '10px 20px', fontSize: 13.5, borderRadius: 999 }} onClick={onOpenDocs}>
            <Code2 size={14} /> View Documentation
          </button>
        </div>

        {/* Floating Dashboard Preview Cards (Aplink style) */}
        <div className="grid-3" style={{ textAlign: 'left' }}>
          <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <span className="pill pill-blue" style={{ alignSelf: 'flex-start' }}>Integration Guide</span>
            <strong style={{ fontSize: 13.5 }}>Drop-in OpenAI SDK</strong>
            <pre className="code-box mono" style={{ fontSize: 11, padding: 10 }}>{`client = OpenAI(\n  base_url=".../v1",\n  api_key="ag_live_..."\n)`}</pre>
          </div>
          <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <span className="pill pill-green" style={{ alignSelf: 'flex-start' }}>Illustration</span>
            <strong style={{ fontSize: 13.5 }}>Response Cache & Latency</strong>
            <div style={{ display: 'flex', alignItems: 'flex-end', gap: 6, height: 64, paddingTop: 10 }}>
              {[32, 48, 42, 60, 52, 74, 88, 66].map((h, i) => (
                <div key={i} style={{ flex: 1, height: `${h}%`, background: i % 2 === 0 ? '#2563eb' : '#10b981', borderRadius: 3 }} />
              ))}
            </div>
            <div className="mono" style={{ fontSize: 11, color: 'var(--muted)' }}>Cache hits make no provider call</div>
          </div>
          <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <span className="pill pill-amber" style={{ alignSelf: 'flex-start' }}>Multi-Provider</span>
            <strong style={{ fontSize: 13.5 }}>Automatic Failover</strong>
            <div className="mono" style={{ fontSize: 11.5, display: 'flex', flexDirection: 'column', gap: 5 }}>
              <div><span className="dot dot-green" style={{ marginRight: 6 }} />Groq</div>
              <div><span className="dot dot-green" style={{ marginRight: 6 }} />OpenAI</div>
              <div><span className="dot dot-green" style={{ marginRight: 6 }} />Ollama / vLLM · Local</div>
            </div>
          </div>
        </div>
      </section>

      <section id="features" style={{ maxWidth: 1160, margin: '0 auto', padding: '16px 24px 44px' }}>
        <div className="grid-3">
          {pillars.map((p) => {
            const Icon = p.icon;
            return (
              <div className="card" key={p.title} style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 9 }}>
                  <div style={{ width: 28, height: 28, borderRadius: 7, background: 'rgba(37, 99, 235, 0.14)', color: '#60a5fa', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                    <Icon size={15} />
                  </div>
                  <strong style={{ fontSize: 13.5 }}>{p.title}</strong>
                </div>
                <p style={{ fontSize: 12.5, color: 'var(--muted)' }}>{p.desc}</p>
              </div>
            );
          })}
        </div>
      </section>

      <section id="pricing" style={{ maxWidth: 1160, margin: '0 auto', padding: '0 24px 64px' }}>
        <div style={{ textAlign: 'center', marginBottom: 22 }}>
          <h2 style={{ fontSize: 22, fontWeight: 700 }}>Simple Infrastructure Pricing</h2>
          <p className="kpi-sub">Illustrative tiers for this portfolio project. Nothing is for sale.</p>
        </div>
        <div className="grid-3">
          {tiers.map((t) => (
            <div key={t.name} className="card" style={{ borderColor: t.highlight ? 'var(--primary)' : 'var(--border)', display: 'flex', flexDirection: 'column', gap: 10 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <strong>{t.name}</strong>
                {t.highlight && <span className="pill pill-blue">Recommended</span>}
              </div>
              <div style={{ fontSize: 26, fontWeight: 800 }}>{t.price}</div>
              <div className="kpi-sub">{t.desc}</div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 6 }}>
                {t.features.map((f) => (
                  <div key={f} style={{ fontSize: 12, color: 'var(--text-2)', display: 'flex', alignItems: 'center', gap: 7 }}>
                    <Check size={13} color="#10b981" /> {f}
                  </div>
                ))}
              </div>
              <button className={`btn ${t.highlight ? 'btn-primary' : ''}`} style={{ marginTop: 'auto', justifyContent: 'center' }} onClick={onEnterConsole}>
                Launch {t.name}
              </button>
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}
