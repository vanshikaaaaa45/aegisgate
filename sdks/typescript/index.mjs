export class AegisGateClient {
  constructor({ baseUrl, apiKey = null, bearerToken = null, workspaceId = null, fetchImpl = null }) {
    this.baseUrl = String(baseUrl || '').replace(/\/+$/, '');
    this.apiKey = apiKey;
    this.bearerToken = bearerToken;
    this.workspaceId = workspaceId;
    this._fetch = fetchImpl || globalThis.fetch;
  }

  _headers(useApiKey = false) {
    const h = { 'Content-Type': 'application/json' };
    if (useApiKey && this.apiKey) h['X-API-Key'] = this.apiKey;
    else if (this.bearerToken) h.Authorization = `Bearer ${this.bearerToken}`;
    else if (this.apiKey) h['X-API-Key'] = this.apiKey;
    if (this.workspaceId) h['X-Workspace-Id'] = this.workspaceId;
    return h;
  }

  async chatCompletions({ messages, model = 'auto', temperature = 0.2, maxTokens = 512 }) {
    const res = await this._fetch(`${this.baseUrl}/v1/chat/completions`, {
      method: 'POST',
      headers: this._headers(true),
      body: JSON.stringify({ model, messages, temperature, max_tokens: maxTokens, stream: false }),
    });
    if (!res.ok) throw new Error(`AegisGate error ${res.status}: ${await res.text()}`);
    return res.json();
  }

  async renderPrompt(templateId, variables = {}) {
    const res = await this._fetch(`${this.baseUrl}/api/prompts/${templateId}/render`, {
      method: 'POST',
      headers: this._headers(false),
      body: JSON.stringify({ variables }),
    });
    if (!res.ok) throw new Error(`AegisGate error ${res.status}: ${await res.text()}`);
    return res.json();
  }

  async getTrace(requestId) {
    const res = await this._fetch(`${this.baseUrl}/api/observability/traces/${requestId}`, {
      method: 'GET',
      headers: this._headers(false),
    });
    if (!res.ok) throw new Error(`AegisGate error ${res.status}: ${await res.text()}`);
    return res.json();
  }
}
