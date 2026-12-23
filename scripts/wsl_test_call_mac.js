// Run locally with: osascript -l JavaScript wsl_test_call_mac.js [inspect|start|join]
// No network, clipboard, keystrokes, password fields, or coordinate clicks.
const GROUP = "1459282";
const TITLE = "测试群";
const ACTIONS = {
  start: ["发起群通话", "开启群通话", "群通话"],
  join: ["加入群通话", "加入通话"],
};
const OBSERVABLE = [
  "设置群通话密码", "请输入群通话密码", "群通话密码", "正在连接",
  "挂断", "离开通话", "结束通话", "共享屏幕", "屏幕共享", "停止共享",
  "麦克风已开", "麦克风已关", "摄像头已开", "摄像头已关",
  "共享", "结束共享", "申请通知", "群通话成员", "离开",
];

function label(item, attribute) {
  try {
    return item[attribute]();
  } catch (_) {
    // Some native controls do not expose AXHelp or AXDescription.
    return "";
  }
}

function inspectWindow(win) {
  const origin = win.position();
  const size = win.size();
  const labels = new Set();
  const ids = new Set();
  const buttons = { start: [], join: [] };
  const pending = [win];
  let headings = 0;
  let visited = 0;
  while (pending.length) {
    if (++visited > 600) throw new Error("控件过多，未操作。");
    const item = pending.pop();
    const role = item.role();
    if (role === "AXSheet" || role === "AXDialog") labels.add("对话框已打开");
    // Do not inspect chat lists, edit controls, or web page contents.
    if (["AXTextField", "AXTextArea", "AXSecureTextField", "AXComboBox",
      "AXWebArea", "AXTable", "AXList", "AXOutline", "AXScrollArea"].includes(role)) continue;
    if (role === "AXGroup") {
      for (const attr of ["name", "description"]) {
        const text = label(item, attr);
        if (typeof text === "string" && OBSERVABLE.includes(text.trim())) labels.add(text.trim());
      }
    }
    if (["AXStaticText", "AXHeading", "AXButton", "AXCheckBox", "AXRadioButton"].includes(role)) {
      const pos = item.position();
      const x = pos[0] - origin[0], y = pos[1] - origin[1];
      if (!(x >= 0 && x < size[0] && y >= 0 && y < size[1])) continue;
      const names = [label(item, "name"), label(item, "description")];
      if (role === "AXStaticText") names.push(label(item, "value"));
      if (role === "AXButton") names.push(label(item, "help"));
      const found = new Set();
      let headingMatched = false;
      for (const raw of names) {
        if (typeof raw !== "string") continue;
        const text = raw.trim();
        const heading = text.match(/^测试群(?:\s*[（(]([0-9]+)[)）])?$/);
        if (heading && y < 120 && x > size[0] * 0.15 && x < size[0] * 0.8 &&
            (role === "AXStaticText" || role === "AXHeading")) {
          headingMatched = true;
          if (heading[1]) ids.add(heading[1]);
        }
        const number = text.match(/^群(?:聊)?(?:号|ID)\s*[:：]?\s*([0-9]+)$/i);
        if (role === "AXStaticText" && number && (x >= size[0] * 0.70 || y < 120)) {
          ids.add(number[1]);
        }
        if (OBSERVABLE.includes(text)) labels.add(text);
        if (role === "AXButton") {
          for (const mode of ["start", "join"]) {
            if (ACTIONS[mode].includes(text)) found.add(mode);
          }
        }
      }
      if (headingMatched) headings++;
      if (found.size > 1) throw new Error("通话按钮含义冲突，未操作。");
      for (const mode of found) buttons[mode].push(item);
      continue;
    }
    const children = item.uiElements();
    if (children.length + pending.length + visited > 600) throw new Error("控件过多，未操作。");
    for (const child of children) pending.push(child);
  }
  return { header: headings === 1, ids, labels, buttons };
}

function describe(info) {
  const toolbar = info.labels.has("群通话成员") && info.labels.has("离开");
  const group = !info.header ? "未识别测试群标题，群号未核实" : info.ids.size === 0
    ? "测试群标题可见，群号未核实" : info.ids.size === 1 && info.ids.has(GROUP)
      ? `测试群 ${GROUP}` : "群号不符或冲突";
  if (toolbar) return `已识别群通话工具栏；${group}。仅检查控件：${Array.from(info.labels).join("、")}。`;
  return `${group}；发起按钮 ${info.buttons.start.length}，加入按钮 ${info.buttons.join.length}；` +
    `通话控件：${Array.from(info.labels).join("、") || "未识别"}。`;
}

function eligible(info, mode) {
  if (!info.header || info.ids.size !== 1 || !info.ids.has(GROUP)) return false;
  if (info.labels.size || info.buttons[mode].length !== 1) return false;
  if (mode === "start" && info.buttons.join.length) return false;
  return info.buttons[mode][0].enabled() === true;
}

function invoke(mode, read, consent, now) {
  if (!["inspect", "start", "join"].includes(mode)) return "仅支持 inspect、start、join。";
  const deadline = now() + 60000;
  const first = read();
  if (mode === "inspect" || !eligible(first.info, mode)) {
    return describe(first.info) + "未操作。";
  }
  if (!consent(mode)) return "已取消，未操作。";
  const last = read();
  if (last.pid !== first.pid || !eligible(last.info, mode) || now() >= deadline) {
    return "窗口、群号或按钮已变化，或已超时。未操作。";
  }
  try {
    last.info.buttons[mode][0].click();
  } catch (_) {
    return "按钮操作结果未知，请在客户端核对，不会重试。";
  }
  return "已点击一次" + (mode === "start" ? "发起" : "加入") +
    "入口。请在旺商聊完成确认，以双方通话界面为准。";
}

function run(argv) {
  if (argv.length > 1) return "不接收群号、密码或其他参数。";
  const mode = argv.length ? argv[0] : "inspect";
  const host = Application.currentApplication();
  host.includeStandardAdditions = true;
  const events = Application("System Events");
  const issues = {
    window: "请先在旺商聊中打开测试群，并将目标窗口置于最前。",
    multiple: "旺商聊有多个窗口，无法排除已有通话。请先核对窗口。",
    minimized: "旺商聊窗口已最小化，请先展开。",
    "控件过多，未操作。": "窗口控件过多，请关闭不需要的面板。",
    "通话按钮含义冲突，未操作。": "通话按钮含义冲突。",
  };
  function read() {
    const processes = events.applicationProcesses.whose({ name: "旺商聊" })();
    if (processes.length !== 1 || !processes[0].windows.length) throw new Error("window");
    const app = processes[0];
    if (mode !== "inspect" && app.windows.length !== 1) throw new Error("multiple");
    const win = app.windows[0];
    if (win.attributes.byName("AXMinimized").value() === true) throw new Error("minimized");
    const pid = app.unixId();
    if (!Number.isInteger(pid) || pid <= 0) throw new Error("window");
    return { pid, info: inspectWindow(win) };
  }
  function consent(action) {
    const verb = action === "start" ? "发起" : "加入";
    const reply = host.displayDialog(`仅在${TITLE} ${GROUP} ${verb}群通话，可能通知成员并启用音视频。`, {
      buttons: ["取消", verb], defaultButton: "取消", cancelButton: "取消", givingUpAfter: 30,
    });
    return !reply.gaveUp && reply.buttonReturned === verb;
  }
  try {
    return invoke(mode, read, consent, Date.now);
  } catch (error) {
    if (error.errorNumber === -128) return "已取消，未操作。";
    if (Object.prototype.hasOwnProperty.call(issues, error.message)) {
      return issues[error.message] + "未操作。";
    }
    return "无法核对旺商聊窗口。请打开测试群，检查 macOS 辅助功能及自动化权限。未操作。";
  }
}
