export interface AegisGateClientOptions {
  baseUrl: string;
  apiKey?: string | null;
  bearerToken?: string | null;
  workspaceId?: string | null;
  fetchImpl?: typeof fetch | null;
}

export interface ChatMessage {
  role: 'system' | 'user' | 'assistant';
  content: string | Array<Record<string, unknown>>;
}

export declare class AegisGateClient {
  constructor(options: AegisGateClientOptions);
  chatCompletions(params: {
    messages: ChatMessage[];
    model?: string;
    temperature?: number;
    maxTokens?: number;
  }): Promise<Record<string, unknown>>;
  renderPrompt(templateId: string, variables?: Record<string, unknown>): Promise<Record<string, unknown>>;
  getTrace(requestId: string): Promise<Record<string, unknown>>;
}
