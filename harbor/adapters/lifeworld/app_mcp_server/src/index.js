#!/usr/bin/env node
/** Application tools over stdio, using the installed product hostname. */

import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { CallToolRequestSchema, ListToolsRequestSchema } from "@modelcontextprotocol/sdk/types.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";

const REQUEST_TIMEOUT_MS = Number(
  process.env.APPLICATION_TIMEOUT_MS || "60000",
);

function usage(message) {
  process.stderr.write(`${message}\n`);
  process.stderr.write("usage: index.js <app_id> [--list-tools]\n");
  process.exit(64);
}

const argv = process.argv.slice(2);
const listOnly = argv.includes("--list-tools");
const positional = argv.filter((item) => item !== "--list-tools");
if (positional.length !== 1) {
  usage("exactly one application id is required");
}
const appId = positional[0];
if (!/^[a-z][a-z0-9_-]*$/.test(appId)) {
  usage(`invalid application id: ${appId}`);
}
const appHost = (process.env.APPLICATION_HOST || "").trim();
if (!appHost) {
  usage("APPLICATION_HOST is required");
}

const base = `http://${appHost}/mcp/${appId}`;

async function request(path, body) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  try {
    const response = await fetch(base + path, {
      method: body === undefined ? "GET" : "POST",
      headers:
        body === undefined ? {} : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
    });
    const text = await response.text();
    let parsed;
    try {
      parsed = text ? JSON.parse(text) : {};
    } catch {
      // A non-JSON body means the application answered with something this
      // bridge does not understand. Surfacing the status is more useful to a
      // caller than a parse error about bytes it never sees.
      throw new Error(`application returned a non-JSON ${response.status} reply`);
    }
    if (!response.ok) {
      const detail = parsed.error || `HTTP ${response.status}`;
      throw new Error(String(detail));
    }
    return parsed;
  } finally {
    clearTimeout(timer);
  }
}

const catalog = await request("/tools");
const tools = Array.isArray(catalog.tools) ? catalog.tools : [];
if (tools.length === 0) {
  // An application with no operations cannot be operated, so starting a server
  // for it would advertise a product that does nothing.
  process.stderr.write(`application ${appId} exposes no product tools\n`);
  process.exit(69);
}

// Tool names arrive fully qualified ("food.place_order"). The agent sees one
// application per server, so the qualifier is redundant noise in that context --
// but the application still expects it on the wire.
const localName = (qualified) => qualified.slice(appId.length + 1);

if (listOnly) {
  console.log(JSON.stringify(tools.map((tool) => localName(tool.name))));
  process.exit(0);
}

const server = new Server(
  { name: appHost, version: "1.0.0" },
  { capabilities: { tools: {} } },
);
const declared = new Map(tools.map((tool) => [localName(tool.name), tool]));

server.setRequestHandler(ListToolsRequestSchema, async () => ({
  tools: tools.map((tool) => ({
    name: localName(tool.name),
    description: tool.description || localName(tool.name),
    inputSchema: tool.input_schema,
  })),
}));

server.setRequestHandler(CallToolRequestSchema, async ({ params }) => {
  const tool = declared.get(params.name);
  if (!tool) throw new Error(`unknown application tool: ${params.name}`);
  const result = await request("/call", {
    tool: tool.name,
    args: params.arguments || {},
  });
  return { content: [{ type: "text", text: JSON.stringify(result, null, 2) }] };
});

await server.connect(new StdioServerTransport());
