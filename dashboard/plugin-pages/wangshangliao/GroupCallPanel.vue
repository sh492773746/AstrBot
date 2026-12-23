<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { CircleCheck, LoaderCircle, RefreshCw, Video, X } from "@lucide/vue";

type Group = { id: string; name: string; role: string };
type Call = {
  group_id: string; active_group_id: string; state: string; seconds: number;
  screen: string; started_at: number | null; ends_at: number | null;
  remaining_seconds: number; sharing: boolean; cleanup: string; peer_observed: boolean;
  run_id: string;
};
const props = defineProps<{
  botId: string; groupId: string; locale: string;
  bridge: {
    apiGet(endpoint: string, params: Record<string, string>): Promise<any>;
    apiPost(endpoint: string, body: unknown): Promise<any>;
  };
}>();
const t = (zh: string, en: string) => props.locale.startsWith("zh") ? zh : en;
const groups = ref<Group[]>([]);
const selected = ref(props.groupId);
const minutes = ref(60);
const screen = ref("none");
const previewTime = ref(new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  hourCycle: "h23",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
}).format(new Date()));
const state = ref<Call | null>(null);
const error = ref("");
const loading = ref(false);
const pending = ref(false);
const preview = ref<{ confirmation: string; group_name: string; account_name: string; minutes: number; screen: string } | null>(null);
const dialog = ref<HTMLDialogElement | null>(null);
let timer: ReturnType<typeof setInterval> | undefined;
let previewTimer: ReturnType<typeof setInterval> | undefined;
let sequence = 0;
let alive = true;
const active = computed(() => ["starting", "connected", "unconfirmed", "stopping"].includes(state.value?.state || ""));
const format = (seconds: number) =>
  [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    .map(value => String(value).padStart(2, "0")).join(":");
const stateLabel = (value?: string) => ({
  starting: t("正在接入", "Connecting"), connected: t("通话中", "Live"),
  unconfirmed: t("状态待核对", "Status unconfirmed"), stopping: t("正在结束", "Ending"),
  test_elapsed: t("已到时，正在核对解散", "Duration ended; verifying close"),
  stopped: t("已结束", "Ended"), inactive: t("未开启", "Not running"),
  failed: t("未启动，请查看提示", "Not started; see message"),
}[value || "inactive"] || t("正在核对", "Checking"));
const screenLabel = (value: string) => ({
  none: t("不共享画面", "No screen"),
  clock: t("服务器北京时间", "Server clock (Beijing)"),
  countdown: t("服务器通话倒计时", "Server call countdown"),
  webpage: t("轻量动态网页", "Lightweight live page"),
}[value] || t("不共享画面", "No screen"));

async function refresh() {
  const current = ++sequence;
  if (!selected.value) return;
  loading.value = true;
  try {
    const result = await props.bridge.apiGet("group-call", {
      operation: "status", bot_id: props.botId, group_id: selected.value,
    });
    if (alive && current === sequence) state.value = result;
  } catch {
    if (alive && current === sequence) error.value = t("通话状态读取失败，请刷新核对。", "Could not read call state. Refresh to verify.");
  } finally {
    if (alive && current === sequence) loading.value = false;
  }
}
async function loadGroups() {
  loading.value = true;
  try {
    const result = await props.bridge.apiGet("group-call", {
      operation: "groups", bot_id: props.botId,
    });
    if (!alive) return;
    groups.value = result.groups;
    if (!groups.value.some(group => group.id === selected.value)) {
      selected.value = groups.value[0]?.id || "";
    }
    await refresh();
  } catch {
    if (alive) error.value = t("无法读取小满的群管理员列表。", "Could not read Xiao Man's administered groups.");
  } finally {
    if (alive) loading.value = false;
  }
}
function changeGroup(event: Event) {
  const value = (event.target as HTMLSelectElement).value;
  if (value === selected.value) return;
  selected.value = value;
  state.value = null;
  preview.value = null;
  error.value = "";
  void refresh();
}
async function prepare() {
  if (pending.value || active.value || !selected.value) return;
  pending.value = true;
  error.value = "";
  try {
    preview.value = await props.bridge.apiPost("group-call", {
      operation: "preview", bot_id: props.botId, group_id: selected.value,
      minutes: minutes.value, screen: screen.value,
    });
    dialog.value?.showModal();
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : t("启动前核验失败，未发起通话。", "Preflight failed; no call was started.");
    await refresh();
  } finally {
    pending.value = false;
  }
}
async function start() {
  if (!preview.value || pending.value || !groups.value.some(group => group.id === selected.value)) return;
  const command = preview.value;
  pending.value = true;
  error.value = "";
  try {
    const result = await props.bridge.apiPost("group-call", {
      operation: "start", bot_id: props.botId, group_id: selected.value,
      confirmation: command.confirmation,
    });
    if (alive) state.value = result;
    dialog.value?.close();
    preview.value = null;
    await refresh();
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : t("提交结果未确认，请刷新群通话状态。", "Start receipt is unconfirmed. Refresh call status.");
    dialog.value?.close();
    preview.value = null;
    await refresh();
  } finally {
    pending.value = false;
  }
}
async function stop() {
  if (!state.value || pending.value || state.value.state !== "connected") return;
  pending.value = true;
  error.value = "";
  try {
    await props.bridge.apiPost("group-call", {
      operation: "stop", bot_id: props.botId, group_id: state.value.active_group_id,
      run_id: state.value.run_id,
    });
    await refresh();
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : t("结束结果待核对，请刷新状态。", "End request is unconfirmed. Refresh to verify.");
    await refresh();
  } finally {
    pending.value = false;
  }
}

watch(() => props.groupId, value => {
  if (value && value !== selected.value && groups.value.some(group => group.id === value)) {
    selected.value = value;
    void refresh();
  }
});
onMounted(() => {
  void loadGroups();
  timer = setInterval(() => void refresh(), 5000);
  previewTimer = setInterval(() => {
    previewTime.value = new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      hourCycle: "h23",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    }).format(new Date());
  }, 1000);
});
onBeforeUnmount(() => {
  alive = false;
  sequence++;
  if (timer) clearInterval(timer);
  if (previewTimer) clearInterval(previewTimer);
});
</script>

<template>
  <section id="panel-group-call" class="group-call" role="tabpanel" aria-labelledby="tab-group-call">
    <header class="section-heading">
      <h2>{{ t("群通话", "Group Call") }}</h2>
      <button type="button" class="icon-button" :disabled="loading || pending" :title="t('刷新状态', 'Refresh status')" :aria-label="t('刷新状态', 'Refresh status')" @click="loadGroups">
        <RefreshCw :size="17" :class="{ spin: loading }" />
      </button>
    </header>
    <p class="group-call-summary">{{ t("小满在服务器发起通话，到时自动解散。可选轻量网页画面，不采集你的桌面。", "Xiao Man hosts the call on the server and dissolves it at expiry. An optional lightweight page is generated server-side; your desktop is not captured.") }}</p>
    <div class="group-call-grid">
      <label>
        <span>{{ t("群", "Group") }}</span>
        <select :value="selected" :disabled="loading || pending || active" :aria-label="t('选择群', 'Select group')" @change="changeGroup">
          <option v-if="!groups.length" value="">{{ t("没有可用管理员群", "No administered groups available") }}</option>
          <option v-for="group in groups" :key="group.id" :value="group.id">{{ group.name }} · {{ group.id }}</option>
        </select>
      </label>
      <label>
        <span>{{ t("时长（分钟）", "Duration (minutes)") }}</span>
        <input v-model.number="minutes" type="number" min="1" max="60" step="1" :disabled="pending || active" />
      </label>
      <label class="group-call-screen">
        <span>{{ t("共享画面", "Shared screen") }}</span>
        <select v-model="screen" :disabled="pending || active">
          <option value="none">{{ t("不共享", "None") }}</option>
          <option value="clock">{{ t("服务器北京时间", "Server clock (Beijing)") }}</option>
          <option value="countdown">{{ t("服务器通话倒计时", "Server call countdown") }}</option>
          <option value="webpage">{{ t("轻量动态网页", "Lightweight live page") }}</option>
        </select>
      </label>
    </div>
    <div v-if="screen === 'webpage'" class="group-call-web-preview" :aria-label="t('动态共享画面预览', 'Live shared-page preview')">
      <header>
        <strong>{{ t("群通话 · 动态画面", "Group call · Live page") }}</strong>
        <span><i></i>{{ t("通话中", "LIVE") }}</span>
      </header>
      <div class="group-call-web-preview-main">
        <small>{{ t("北京时间 UTC+8", "Beijing time · UTC+8") }}</small>
        <time>{{ previewTime }}</time>
        <p>{{ t("轻量动态网页画面", "Lightweight live page") }}</p>
      </div>
      <div class="group-call-web-preview-footer">
        <span>{{ t("服务端生成", "Server-rendered") }}</span>
        <span>{{ t("约 2 帧/秒", "About 2 fps") }}</span>
      </div>
    </div>
    <div class="group-call-state" role="status" aria-live="polite">
      <span class="group-call-dot" :class="{ live: state?.state === 'connected' }"></span>
      <strong>{{ stateLabel(state?.state) }}</strong>
      <span v-if="state?.active_group_id && state.active_group_id !== selected">{{ t("当前运行群", "Active group") }} · {{ state.active_group_id }}</span>
      <span v-if="state?.state === 'connected'">{{ screenLabel(state.screen) }}</span>
      <output v-if="state?.state === 'connected' && state.ends_at">{{ format(state.remaining_seconds) }}</output>
      <span v-if="state?.cleanup === 'unconfirmed'" class="group-call-error">{{ t("结束回执未确认", "Close receipt unconfirmed") }}</span>
    </div>
    <div v-if="error" class="message error" role="alert">{{ error }}</div>
    <footer class="group-call-actions">
      <button type="button" :disabled="pending || loading || active || !groups.length || minutes < 1 || minutes > 60 || !Number.isInteger(minutes)" @click="prepare">
        <Video :size="16" />{{ pending ? t("请稍候", "Please wait") : t("预览并发起", "Preview and start") }}
      </button>
      <button v-if="state?.state === 'connected'" type="button" class="quiet" :disabled="pending" @click="stop">
        <X :size="16" />{{ t("结束并解散", "End and dissolve") }}
      </button>
    </footer>
    <dialog ref="dialog" class="group-call-dialog" @close="preview = null">
      <h2>{{ t("确认群通话", "Confirm group call") }}</h2>
      <p v-if="preview">
        {{ preview.account_name }} · {{ preview.group_name }}<br />
        {{ preview.minutes }} {{ t("分钟，到时自动解散", "minutes; auto-dissolve at expiry") }}<br />
        {{ t("画面", "Screen") }}：{{ screenLabel(preview.screen) }}
      </p>
      <p class="group-call-summary">{{ t("不使用本机屏幕、摄像头或麦克风；不会邀请群员或录制通话。", "No local screen, camera or microphone; no participant invitations or call recording.") }}</p>
      <div class="group-call-actions">
        <button type="button" class="quiet" :disabled="pending" @click="dialog?.close()">{{ t("取消", "Cancel") }}</button>
        <button type="button" :disabled="pending || !preview" @click="start">
          <LoaderCircle v-if="pending" class="spin" :size="16" />
          <CircleCheck v-else :size="16" />{{ t("确认发起", "Confirm and start") }}
        </button>
      </div>
    </dialog>
  </section>
</template>
