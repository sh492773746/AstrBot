import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../../scripts/wsl_test_host.js", import.meta.url), "utf8");

async function boot({ rejectPublish = false, rate = 4 } = {}) {
  const fills = [];
  const published = [];
  let cleared = false;
  let track;
  const context = {
    scale: (...args) => fills.push(["scale", ...args]),
    beginPath() {}, arc() {}, fill() {},
    fillRect: (...args) => fills.push(["rect", ...args]),
    fillText: (...args) => fills.push(["text", ...args]),
    set fillStyle(value) { fills.push(["color", value]); },
    set textAlign(value) { fills.push(["align", value]); },
    set font(value) { fills.push(["font", value]); },
  };
  const client = {
    state: "CONNECTED",
    getConnectionState() { return this.state; },
    getChannelInfo() { return { channelName: "1517858", uid: 42 }; },
    on() {},
    async join(args) { return args.channelName === "1517858"; },
    async publish(stream, type) {
      published.push([stream, type]);
      if (rejectPublish) throw new Error("publish receipt unknown");
    },
    async unpublish(stream, type) { published.push(["unpublish", stream, type]); },
    async leave() { this.state = "DISCONNECTED"; },
    async destroy() {},
  };
  const stream = {
    async init() {},
    hasScreen: () => true,
    hasAudio: () => false,
    hasAudioSlave: () => false,
    hasVideo: () => false,
    getVideoTrack: kind => kind === "screen" ? track : undefined,
    destroy() {},
  };
  const NERTC = {
    VERSION: "5.8.35",
    checkSystemRequirements: () => true,
    Logger: { NONE: 0, setLogLevel() {} },
    createClient: () => client,
    createStream: options => {
      track = options.screenVideoSource;
      assert.equal(options.audio, false);
      assert.equal(options.video, false);
      assert.equal(options.screenAudio, false);
      return stream;
    },
  };
  const browser = vm.createContext({
    isSecureContext: true,
    location: { origin: "https://wsl-test.invalid" },
    NERTC,
    document: { createElement: () => ({ width: 0, height: 0, getContext: () => context,
      captureStream: actualRate => {
        assert.equal(actualRate, rate);
        return { getVideoTracks: () => [{
          readyState: "live", stop() { this.readyState = "ended"; },
        }] };
      },
    }) },
    Intl,
    Date,
    Math,
    setInterval: () => 99,
    clearInterval: id => { cleared = id === 99; },
    console,
  });
  const install = vm.runInContext(source, browser);
  assert.equal(await install("1517858"), true);
  const host = browser.hostCall;
  assert.equal(await host.join({
    channel: "1517858", uid: 42, token: "test-only", appKey: "test-app",
  }), true);
  return { host, fills, published, wasCleared: () => cleared };
}

test("the selectable call screen is a moving server-rendered canvas and never a local display capture", async () => {
  const { host, fills, published } = await boot();
  assert.equal(await host.share({ mode: "countdown", until: Date.now() + 60_000 }), true);
  assert(fills.some(item => item[0] === "text" && item[1] === "通话剩余时间"));
  assert(published.every(([, kind]) => kind === "screen"));
  assert.equal((await host.state()).sharing, true);
  assert.equal(published.length, 1);
  await host.leave();
  assert.equal(published.at(-1)[0], "unpublish");
  assert.doesNotMatch(source, /getDisplayMedia|navigator\.mediaDevices/);
});

test("lightweight shared page scales down and stops its two fps timer on leave", async () => {
  const { host, fills, wasCleared } = await boot({ rate: 2 });
  assert.equal(await host.share({ mode: "webpage", duration: 60, until: Date.now() + 60_000 }), true);
  assert.deepEqual(fills[0], ["scale", 0.75, 0.75]);
  assert(fills.some(item => item[0] === "text" && item[1] === "通话进行中"));
  await host.leave();
  assert.equal(wasCleared(), true);
});

test("invalid display modes cannot create or publish a screen", async () => {
  const { host, published } = await boot();
  await assert.rejects(host.share({ mode: "desktop", until: Date.now() + 1000 }));
  assert.deepEqual(published, []);
  await host.leave();
});

test("a publish with an unknown receipt is still explicitly unpublished on cleanup", async () => {
  const { host, published } = await boot({ rejectPublish: true });
  await assert.rejects(host.share({ mode: "clock", until: Date.now() + 60_000 }));
  await host.leave();
  assert.equal(published.filter(([kind]) => kind === "unpublish").length, 1);
});
