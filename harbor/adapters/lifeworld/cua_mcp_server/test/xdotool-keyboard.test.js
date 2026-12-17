import assert from "node:assert/strict";
import test from "node:test";

import { XdotoolKeyboard } from "../src/xdotool-keyboard.js";

function recordingClient(runResult = { return_code: 0, stdout: "", stderr: "" }) {
  const calls = [];
  return {
    calls,
    async sendCommand(command, params) {
      calls.push([command, params]);
      if (command !== "run_command" && runResult.return_code !== 0) {
        throw new Error(runResult.stderr);
      }
      return command === "run_command" ? runResult : { success: true };
    },
  };
}

test("keeps date and numeric controls on the actual keyboard path", async () => {
  for (const text of ["2026", "1234567890", "2026-09-21"]) {
    const client = recordingClient();
    const keyboard = new XdotoolKeyboard(client);

    await keyboard.type(text);

    assert.equal(client.calls.length, 1);
    assert.deepEqual(client.calls[0], ["type_text", { text }]);
  }
});

test("keeps text literal instead of interpreting shell metacharacters or options", async () => {
  const client = recordingClient();
  const keyboard = new XdotoolKeyboard(client);
  await keyboard.type("--help 'quoted' $(exit 42) `exit 43`");
  assert.deepEqual(client.calls[0], ["type_text", { text: "--help 'quoted' $(exit 42) `exit 43`" }]);
});

test("uses ordinary clipboard input for Unicode, multiline and long prose", async () => {
  for (const text of ["康佑-CUA-é-🙂", "first\nsecond", "a".repeat(15000)]) {
    const client = recordingClient();
    await new XdotoolKeyboard(client).type(text);
    assert.deepEqual(client.calls, [["paste_text", { text }]]);
  }
});

test("maps desktop key aliases to xdotool symbols", async () => {
  const client = recordingClient();
  const keyboard = new XdotoolKeyboard(client);

  await keyboard.press(["cmd", "page_down"]);
  await keyboard.keyDown(["shift"]);
  await keyboard.keyUp(["shift"]);

  assert.deepEqual(client.calls[0], ["press_keys", { keys: ["Super_L", "Next"] }]);
  assert.deepEqual(client.calls[1], ["key_down", { keys: ["shift"] }]);
  assert.deepEqual(client.calls[2], ["key_up", { keys: ["shift"] }]);
});

test("propagates xdotool command failures", async () => {
  const client = recordingClient({
    return_code: 1,
    stdout: "",
    stderr: "cannot open display",
  });
  const keyboard = new XdotoolKeyboard(client);

  await assert.rejects(keyboard.press(["esc"]), /cannot open display/);
});

test("does not silently paste when keyboard input fails", async () => {
  const client = recordingClient({ return_code: 1, stderr: "cannot open display" });
  await assert.rejects(new XdotoolKeyboard(client).type("2026"), /cannot open display/);
  assert.equal(client.calls.length, 1);
});
