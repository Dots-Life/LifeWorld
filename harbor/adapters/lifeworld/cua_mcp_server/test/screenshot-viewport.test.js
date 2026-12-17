import assert from "node:assert/strict";
import test from "node:test";

import { ScreenshotViewport } from "../src/screenshot-viewport.js";

function clientFor(width, height, imageBase64 = "raw-image") {
  return {
    async getScreenSize() {
      return { width, height };
    },
    async screenshot() {
      return { base64: imageBase64, mimeType: "image/png" };
    },
  };
}

test("maps fixed viewport pixels to physical display pixels", async () => {
  const viewport = new ScreenshotViewport(clientFor(1920, 1080));

  assert.deepEqual(await viewport.getSize(), { width: 1280, height: 720 });
  assert.deepEqual(await viewport.toScreen([0, 0]), { x: 0, y: 0 });
  assert.deepEqual(await viewport.toScreen([1279, 719]), {
    x: 1919,
    y: 1079,
  });
  assert.deepEqual(await viewport.toViewport(1919, 1079), [1279, 719]);
});

test("clamps edge coordinates to visible viewport pixels", async () => {
  const viewport = new ScreenshotViewport(clientFor(1920, 1080));

  assert.deepEqual(await viewport.toScreen([1280, 720]), {
    x: 1919,
    y: 1079,
  });
});

test("rejects an invalid physical display size", async () => {
  const viewport = new ScreenshotViewport(clientFor(0, 1080));

  await assert.rejects(viewport.getSize(), /invalid CUA screen size/);
});

test("resizes physical screenshots to the fixed model viewport", async () => {
  const resized = [];
  const viewport = new ScreenshotViewport(clientFor(1920, 1080), {
    resize: async (base64, width, height) => {
      resized.push({ base64, width, height });
      return "resized-image";
    },
  });

  assert.deepEqual(await viewport.screenshot(), {
    base64: "resized-image",
    mimeType: "image/png",
    width: 1280,
    height: 720,
  });
  assert.deepEqual(resized, [
    { base64: "raw-image", width: 1280, height: 720 },
  ]);
});

test("returns an already-sized screenshot unchanged", async () => {
  const viewport = new ScreenshotViewport(clientFor(1280, 720), {
    resize: async () => assert.fail("resize should not be called"),
  });

  assert.equal((await viewport.screenshot()).base64, "raw-image");
});

test("identical resized pixels exclude wall-clock metadata", async () => {
  const { execFileSync } = await import("node:child_process");
  const source = execFileSync("/usr/bin/convert", ["-size", "8x8", "xc:blue", "png:-"]).toString("base64");
  const viewport = new ScreenshotViewport(clientFor(8, 8, source), { width: 16, height: 16 });
  const first = await viewport.screenshot();
  await new Promise(resolve => setTimeout(resolve, 1100));
  const second = await viewport.screenshot();
  assert.equal(first.base64, second.base64);
});
