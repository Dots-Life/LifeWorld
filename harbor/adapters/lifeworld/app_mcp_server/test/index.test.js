import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createServer } from 'node:http';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';

for (const appId of ['communications', 'community-notices']) {
  test(`product MCP ${appId} preserves JSON Schema and routes only declared tools`, async () => {
    const schema = { type: 'object', properties: { body: { type: 'string' } }, required: ['body'], additionalProperties: false, allOf: [{ properties: { body: { minLength: 1 } } }] };
    const calls = [];
    const backend = createServer(async (request, response) => {
      response.setHeader('Content-Type', 'application/json');
      if (request.url === `/mcp/${appId}/tools`) {
        response.end(JSON.stringify({ tools: [{ name: `${appId}.send_message`, description: 'Send a message', input_schema: schema }] }));
        return;
      }
      assert.equal(request.url, `/mcp/${appId}/call`);
      let body = '';
      for await (const chunk of request) body += chunk;
      calls.push(JSON.parse(body));
      response.end(JSON.stringify({ delivered: true }));
    });
    await new Promise(resolve => backend.listen(0, '127.0.0.1', resolve));
    const transport = new StdioClientTransport({ command: process.execPath, args: [fileURLToPath(new URL('../src/index.js', import.meta.url)), appId], env: { PATH: process.env.PATH, APPLICATION_HOST: `127.0.0.1:${backend.address().port}` }, stderr: 'pipe' });
    const client = new Client({ name: 'product-protocol-test', version: '1.0.0' });
    try {
      await client.connect(transport);
      const listed = await client.listTools();
      assert.equal(listed.tools[0].name, 'send_message');
      assert.deepEqual(listed.tools[0].inputSchema, schema);
      const result = await client.callTool({ name: 'send_message', arguments: { body: 'Hello' } });
      assert.deepEqual(JSON.parse(result.content[0].text), { delivered: true });
      assert.deepEqual(calls, [{ tool: `${appId}.send_message`, args: { body: 'Hello' } }]);
      await assert.rejects(client.callTool({ name: 'privileged_query', arguments: {} }));
      assert.equal(calls.length, 1);
      // The operator terminal can also submit one ordinary product RPC and EOF.
      const terminalReply = await new Promise((resolve, reject) => {
        const child = spawn(process.execPath, [fileURLToPath(new URL('../src/index.js', import.meta.url)), appId], {
          env: { PATH: process.env.PATH, APPLICATION_HOST: `127.0.0.1:${backend.address().port}` },
        });
        let output = '';
        let errors = '';
        child.stdout.on('data', chunk => { output += chunk; });
        child.stderr.on('data', chunk => { errors += chunk; });
        child.on('error', reject);
        child.on('close', code => code === 0 ? resolve(output) : reject(new Error(errors)));
        child.stdin.end(JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'send_message', arguments: { body: 'Terminal' } } }) + '\n');
      });
      const envelope = JSON.parse(terminalReply);
      assert.equal(envelope.id, 1);
      assert.deepEqual(JSON.parse(envelope.result.content[0].text), { delivered: true });
      assert.deepEqual(calls[1], { tool: `${appId}.send_message`, args: { body: 'Terminal' } });
    } finally {
      await client.close();
      await new Promise(resolve => backend.close(resolve));
    }
  });
}
