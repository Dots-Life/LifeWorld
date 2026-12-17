/** Local keyboard, pointer and screenshot client. */

import { spawn } from "node:child_process";

const OBSERVATIONS = new Set(["screenshot", "get_screen_size", "get_cursor_position", "read_bytes"]);

export function safeDesktopErrorText(error) {
  // Keep ordinary errors readable while making user-controlled newlines and
  // Unicode line separators incapable of forging a second MCP content block.
  return JSON.stringify(String(error?.message ?? error)).slice(1, -1)
    .replaceAll("\u0085", "\\u0085").replaceAll("\u2028", "\\u2028").replaceAll("\u2029", "\\u2029");
}

export class DesktopFailure extends Error {
  constructor(message, { code, command, effectUnknown }) {
    super(message);
    this.name = "DesktopFailure";
    this.desktopFailure = {
      source: "xdg-desktop-bridge", code, command,
      fatal: true, effect_unknown: effectUnknown,
    };
  }
}

export class CuaClient {
  constructor({ spawnDesktop = () => spawn(
    "/usr/bin/python3", ["-u", "/usr/local/lib/xdg-desktop-bridge/bridge.py"],
    { stdio: ["pipe", "pipe", "pipe"] },
  ) } = {}) {
    this.spawnDesktop = spawnDesktop;
    this.child = null;
    this.pending = [];
    this.buffer = Buffer.alloc(0);
    this.failure = null;
    this.closed = false;
    this.lastInputAt = 0;
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    this.child?.stdin.end();
  }

  abort(error = new Error("Desktop request was cancelled")) {
    this.failure ??= error;
    this.closed = true;
    for (const item of this.pending.splice(0)) item.reject(this.failure);
    // The Python supervisor joins its owned worker before exit. An ambiguous
    // input must never remain queued after MCP cancellation or be replayed.
    this.child?.kill("SIGTERM");
  }

  async sendCommand(command, params = {}) {
    if (this.failure) throw this.failure;
    if (this.closed) throw new Error("Desktop client is closed");
    if (!this.child) {
      // One ordinary desktop process for the MCP lifetime. Its imports stay
      // warm; each screenshot request still reads the current X11 framebuffer.
      if (!this.child) {
        const child = this.spawnDesktop();
        this.child = child;
        let errors = "";
        const fail = (error) => {
          // A close/error after a fatal JSON reply is a consequence, not a new
          // cause. Preserve that first cause for every queued or later caller.
          const command = this.pending[0]?.command ?? null;
          this.failure ??= error.desktopFailure ? error : new DesktopFailure(error.message, {
            code: "desktop_transport_failed", command,
            effectUnknown: command !== null && !OBSERVATIONS.has(command),
          });
          for (const item of this.pending.splice(0)) item.reject(this.failure);
          child.kill();
        };
        child.stdout.on("data", (data) => {
          this.buffer = Buffer.concat([this.buffer, data]);
          if (this.buffer.length > 24 * 1024 * 1024) {
            fail(new Error("Desktop response exceeds limit"));
            return;
          }
          let end;
          while ((end = this.buffer.indexOf(10)) !== -1) {
            const line = this.buffer.subarray(0, end);
            this.buffer = this.buffer.subarray(end + 1);
            const item = this.pending.shift();
            if (!item) {
              fail(new Error("Unsolicited desktop response"));
              return;
            }
            try {
              const result = JSON.parse(line.toString());
              if (typeof result?.success !== "boolean") throw new Error("Invalid desktop response");
              if (result.fatal === true) {
                if (result.success !== false || !["desktop_timeout", "desktop_worker_failed", "desktop_backend_failed"].includes(result.code)
                    || result.command !== item.command || typeof result.effect_unknown !== "boolean") {
                  throw new Error("Invalid fatal desktop receipt");
                }
                const error = new DesktopFailure(result.error || "Desktop operation failed", {
                  code: result.code,
                  command: result.command,
                  effectUnknown: result.effect_unknown,
                });
                this.failure ??= error;
                item.reject(this.failure);
                for (const queued of this.pending.splice(0)) queued.reject(this.failure);
                this.close();
                return;
              }
              item.resolve(result);
            }
            catch (error) {
              const failure = new DesktopFailure(error.message, {
                code: "desktop_invalid_response", command: item.command,
                effectUnknown: !OBSERVATIONS.has(item.command),
              });
              item.reject(failure); fail(failure);
            }
          }
        });
        child.stderr.on("data", data => {
          errors = (errors + data.toString()).slice(-1000);
          // The supervisor's timeout stack is evidence; do not hide it in a
          // tail buffer which disappears once the fatal JSON cause is retained.
          process.stderr.write(data);
        });
        child.on("error", fail);
        child.stdin.on("error", fail);
        child.on("close", (code, signal) => {
          if (this.closed && this.pending.length === 0) return;
          const command = this.pending[0]?.command ?? null;
          fail(new DesktopFailure(`Desktop process ended (${signal || code}): ${errors}`, {
            code: "desktop_process_ended", command,
            effectUnknown: command !== null && !OBSERVATIONS.has(command),
          }));
        });
      }
    }
    const result = await new Promise((resolve, reject) => {
      this.pending.push({ resolve, reject, command });
      this.child.stdin.write(JSON.stringify({ command, params }) + "\n");
    });
    if (result.success === false) {
      const error = new Error(result.error || "Desktop operation failed");
      if (result.fatal) { this.failure = error; this.close(); }
      throw error;
    }
    if (!OBSERVATIONS.has(command)) {
      this.lastInputAt = performance.now();
    }
    return result;
  }

  /**
   * Take a screenshot and return raw base64 image data.
   * @returns {Promise<{base64: string, mimeType: string}>}
   */
  async screenshot() {
    const result = await this.sendCommand("screenshot");
    const imageData = result.image_data;
    if (!imageData) {
      throw new Error("Screenshot returned no image data");
    }
    return { base64: imageData, mimeType: "image/png" };
  }

  /**
   * Get screen dimensions.
   * @returns {Promise<{width: number, height: number}>}
   */
  async getScreenSize() {
    const result = await this.sendCommand("get_screen_size");
    const size = result.size;
    if (size) return size;
    return { width: result.width, height: result.height };
  }
}
