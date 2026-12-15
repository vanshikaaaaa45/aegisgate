import { useState } from 'react';
import { ArrowRight, CheckCircle2, ShieldCheck } from 'lucide-react';

export function AuthPage({ onComplete, onBack }) {
  const [mode, setMode] = useState('login');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [fullName, setFullName] = useState('');
  const [workspaceName, setWorkspaceName] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e) {
    e.preventDefault();
    setError('');
    if (!email.trim() || !password) {
      setError('Email and password are required.');
      return;
    }
    if (mode === 'signup' && password.length < 8) {
      setError('Password must be at least 8 characters.');
      return;
    }
    setLoading(true);
    try {
      const endpoint = mode === 'login' ? '/api/auth/login' : '/api/auth/register';
      const payload = mode === 'login'
        ? { email: email.trim(), password }
        : {
            email: email.trim(),
            password,
            full_name: fullName.trim() || 'Workspace Owner',
            workspace_name: workspaceName.trim() || 'AegisGate Workspace',
          };
      const res = await fetch(endpoint, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(typeof data.detail === 'string' ? data.detail : 'Authentication failed');
        return;
      }
      onComplete(data);
    } catch (err) {
      setError(err.message || 'Network error');
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="auth-shell">
      <div className="auth-card">
        <div className="auth-glow">
          <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            <div className="brand-badge" style={{ background: 'rgba(255,255,255,0.16)' }}>
              <ShieldCheck size={17} />
            </div>
            <strong style={{ fontSize: 16 }}>AegisGate</strong>
          </div>
          <div>
            <h2 style={{ fontSize: 22, fontWeight: 700, lineHeight: 1.2, marginBottom: 8 }}>
              One Gateway. Every LLM. Total Control.
            </h2>
            <p style={{ fontSize: 12.5, color: 'rgba(255,255,255,0.78)' }}>
              Unified OpenAI-compatible routing, prompt-injection guardrails, Redis response caching, and LangGraph FinOps.
            </p>
          </div>
          <button className="btn btn-ghost" style={{ color: '#fff', alignSelf: 'flex-start', paddingLeft: 0 }} onClick={onBack}>
            ← Back to Product Home
          </button>
        </div>

        <form onSubmit={handleSubmit} style={{ padding: 28, display: 'flex', flexDirection: 'column', gap: 14 }}>
          <div style={{ display: 'flex', gap: 8 }}>
            <button
              type="button"
              className={`btn ${mode === 'login' ? 'btn-primary' : ''}`}
              style={{ flex: 1, justifyContent: 'center' }}
              onClick={() => { setMode('login'); setError(''); }}
            >
              Sign In
            </button>
            <button
              type="button"
              className={`btn ${mode === 'signup' ? 'btn-primary' : ''}`}
              style={{ flex: 1, justifyContent: 'center' }}
              onClick={() => { setMode('signup'); setError(''); }}
            >
              Create Account
            </button>
          </div>

          {error && (
            <div className="alert-banner alert-error" style={{ fontSize: 12 }}>
              {error}
            </div>
          )}

          {mode === 'signup' && (
            <>
              <div>
                <label className="field-label">Full Name</label>
                <input
                  className="input"
                  placeholder="Vanshika Chauhan"
                  value={fullName}
                  onChange={(e) => setFullName(e.target.value)}
                />
              </div>
              <div>
                <label className="field-label">Workspace Name</label>
                <input
                  className="input"
                  placeholder="Acme AI Platform"
                  value={workspaceName}
                  onChange={(e) => setWorkspaceName(e.target.value)}
                />
              </div>
            </>
          )}

          <div>
            <label className="field-label">Work Email</label>
            <input
              className="input"
              type="email"
              required
              placeholder="you@company.com"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
            />
          </div>
          <div>
            <label className="field-label">Password</label>
            <input
              className="input"
              type="password"
              required
              placeholder={mode === 'signup' ? 'Minimum 8 characters' : 'Enter password'}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </div>

          <button
            type="submit"
            disabled={loading}
            className="btn btn-primary"
            style={{ justifyContent: 'center', padding: '10px 14px', marginTop: 4 }}
          >
            {loading ? 'Authenticating...' : (mode === 'login' ? 'Log In to Workspace' : 'Create Workspace')} <ArrowRight size={14} />
          </button>
        </form>
      </div>
    </div>
  );
}

export function OnboardingBanner({ tenants, summary, circuits, onNavigate, onSimulate }) {
  const steps = [
    { id: 1, title: 'Create workspace', desc: 'Organization workspace active', done: true },
    { id: 2, title: 'Connect LLM provider', desc: 'Test provider connectivity in Providers', done: circuits.length > 0, action: () => onNavigate('providers') },
    { id: 3, title: 'Configure routing', desc: 'Auto smart router enabled', done: true, action: () => onNavigate('routing') },
    { id: 4, title: 'Create application', desc: 'Register an app in Gateway', done: tenants.length > 0, action: () => onNavigate('apps') },
    { id: 5, title: 'Generate API key', desc: 'Issue ag_live_ key', done: tenants.length > 0, action: () => onNavigate('apikeys') },
    { id: 6, title: 'Make your first API call', desc: 'Send traffic via Playground', done: (summary?.total_requests || 0) > 0, action: onSimulate },
  ];
  const doneCount = steps.filter((s) => s.done).length;
  if (doneCount === steps.length) return null;

  return (
    <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
        <div>
          <strong style={{ fontSize: 13.5 }}>Set up your AegisGate workspace ({doneCount}/{steps.length})</strong>
          <div className="kpi-sub">Complete these steps to start routing, caching, and securing LLM requests.</div>
        </div>
        <button className="btn btn-primary" onClick={() => onNavigate('playground')}>Open API Playground →</button>
      </div>
      <div className="grid-3">
        {steps.map((s) => (
          <div
            key={s.id}
            onClick={s.action}
            style={{
              display: 'flex', alignItems: 'center', gap: 9, padding: '8px 10px',
              background: 'var(--bg)', border: '1px solid var(--border)', borderRadius: 7,
              cursor: s.action ? 'pointer' : 'default',
            }}
          >
            <CheckCircle2 size={15} color={s.done ? '#10b981' : '#475569'} />
            <div>
              <div style={{ fontSize: 12, fontWeight: 600, color: s.done ? 'var(--text)' : 'var(--muted)' }}>
                {s.id}. {s.title}
              </div>
              <div style={{ fontSize: 10.5, color: '#64748b' }}>{s.desc}</div>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
