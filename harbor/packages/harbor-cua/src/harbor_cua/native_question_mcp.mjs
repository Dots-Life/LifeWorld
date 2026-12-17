// A normal local MCP contact tool. Its private socket is owned by the running
// desktop session; it cannot access application state or answer for a user.
import net from 'node:net';
import readline from 'node:readline';
import { randomUUID } from 'node:crypto';

export const questionSchema = {
  type: 'object', additionalProperties: false, required: ['questions'],
  properties: { questions: { type: 'array', minItems: 1, items: {
    type: 'object', required: ['question'], properties: {
      id: { type: 'string' }, header: { type: 'string' }, question: { type: 'string' },
      options: { type: 'array', items: { type: 'object', required: ['label'],
        properties: { label: { type: 'string' }, description: { type: 'string' } } } },
    },
  } } },
};

// Kept equal to harbor_cua.user_interaction.NO_RESPONSE_TEXT (the pinned Claude
// Code's own result for an AskUserQuestion with no answers).
export const NO_RESPONSE_TEXT = 'The user did not answer the questions.';

export async function exchange(method, params) {
  const socket = net.createConnection(process.env.DESKTOP_SESSION_SOCKET);
  const id = randomUUID();
  const lines = readline.createInterface({ input: socket });
  let inputError;
  lines.on('error', error => { inputError = error; });
  try {
    await new Promise((resolve, reject) => {
      socket.once('connect', resolve); socket.once('error', reject);
    });
    if (inputError) throw inputError;
    socket.write(JSON.stringify({ id, method, params }) + '\n');
    for await (const line of lines) {
      const response = JSON.parse(line);
      if (response.id !== id) throw new Error('contact response identity changed');
      if (response.error) throw new Error(response.error.message);
      return response.result;
    }
    throw inputError || new Error('desktop contact channel closed before its reply');
  } finally { lines.close(); socket.destroy(); }
}

async function serve() {
  const lines = readline.createInterface({ input: process.stdin });
  const respond = row => process.stdout.write(JSON.stringify(row) + '\n');
  const handle = async row => {
    if (!('id' in row)) return;
    let result;
    if (row.method === 'initialize') result = {
      protocolVersion: '2024-11-05', capabilities: { tools: {} },
      serverInfo: { name: 'desktop-contact', version: '1.0.0' },
    };
    else if (row.method === 'ping') result = {};
    else if (row.method === 'tools/list') result = { tools: [{
      name: 'request_user_input', description: 'Ask the user one or more questions and wait for their answers.',
      inputSchema: questionSchema,
    }] };
    else if (row.method === 'tools/call' && row.params?.name === 'request_user_input') {
      // v3.6 I-21: wait for the user's answers (or the fixed window), then
      // report each question's answer; unanswered ones carry the same
      // away-from-keyboard text Claude Code uses natively.
      const answered = await exchange('question', {
        session_id: process.env.DESKTOP_SESSION_ID, tool_use_id: String(row.id),
        input: row.params.arguments,
      });
      const answers = answered.answers || {};
      const questions = row.params.arguments.questions || [];
      result = { content: [{ type: 'text', text: JSON.stringify({
        questions,
        answers: Object.fromEntries(questions.map(q => [q.question,
          Object.hasOwn(answers, q.question) ? answers[q.question] : NO_RESPONSE_TEXT])),
      }) }] };
    } else throw new Error('unsupported desktop contact method: ' + row.method);
    respond({ jsonrpc: '2.0', id: row.id, result });
  };
  for await (const line of lines) {
    const row = JSON.parse(line);
    void handle(row).catch(error => respond({ jsonrpc: '2.0', id: row.id,
      error: { code: -32000, message: error.message } }));
  }
}

if (process.argv[1] && import.meta.url === new URL('file://' + process.argv[1]).href) {
  void serve().catch(error => { console.error(error); process.exitCode = 1; });
}
