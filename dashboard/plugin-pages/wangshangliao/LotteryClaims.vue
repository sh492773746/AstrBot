<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from "vue";
import { RefreshCw } from "@lucide/vue";

type Claim = {
  name: string; award: string; reference?: string; requested?: number;
  paid?: number; settled?: number;
};
type Round = { id: string; number: number; prize: string; notice: string; deadline: number; completed?: number };
type Response = { rounds: Round[]; selected: string; items: Claim[] };
const props = defineProps<{
  bot: string; group: string; t: (zh: string, en: string) => string;
  bridge: {
    apiGet: (path: string, params: Record<string, string>) => Promise<Response>;
  };
}>();
const data = ref<Response>({ rounds: [], selected: "", items: [] });
const round = computed(() => data.value.rounds.find(r => r.id === data.value.selected));
const query = ref("");
const filter = ref("");
const error = ref("");
const busy = ref(false);
const state = (item: Claim) => item.paid ? "paid" : item.settled ? "settled" : item.reference ? "ready" : "new";
const states = computed<Record<string, string>>(() => ({
  new: props.t("未登记", "Not registered"), ready: props.t("已登记", "Registered"),
  settled: props.t("已结算", "Settled"),
  paid: props.t("已发放", "Paid"),
}));
const notice = computed(() => ({
  verified: props.t("已回查确认", "Verified"),
  accepted: props.t("平台已受理，未回查确认", "Accepted, not verified"),
  rejected: props.t("平台拒绝", "Rejected"),
  unauthorized: props.t("无公告权限", "Not authorized"),
  chat_only: props.t("仅群内发榜", "Posted in chat only"),
  too_long: props.t("名单超过 2000 字，仅群内发榜", "Over 2,000 characters; posted in chat only"),
  pending: props.t("待提交", "Pending"),
  sending: props.t("提交中，待核实", "Awaiting receipt"),
} as Record<string, string>)[round.value?.notice ?? ""] || props.t("结果待核对", "Unknown"));
const visible = computed(() => {
  const needle = query.value.trim().toLowerCase();
  return data.value.items.filter(item =>
    (!filter.value || filter.value === state(item)) &&
    (!needle || item.name.toLowerCase().includes(needle) || item.reference?.toLowerCase().includes(needle))
  );
});
let alive = true;
onUnmounted(() => { alive = false; });
onMounted(() => load(""));

async function load(id: string) {
  if (!alive || busy.value) return;
  busy.value = true;
  error.value = "";
  try {
    const next = await props.bridge.apiGet("lottery-claims", {
      bot_id: props.bot, group_id: props.group, lottery_id: id,
    });
    if (!alive) return;
    if (data.value.selected !== next.selected) query.value = filter.value = "";
    data.value = next;
  } catch {
    error.value = props.t("领奖记录未刷新，请重新核对。", "Refresh failed. Check the records again.");
  } finally {
    busy.value = false;
  }
}

const paidAt = (seconds: number) => new Date(seconds * 1000).toLocaleString("zh-CN", {
  timeZone: "Asia/Shanghai", hour12: false,
});
</script>

<template>
  <div class="claims">
    <div class="row">
      <select :value="data.selected" :disabled="busy || !round" :aria-label="t('开奖期数', 'Round')"
        @change="load(($event.target as HTMLSelectElement).value)">
        <option v-if="!round" value="">{{ t("暂无已开放的领奖期次", "No published draws") }}</option>
        <option v-for="r in data.rounds" :key="r.id" :value="r.id">
          {{ t(`第${r.number}期`, `Round ${r.number}`) }} · {{ r.prize }}
        </option>
      </select>
      <button type="button" class="icon-button" :disabled="busy" :title="t('刷新领奖记录', 'Refresh claims')"
        :aria-label="t('刷新领奖记录', 'Refresh claims')" @click="load(data.selected)">
        <RefreshCw :size="18" :class="{ spin: busy }" />
      </button>
    </div>
    <p v-if="error" role="alert" class="message error">{{ error }}</p>
    <template v-if="round">
      <p>{{ t("开奖群公告", "Draw announcement") }}：{{ notice }}</p>
      <p v-if="round.deadline">
        {{ round.completed ? t("已自动结算", "Auto-closed") : t("自动结算时间", "Auto-close time") }}：
        {{ paidAt(round.completed || round.deadline) }} {{ t("北京时间", "CST") }}
      </p>
      <div class="filters">
        <input v-model="query" type="search" :placeholder="t('核奖编号或昵称', 'Reference or name')"
          :aria-label="t('核奖编号或昵称', 'Reference or name')" maxlength="64" />
        <select v-model="filter" :aria-label="t('发放状态', 'Payment status')">
          <option value="">{{ t("全部", "All") }} {{ data.items.length }}</option>
          <option v-for="(label, key) in states" :key="key" :value="key">
            {{ label }} {{ data.items.filter(i => state(i) === key).length }}
          </option>
        </select>
      </div>
      <p v-if="!visible.length">{{ t("没有匹配记录", "No matches") }}</p>
      <ul>
        <li v-for="(item, i) in visible" :key="item.reference || `new-${i}`">
          <div><strong>{{ item.name }}</strong> · {{ item.award }}
            <small v-if="item.reference">{{ t("核奖编号", "Reference") }}：{{ item.reference }}</small>
            <small v-if="item.paid">{{ paidAt(item.paid) }} {{ t("北京时间", "CST") }}</small>
          </div>
          <span>{{ states[state(item)] }}</span>
        </li>
      </ul>
    </template>
  </div>
</template>

<style scoped>
.claims { min-width: 0; overflow-wrap: anywhere; }
.row, li { display: flex; align-items: center; gap: 10px; }
.row > :first-child { flex: 1; min-width: 0; }
.filters { display: grid; grid-template-columns: minmax(0, 1fr) minmax(110px, 160px); gap: 10px; }
.filters > * { width: 100%; min-width: 0; }
@media (max-width: 540px) { .filters { grid-template-columns: minmax(0, 1fr); } }
input, select { box-sizing: border-box; max-width: 100%; min-height: 38px; }
ul { margin: 12px 0; padding: 0; list-style: none; }
li { padding: 12px 0; border-bottom: 1px solid var(--border); justify-content: space-between; flex-wrap: wrap; }
li > div { min-width: 0; }
small { display: block; margin-top: 5px; color: var(--muted); font-variant-numeric: tabular-nums; }
button { display: inline-flex; align-items: center; justify-content: center; gap: 4px; }
</style>
