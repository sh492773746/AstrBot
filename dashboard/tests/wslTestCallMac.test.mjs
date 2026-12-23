import { strict as assert } from "node:assert";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../../scripts/wsl_test_call_mac.js", import.meta.url), "utf8");
const runtime = vm.createContext({});
vm.runInContext(source, runtime);
const { inspectWindow, invoke } = runtime;

function control(role, name, x = 500, y = 330, children = []) {
  return {
    role: () => role, name: () => name, description: () => name,
    value: () => name, enabled: () => true, position: () => [x, y],
    uiElements: () => children, size: () => [1200, 840],
  };
}

function windowWith(...items) {
  return control("AXWindow", "", 0, 0, items);
}

function group(...items) {
  return windowWith(control("AXStaticText", "测试群", 450, 66),
    control("AXStaticText", "群号：1459282", 985, 290), ...items);
}

function exercise(mode, first, second = first, { cancel = false, expire = false, restart = false } = {}) {
  let reads = 0, prompts = 0;
  const result = invoke(mode, () => {
    reads++;
    return { pid: restart && reads > 1 ? 200 : 100, info: inspectWindow(reads === 1 ? first : second) };
  }, () => { prompts++; return !cancel; }, () => expire && reads > 1 ? 61000 : 0);
  return { result, prompts, reads };
}

test("inspection recognizes the native password step, never reads fields or chat history", () => {
  let touched = false;
  const field = control("AXTextField", "");
  field.value = field.name = field.uiElements = () => { touched = true; };
  const list = control("AXScrollArea", "");
  list.uiElements = () => { touched = true; };
  const info = group(list, field, control("AXCheckBox", "设置群通话密码"),
    control("AXButton", "确定"), control("AXButton", "群通话"));
  assert.match(exercise("inspect", info).result, /设置群通话密码/);
  assert.equal(exercise("start", info).prompts, 0);
  assert.equal(touched, false);
});

for (const [mode, title] of [["start", "发起群通话"], ["join", "加入群通话"]]) {
  test(`${mode}: only click the newly verified control, once and with consent`, () => {
    const clicks = [];
    const before = control("AXButton", title), after = control("AXButton", title);
    before.click = () => clicks.push("stale");
    after.click = () => clicks.push("fresh");
    const run = exercise(mode, group(before), group(after));
    assert.equal(run.prompts, 1);
    assert.equal(run.reads, 2);
    assert.match(run.result, /已点击一次/);
    assert.deepEqual(clicks, ["fresh"]);
  });

  test(`${mode}: reject missing or conflicting group, stale UI and cancellation`, () => {
    let clicks = 0;
    const button = control("AXButton", title);
    button.click = () => clicks++;
    const original = group(button);
    for (const invalid of [
      windowWith(control("AXStaticText", "测试群", 500, 70), button),
      windowWith(control("AXStaticText", "测试群", 20, 550), control("AXStaticText", "群号:1459282", 980), button),
      group(button, control("AXStaticText", "群号:1417872", 970)),
      group(button, control("AXButton", title)), group(button, control("AXSheet", "")),
      group(button, control("AXButton", "挂断")), group(control("AXButton", "确定")),
    ]) {
      assert.equal(exercise(mode, invalid).prompts, 0);
      assert.match(exercise(mode, original, invalid).result, /未操作/);
    }
    for (const option of ["cancel", "expire", "restart"]) {
      assert.match(exercise(mode, original, original, { [option]: true }).result, /未操作/);
    }
    button.enabled = () => false;
    assert.equal(exercise(mode, original).prompts, 0);
    assert.equal(clicks, 0);
  });
}

test("never start over an existing call or retry an unknown click", () => {
  let clicks = 0;
  const start = control("AXButton", "群通话");
  start.click = () => { clicks++; throw new Error("native operation uncertain"); };
  assert.equal(exercise("start", group(start, control("AXButton", "加入通话"))).prompts, 0);
  assert.equal(exercise("inspect", group(start)).prompts, 0);
  assert.equal(exercise("other", group(start)).reads, 0);
  assert.match(exercise("start", group(start)).result, /结果未知/);
  assert.equal(clicks, 1);
});

test("Mac call toolbar is observable without inferring a group, a connection or sharing", () => {
  const toolbar = [
    control("AXCheckBox", "麦克风已开"), control("AXStaticText", "摄像头已关"),
    control("AXButton", "共享"), control("AXButton", "申请通知"),
    control("AXGroup", "群通话成员", 1000, 760, [control("AXStaticText", "私人名称")]),
    control("AXButton", "离开"),
  ];
  const report = exercise("inspect", windowWith(...toolbar)).result;
  assert.match(report, /已识别群通话工具栏.*群号未核实/);
  for (const item of toolbar) assert.ok(report.includes(item.name()));
  assert.doesNotMatch(report, /已连接|已共享|私人名称|1459282/);
  assert.doesNotMatch(exercise("inspect", windowWith(toolbar[2])).result, /已识别群通话工具栏/);
  for (const [mode, title] of [["start", "发起群通话"], ["join", "加入群通话"]]) {
    const button = control("AXButton", title);
    assert.equal(exercise(mode, group(button, ...toolbar)).prompts, 0);
    assert.match(exercise(mode, group(button), group(button, ...toolbar)).result, /未操作/);
  }
});

test("Mac entry point defaults to inspection and blocks inaccessible or minimized windows", () => {
  const button = control("AXButton", "群通话");
  const win = group(button);
  let clicks = 0, dialogs = 0, minimized = false, denied = false;
  button.click = () => clicks++;
  win.attributes = { byName: attr => {
    assert.equal(attr, "AXMinimized");
    return { value: () => minimized };
  } };
  const app = { unixId: () => 1234, windows: [win] };
  const host = { displayDialog: (_text, options) => {
    dialogs++;
    assert.equal(options.defaultButton, "取消");
    assert.equal(options.givingUpAfter, 30);
    return { buttonReturned: "发起", gaveUp: true };
  } };
  runtime.Application = name => {
    assert.equal(name, "System Events");
    return { applicationProcesses: { whose: filter => () => {
      assert.equal(filter.name, "旺商聊");
      if (denied) throw new Error("inaccessible: never print this string");
      return [app];
    } } };
  };
  runtime.Application.currentApplication = () => host;
  assert.match(runtime.run([]), /测试群 1459282.*发起按钮 1.*未操作/);
  app.windows.push(windowWith(control("AXButton", "群通话成员")));
  assert.match(runtime.run(["start"]), /多个窗口/);
  assert.match(runtime.run(["join"]), /多个窗口/);
  assert.match(runtime.run(["inspect"]), /测试群 1459282/);
  app.windows.pop();
  assert.equal(dialogs, 0);
  assert.match(runtime.run(["start"]), /已取消/);
  minimized = true;
  assert.match(runtime.run(["start"]), /最小化/);
  denied = true;
  assert.match(runtime.run(["join"]), /辅助功能/);
  assert.doesNotMatch(runtime.run(["inspect"]), /inaccessible/);
  assert.match(runtime.run(["start", "other"]), /不接收/);
  assert.equal(dialogs, 1);
  assert.equal(clicks, 0);
});
