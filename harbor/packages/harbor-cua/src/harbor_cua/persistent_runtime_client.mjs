// Native guest entrypoint. Stdout belongs exclusively to the controller's RPC.
// Every runtime and tool child stays inside this guest and its ordinary OS.
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import fs from 'node:fs/promises';
import net from 'node:net';
import path from 'node:path';
import readline from 'node:readline';
import { pathToFileURL } from 'node:url';
import { randomUUID, createHash } from 'node:crypto';
import { NativeGatewayEventStream } from './native_gateway_events.mjs';

const emit = row => process.stdout.write(JSON.stringify(row) + '\n');
console.log = (...values) => console.error(...values);
let runtime, ipc, gateway, connected = false, closing = false, serial = 0;
let ownedSession, pluginReadyResolve, stripOpenClawEnvelope, suppressOpenClawReply, gatewayRecovery;
const completedOpenClawRuns = new Set(), watchedOpenClawRuns = new Set();
const submittedOpenClaw = new Map();
const observedOpenClawRuns = new Set();
const verifiedOpenClawInputs = new Set();
const runtimePending = new Map(), questions = new Map(), sockets = new Set();


// Retry observation RPCs only. Agent submission is sent once; a lost response
// is reconciled against the original native receipt without resubmitting work.
export class NativeGatewayRecovery {
  constructor(request, {notify = () => {}, fail = () => {}, timeoutMs = 600000} = {}) {
    this.request = request; this.notify = notify; this.fail = fail;
    this.timeoutMs = timeoutMs; this.online = false; this.waiters = new Set();
    this.generation = 0; this.aborted = null; this.recoveryTimer = null;
  }
  hello() {
    if (this.aborted) return;
    const recovered = this.recoveryTimer !== null;
    clearTimeout(this.recoveryTimer); this.recoveryTimer = null; this.online = true;
    for (const waiter of this.waiters) { clearTimeout(waiter.timer); waiter.resolve(); }
    this.waiters.clear();
    if (recovered) this.notify({phase: 'reconnected', generation: this.generation});
  }
  offline() {
    this.online = false;
    if (this.recoveryTimer === null) this.recoveryTimer = setTimeout(() => {
      const error = new Error('native Gateway transport recovery deadline exceeded');
      this.abort(error); this.fail(error);
    }, this.timeoutMs);
  }
  close(code, reason) {
    // RFC 6455's abnormal-close code is local transport loss, not an
    // application or authentication verdict. Let the native SDK reconnect it
    // under the same bounded observation recovery, without replaying input.
    const transient = (code === 4000 && reason === 'tick timeout')
      || (code === 1006 && !reason);
    if (!transient) return false;
    this.generation++; this.offline();
    this.notify({phase: 'disconnected', code, reason, generation: this.generation});
    return true;
  }
  abort(error) {
    this.aborted = error; clearTimeout(this.recoveryTimer); this.recoveryTimer = null;
    for (const waiter of this.waiters) { clearTimeout(waiter.timer); waiter.reject(error); }
    this.waiters.clear();
  }
  async ready(deadline) {
    if (this.aborted) throw this.aborted;
    if (Date.now() >= deadline) throw new Error('native Gateway observation recovery deadline exceeded');
    if (this.online) return;
    await new Promise((resolve, reject) => {
      const waiter = {resolve, reject};
      waiter.timer = setTimeout(() => {
        this.waiters.delete(waiter); reject(new Error('native Gateway observation recovery deadline exceeded'));
      }, Math.max(1, deadline - Date.now()));
      this.waiters.add(waiter);
    });
  }
  async read(method, params, options, deadline = Date.now() + this.timeoutMs) {
    if (!['agent.wait', 'desktop_session.run_result', 'desktop_session.release_result', 'desktop_session.events', 'desktop_session.input_status'].includes(method)) {
      throw new Error('native Gateway recovery cannot submit Agent input');
    }
    while (true) {
      await this.ready(deadline);
      const generation = this.generation;
      try { return await this.request(method, params, {...options,
        timeoutMs: Math.max(1, Math.min(options?.timeoutMs ?? this.timeoutMs, deadline - Date.now()))}); }
      catch (error) {
        if (this.aborted) throw this.aborted;
        const message = error?.message || '';
        const interrupted = this.generation !== generation;
        const timeout = message === 'gateway request timeout for ' + method;
        const disconnected = message === 'gateway not connected';
        if (!interrupted && !timeout && !disconnected) throw error;
        if (disconnected) this.offline();
        if (Date.now() >= deadline) throw error;
      }
    }
  }
  async submitAgent(params) {
    const input = structuredClone(params);
    const deadline = Date.now() + this.timeoutMs;
    const unknownGraceMs = Math.min(8000, Math.max(0, Math.floor(this.timeoutMs / 4)));
    const maxAttempts = 4;
    let attempts = 0;
    while (true) {
      await this.ready(deadline);
      const generation = this.generation;
      attempts++;
      try { return await this.request('agent', input); }
      catch (error) {
        const message = error?.message || '';
        if (this.aborted) throw this.aborted;
        if (error?.code) throw error;
        if (generation === this.generation && message !== 'gateway not connected' &&
            message !== 'gateway request timeout for agent') throw error;
        // The pinned Gateway stores accepted in context.dedupe before dispatching
        // the run. First reconcile against that original receipt without resending.
        // If the reconnected Gateway still reports 'unknown' after a short grace
        // window, the outbound frame was dropped on the closed transport before
        // reaching the Gateway — resubmit with the exact same idempotencyKey
        // (deduplicated server-side by context.dedupe['agent:' + runId]).
        const probeDeadline = Math.min(deadline, Date.now() + unknownGraceMs);
        let probes = 0;
        let sawTimeout = false;
        while (Date.now() < probeDeadline || probes < 2) {
          if (Date.now() >= deadline) break;
          probes++;
          let status;
          try {
            status = await this.read('desktop_session.input_status', {
              sessionKey: input.sessionKey, runId: input.idempotencyKey,
              timeoutMs: Math.min(1000, Math.max(0, deadline - Date.now())),
            }, {timeoutMs: 15000}, deadline);
          } catch (probeError) {
            if (this.aborted) throw this.aborted;
            if (Date.now() >= deadline) throw probeError;
            sawTimeout = true;
            break;
          }
          if (status.state === 'accepted' && status.runId === input.idempotencyKey) {
            this.notify({phase: 'submission_reconciled', runId: status.runId, source: status.source});
            return {runId: status.runId};
          }
          if (status.state !== 'unknown') throw new Error('invalid native input admission receipt');
          if (Date.now() >= probeDeadline && probes >= 2) break;
        }
        if (!sawTimeout && attempts < maxAttempts && Date.now() < deadline) {
          this.notify({phase: 'submission_resubmitted', runId: input.idempotencyKey, attempt: attempts + 1});
          continue;
        }
        throw new Error('native Gateway input admission remains unknown after transport recovery');
      }
    }
  }
}

function emitOpenClawCompletion(frame, source) {
  const completed = openClawRunCompletion(frame, ownedSession, observedOpenClawRuns);
  if (!completed) return;
  const executionId = source?.execution_id || completed.params.run_id;
  if (completedOpenClawRuns.has(executionId)) return;
  completedOpenClawRuns.add(executionId);
  if (executionId !== completed.params.run_id) completed.params.execution_id = executionId;
  if (source) completed.params.completion_source = source;
  emit(completed);
}

async function watchOpenClawResult(runId, executionId = runId) {
  if (watchedOpenClawRuns.has(executionId)) return;
  watchedOpenClawRuns.add(executionId);
  while (!closing && !completedOpenClawRuns.has(executionId)) {
    const result = await gatewayRecovery.read('desktop_session.run_result',
      {runId, executionId, sessionKey: ownedSession, timeoutMs: 30000}, {timeoutMs: 45000});
    if (result.state === 'pending') continue;
    const entry = result.entry;
    if (result.state !== 'completed' || entry?.payload?.runId !== runId ||
        (entry.executionId || runId) !== executionId ||
        typeof entry.ok !== 'boolean' || typeof entry.payload.summary !== 'string' ||
        !['ok', 'error'].includes(entry.payload.status)) {
      throw new Error('native Gateway outer-result observation changed run or terminal state');
    }
    emitOpenClawCompletion({type: 'res', ok: entry.ok, payload: entry.payload, error: entry.error},
      {kind: entry.source || 'gateway_result_cache', run_id: runId, execution_id: executionId, native_completed_at_ms: entry.ts});
  }
  if (!closing) {
    // This acknowledges only the observer's retained copy. The native dedupe
    // cache, Agent and business state are untouched.
    try { await gatewayRecovery.read('desktop_session.release_result',
      {runId, executionId, sessionKey: ownedSession}, {timeoutMs: 45000}); }
    catch (error) { if (!closing) console.error('native result observer release failed:', error?.name || 'Error'); }
  }
}

export function gatewayStartupConnectError(error, reject) {
  // Before hello there is no Agent input to repeat. The pinned GatewayClient
  // already reconnects transport closures; do not tear it down first. An auth
  // or policy rejection must still fail immediately with its original error.
  const transient = ['ECONNREFUSED', 'ECONNRESET'].includes(error?.code)
    || /^gateway closed \(1000\):\s*$/.test(error?.message ?? '')
    || /^gateway closed \(1006\):/.test(error?.message ?? '');
  if (!transient) reject(error);
}

export function verifyOpenClawInputEcho(prompt, submitted, stripEnvelope) {
  if (typeof prompt !== 'string' || typeof submitted !== 'string') throw new Error('native Gateway input is not text');
  const nativeText = prompt === submitted ? prompt : stripEnvelope(prompt);
  // The pinned Gateway trims the message boundary before adding its envelope.
  // Preserve both the submitted bytes and the actual native body in the receipt;
  // internal whitespace or any other body change must still fail closed.
  if (nativeText !== submitted && nativeText !== submitted.trim()) throw new Error('native Gateway changed submitted input body');
  return { text: submitted, native_text: nativeText,
    normalization: 'openclaw-2026.4.15-strip-envelope-and-boundary-whitespace' };
}

export function openClawRunCompletion(frame, sessionId, submittedRuns) {
  const payload = frame?.payload;
  if (frame?.type !== 'res' || !submittedRuns.has(payload?.runId) ||
      typeof payload?.summary !== 'string' || !['ok', 'error'].includes(payload.status)) return;
  // agent.wait can report an inner attempt's lifecycle. The original agent RPC
  // sends this terminal response only after its compaction/retry loop returns.
  const meta = payload.result?.meta;
  const failedPayload = payload.result?.payloads?.find(value => value?.isError === true);
  // The ordinary RPC wraps abandoned output in status=ok; cron marks the same
  // native failure with isError. Use native structural receipts, never match
  // prose that could be a legitimate assistant quotation.
  const error = meta?.error || failedPayload || (['abandoned', 'blocked'].includes(meta?.livenessState)
    ? {message: 'native generation ' + meta.livenessState + ' without a deliverable response'} : undefined);
  const outcome = { ...payload, status: frame.ok === false || error ? 'error' : payload.status,
    ...(error ? { error: error.message || error.text || JSON.stringify(error), failure_origin: 'model_output' } :
      frame.ok === false ? { error: frame.error?.message || payload.error || payload.summary } : {}) };
  return { method: 'openclaw/completed', params: { session_id: sessionId, run_id: payload.runId, outcome } };
}

export function observeReadlineErrors(lines, onError = fail) {
  // readline forwards its input stream's error separately. Without a listener
  // shutdown ECONNRESET becomes an uncaught exception and hides the first error.
  lines.on('error', onError);
  return lines;
}

function fail(error) {
  if (closing) return;
  gatewayRecovery?.abort(error);
  emit({ method: 'transport/error', params: { message: String(error.message || error) } });
  void shutdown().finally(() => { process.exitCode = 1; process.stdin.destroy(); });
}

function child(argv, options) {
  const process = spawn(argv[0], argv.slice(1), {
    ...options, detached: true, stdio: ['pipe', 'pipe', 'pipe'],
  });
  process.stderr.pipe(globalThis.process.stderr);
  process.on('error', fail);
  process.on('exit', code => {
    for (const pending of runtimePending.values()) pending.reject(new Error('DSH exited: ' + code));
    runtimePending.clear();
    if (!closing) fail(new Error('native harness exited before session close: ' + code));
  });
  return process;
}

function dshRequest(method, params) {
  const id = ++serial;
  return new Promise((resolve, reject) => {
    runtimePending.set(id, { resolve, reject });
    runtime.stdin.write(JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n');
  });
}

async function connect(params) {
  if (connected || runtime) throw new Error('runtime already opened');
  if (!['openclaw', 'dsh'].includes(params.harness)) throw new Error('unsupported runtime');
  const config = JSON.parse(await fs.readFile(params.launch_file, 'utf8'));
  if (config.harness !== params.harness) throw new Error('native launch profile changed');
  const socketPath = path.join(path.dirname(params.launch_file), 'session.sock');
  const expected = ownedSession = params.session_id;
  process.env.DESKTOP_SESSION_ID = expected;
  ipc = net.createServer(socket => {
    sockets.add(socket); socket.on('close', () => sockets.delete(socket)); socket.on('error', fail);
    const lines = observeReadlineErrors(readline.createInterface({ input: socket }));
    socket.on('close', () => {
      for (const [id, owner] of questions) if (owner.socket === socket) {
        questions.delete(id); if (!closing) fail(new Error('contact caller closed before its response'));
      }
    });
    lines.on('line', line => {
      try {
        const value = JSON.parse(line);
        if (value.method === 'openclaw/ready') {
          pluginReadyResolve();
          socket.write(JSON.stringify({ id: value.id, result: {} }) + '\n');
        } else if (value.method === 'openclaw/hook') {
          const p = value.params;
          const expectedText = submittedOpenClaw.get(p.event.runId);
          if (p.name === 'llm_input' && p.context.sessionKey === expected) {
            if (p.context.trigger === 'cron' && p.event.sessionId === p.event.runId &&
                (typeof p.execution_id !== 'string' || !p.execution_id)) {
              throw new Error('native cron input omitted its execution identity');
            }
            observedOpenClawRuns.add(p.event.runId);
            void watchOpenClawResult(p.event.runId, p.execution_id || p.event.runId).catch(fail);
          }
          if (p.name === 'llm_input' && p.context.sessionKey === expected && expectedText !== undefined) {
            if (verifiedOpenClawInputs.has(p.event.runId)) {
              if (completedOpenClawRuns.has(p.event.runId)) throw new Error('native Gateway repeated an already completed input');
              p.input_replay = { kind: 'native-recovery', native_message_id: p.event.runId };
            } else {
              p.input_echo = verifyOpenClawInputEcho(p.event.prompt, expectedText, stripOpenClawEnvelope);
              verifiedOpenClawInputs.add(p.event.runId);
              void watchOpenClawResult(p.event.runId).catch(fail);
            }
          }
          if (p.name === 'llm_output') {
            const content = p.event.lastAssistant?.content;
            const text = typeof content === 'string' ? content : (content || []).filter(block => block.type === 'text').map(block => block.text).join('\n');
            p.reply_suppressed = suppressOpenClawReply(text);
          }
          emit({ method: value.method, params: p });
          socket.write(JSON.stringify({ id: value.id, result: {} }) + '\n');
        } else if (value.method === 'question' || value.method === 'openclaw/delivery') {
          if (value.params.session_id !== expected) throw new Error('question is outside the owned session');
          const id = 'contact:' + randomUUID();
          questions.set(id, { socket, id: value.id });
          emit({ id, method: value.method === 'question' ? 'question' : 'delivery', params: value.params });
        } else throw new Error('unknown desktop session operation');
      } catch (error) { fail(error); }
    });
  });
  ipc.listen(socketPath); await once(ipc, 'listening'); await fs.chmod(socketPath, 0o600);
  const env = { ...process.env, DESKTOP_SESSION_SOCKET: socketPath, DESKTOP_SESSION_ID: expected };
  if (params.harness === 'dsh') {
    const composition = JSON.parse(await fs.readFile(config.config_file, 'utf8'));
    const contact = composition.find(plugin => plugin.id === 'mcp-desktop-contact');
    if (!contact) throw new Error('DSH contact composition is absent');
    contact.config.env.DESKTOP_SESSION_ID = expected;
    await fs.writeFile(config.config_file, JSON.stringify(composition));
    let readyResolve;
    const ready = new Promise(resolve => { readyResolve = resolve; });
    runtime = child(['/usr/local/bin/node', '/usr/local/lib/desktop-helpers/clients/dsh_runtime_entry.mjs', config.config_file],
      { cwd: config.cwd, env });
    const lines = observeReadlineErrors(readline.createInterface({ input: runtime.stdout }));
    let output = Promise.resolve();
    lines.on('line', line => {
      output = output.then(async () => {
        const row = JSON.parse(line);
        if (row.method === 'runtime/ready' && row.params?.harness === 'dsh') {
          readyResolve();
        } else if ('id' in row && !row.method) {
          const pending = runtimePending.get(row.id);
          if (!pending) throw new Error('unexpected native DSH response');
          runtimePending.delete(row.id);
          if (row.error) pending.reject(new Error(JSON.stringify(row.error))); else pending.resolve(row.result);
        } else {
          const attachments = {};
          async function collect(value) {
            if (!value || typeof value !== 'object') return;
            if (value.type === 'image' && value.attachment) {
              const ref = value.attachment;
              const match = /^sha256:([0-9a-f]{64})$/.exec(ref.attachmentId);
              if (!match) throw new Error('invalid native attachment identity');
              const digest = match[1];
              const bytes = await fs.readFile(path.join(process.env.DSH_HOME, 'attachments/v1/objects', digest.slice(0, 2), digest));
              if (bytes.length !== ref.bytes || createHash('sha256').update(bytes).digest('hex') !== digest) throw new Error('native image digest mismatch');
              attachments[ref.attachmentId] = { mimeType: ref.mediaType, data: bytes.toString('base64') };
            }
            for (const child of Object.values(value)) await collect(child);
          }
          if (row.params?.event?.type === 'tool/result') await collect(row.params.event);
          emit({ method: 'dsh/event', params: row, ...(Object.keys(attachments).length ? { attachments } : {}) });
        }
      }).catch(fail);
    });
    await ready;
    await dshRequest('initialize', { cwd: config.cwd, provider: config.provider || 'local', model: config.model, maxTokens: config.max_tokens });
  } else {
    env.OPENCLAW_CONFIG_PATH = config.config_file;
    env.OPENCLAW_STATE_DIR = config.state_directory;
    process.env.OPENCLAW_STATE_DIR = config.state_directory;
    process.env.OPENCLAW_CONFIG_PATH = config.config_file;
    const pluginReady = new Promise(resolve => { pluginReadyResolve = resolve; });
    runtime = child(['/usr/local/bin/node', '/opt/desktop-helpers/agents/openclaw/node_modules/openclaw/openclaw.mjs',
      'gateway', 'run', '--bind', 'loopback', '--port', '18789'], { cwd: config.cwd, env });
    runtime.stdout.pipe(process.stderr);
    // The export and its filename belong to the exact 2026.4.15 archive lock.
    const { t: GatewayClient } = await import(pathToFileURL('/opt/desktop-helpers/agents/openclaw/node_modules/openclaw/dist/client-DkWAat_P.js'));
    ({ t: stripOpenClawEnvelope } = await import(pathToFileURL('/opt/desktop-helpers/agents/openclaw/node_modules/openclaw/dist/chat-envelope-h-iiJlhw.js')));
    ({ f: suppressOpenClawReply } = await import(pathToFileURL('/opt/desktop-helpers/agents/openclaw/node_modules/openclaw/dist/chat-CMSNlsvD.js')));
    gatewayRecovery = new NativeGatewayRecovery((...args) => gateway.request(...args), {
      fail, notify: state => emit({method: 'openclaw/transport_recovery',
        params: {session_id: expected, ...state}}),
    });
    const nativeEvents = new NativeGatewayEventStream({
      read: params => gatewayRecovery.read('desktop_session.events', {sessionKey: expected, ...params}, {timeoutMs: 45000}),
      audit: state => emit({method: 'openclaw/transport_recovery', params: {session_id: expected, ...state}}),
      dispatch: event => {
        if (event.event === 'cron' || (event.event === 'agent' && event.payload?.stream === 'lifecycle')) {
          emit({ method: 'openclaw/event', params: event });
        }
      },
    });
    let startupDeadline;
    try { await new Promise((resolve, reject) => {
      startupDeadline = setTimeout(() => reject(new Error('native Gateway startup deadline exceeded')), 600000);
      gateway = new GatewayClient({ url: 'ws://127.0.0.1:18789', token: config.gateway_token,
        clientName: 'gateway-client', mode: 'backend', scopes: ['operator.admin'],
        onHelloOk: () => { gatewayRecovery.hello(); void pluginReady.then(resolve); },
        onConnectError: error => gatewayStartupConnectError(error, connected ? fail : reject),
        // The pinned SDK reports a global broadcast gap. Recover the exact
        // original range before delivering later lifecycle/cron events.
        onGap: ({expected: first, received}) => emit({method: 'openclaw/transport_recovery',
          params: {session_id: expected, phase: 'event_gap_detected', expected: first, received}}),
        onEvent: event => { void nativeEvents.accept(event).catch(fail); },
        onClose: (code, reason) => {
          if (connected && !closing && !gatewayRecovery.close(code, reason)) {
            fail(new Error('native Gateway connection closed (' + code + '): ' + String(reason || '').slice(0, 256)));
          }
        },
      });
      // The pinned client resolves request() on "accepted" and otherwise drops
      // the later response. Observe that original protocol frame while leaving
      // the client's connection, validation and response ownership intact.
      const handleMessage = gateway.handleMessage.bind(gateway);
      gateway.handleMessage = raw => {
        handleMessage(raw);
        try {
          emitOpenClawCompletion(JSON.parse(raw), {kind: 'gateway_original_response'});
        } catch (error) { fail(error); }
      };
      gateway.start();
    }); } finally { clearTimeout(startupDeadline); }
  }
  connected = true;
  return { session_id: expected };
}

async function shutdown() {
  if (closing) return;
  closing = true;
  gatewayRecovery?.abort(new Error('native session is closing'));
  try {
    if (gateway) await gateway.stopAndWait();
    if (runtime && runtime.exitCode === null) {
      if (!gateway && connected) await dshRequest('shutdown', {});
      else process.kill(-runtime.pid, 'SIGTERM');
      if (runtime.exitCode === null) {
        const deadline = setTimeout(() => { try { process.kill(-runtime.pid, 'SIGKILL'); } catch {} }, 5000);
        try { await once(runtime, 'close'); } finally { clearTimeout(deadline); }
      }
    }
  } finally {
    for (const socket of sockets) socket.destroy();
    questions.clear();
    if (ipc) await new Promise(resolve => ipc.close(resolve));
  }
}

async function request(row) {
  if ('id' in row && !row.method) {
    const target = questions.get(row.id);
    if (!target) throw new Error('unknown desktop question response');
    questions.delete(row.id);
    target.socket.write(JSON.stringify({ id: target.id, ...(row.error ? { error: row.error } : { result: row.result }) }) + '\n');
    return;
  }
  let result;
  if (row.method === 'connect') result = await connect(row.params);
  else if (row.method === 'prompt' && connected && !closing) {
    const p = row.params;
    if (p.session_id !== ownedSession) throw new Error('session changed');
    if (gateway) {
      if (submittedOpenClaw.has(p.identity)) throw new Error('native Gateway input identity reused');
      submittedOpenClaw.set(p.identity, p.text);
      const accepted = await gatewayRecovery.submitAgent({ sessionKey: p.session_id,
        message: p.text, idempotencyKey: p.identity, deliver: false,
        channel: 'desktop-session', to: p.session_id,
        timeout: 36000 });
      if (accepted.runId !== p.identity) throw new Error('Gateway changed accepted run identity');
      result = { native_message_id: accepted.runId };
    } else {
      const accepted = await dshRequest('session/prompt', { sessionId: p.session_id,
        contentBlocks: [{ type: 'text', text: p.text }] });
      result = { native_message_id: accepted.messageId };
    }
  } else if (row.method === 'shutdown') { await shutdown(); result = {}; }
  else throw new Error('unsupported native desktop request: ' + row.method);
  emit({ id: row.id, result });
}

if (process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url) {
  const input = observeReadlineErrors(readline.createInterface({ input: process.stdin }));
  input.on('line', line => {
    let row;
    try { row = JSON.parse(line); } catch (error) { fail(error); return; }
    void request(row).catch(error => {
      emit({ id: row.id, error: { code: -32000, message: error.message } });
    });
  });
  input.on('close', () => { void shutdown(); });
  process.on('SIGTERM', () => { void shutdown().finally(() => process.exit(0)); });
}
