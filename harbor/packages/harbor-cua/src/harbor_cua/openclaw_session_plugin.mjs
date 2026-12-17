import { exchange, questionSchema, NO_RESPONSE_TEXT } from './native_question_mcp.mjs';
import { NativeGatewayEventJournal } from './native_gateway_events.mjs';
import { randomUUID } from 'node:crypto';


export function desktopChannel(sessionId, send = exchange) {
  const id = 'desktop-session';
  const target = to => to === sessionId;
  async function deliver(ctx, payload) {
    if (!target(ctx.to) || (ctx.accountId && ctx.accountId !== 'default') || ctx.threadId != null) {
      throw new Error('desktop delivery is outside the owned conversation');
    }
    const delivery_id = randomUUID();
    const receipt = await send('openclaw/delivery', {session_id: sessionId, delivery_id, payload});
    if (receipt?.delivery_id !== delivery_id || receipt?.accepted !== true) {
      throw new Error('desktop delivery was not accepted by its conversation');
    }
    return {channel: id, messageId: delivery_id, chatId: sessionId};
  }
  return {
    id, meta: {id, label: 'Desktop chat', selectionLabel: 'Desktop chat', docsPath: '/channels/desktop',
      blurb: 'The current local conversation.'},
    capabilities: {chatTypes: ['direct'], media: true},
    configSchema: {schema: {type: 'object', additionalProperties: false, required: ['accounts'], properties: {
      enabled: {type: 'boolean'},
      accounts: {type: 'object', additionalProperties: false, required: ['default'], properties: {
        default: {type: 'object', additionalProperties: false, required: ['enabled'], properties: {enabled: {type: 'boolean'}}},
      }},
    }}},
    config: {
      listAccountIds: () => ['default'],
      resolveAccount: (cfg, accountId = 'default') => ({accountId, enabled: accountId === 'default'
        && cfg.channels?.[id]?.enabled === true && cfg.channels?.[id]?.accounts?.[accountId]?.enabled === true}),
      isConfigured: account => account.accountId === 'default' && account.enabled,
      resolveAllowFrom: () => [sessionId], resolveDefaultTo: () => sessionId,
    },
    messaging: {normalizeTarget: raw => target(raw) ? raw : undefined},
    outbound: {
      deliveryMode: 'direct',
      resolveTarget: ({to}) => target(to) ? {ok: true, to} : {ok: false, error: new Error('desktop recipient is not the current conversation')},
      sendPayload: ctx => deliver(ctx, ctx.payload),
      sendText: ctx => deliver(ctx, {text: ctx.text}),
      sendMedia: ctx => deliver(ctx, {text: ctx.text, mediaUrl: ctx.mediaUrl}),
    },
  };
}


// Observe the pinned Gateway's OUTER agent-result cache. This hook preserves
// Map.set's native mutation and return value; it changes no entry or Agent job.
export class NativeGatewayResults {
  constructor(sessionId) {
    this.sessionId = sessionId;
    this.sources = new Map();
    this.nativeRunIds = new Map();
    this.cronRuns = new Map();
    this.records = new Map();
    this.observed = new WeakSet();
    this.events = new NativeGatewayEventJournal(sessionId);
  }
  noteInput(runId, sessionId, {trigger, nativeSessionId} = {}) {
    if (sessionId !== this.sessionId || typeof runId !== 'string' || !runId) return;
    let executionId = runId;
    // The pinned agentTurn executor reuses the conversation sessionId as runId.
    // Retain that original ID, and distinguish successive executions only after
    // their real OUTER completion. Inner retries remain in the same execution.
    if (trigger === 'cron' && nativeSessionId === runId) {
      let current = this.cronRuns.get(runId);
      const record = current && this.records.get(current.executionId);
      if (!current || !record || record.terminal) {
        const occurrence = (current?.occurrence || 0) + 1;
        current = {occurrence, executionId: JSON.stringify(['native-cron', runId, occurrence])};
        this.cronRuns.set(runId, current);
      }
      executionId = current.executionId;
      this.record(executionId);
    }
    this.sources.set(executionId, sessionId);
    this.nativeRunIds.set(executionId, runId);
    return executionId;
  }
  executionId(runId) {
    return this.cronRuns.get(runId)?.executionId || runId;
  }
  validate(runId, sessionId, executionId = runId) {
    if (!this.sessionId || sessionId !== this.sessionId || this.sources.get(executionId) !== sessionId ||
        this.nativeRunIds.get(executionId) !== runId) {
      throw new Error('native result query is outside the observed session/run (' + (!this.sessionId ? 'owner_unset' : sessionId !== this.sessionId ? 'session_mismatch' : 'run_unobserved') + ')');
    }
  }
  record(runId) {
    let record = this.records.get(runId);
    if (!record) {
      record = {};
      record.ready = new Promise(resolve => { record.resolve = resolve; });
      this.records.set(runId, record);
    }
    return record;
  }
  captureCron(event) {
    if (event.sessionKey !== this.sessionId) return;
    if (typeof event.runId !== 'string' || !event.runId) throw new Error('native cron omitted its run identity');
    this.noteInput(event.runId, event.sessionKey);
    const record = this.record(event.runId);
    if (event.phase === 'start') return;
    if (!['completed', 'error'].includes(event.phase) || record.terminal) throw new Error('invalid native cron terminal receipt');
    const payloads = Array.isArray(event.result) ? event.result : event.result ? [event.result] : [];
    const failed = event.phase === 'error' || payloads.some(value => value?.isError === true);
    record.terminal = structuredClone({ts: Date.now(), ok: !failed, source: 'native_cron_reply',
      payload: {runId: event.runId, status: failed ? 'error' : 'ok', summary: 'native cron reply returned',
        result: {payloads}, ...(failed ? {error: event.error || payloads.find(value => value?.isError === true)?.text || 'native cron reply reported an error'} : {})}});
    record.resolve();
  }
  captureBroadcast(raw) {
    this.events.capture(raw);
    if (this.events.failure) throw this.events.failure;
    const frame = JSON.parse(raw), event = frame.payload;
    // agentTurn cron jobs bypass both the agent RPC and heartbeat reply path.
    // The pinned executor uses its sessionId as runId; the service broadcasts
    // "finished" only after native retries, finalization and delivery return.
    // Match an actual llm_input before accepting this separate outer receipt.
    if (frame.type !== 'event' || frame.event !== 'cron' || event?.action !== 'finished' ||
        event.sessionKey !== this.sessionId) return;
    const executionId = this.cronRuns.get(event.sessionId)?.executionId;
    if (!executionId || this.sources.get(executionId) !== this.sessionId) return;
    if (typeof event.jobId !== 'string' || !event.jobId ||
        !Number.isFinite(event.runAtMs) || !Number.isFinite(event.durationMs) || event.durationMs < 0 ||
        !['ok', 'error', 'skipped'].includes(event.status)) throw new Error('invalid native cron finished receipt');
    const runId = event.sessionId, record = this.record(executionId);
    if (record.terminal || record.failure) throw new Error('native cron repeated its outer completion');
    const failed = event.status !== 'ok';
    record.terminal = structuredClone({ts: event.runAtMs + event.durationMs, ok: !failed, executionId,
      source: 'native_cron_finished', payload: {runId, status: failed ? 'error' : 'ok',
        summary: 'native cron job finished', result: {cron: event},
        ...(failed ? {error: event.error || 'native cron job ' + event.status} : {})}});
    record.resolve();
  }
  capture(key, entry) {
    if (typeof key !== 'string' || !key.startsWith('agent:')) return;
    const runId = key.slice(6), record = this.records.get(runId), payload = entry?.payload;
    if (!record || record.terminal || record.failure || !['ok', 'error'].includes(payload?.status) ||
        typeof payload.summary !== 'string' || payload.runId !== runId || typeof entry.ok !== 'boolean') return;
    try {
      record.terminal = structuredClone({ts: entry.ts, ok: entry.ok, payload, error: entry.error});
      record.resolve();
    } catch {
      record.failure = new Error('native outer result cannot be retained');
      record.resolve();
    }
  }
  watch(runId, sessionId, dedupe, executionId = runId) {
    this.validate(runId, sessionId, executionId);
    if (!(dedupe instanceof Map)) throw new Error('native Gateway result cache is unavailable');
    if (!this.observed.has(dedupe)) {
      const original = dedupe.set, observer = this;
      Object.defineProperty(dedupe, 'set', {configurable: true, writable: true, value(key, entry) {
        const result = original.call(this, key, entry);
        if (this === dedupe) observer.capture(key, entry);
        return result;
      }});
      this.observed.add(dedupe);
    }
    const record = this.record(executionId);
    if (executionId === runId) this.capture('agent:' + runId, dedupe.get('agent:' + runId));
    return record;
  }
  async query({runId, sessionKey, executionId = runId, timeoutMs = 30000}, dedupe) {
    if (!Number.isFinite(timeoutMs) || timeoutMs < 0 || timeoutMs > 30000) throw new Error('invalid native result wait');
    const record = this.watch(runId, sessionKey, dedupe, executionId);
    let timer;
    try {
      if (!record.terminal && !record.failure && timeoutMs > 0) {
        await Promise.race([record.ready, new Promise(resolve => { timer = setTimeout(resolve, timeoutMs); })]);
      }
    } finally { clearTimeout(timer); }
    if (record.failure) throw record.failure;
    return record.terminal ? {state: 'completed', entry: record.terminal} : {state: 'pending'};
  }
  async inputStatus({runId, sessionKey, timeoutMs = 1000}, dedupe) {
    if (sessionKey !== this.sessionId || typeof runId !== 'string' || !runId ||
        !Number.isFinite(timeoutMs) || timeoutMs < 0 || timeoutMs > 1000 || !(dedupe instanceof Map)) {
      throw new Error('invalid native input status query');
    }
    const deadline = Date.now() + timeoutMs;
    do {
      const cached = dedupe.get('agent:' + runId);
      if (cached?.payload?.runId === runId && ['accepted', 'ok', 'error'].includes(cached.payload.status)) {
        return {state: 'accepted', runId, source: 'native_agent_receipt'};
      }
      if (this.sources.get(runId) === sessionKey) return {state: 'accepted', runId, source: 'native_llm_input'};
      if (Date.now() >= deadline) break;
      await new Promise(resolve => setTimeout(resolve, Math.min(50, deadline - Date.now())));
    } while (true);
    return {state: 'unknown', runId};
  }
  release({runId, sessionKey, executionId = runId}) {
    this.validate(runId, sessionKey, executionId);
    const record = this.records.get(executionId);
    if (record && !record.terminal && !record.failure) throw new Error('cannot release a pending native run');
    this.records.delete(executionId);
    return {released: true};
  }
}

// OpenClaw loads Gateway and workspace registries independently. Their native
// callbacks must observe the same run, including when a loader module is loaded
// through another module cache. Bind lazily to this actual private IPC owner.
export function ownedGatewayResults() {
  const session = process.env.DESKTOP_SESSION_ID, socket = process.env.DESKTOP_SESSION_SOCKET;
  if (!session || !socket) throw new Error('native result observer has no private session owner');
  const symbol = Symbol.for('harbor.openclaw.nativeGatewayResults.v1');
  const scopes = globalThis[symbol] ??= new Map();
  const key = JSON.stringify([session, socket]);
  if (!scopes.has(key)) scopes.set(key, new NativeGatewayResults(session));
  return scopes.get(key);
}

export default function register(api) {
  api.registerChannel({plugin: desktopChannel(ownedGatewayResults().sessionId)});
  globalThis[Symbol.for('harbor.openclaw.nativeCronReplyObserver')] = event => ownedGatewayResults().captureCron(event);
  globalThis[Symbol.for('harbor.openclaw.nativeGatewayBroadcastObserver.v1')] = raw => ownedGatewayResults().captureBroadcast(raw);
  api.registerGatewayMethod('desktop_session.events', ({params, respond}) => {
    try {
      if (globalThis[Symbol.for('harbor.openclaw.nativeGatewayBroadcastObserverFailure.v1')]) {
        throw new Error('native broadcast observation failed');
      }
      respond(true, ownedGatewayResults().events.query(params));
    } catch (error) { respond(false, undefined, {code: 'INVALID_REQUEST', message: error.message}); }
  }, {scope: 'operator.admin'});
  api.registerGatewayMethod('desktop_session.input_status', async ({params, context, respond}) => {
    try { respond(true, await ownedGatewayResults().inputStatus(params, context.dedupe)); }
    catch (error) { respond(false, undefined, {code: 'INVALID_REQUEST', message: error.message}); }
  }, {scope: 'operator.admin'});
  api.registerGatewayMethod('desktop_session.run_result', async ({params, context, respond}) => {
    try {
      if (globalThis[Symbol.for('harbor.openclaw.nativeCronReplyObserverFailure')]) throw new Error('native cron completion observation failed');
      if (globalThis[Symbol.for('harbor.openclaw.nativeGatewayBroadcastObserverFailure.v1')]) throw new Error('native broadcast observation failed');
      respond(true, await ownedGatewayResults().query(params, context.dedupe));
    }
    catch (error) { respond(false, undefined, {code: 'INVALID_REQUEST', message: error.message}); }
  }, {scope: 'operator.admin'});
  api.registerGatewayMethod('desktop_session.release_result', ({params, respond}) => {
    try { respond(true, ownedGatewayResults().release(params)); }
    catch (error) { respond(false, undefined, {code: 'INVALID_REQUEST', message: error.message}); }
  }, {scope: 'operator.admin'});
  const pendingPersistence = new Set();
  let persistenceFailure;
  if (typeof api.pluginConfig?.instructions !== 'string' || !api.pluginConfig.instructions.trim()) {
    throw new Error('desktop session instructions are required');
  }
  api.on('before_prompt_build', () => ({ appendSystemContext: api.pluginConfig.instructions }));
  // These are the pinned harness's real hooks, not reconstructed CLI output.
  for (const name of ['llm_input', 'llm_output', 'before_tool_call', 'after_tool_call', 'agent_end']) {
    api.on(name, async (event, context) => {
      const results = ownedGatewayResults(), runId = context.runId || event.runId;
      const executionId = name === 'llm_input'
        ? results.noteInput(event.runId, context.sessionKey, {trigger: context.trigger, nativeSessionId: event.sessionId})
        : results.executionId(runId);
      if (name === 'agent_end' || name === 'llm_output') {
        await Promise.all([...pendingPersistence]);
        if (persistenceFailure) throw persistenceFailure;
      }
      // The native hooks include entire historical transcripts. Their committed
      // input/output/tool fields are already emitted separately; replaying the
      // history would repeatedly copy every prior screenshot into one frame.
      let fact = event;
      if (name === 'llm_input') {
        const { runId, sessionId, provider, model, prompt, imagesCount } = event;
        fact = { runId, sessionId, provider, model, prompt, imagesCount };
      } else if (name === 'agent_end') {
        const { success, error, durationMs } = event;
        fact = { success, error, durationMs };
      }
      await exchange('openclaw/hook', { name, event: fact, context,
        ...(executionId && executionId !== runId ? {execution_id: executionId} : {}) });
    });
  }
  // after_tool_call deliberately strips image bytes in OpenClaw. The native
  // synchronous persistence hook carries the original committed tool message.
  // Observe it without changing the message or returning a Promise to the hook;
  // drain the actual IPC writes before announcing completion of the native run.
  api.on('tool_result_persist', (event, context) => {
    if (event.isSynthetic || !event.message?.content?.some(block => block.type === 'image')) return;
    const write = exchange('openclaw/hook', { name: 'tool_result_persist', event, context });
    pendingPersistence.add(write);
    void write.then(() => pendingPersistence.delete(write), error => {
      persistenceFailure = error;
      pendingPersistence.delete(write);
    });
  });
  api.registerTool(context => ({
    name: 'request_user_input', label: 'Ask user',
    description: 'Ask the user one or more questions and wait for their answers.',
    parameters: questionSchema,
    async execute(id, input) {
      // v3.6 I-21: wait for the user's answers (or the fixed window); an
      // unanswered question carries the pinned Claude Code's own wording.
      const answered = await exchange('question', {
        session_id: context.sessionKey, tool_use_id: id, input,
      });
      const answers = answered.answers || {};
      const questions = input.questions || [];
      return { content: [{ type: 'text', text: JSON.stringify({
        questions,
        answers: Object.fromEntries(questions.map(q => [q.question,
          Object.hasOwn(answers, q.question) ? answers[q.question] : NO_RESPONSE_TEXT])),
      }) }] };
    },
  }), { name: 'request_user_input' });
  void exchange('openclaw/ready', {}).catch(error => { throw error; });
}
