import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const probe = readFileSync(new URL("../../scripts/wwtalk-mac-readonly.js", import.meta.url), "utf8");
const marker = key => `WSLAX-AAAAAAAAAA-${key}`;
function element(role, x, y, width, height, label, children = []) {
  return {
    role: () => role, position: () => [x, y], size: () => [width, height],
    uiElements: () => children, value: () => label, name: () => "", description: () => "",
  };
}

function row(y, body, sender = "test-peer") {
  return element("AXRow", 505, y, 510, 55, null, [
    element("AXStaticText", 534, y + 3, 138, 18, sender),
    element("AXStaticText", 544, y + 24, 138, 18, body),
  ]);
}

function simulate({ title = "测试群", deny, wrongApp = false, baseline = false,
  otherRow = false, duplicate = false, change = false } = {}) {
  let ms = 0, reads = 0;
  const logs = [];
  const app = {
    bundleIdentifier: () => wrongApp ? "other.app" : "com.wang.wangbuinesschatpc2",
    unixId: () => 41, frontmost: () => true,
    windows() {
      const pane = element("AXScrollArea", 493, 169, 590, 472, null);
      pane.uiElements = () => {
        reads++;
        const rows = [row(334, "unrelated private text")];
        if (ms >= 4000 || baseline) rows.push(row(410, marker("A"), otherRow ? "other" : "test-peer"));
        if (ms >= 6000) rows.push(row(485, marker("B")));
        if (duplicate && ms >= 4000) rows.push(row(550, marker("A")));
        return rows;
      };
      const win = element("AXWindow", 100, 80, 1200, 740, null, [
        element("AXList", 130, 140, 320, 610, null, [
          element("AXStaticText", 172, 154, 120, 22, "测试群"),
        ]),
        element("AXHeading", 510, 123, 115, 24, change && ms ? "其他群" : title),
        pane, element("AXTextArea", 510, 658, 500, 100, marker("B")),
      ]);
      win.attributes = { byName: () => ({ value: () => false }) };
      return [win];
    },
  };
  const output = vm.runInNewContext(`${probe}\nMath.random = () => 0; run(["1459282", "test-peer"]);`, {
    console: { log: line => logs.push(line) },
    Date: { now: () => ms }, delay: seconds => { ms += seconds * 1000; },
    Application(name) {
      assert.equal(name, "System Events");
      if (deny) throw Object.assign(new Error("sensitive exception"), { errorNumber: deny });
      return { applicationProcesses: { whose: () => () => [app] } };
    },
  }, { timeout: 1500 });
  assert.doesNotMatch([...logs, output].join("\n"), /unrelated private text|sensitive exception|test-peer/);
  return { ...JSON.parse(output), reads };
}

test("only fresh markers with a nickname in the same row verify the test conversation", () => {
  assert.equal(simulate().status, "passed");
  assert.equal(simulate().group_number_checked_by, "operator");
  assert.equal(simulate({ title: "测试群（1459282）" }).group_number_checked_by, "client_heading");
  assert.equal(simulate({ otherRow: true }).A, "text_only");
  assert.equal(simulate({ duplicate: true }).A, "ambiguous");
  assert.equal(simulate({ baseline: true }).reason, "marker_seen_at_start");
  const changed = simulate({ change: true });
  assert.equal(changed.status, "stopped");
  assert.equal(changed.reads, 1);
});

test("reject a wrong conversation, unrelated client or denied permissions before reading rows", () => {
  for (const [options, reason] of [
    [{ title: "其他群" }, "test_chat_heading_not_verified"],
    [{ title: "测试群 (999)" }, "wrong_group_number"],
    [{ wrongApp: true }, "client_not_foreground"],
    [{ deny: -1743 }, "system_events_automation_denied"],
    [{ deny: -25211 }, "mac_accessibility_denied"],
  ]) {
    const result = simulate(options);
    assert.equal(result.reason, reason);
    assert.equal(result.reads, 0);
  }
});
