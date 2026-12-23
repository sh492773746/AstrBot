import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const code = readFileSync(new URL("../../scripts/wsl_join_test_room.js", import.meta.url), "utf8");

async function run({ grant, state, refuse, interrupt, busy, unknown } = {}) {
  let now = 100000;
  const calls = [];
  const success = (name, data = null) => {
    calls.push(name);
    if (name === unknown) throw Error("sensitive SDK response");
    return { code: name === refuse ? 403 : 0, data };
  };
  const room = {
    roomUuid: "current-call", isCloudRecording: false,
    localMember: {
      uuid: "rtc-account", role: { name: "participant" }, isVideoOn: false,
      isAudioOn: false, isSharingSystemAudio: false, isInRtcChannel: false,
    },
    remoteMembers: [{ uuid: "host", isInRtcChannel: true }],
    addRoomListener(listener) { this.listener = listener; },
    rtcController: {
      getScreenSharingUserUuid: () => busy ? "host" : "",
      joinRtcChannel() {
        room.localMember.isInRtcChannel = true;
        return success("rtc");
      },
      startScreenShare() {
        room.localMember.isSharingScreen = true;
        if (interrupt) room.listener.onRoomEnded();
        return success("share");
      },
      stopScreenShare: () => success("stop"),
      leaveRtcChannel: () => success("leaveRtc"),
    },
    leaveRoom: () => success("leaveRoom"),
    ...state,
  };
  class Kit {
    sdkVersions = { roomKitVersion: "1.31.5" };
    initialize() { return success("init"); }
    authService = { login: () => success("login"), logout: () => success("logout") };
    roomService = {
      joinRoom: () => success("room", room),
      createRoom: () => success("unexpectedCreate"),
    };
    release() { return success("release"); }
  }
  const launch = vm.runInNewContext(code, {
    Neroom: Kit,
    Date: { now: () => now },
    setTimeout(fn, ms) {
      if (ms === 250) { now += ms; fn(); }
    },
    clearTimeout() {},
  });
  const report = await launch({
    account: "43506527", group: "1459282", roomUuid: "current-call",
    userUuid: "rtc-account", role: "participant", canShare: true,
    issuedAtMs: now, expiresAtMs: now + 60000, appKey: "test", roomToken: "confidential",
    ...grant,
  });
  assert.doesNotMatch(JSON.stringify(report), /confidential|sensitive/);
  assert.equal(calls.includes("unexpectedCreate"), false);
  return { calls, report };
}

test("reject stale authorization, group numbers and non-test scopes before login", async () => {
  for (const grant of [
    { roomUuid: "1459282" }, { roomUuid: "64031167010" }, { account: "other" },
    { group: "another" }, { expiresAtMs: 1 }, { roomToken: "" }, { canShare: false },
    { expiresAtMs: 400001 }, { issuedAtMs: 100001 },
  ]) {
    assert.deepEqual((await run({ grant })).calls, []);
  }
});

test("existing live room only, no displacement of another presenter", async () => {
  for (const options of [
    { busy: true }, { state: { roomUuid: "other" } }, { state: { remoteMembers: [] } },
    { state: { isCloudRecording: true } }, { state: { localMember: { uuid: "other" } } },
  ]) {
    const { calls, report } = await run(options);
    assert.equal(report.status, "room_not_eligible");
    assert.deepEqual(calls, ["init", "login", "room", "leaveRoom", "logout", "release"]);
  }
});

test("share acceptance is not receiver verification; cleanup follows interrupted calls too", async () => {
  for (const interrupt of [true, false]) {
    const { calls, report } = await run({ interrupt });
    assert.equal(report.status, interrupt ? "share_interrupted" : "share_accepted");
    assert.equal(report.verifiedByReceiver, false);
    assert.deepEqual(calls, ["init", "login", "room", "rtc", "share", "stop", "leaveRtc",
      "leaveRoom", "logout", "release"]);
  }
});

test("no retries for rejected or unknown operations and no skipped cleanup", async () => {
  for (const phase of ["login", "room", "rtc", "share"]) {
    for (const key of ["refuse", "unknown"]) {
      const { calls, report } = await run({ [key]: phase });
      assert.equal(calls.filter(action => action === phase).length, 1);
      assert.match(report.status, key === "refuse" ? /_rejected$/ : /_unknown$/);
      assert.equal(report.clean, key !== "unknown");
      assert.equal(calls.at(-1), "release");
    }
  }
  const { calls, report } = await run({ refuse: "stop" });
  assert.equal(report.clean, false);
  assert.deepEqual(calls.slice(-4), ["leaveRtc", "leaveRoom", "logout", "release"]);
});
