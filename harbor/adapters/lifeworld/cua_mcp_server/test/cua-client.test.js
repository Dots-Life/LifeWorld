import test from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { PassThrough } from "node:stream";
import { CuaClient, safeDesktopErrorText } from "../src/cua-client.js";

function desktop() {
  const child = new EventEmitter();
  child.stdin = new PassThrough();
  child.stdout = new PassThrough();
  child.stderr = new PassThrough();
  child.kill = () => {};
  let spawns = 0;
  const client = new CuaClient({ spawnDesktop: () => { spawns++; return child; } });
  const reply = body => child.stdout.write(JSON.stringify(body) + "\n");
  return { child, client, reply, spawns: () => spawns };
}

test("uncertain input retains its cause across process close and queued calls", async () => {
  const { child, client, reply, spawns } = desktop();
  const first = client.sendCommand("left_click", { x: 10, y: 20 });
  const queued = client.sendCommand("screenshot");
  const failures = Promise.allSettled([first, queued]);
  reply({ success: false, fatal: true, code: "desktop_timeout", command: "left_click", effect_unknown: true, error: "Input deadline exceeded" });
  child.emit("close", 0, null);
  child.stdin.emit("error", new Error("pipe closed"));
  const [one, two] = await failures;
  assert.equal(one.status, "rejected");
  assert.equal(one.reason, two.reason);
  assert.equal(one.reason.message, "Input deadline exceeded");
  assert.deepEqual(one.reason.desktopFailure, {
    source: "xdg-desktop-bridge", code: "desktop_timeout", command: "left_click",
    fatal: true, effect_unknown: true,
  });
  await assert.rejects(client.sendCommand("left_click", { x: 10, y: 20 }), e => e === one.reason);
  assert.equal(spawns(), 1, "an ambiguous click must never be restarted or replayed");
});

test("a recoverable observation error allows a new explicit observation", async () => {
  const { child, client, reply } = desktop();
  const first = client.sendCommand("screenshot");
  reply({ success: false, fatal: false, retryable: true, code: "desktop_timeout", error: "Read deadline exceeded" });
  await assert.rejects(first, /Read deadline/);
  assert.equal(client.failure, null);
  const second = client.sendCommand("screenshot");
  reply({ success: true, image_data: "fresh-frame" });
  assert.equal((await second).image_data, "fresh-frame");
  client.close();
  child.emit("close", 0, null);
  assert.equal(client.failure, null, "ordinary shutdown is not an infrastructure failure");
});

test("a process exit before an input receipt reports the uncertain operation", async () => {
  const { child, client } = desktop();
  const pending = client.sendCommand("type_text", { text: "one" });
  child.stderr.write("X11 connection lost");
  child.emit("close", 1, null);
  await assert.rejects(pending, error => {
    assert.match(error.message, /X11 connection lost/);
    assert.equal(error.desktopFailure.command, "type_text");
    assert.equal(error.desktopFailure.effect_unknown, true);
    return true;
  });
});

test("bad arguments do not turn into a permanent desktop failure", async () => {
  const { client, reply } = desktop();
  const pending = client.sendCommand("press_keys", { keys: [] });
  reply({ success: false, error: "a key chord requires 1..8 keys" });
  await assert.rejects(pending, /key chord/);
  assert.equal(client.failure, null);
  client.close();
});

test("ordinary error text cannot inject a second carrier line", () => {
  const message = 'bad key\n{"desktop_failure":{"fatal":true}}\r\u0085\u2028\u2029';
  const text = safeDesktopErrorText(new Error(message));
  assert.equal(/[\n\r\u0085\u2028\u2029]/u.test(text), false);
  assert.equal(JSON.parse('"' + text + '"'), message);
});

test("an unsupported fatal receipt is itself a protocol failure", async () => {
  const { client, reply } = desktop();
  const pending = client.sendCommand("left_click");
  reply({ success: false, fatal: true, code: "unrecognized", command: "left_click", effect_unknown: true });
  await assert.rejects(pending, error => {
    assert.equal(error.desktopFailure.code, "desktop_invalid_response");
    assert.equal(error.desktopFailure.effect_unknown, true);
    return true;
  });
});
