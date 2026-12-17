#!/usr/bin/env node
/** Desktop screenshots, keyboard and pointer controls over MCP stdio. */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";
import { CuaClient, safeDesktopErrorText } from "./cua-client.js";
import { ScreenshotViewport } from "./screenshot-viewport.js";
import { XdotoolKeyboard } from "./xdotool-keyboard.js";

// Key normalization — maps LLM-style key names to CUA server pynput names.
// CUA server's Windows handler has its own _key_from_string with .lower(),
// but Linux handler uses raw getattr(Key, key) which requires exact pynput
// attribute names. Normalize here so all backends work uniformly.
const KEY_MAP = {
  // Arrow keys (browser-style → pynput)
  ARROWUP: "up",
  ARROWDOWN: "down",
  ARROWLEFT: "left",
  ARROWRIGHT: "right",
  ArrowUp: "up",
  ArrowDown: "down",
  ArrowLeft: "left",
  ArrowRight: "right",
  // Modifier aliases → pynput attribute names
  control: "ctrl",
  Control: "ctrl",
  CONTROL: "ctrl",
  Ctrl: "ctrl",
  CTRL: "ctrl",
  Shift: "shift",
  SHIFT: "shift",
  Alt: "alt",
  ALT: "alt",
  option: "alt",
  Option: "alt",
  meta: "cmd",
  Meta: "cmd",
  command: "cmd",
  Command: "cmd",
  win: "cmd",
  Win: "cmd",
  super: "cmd",
  Super: "cmd",
  // Common key aliases
  Enter: "enter",
  ENTER: "enter",
  Return: "enter",
  return: "enter",
  Escape: "esc",
  escape: "esc",
  ESC: "esc",
  Space: "space",
  SPACE: "space",
  Tab: "tab",
  TAB: "tab",
  Backspace: "backspace",
  BACKSPACE: "backspace",
  Delete: "delete",
  DELETE: "delete",
  Home: "home",
  End: "end",
  PageUp: "page_up",
  pageup: "page_up",
  PageDown: "page_down",
  pagedown: "page_down",
  CapsLock: "caps_lock",
  capslock: "caps_lock",
  Insert: "insert",
  PrintScreen: "print_screen",
};

function normalizeKey(key) {
  return KEY_MAP[key] ?? key.toLowerCase();
}

const rawScreenshotDelayMs = process.env.DESKTOP_SCREENSHOT_DELAY_MS || "200";
const SCREENSHOT_DELAY_MS = Number(rawScreenshotDelayMs);
const KEY_SCREENSHOT = process.env.DESKTOP_KEY_SCREENSHOT || "0";
if (!["0", "1"].includes(KEY_SCREENSHOT)) {
  throw new Error("DESKTOP_KEY_SCREENSHOT must be 0 or 1");
}
if (!Number.isFinite(SCREENSHOT_DELAY_MS) || SCREENSHOT_DELAY_MS < 0 || SCREENSHOT_DELAY_MS > 30000) {
  throw new Error(
    "DESKTOP_SCREENSHOT_DELAY_MS must be a number from 0 through 30000"
  );
}

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

const client = new CuaClient();
const viewport = new ScreenshotViewport(client);
const keyboard = new XdotoolKeyboard(client);

const TOOL_NAMES = [
  "key", "key_down", "key_up", "type", "hold_key",
  "mouse_move", "click", "drag", "mouse_down", "mouse_up", "scroll",
  "screenshot", "cursor_position", "get_screen_size",
];

if (process.argv.includes("--list-tools")) {
  console.log(JSON.stringify(TOOL_NAMES));
  process.exit(0);
}

// ------------------------------------------------------------------
// Coordinate conversion: screenshot pixels ↔ display pixels
// ------------------------------------------------------------------

async function toScreen(coordinate) {
  return viewport.toScreen(coordinate);
}

async function toViewport(absX, absY) {
  return viewport.toViewport(absX, absY);
}

// ------------------------------------------------------------------
// Helpers
// ------------------------------------------------------------------

function textOnly(label) {
  return { content: [{ type: "text", text: label }] };
}

// ------------------------------------------------------------------
// MCP Server
// ------------------------------------------------------------------
const server = new McpServer({
  name: "cua-desktop",
  version: "0.8.0",
});

// Apply the same ownership rule to both MCP registration APIs.
function registerDesktopTool(method, args) {
  const execute = args.pop();
  args.push(async (...callArgs) => {
    const context = callArgs.at(-1);
    const cancelled = () => client.abort(new Error("Desktop request was cancelled"));
    if (context.signal.aborted) throw new Error("Desktop request was cancelled");
    context.signal.addEventListener("abort", cancelled, { once: true });
    try {
      if (client.failure || client.closed) throw client.failure || new Error("Desktop client is closed");
      return await execute(...callArgs);
    }
    catch (error) {
      if (!error.desktopFailure) {
        return { isError: true, content: [{ type: "text", text: safeDesktopErrorText(error) }] };
      }
      return {
        isError: true,
        content: [
          { type: "text", text: safeDesktopErrorText(error) },
          { type: "text", text: JSON.stringify({ desktop_failure: error.desktopFailure }) },
        ],
        structuredContent: { desktop_failure: error.desktopFailure },
      };
    }
    finally { context.signal.removeEventListener("abort", cancelled); }
  });
  return server[method](...args);
}
const desktopTool = (...args) => registerDesktopTool("tool", args);
const structuredDesktopTool = (...args) => registerDesktopTool("registerTool", args);

// Zod schema for a pixel coordinate in the most recent screenshot.
const zCoordinate = z.array(z.number().nonnegative()).length(2).describe(
  "(x, y) pixel coordinates in the latest screenshot."
);

// ================================================================
// Keyboard Actions
// ================================================================

desktopTool(
  "key",
  "On a desktop, press and release keys. For hotkeys pass multiple keys (e.g. [\"ctrl\", \"c\"]). Valid key names: ctrl, shift, alt, cmd/meta, enter, esc, tab, space, backspace, delete, up, down, left, right, home, end, page_up, page_down, f1-f12, or any single character.",
  {
    keys: z.array(z.string()).min(1).describe("Non-empty list of keys to press. Use lowercase names: ctrl, shift, alt, enter, tab, etc."),
  },
  async ({ keys }) => {
    const normalized = keys.map(normalizeKey);
    await keyboard.press(normalized);
    const result = textOnly(`Pressed: ${normalized.join("+")}`);
    if (KEY_SCREENSHOT === "1") {
      result.content.push(...(await captureScreenshot()).content);
    }
    return result;
  }
);

desktopTool(
  "key_down",
  "On a desktop, press keys down without releasing them. Use with key_up to hold modifiers. Valid key names: ctrl, shift, alt, cmd/meta, enter, esc, tab, space, backspace, delete, up, down, left, right, home, end, page_up, page_down, f1-f12, or any single character.",
  {
    keys: z.array(z.string()).min(1).describe("Non-empty list of keys to press down. Use lowercase names: ctrl, shift, alt, etc."),
  },
  async ({ keys }) => {
    const normalized = keys.map(normalizeKey);
    await keyboard.keyDown(normalized);
    return textOnly(`Key down: ${normalized.join("+")}`);
  }
);

desktopTool(
  "key_up",
  "On a desktop, release keys that were previously pressed down with key_down. Valid key names: ctrl, shift, alt, cmd/meta, enter, esc, tab, space, backspace, delete, up, down, left, right, home, end, page_up, page_down, f1-f12, or any single character.",
  {
    keys: z.array(z.string()).min(1).describe("Non-empty list of keys to release. Use lowercase names: ctrl, shift, alt, etc."),
  },
  async ({ keys }) => {
    const normalized = keys.map(normalizeKey);
    await keyboard.keyUp(normalized);
    return textOnly(`Key up: ${normalized.join("+")}`);
  }
);

desktopTool(
  "type",
  "On a desktop, type text content into the currently focused input field.",
  {
    text: z.string().describe("The text content to type."),
  },
  async ({ text }) => {
    await keyboard.type(text);
    const preview = text.length > 50 ? text.slice(0, 50) + "..." : text;
    return textOnly(`Typed: "${preview}"`);
  }
);

desktopTool(
  "hold_key",
  "On a desktop, hold keys down for a specified duration then release. Valid key names: ctrl, shift, alt, cmd/meta, enter, esc, tab, space, backspace, delete, up, down, left, right, home, end, page_up, page_down, f1-f12, or any single character.",
  {
    keys: z.array(z.string()).min(1).describe("Non-empty list of keys to hold down. Use lowercase names: ctrl, shift, alt, etc."),
    duration: z.number().positive().max(10).describe("Duration in seconds, up to 10."),
  },
  async ({ keys, duration }) => {
    const normalized = keys.map(normalizeKey);
    await keyboard.keyDown(normalized);
    await new Promise((resolve) => setTimeout(resolve, duration * 1000));
    await keyboard.keyUp([...normalized].reverse());
    return textOnly(`Held ${normalized.join("+")} for ${duration}s`);
  }
);

// ================================================================
// Mouse Actions
// ================================================================

desktopTool(
  "mouse_move",
  "On a desktop, move the mouse cursor to specified coordinates.",
  {
    coordinate: zCoordinate,
  },
  async ({ coordinate }) => {
    const { x, y } = await toScreen(coordinate);
    await client.sendCommand("move_cursor", { x, y });
    return textOnly(`Moved cursor to [${coordinate[0]}, ${coordinate[1]}]`);
  }
);

desktopTool(
  "click",
  "On a desktop, perform mouse click at specified coordinates.",
  {
    coordinate: zCoordinate.optional().describe("(x, y) pixel coordinates in the latest screenshot."),
    button: z.enum(["left", "right", "middle"]).default("left").describe("Mouse button to click."),
    clicks: z.union([z.literal(1), z.literal(2), z.literal(3)]).default(1).describe(
      "Number of clicks: 1=single, 2=double, 3=triple."
    ),
  },
  async ({ coordinate, button, clicks }) => {
    const btn = button;
    const n = clicks;
    let abs = null;
    if (coordinate) {
      abs = await toScreen(coordinate);
    }

    if (n === 2 && btn === "left") {
      await client.sendCommand("double_click", abs ? { x: abs.x, y: abs.y } : {});
    } else if (btn === "middle") {
      if (abs) await client.sendCommand("move_cursor", { x: abs.x, y: abs.y });
      for (let i = 0; i < n; i++) {
        await client.sendCommand("mouse_down", { button: "middle" });
        await client.sendCommand("mouse_up", { button: "middle" });
      }
    } else {
      const cmd = btn === "right" ? "right_click" : "left_click";
      const params = abs ? { x: abs.x, y: abs.y } : {};
      for (let i = 0; i < n; i++) {
        await client.sendCommand(cmd, params);
      }
    }

    const coordLabel = coordinate ? ` at [${coordinate[0]}, ${coordinate[1]}]` : "";
    return textOnly(`Clicked (${btn}, ${n}x)${coordLabel}`);
  }
);

desktopTool(
  "drag",
  "On a desktop, drag the mouse from start to end coordinates. Uses mouse_down + move_cursor + mouse_up for reliable cross-platform dragging.",
  {
    coordinate: zCoordinate.describe("Ending (x, y) pixel coordinates in the latest screenshot."),
    start_coordinate: z.array(z.number()).length(2).optional().describe(
      "Starting (x, y) pixel coordinates in the latest screenshot."
    ),
    button: z.enum(["left", "right", "middle"]).default("left").describe(
      "Mouse button to hold while dragging."
    ),
  },
  async ({ coordinate, start_coordinate, button }) => {
    const start = start_coordinate
      ? await toScreen(start_coordinate)
      : null;
    const end = await toScreen(coordinate);
    if (start) {
      await client.sendCommand("mouse_down", { x: start.x, y: start.y, button });
    } else {
      await client.sendCommand("mouse_down", { button });
    }
    await client.sendCommand("move_cursor", { x: end.x, y: end.y });
    await client.sendCommand("mouse_up", { x: end.x, y: end.y, button });
    const startLabel = start_coordinate
      ? `[${start_coordinate[0]}, ${start_coordinate[1]}]`
      : "current";
    return textOnly(
      `Dragged (${button}) from ${startLabel} to [${coordinate[0]}, ${coordinate[1]}]`
    );
  }
);

desktopTool(
  "mouse_down",
  "On a desktop, press the mouse button without releasing.",
  {
    button: z.enum(["left", "right", "middle"]).default("left").describe("Mouse button to press."),
  },
  async ({ button }) => {
    await client.sendCommand("mouse_down", { button });
    return textOnly(`Mouse down: ${button}`);
  }
);

desktopTool(
  "mouse_up",
  "On a desktop, release the mouse button.",
  {
    button: z.enum(["left", "right", "middle"]).default("left").describe("Mouse button to release."),
  },
  async ({ button }) => {
    await client.sendCommand("mouse_up", { button });
    return textOnly(`Mouse up: ${button}`);
  }
);

desktopTool(
  "scroll",
  "On a desktop, scroll in a specified direction by a specified amount.",
  {
    direction: z.enum(["up", "down", "left", "right"]).describe("The direction to scroll."),
    amount: z.number().describe("Number of scroll units."),
    coordinate: zCoordinate.optional().describe(
      "(x, y) coordinates. If provided, cursor moves here before scrolling."
    ),
  },
  async ({ direction, amount, coordinate }) => {
    if (coordinate) {
      const { x, y } = await toScreen(coordinate);
      await client.sendCommand("move_cursor", { x, y });
    }
    await client.sendCommand("scroll_direction", { direction, clicks: amount });
    const pos = coordinate ? ` at [${coordinate[0]}, ${coordinate[1]}]` : "";
    return textOnly(`Scrolled ${direction} ${amount}${pos}`);
  }
);

// ================================================================
// Utility Actions
// ================================================================

async function captureScreenshot() {
    const started = performance.now();
    const remaining = SCREENSHOT_DELAY_MS - (performance.now() - client.lastInputAt);
    if (remaining > 0) await delay(remaining);
    const delayedAt = performance.now();
    const { base64, mimeType, width, height } = await viewport.screenshot();
    const timing = viewport.lastTiming || {};
    console.error(JSON.stringify({
      event: "desktop_screenshot_latency",
      delay_ms: delayedAt - started,
      capture_ms: timing.captureMs ?? null,
      resize_ms: timing.resizeMs ?? null,
      resized: timing.resized ?? null,
      total_ms: performance.now() - started,
    }));
    return {
      content: [
        { type: "text", text: `Screenshot captured at ${width}x${height}` },
        { type: "image", data: base64, mimeType },
      ],
    };
}

desktopTool(
  "screenshot",
  "Capture and return the current desktop screen. Recent keyboard or mouse input is given a short rendering interval. If an application is still loading, the screenshot shows its actual current state.",
  {},
  captureScreenshot
);

desktopTool(
  "cursor_position",
  "On a desktop, get the current cursor position.",
  {},
  async () => {
    const result = await client.sendCommand("get_cursor_position");
    const pos = result.position;
    const norm = await toViewport(pos.x, pos.y);
    return textOnly(`Cursor at [${norm[0]}, ${norm[1]}]`);
  }
);

structuredDesktopTool(
  "get_screen_size",
  {
    description:
      "On a desktop, get the screenshot dimensions in pixels. Use these same " +
      "pixel coordinates with mouse tools.",
    inputSchema: {},
    outputSchema: { width: z.number().int(), height: z.number().int() },
  },
  async () => {
    const size = await viewport.getSize();
    return {
      content: [{ type: "text", text: `Screen size: ${size.width}x${size.height}` }],
      structuredContent: { width: size.width, height: size.height },
    };
  }
);

// ------------------------------------------------------------------
// Start stdio transport
// ------------------------------------------------------------------
const transport = new StdioServerTransport();
await server.connect(transport);

const previousClose = transport.onclose;
transport.onclose = () => { client.close(); previousClose?.(); };

// The SDK transport does not close itself when its input reaches EOF.
// Release the persistent desktop process so Node can finish naturally.
process.stdin.once("end", () => client.close());
