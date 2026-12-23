// macOS: /usr/bin/osascript -l JavaScript wwtalk-mac-readonly.js 1459282 'Test nickname'
// Reads System Events accessibility properties only. No actions, files, or networking.
const TEST_GROUP = "1459282";
const CLIENT_ID = "com.wang.wangbuinesschatpc2";
const TEST_TITLE = /^\u6d4b\u8bd5\u7fa4(?:\s*[(\uff08](\d+)[)\uff09])?$/;
const GET = { timeout: 2 };
const TEXT_ROLES = new Set(["AXStaticText", "AXHeading"]);
const HISTORY_ROLES = new Set(["AXScrollArea", "AXList", "AXTable", "AXOutline"]);
const ROW_ROLES = new Set(["AXRow", "AXListItem"]);
const SKIP = new Set([
  "AXTextArea", "AXTextField", "AXSecureTextField", "AXSearchField", "AXComboBox",
  "AXButton", "AXMenu", "AXMenuBar", "AXLink", "AXImage", "AXScrollBar",
]);

function optional(read) {
  try {
    return read();
  } catch (error) {
    if ([-1712, -1719, -1743, -25211].includes(error.errorNumber)) throw error;
    return null;
  }
}

function bounds(item) {
  const pos = optional(() => item.position(GET));
  const size = optional(() => item.size(GET));
  if (!pos || !size || ![pos[0], pos[1], size[0], size[1]].every(Number.isFinite) ||
      size[0] <= 0 || size[1] <= 0) return null;
  return { x: pos[0], y: pos[1], right: pos[0] + size[0], bottom: pos[1] + size[1] };
}

function intersects(a, b) {
  return a.x < b.right && a.right > b.x && a.y < b.bottom && a.bottom > b.y;
}

function inside(a, b) {
  return a.x >= b.x && a.right <= b.right && a.y >= b.y && a.bottom <= b.bottom;
}

function labels(item) {
  return ["value", "name", "description"].map(key => optional(() => item[key](GET)))
    .filter(value => typeof value === "string").map(value => value.trim());
}

function walk(root, clip, limit, deadline, visitor) {
  const pending = [{ item: root, depth: 0, row: null, parentRole: null }];
  let visited = 0;
  while (pending.length) {
    if (Date.now() >= deadline) throw new Error("scan_timed_out");
    const node = pending.pop();
    const { item, depth, parentRole } = node;
    const role = optional(() => item.role(GET));
    visited++;
    if (!role || SKIP.has(role)) continue;
    if (role === "AXSheet" || role === "AXDialog") throw new Error("close_dialog");
    const box = bounds(item);
    if (box && !intersects(box, clip)) continue;
    const row = visitor({ item, box, role, depth, parentRole, row: node.row });
    if (row === false || TEXT_ROLES.has(role)) continue;
    const children = optional(() => item.uiElements(GET));
    if (!children || !children.length) continue;
    if (depth >= 15 || visited + pending.length + children.length > limit) {
      throw new Error("ui_too_complex");
    }
    for (let i = children.length - 1; i >= 0; i--) {
      pending.push({ item: children[i], depth: depth + 1, row, parentRole: role });
    }
  }
}

function headerIds(item) {
  return labels(item).map(label => label.match(TEST_TITLE))
    .filter(Boolean).map(match => match[1] || "");
}

function discover(win, frame, deadline) {
  const width = frame.right - frame.x;
  const height = frame.bottom - frame.y;
  const headerBand = {
    x: frame.x + Math.max(140, width * 0.23), right: frame.x + width * 0.67,
    y: frame.y + 14, bottom: frame.y + Math.min(100, height * 0.18),
  };
  const headers = [];
  const views = [];
  walk(win, frame, 160, deadline, ({ item, box, role }) => {
    if (HISTORY_ROLES.has(role)) {
      if (box && box.y >= headerBand.y) views.push({ item, box });
      // Lists cannot supply the active conversation heading.
      return false;
    }
    if (box && TEXT_ROLES.has(role) && inside(box, headerBand)) {
      const ids = headerIds(item);
      if (ids.length) headers.push({ item, box, ids });
    }
    return null;
  });
  if (headers.length !== 1) throw new Error("test_chat_heading_not_verified");
  const header = headers[0];
  if (header.ids.some(id => id && id !== TEST_GROUP)) throw new Error("wrong_group_number");
  const groupProof = header.ids.includes(TEST_GROUP) ? "client_heading" : "operator";
  const candidates = views.filter(({ box }) =>
    Math.abs(box.x - header.box.x) <= Math.max(58, width * 0.057) &&
    box.y >= header.box.bottom - 8 && box.y <= header.box.bottom + 100 &&
    box.right - box.x >= width * 0.24 && box.bottom - box.y >= 110 &&
    box.right <= frame.right && box.bottom <= frame.bottom - 30);
  if (candidates.length !== 1) throw new Error("message_pane_not_verified");
  return { header, groupProof, pane: candidates[0] };
}

function observe(pane, markers, expectedName, deadline) {
  const matches = markers.map(() => []);
  const names = new Map();
  walk(pane.item, pane.box, 250, deadline, ({ item, box, role, depth, parentRole, row }) => {
    // Do not attribute a marker to a nearby nickname outside its message row.
    if (box && depth && (ROW_ROLES.has(role) || (role === "AXGroup" && parentRole === "AXList")) &&
        box.bottom - box.y <= 136) row = row || { box };
    if (!box || !inside(box, pane.box) || !TEXT_ROLES.has(role)) return row;
    const text = labels(item);
    for (let i = 0; i < markers.length; i++) {
      if (text.includes(markers[i])) matches[i].push({ row, box });
    }
    if (row && text.includes(expectedName)) {
      if (!names.has(row)) names.set(row, []);
      names.get(row).push(box);
    }
    return row;
  });
  return matches.map(items => {
    if (items.length === 0) return "not_seen";
    if (items.length > 1) return "ambiguous";
    const { row, box } = items[0];
    if (!row || !inside(box, row.box) || !names.has(row)) return "text_only";
    if (matches.filter(other => other.some(item => item.row === row)).length > 1) return "text_only";
    const possible = names.get(row);
    if (possible.length !== 1) return "text_only";
    const name = possible[0];
    return inside(name, row.box) && name.y < box.y &&
      name.bottom <= box.y + 4 && box.y - name.bottom <= 40 &&
      Math.abs(name.x - box.x) <= 75 ? "nickname_matched" : "text_only";
  });
}

function readClient(events, end, markers, expectedName, reference) {
  const processes = events.applicationProcesses.whose({ frontmost: true })(GET);
  if (processes.length !== 1 || processes[0].bundleIdentifier(GET) !== CLIENT_ID) {
    throw new Error("client_not_foreground");
  }
  const app = processes[0];
  const pid = app.unixId(GET);
  const windows = app.windows(GET);
  if (!Number.isInteger(pid) || pid <= 0 || windows.length !== 1) {
    throw new Error("need_one_client_window");
  }
  const win = windows[0];
  const frame = bounds(win);
  if (!frame || frame.right - frame.x < 720 || frame.bottom - frame.y < 460 ||
      win.attributes.byName("AXMinimized").value(GET) !== false) {
    throw new Error("expand_client_window");
  }
  const deadline = Math.min(end, Date.now() + 8000);
  const { header, groupProof, pane } = discover(win, frame, deadline);
  const scope = JSON.stringify([pid, frame, header.box, groupProof, pane.box]);
  if (reference && scope !== reference) throw new Error("test_window_changed");
  if (app.frontmost(GET) !== true) throw new Error("client_not_foreground");
  const samples = observe(pane, markers, expectedName, deadline);
  const currentIds = headerIds(header.item);
  if (Date.now() >= deadline) throw new Error("scan_timed_out");
  if (!currentIds.length || currentIds.some(id => id && id !== TEST_GROUP) ||
      currentIds.includes(TEST_GROUP) !== (groupProof === "client_heading") ||
      app.frontmost(GET) !== true) throw new Error("test_window_changed");
  return { groupProof, scope, samples };
}

const ISSUES = new Set([
  "scan_timed_out", "close_dialog", "ui_too_complex", "test_chat_heading_not_verified",
  "wrong_group_number", "message_pane_not_verified", "client_not_foreground",
  "need_one_client_window", "expand_client_window", "test_window_changed", "marker_seen_at_start",
]);

function issue(error) {
  if (error.errorNumber === -1743) return "system_events_automation_denied";
  if ([-1719, -25211].includes(error.errorNumber)) return "mac_accessibility_denied";
  if (error.errorNumber === -1712) return "scan_timed_out";
  return ISSUES.has(error.message) ? error.message : "client_accessibility_unavailable";
}

function run(argv) {
  const expectedName = argv[1] && argv[1].trim();
  if (argv.length !== 2 || argv[0] !== TEST_GROUP || !expectedName ||
      Array.from(expectedName).length > 64 || /[\u0000-\u001f\u007f]/.test(expectedName)) {
    return "Usage: osascript -l JavaScript wwtalk-mac-readonly.js 1459282 'Other test account nickname'";
  }
  const suffix = Array.from({ length: 10 }, () =>
    String.fromCharCode(65 + Math.floor(Math.random() * 26))).join("");
  const markers = ["WSLAX-" + suffix + "-A", "WSLAX-" + suffix + "-B"];
  console.log("Switch back to WWTalk test group 1459282 within 40 seconds. Keep it in front.");
  console.log("Wait 10 seconds after switching. From the other test account, send these separately:");
  console.log(markers.join("\n"));
  const result = { test_group: TEST_GROUP, group_number_checked_by: "not_checked",
    A: "not_seen", B: "not_seen", status: "not_verified" };
  let first;
  try {
    const events = Application("System Events");
    const startBy = Date.now() + 40000;
    while (Date.now() < startBy) {
      try {
        first = readClient(events, startBy, markers, expectedName, null);
        break;
      } catch (error) {
        if (issue(error) !== "client_not_foreground") throw error;
        delay(1);
      }
    }
    if (!first) throw new Error("client_not_foreground");
    result.group_number_checked_by = first.groupProof;
    if (first.samples.some(value => value !== "not_seen")) throw new Error("marker_seen_at_start");
    const end = Date.now() + 90000;
    const keys = ["A", "B"];
    while (Date.now() + 2500 < end) {
      delay(2);
      const scan = readClient(events, end, markers, expectedName, first.scope);
      for (let i = 0; i < keys.length; i++) {
        const key = keys[i], sample = scan.samples[i];
        if (sample === "ambiguous" || (result[key] !== "ambiguous" && sample === "nickname_matched") ||
            (result[key] === "not_seen" && sample === "text_only")) result[key] = sample;
      }
      if (keys.every(key => result[key] !== "not_seen")) break;
    }
    result.status = keys.every(key => result[key] === "nickname_matched") ? "passed" :
      keys.some(key => result[key] !== "not_seen") ? "partial" : "not_verified";
  } catch (error) {
    result.status = first ? "stopped" : "not_verified";
    result.reason = issue(error);
  }
  return JSON.stringify(result, null, 2);
}
