import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const code = readFileSync(new URL("../../scripts/wsl_join_test_participant.js", import.meta.url), "utf8");
const origin = "https://portal.invalid";
const groupId = "abc00000-0000-4000-8000-000000000001";
const accountId = "abc00000-0000-4000-8000-000000000002";
const opId = "abc00000-0000-4000-8000-000000000003";
const path = `/api/v1/groups/${groupId}/group-call`;
const receipt = "x".repeat(43);
const target = "a".repeat(64);

async function run(options = {}) {
  const calls = [];
  let views = 0, onState, bug;
  const check = fn => {
    try { fn(); } catch (error) { bug = error; throw error; }
  };
  const operation = {
    id:opId, kind:"join_group_call", stage:"admitted", status:"succeeded",
    result_code:"native_group_call_admitted", room_confirmed:true,
    expires_at:new Date(Date.now() + 44000).toISOString(),
    ...options.operation,
  };
  const admission = {
    operation, browser_receipt:receipt,
    media:{app_key:"test", channel:"1459282", uid:53, token:btoa("private"), ...options.media},
    ...options.admission,
  };
  const client = {
    on(name, callback) { if (name === "connection-state-change") onState = callback; },
    async join(request) {
      calls.push("rtc");
      check(() => assert.deepEqual({...request}, {channelName:"1459282", uid:53, token:"private"}));
      if (options.rtcError) throw Error("sensitive");
    },
    getConnectionState:() => options.state ?? "CONNECTED",
    getChannelInfo:() => ({channelName:"1459282", uid:"53", ...options.info}),
    async leave() { calls.push("leave"); if (options.leaveError) throw Error("sensitive"); },
    async destroy() { calls.push("destroy"); },
  };
  const data = (url, request) => {
    const body = request.body && JSON.parse(request.body);
    check(() => {
      assert.equal(request.credentials, "same-origin");
      assert.equal(request.redirect, "error");
      assert.equal(request.cache, "no-store");
      assert.equal(request.headers["X-Workspace"], "wsl");
      if (body) assert.equal(request.headers["X-CSRF-Token"], "test-csrf");
    });
    if (url === "/api/v1/groups") return [{
      native_id:"1459282", platform:"wsl", active:true, version:12,
      primary_account_id:accountId, group_id:groupId, ...options.group,
    }];
    if (url === "/api/v1/accounts") return [{
      id:accountId, workspace:"wsl", platform:"wsl", purpose:"management",
      native_uid:"43506527", auth_state:"authenticated", connection_enabled:true, ...options.account,
    }];
    if (url === path) return {
      active:true, started_here:false, actions:{join_group_call:true}, join_target:target,
      binding_version:12, sampled_at:new Date().toISOString(),
      ...options.room, ...(views++ ? options.refresh : {}),
    };
    if (url === `${path}/join`) {
      check(() => {
        assert.deepEqual(body, {target_id:target, binding_version:12, confirm:true});
        assert.equal(request.headers["Idempotency-Key"], "one-key");
      });
      if (options.admissionError) throw Error("sensitive");
      return admission;
    }
    if (url === `${path}/${opId}/joined`) {
      check(() => assert.deepEqual(body, {browser_receipt:receipt}));
      if (options.receiptError) throw Error("sensitive");
      return {operation:{...operation, result_code:"native_group_call_joined", ...options.result}};
    }
    if (url === `${path}/${opId}/media-status`) {
      if (options.lost) onState({curState:"DISCONNECTED"});
      if (options.revoked) throw Error("sensitive");
      return {share_allowed:options.share ?? false};
    }
    check(() => assert.fail(`unexpected path: ${url}`));
  };
  const launch = vm.runInNewContext(code, {
    isSecureContext:true, location:{origin, protocol:"https:"}, atob, AbortSignal,
    document:{cookie:"wsl_csrf=test-csrf"}, crypto:{randomUUID:() => "one-key"},
    confirmWslTestScope:async () => !options.changed,
    NERTC:{
      VERSION:options.sdk ?? "5.8.35", checkSystemRequirements:() => true,
      Logger:{setLogLevel() {}, NONE:0}, createClient:() => client,
    },
    async fetch(url, request) {
      calls.push(`${request.method} ${url}`);
      return {ok:true, json:async () => ({code:0, data:data(url, request)})};
    },
    setTimeout(fn, ms) { if (ms === 5000) fn(); },
    clearTimeout() {},
  });
  const report = await launch({origin, confirm:true});
  const second = await launch({origin, confirm:true});
  assert.equal(second.joined, false);
  if (bug) throw bug;
  assert.doesNotMatch(JSON.stringify(report), /private|sensitive|test-csrf|xxxxxx/);
  if (calls.includes(`POST ${path}/join`) && !options.admissionError) {
    assert.equal(admission.media.token, "");
    assert.equal(admission.browser_receipt, "");
  }
  return {calls, report};
}

test("only the confirmed account, group, instance, version and participant gate can submit", async () => {
  for (const options of [
    {group:{native_id:"other"}}, {account:{native_uid:"other"}}, {account:{connection_enabled:false}},
    {room:{started_here:true}}, {room:{active:false}}, {room:{join_target:undefined}},
    {room:{pending_start_id:opId}}, {room:{actions:{start_group_call:true}}},
    {refresh:{join_target:"b".repeat(64)}}, {refresh:{binding_version:13}},
    {refresh:{sampled_at:"2020-01-01T00:00:00Z"}}, {changed:true}, {sdk:"5.6.30"},
  ]) {
    const {calls, report} = await run(options);
    assert.equal(report.joined, false);
    assert.ok(calls.every(item => item.startsWith("GET ")));
  }
});

test("do not connect on missing or mismatched participant admission", async () => {
  for (const options of [
    {operation:{kind:"rejoin_group_call"}}, {operation:{status:"unknown"}},
    {admission:{screen_permit:{}}}, {operation:{room_confirmed:false}},
    {operation:{expires_at:new Date().toISOString()}}, {operation:{id:"../other"}},
    {media:{channel:"64031167010"}}, {media:{uid:-1}}, {media:{token:""}},
    {admission:{browser_receipt:"bad"}}, {admissionError:true},
  ]) {
    const {calls, report} = await run(options);
    assert.equal(report.joined, false);
    assert.deepEqual(calls.filter(item => !item.startsWith("GET ")), [`POST ${path}/join`]);
  }
});

test("only exact channel and identity receive a single receipt; failed cleanup is visible", async () => {
  for (const options of [{state:"CONNECTING"}, {info:{uid:54}}, {info:{channelName:"other"}}, {rtcError:true}]) {
    const {calls, report} = await run(options);
    assert.equal(report.joined, false);
    assert.equal(calls.includes(`POST ${path}/${opId}/joined`), false);
    assert.equal(calls.at(-1), "destroy");
  }
  for (const options of [{receiptError:true}, {result:{id:groupId}}, {result:{result_code:"native_group_call_rejoined"}}]) {
    const {calls, report} = await run(options);
    assert.equal(report.status, "receipt_unknown");
    assert.equal(report.joined, false);
    assert.equal(calls.filter(item => item.endsWith("/joined")).length, 1);
    assert.deepEqual(calls.slice(-2), ["leave", "destroy"]);
  }
  assert.equal((await run({leaveError:true})).report.clean, false);
});

test("presence is temporary; permission loss disconnects instead of closing or sharing", async () => {
  for (const options of [{}, {lost:true}, {revoked:true}, {share:true}]) {
    const {calls, report} = await run(options);
    const interrupted = Object.keys(options).length > 0;
    assert.equal(report.status, interrupted ? "presence_interrupted" : "presence_confirmed");
    assert.equal(report.joined, true);
    assert.equal(report.verifiedByReceiver, false);
    assert.deepEqual(calls, [
      "GET /api/v1/groups", "GET /api/v1/accounts", `GET ${path}`, `GET ${path}`,
      `POST ${path}/join`, "rtc", `POST ${path}/${opId}/joined`,
      ...Array(interrupted ? 1 : 2).fill(`GET ${path}/${opId}/media-status`), "leave", "destroy",
    ]);
  }
});
