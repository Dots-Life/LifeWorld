import { spawn } from "node:child_process";

export const VIEWPORT_WIDTH = 1280;
export const VIEWPORT_HEIGHT = 720;

const MAX_IMAGE_BYTES = 32 * 1024 * 1024;

function clamp(value, minimum, maximum) {
  return Math.min(maximum, Math.max(minimum, value));
}

function resizePng(base64, width, height) {
  return new Promise((resolve, reject) => {
    const child = spawn(
      "/usr/bin/convert",
      // Strip timestamps so identical pixels remain identical observations.
      ["png:-", "-resize", `${width}x${height}!`, "-strip", "png:-"],
      { stdio: ["pipe", "pipe", "pipe"] }
    );
    const output = [];
    const errors = [];
    let outputBytes = 0;

    child.stdout.on("data", (chunk) => {
      outputBytes += chunk.length;
      if (outputBytes > MAX_IMAGE_BYTES) {
        child.kill();
        reject(new Error("resized screenshot exceeds safety limit"));
        return;
      }
      output.push(chunk);
    });
    child.stderr.on("data", (chunk) => errors.push(chunk));
    child.on("error", reject);
    child.on("close", (code) => {
      if (code !== 0) {
        reject(
          new Error(
            `ImageMagick screenshot resize failed (${code}): ${Buffer.concat(errors).toString().trim()}`
          )
        );
        return;
      }
      resolve(Buffer.concat(output).toString("base64"));
    });
    child.stdin.end(Buffer.from(base64, "base64"));
  });
}

export class ScreenshotViewport {
  constructor(
    client,
    {
      width = VIEWPORT_WIDTH,
      height = VIEWPORT_HEIGHT,
      resize = resizePng,
    } = {}
  ) {
    this.client = client;
    this.width = width;
    this.height = height;
    this.resize = resize;
    this._screenSize = null;
  }

  async getScreenSize() {
    if (!this._screenSize) {
      const size = await this.client.getScreenSize();
      if (!Number.isInteger(size.width) || !Number.isInteger(size.height)) {
        throw new Error(`invalid CUA screen size: ${JSON.stringify(size)}`);
      }
      if (size.width <= 1 || size.height <= 1) {
        throw new Error(`invalid CUA screen size: ${size.width}x${size.height}`);
      }
      this._screenSize = size;
    }
    return this._screenSize;
  }

  async getSize() {
    await this.getScreenSize();
    return { width: this.width, height: this.height };
  }

  async toScreen(coordinate) {
    const size = await this.getScreenSize();
    const viewportX = clamp(Math.round(coordinate[0]), 0, this.width - 1);
    const viewportY = clamp(Math.round(coordinate[1]), 0, this.height - 1);
    return {
      x: Math.round((viewportX * (size.width - 1)) / (this.width - 1)),
      y: Math.round((viewportY * (size.height - 1)) / (this.height - 1)),
    };
  }

  async toViewport(absX, absY) {
    const size = await this.getScreenSize();
    return [
      clamp(
        Math.round((absX * (this.width - 1)) / (size.width - 1)),
        0,
        this.width - 1
      ),
      clamp(
        Math.round((absY * (this.height - 1)) / (size.height - 1)),
        0,
        this.height - 1
      ),
    ];
  }

  async screenshot() {
    const started = performance.now();
    const screenSize = await this.getScreenSize();
    const captureStarted = performance.now();
    const shot = await this.client.screenshot();
    const captureMs = performance.now() - captureStarted;
    const resizeStarted = performance.now();
    const resized = screenSize.width !== this.width || screenSize.height !== this.height;
    const base64 = resized
      ? await this.resize(shot.base64, this.width, this.height)
      : shot.base64;
    this.lastTiming = {
      captureMs,
      resizeMs: performance.now() - resizeStarted,
      totalMs: performance.now() - started,
      resized,
      sourceWidth: screenSize.width,
      sourceHeight: screenSize.height,
    };
    return {
      ...shot,
      base64,
      width: this.width,
      height: this.height,
    };
  }
}
