import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import test from "node:test";
import ts from "typescript";
import { createRenderer, h } from "vue";
import { compileScript, compileTemplate, parse } from "vue/compiler-sfc";

const require = createRequire(import.meta.url);
const renderer = createRenderer({
  createComment: () => ({}), insert() {}, remove() {},
  parentNode: () => null, nextSibling: () => null,
});
const source = readFileSync(new URL("../plugin-pages/wangshangliao/GroupCallPanel.vue", import.meta.url), "utf8");
const appSource = readFileSync(new URL("../plugin-pages/wangshangliao/App.vue", import.meta.url), "utf8");
const { descriptor } = parse(source);
const id = "wangshangliao-group-call";
const script = compileScript(descriptor, { id });
assert.deepEqual(compileTemplate({
  source: descriptor.template.content, filename: "GroupCallPanel.vue", id,
  compilerOptions: { bindingMetadata: script.bindings, expressionPlugins: ["typescript"] },
}).errors, []);
const compiled = ts.transpileModule(script.content, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
const module = { exports: {} };
new Function("require", "module", "exports", compiled)(require, module, module.exports);
const GroupCallPanel = module.exports.default;

test("loads only the selected robot's authorized groups and defaults to no screen share", async t => {
  const calls = [];
  let instance;
  const bridge = {
    async apiGet(endpoint, params) {
      calls.push([endpoint, params.operation, params.group_id]);
      return params.operation === "groups"
        ? { groups: [{ id: "1459282", name: "Test", role: "GROUP_ROLE_ADMIN" }] }
        : { group_id: params.group_id, active_group_id: "", state: "inactive", seconds: 0, screen: "none", remaining_seconds: 0 };
    },
    async apiPost() { throw new Error("No write expected"); },
  };
  const app = renderer.createApp({
    render: () => h({ ...GroupCallPanel, render: () => null }, {
      botId: "wangshangliao_f79c5b81", groupId: "", locale: "zh-CN", bridge,
      ref: value => { instance = value; },
    }),
  });
  app.mount({});
  t.after(() => app.unmount());
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(instance.$.setupState.selected, "1459282");
  assert.deepEqual(calls, [
    ["group-call", "groups", undefined],
    ["group-call", "status", "1459282"],
  ]);
  assert.equal(instance.$.setupState.screen, "none");
  assert.equal(instance.$.setupState.minutes, 60);
});

test("the screen menu cannot request a local desktop capture", () => {
  assert.match(source, /value="none"/);
  assert.match(source, /value="clock"/);
  assert.match(source, /value="countdown"/);
  assert.doesNotMatch(descriptor.scriptSetup.content, /getDisplayMedia|navigator\.mediaDevices/);
});

test("group-call scope stays pinned to Xiao Man and does not alter the main group selector", () => {
  assert.match(appSource, /const callBotId = "wangshangliao_f79c5b81"/);
  assert.match(appSource, /<GroupCallPanel[^>]*:bot-id="callBotId"/);
  assert.doesNotMatch(descriptor.scriptSetup.content, /defineEmits/);
});
