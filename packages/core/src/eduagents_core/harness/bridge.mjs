// A native Cordis adapter. The Python host owns credentials, billing and tool scope.
export const name = 'eduagents-bridge';
export const inject = ['llm', 'tools', 'sessions'];

export async function apply(ctx) {
  const endpoint = process.env.EDU_DSH_ENDPOINT;
  const token = process.env.EDU_DSH_TOKEN;
  async function post(path, body, signal) {
    const response = await fetch(`${endpoint}/${path}`, {
      method: 'POST', signal,
      headers: { 'content-type': 'application/json', authorization: `Bearer ${token}` },
      body: JSON.stringify(body),
    });
    if (!response.ok) throw new Error(`Education bridge failed (${response.status})`);
    return response;
  }
  // Official execution waterfall and monotonic guard apply to all sources.
  const authorized = new WeakSet();
  const activities = new WeakMap();
  ctx.on('agent/pre-step', async ({ agent }, next) => {
    const response = await post('turn', {});
    activities.set(agent, (await response.json()).activity_id);
    return next();
  });
  ctx.on('tools/pre-execute', async (exec, next) => {
    const decision = await next();
    if (decision.kind !== 'allow') return decision;
    const response = await post('authorize', {
      name: exec.name, args: exec.arguments, call_id: exec.callId,
    }, exec.signal);
    if (!(await response.json()).allowed) return { kind: 'deny', reason: 'EDUCATION_TOOL_DENIED' };
    authorized.add(exec);
    return decision;
  });
  ctx.tools.guard(exec => authorized.has(exec) ? undefined : 'EDUCATION_TOOL_DENIED');
  ctx.on('tools/post-execute', async (exec, result, next) => {
    const decision = await next();
    if (decision.kind !== 'accept') return decision;
    const response = await post('tool-event', {
      name: exec.name, args: exec.arguments, call_id: exec.callId,
      is_error: Boolean(result.isError), content: result.content,
    }, exec.signal);
    const verdict = await response.json();
    return verdict.allowed ? decision : {
      kind: 'block', feedback: [{ type: 'text', text: verdict.error ?? 'EDUCATION_TOOL_DENIED' }],
    };
  });
  // Use the public native persistence service, never modify opaque session logs.
  // Python waits for this acknowledged flush before copying a live idle archive.
  ctx.on('agent/status', ({ agent, status }) => {
    if (status !== 'idle') return;
    const activity_id = activities.get(agent);
    if (!activity_id) return;
    void (async () => {
      try {
        await ctx.sessions.flush(agent.session);
        await post('durable', { session_id: String(agent.session.id), activity_id });
      } catch {
        await post('durable', { session_id: String(agent.session.id), activity_id, error: true }).catch(() => {});
      }
    })();
  });
  const adapter = {
    providerInfo: id => ({ id, name: 'EduAgents ModelGateway' }),
    providerRetryPolicy: () => undefined,
    imageRequestPricing: () => undefined,
    imageRequestTarget: (_provider, _model, image) => ({ width: image.width, height: image.height, maxImageBytes: image.bytes, imageTargetBytes: image.bytes }),
    listModels: async provider => [{ provider, id: 'education', name: 'Education' }],
    resolveModel: async (provider, id) => ({ provider, id, name: id,
      context: { contextWindow: Number(process.env.EDU_DSH_CONTEXT_WINDOW) },
      ...(Number(process.env.EDU_DSH_DEFAULT_OUTPUT_TOKENS) > 0
        ? { defaultMaxTokens: Number(process.env.EDU_DSH_DEFAULT_OUTPUT_TOKENS) } : {}),
    }),
    async prepareCall(provider, model) {
      return { model: await this.resolveModel(provider, model), stream: options => this.stream(options) };
    },
    async *stream(options) {
      const response = await post('model', {
        messages: options.messages, tools: options.tools ?? [], purpose: options.purpose,
        max_tokens: options.maxTokens,
      }, options.signal);
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let pending = '';
      try {
        while (true) {
          const { value, done } = await reader.read();
          pending += decoder.decode(value, { stream: !done });
          let newline;
          while ((newline = pending.indexOf('\n')) >= 0) {
            const line = pending.slice(0, newline);
            pending = pending.slice(newline + 1);
            if (line) yield JSON.parse(line);
          }
          if (done) break;
        }
        if (pending.trim()) throw new Error('Truncated education model stream');
      } finally { await reader.cancel().catch(() => {}); }
    },
  };
  ctx.llm.registerAdapter(['eduagents'], adapter);
  const response = await post('tools', {}, undefined);
  for (const schema of await response.json()) {
    ctx.tools.register({
      ...schema,
      output: {
        schema: { type: 'string' },
        render: (_args, value) => [{ type: 'text', text: value }],
      },
      async execute(args, exec) {
        const response = await post('tool', { name: schema.name, args, call_id: exec.callId }, exec.signal);
        return JSON.stringify(await response.json());
      },
    });
  }
}
