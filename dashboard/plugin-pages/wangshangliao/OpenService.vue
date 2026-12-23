<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, toRaw } from "vue";
import { KeyRound, RefreshCw, Save, ShieldCheck } from "@lucide/vue";
import { getPlatformInstanceName } from "../../src/utils/platformInstanceName.mjs";
import GroupRulesEditor from "./GroupRulesEditor.vue";
import MemberBlacklistPanel from "./MemberBlacklistPanel.vue";
import MemberWhitelistPanel from "./MemberWhitelistPanel.vue";
import RuleAutomationPanel from "./RuleAutomationPanel.vue";
import RaidDefensePanel from "./RaidDefensePanel.vue";
import WelcomePanel from "./WelcomePanel.vue";
import ComponentRuntimePanel from "./ComponentRuntimePanel.vue";
import type { MemberBlacklistApi } from "./memberBlacklistControl";

const props = defineProps<{ bridge: { apiGet: Function; apiPost: Function }; view?: string }>();
const viewNames: Record<string, string> = {
  groups: "开通", rules: "规则",
  runtime: "服务总控", audit: "群管审计",
};
const localView = ref("groups");
const view = computed(() => props.view && props.view in viewNames ? props.view : localView.value);
const state = ref<any>(null);
const selectableGroups = computed(() => {
  const accounts = new Set((state.value?.accounts || []).map((a: any) => a.account));
  return (state.value?.groups || []).filter((g: any) => accounts.has(g.account));
});
const busy = ref(false);
const error = ref("");
const notice = ref("");
const selected = ref("");
const tenant = ref<any>(null);
const keywordText = ref("");
const members = ref<Array<{ id: string; name: string; role?: string; account_id?: string }>>([]);
const memberSearch = ref("");
const selectedManagers = ref<string[]>([]);
const managerCandidates = computed(() => members.value.filter(m =>
  ["GROUP_ROLE_OWNER", "GROUP_ROLE_ADMIN"].includes(m.role || "")));
const invalidManagers = computed(() => membersReady.value ? selectedManagers.value.filter(
  uid => !managerCandidates.value.some(m => m.id === uid),
) : []);
const visibleManagers = computed(() => managerCandidates.value.filter(m =>
  selectedManagers.value.includes(m.id)
    || m.account_id === memberSearch.value.trim()
    || `${m.name} ${m.id}`.toLowerCase().includes(memberSearch.value.trim().toLowerCase())));
const membersReady = ref(false);
let selectionSequence = 0;
const code = ref("");
const pendingTenant = ref<any>(null);
const endpoint = "open-service";

async function api(action: string, payload: any = {}) {
  try {
    return await props.bridge.apiPost(endpoint, {
      action, payload: JSON.parse(JSON.stringify(payload)),
    });
  } catch (error: any) {
    if (error?.message === "Request failed with status code 502") {
      throw new Error("管理接口暂时不可用（502）。请稍后点击刷新；若刚执行保存、拉黑或禁言，请先核对结果，勿重复提交。");
    }
    throw error;
  }
}
const blacklistApi: MemberBlacklistApi = api;
async function run(task: () => Promise<void>) {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  notice.value = "";
  try { await task(); } catch (e: any) { error.value = e?.message || "操作未确认，请刷新核对"; }
  finally { busy.value = false; }
}
async function reload() {
  const current = await api("status");
  if (current.mode !== "integrated") {
    state.value = null;
    tenant.value = null;
    throw new Error("独立开放服务已停用，请在 AstrBot 中启用合并模式后刷新。");
  }
  state.value = current;
  await choose();
}
async function choose() {
  const sequence = ++selectionSequence;
  code.value = "";
  pendingTenant.value = null;
  const row = selectableGroups.value.find((g: any) => `${g.account}/${g.group_id}` === selected.value);
  if (!row) selected.value = "";
  tenant.value = row ? structuredClone(toRaw(row)) : null;
  keywordText.value = row?.rules.keywords.join("\n") || "";
  selectedManagers.value = [...(row?.managers || [])];
  members.value = [];
  membersReady.value = false;
  memberSearch.value = "";
  if (row?.present && !row.membership_pending
      && ["pending", "legacy", "verified"].includes(row.admission || "legacy")
      && (row.cleanup_epoch || 0) <= (row.cleanup_done || 0)) {
    const response = await api("tenant_members", {account: row.account, group_id: row.group_id});
    if (sequence !== selectionSequence || selected.value !== `${row.account}/${row.group_id}`) return;
    members.value = response.members;
    tenant.value.native_capability = response.native_capability || tenant.value.native_capability;
    membersReady.value = true;
  }
}
async function saveTenant() {
  if (!tenant.value) return;
  const row = tenant.value;
  const sequence = selectionSequence;
  const rules = { ...row.rules, keywords: keywordText.value.split("\n").map(w => w.trim()).filter(Boolean) };
  const saved = state.value.groups.find((g: any) => g.account === row.account && g.group_id === row.group_id);
  if (!rules.custom_rules?.length && !("custom_rules" in saved.rules)) delete rules.custom_rules;
  const payload = {
    account: row.account, group_id: row.group_id, version: row.version,
    paused: Boolean(view.value === "groups" ? row.paused : saved.paused),
    managers: view.value === "groups" ? [...selectedManagers.value] : [...saved.managers],
    rules: view.value === "rules" ? rules : structuredClone(toRaw(saved.rules)),
  };
  if (JSON.stringify(saved.managers) !== JSON.stringify(payload.managers)
      || Boolean(saved.rules.raid_defense_enabled) !== Boolean(payload.rules.raid_defense_enabled)) {
    const preview = await api("tenant_preview", payload);
    if (sequence !== selectionSequence || selected.value !== `${row.account}/${row.group_id}`) return;
    pendingTenant.value = { payload, confirmation: preview.confirmation, previous: saved.managers };
    return;
  }
  await api("tenant", payload);
  await reload();
  notice.value = "本群配置已保存";
}
async function previewRulesProvision() {
  const row = tenant.value;
  if (!row || selectedManagers.value.length !== 1) return;
  const sequence = selectionSequence;
  const payload = {
    account: row.account, group_id: row.group_id, version: row.version,
    manager: selectedManagers.value[0],
  };
  const preview = await api("rules_provision_preview", payload);
  if (sequence !== selectionSequence || selected.value !== `${row.account}/${row.group_id}`) return;
  pendingTenant.value = {
    payload, confirmation: preview.confirmation, previous: [],
    action: "rules_provision",
  };
}
async function resumeReview() {
  const row = tenant.value;
  if (!row || !window.confirm("确认已复核丢失的审核证据，并恢复本群后续自动审核？")) return;
  await api("review_resume", {account: row.account, group_id: row.group_id, version: row.version});
  await reload();
  notice.value = "后续自动审核已恢复，历史未决操作未重放";
}
async function saveLimits() {
  const s = state.value.settings;
  await api("limits", {
    version: s.version, paused: Boolean(s.paused),
  });
  await reload();
  notice.value = "服务状态已保存";
}
function membershipStatus(row: any): string {
  if (row.cleanup_epoch > row.cleanup_done) return "离群清理中";
  if (row.admission === "departed") return "已离群 · 工作数据已清理";
  if (row.admission === "rejected") {
    return row.leave_state === "accepted" ? "邀请者非群管理 · 已申请退群"
      : row.leave_state === "rejected" ? "邀请者非群管理 · 退群被拒绝"
      : "邀请者非群管理 · 退群结果待核对";
  }
  if (row.membership_pending) return "成员身份待核验 · 已停用";
  if (!row.present) return "目录暂未确认成员身份 · 已停用";
  if (row.admission === "pending") return "真实邀请来源及群管理身份待核验";
  return row.active ? (row.paused ? "本群已暂停" : row.rules_only ? "已开通 · 仅规则" : "已开通") : "待开通";
}
onMounted(() => run(reload));
onBeforeUnmount(() => { selectionSequence++; });
</script>

<template>
  <section class="open-service" aria-label="开放服务">
    <header>
      <h2><ShieldCheck :size="20" />{{ viewNames[view] }}</h2>
      <button type="button" title="刷新开放服务" :disabled="busy" @click="run(reload)"><RefreshCw :size="18" /></button>
    </header>
    <p v-if="error" role="alert" class="error">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <template v-if="state">
      <nav v-if="!props.view" class="local-views" aria-label="群管理功能">
        <button v-for="(name, id) in viewNames" :key="id" type="button"
          :aria-pressed="view === id" @click="localView = id">{{ name }}</button>
      </nav>
      <p v-if="state.settings.paused && view !== 'runtime'" class="capability" role="status">开放服务已暂停</p>
      <div v-show="view === 'runtime'">
      <ComponentRuntimePanel v-if="view === 'runtime'" :api="api" />
      <div class="runtime" role="status">
        <strong>{{ state.settings.paused ? "开放服务已暂停" : state.operating_count ? "开放服务运行中" : "开放服务已启用" }}</strong>
        <span>占用开通名额 {{ state.allocated_count }} / {{ state.group_limit }} 群</span>
        <span>正在运行 {{ state.operating_count }} 群</span>
        <span v-if="state.health">磁盘余量 {{ (state.health.disk_free_bytes / 1024 ** 3).toFixed(1) }} GiB</span>
        <span v-if="state.health?.capacity_paused" class="error">存储异常，自动暂停新增操作</span>
        <span v-else-if="state.health?.disk_warning" class="error">磁盘余量不足 2 GiB</span>
        <span v-for="q in state.queue_health" :key="q.account">
          <template v-if="state.accounts.some((a: any) => a.account === q.account && a.state === 'online')">
            消息待处理 {{ q.pending }} · 拒绝积压 {{ q.rejected }}
          </template>
          <template v-else>账号 {{ q.account }} 离线，暂无实时队列数据</template>
          <template v-if="q.review_groups.length"> · {{ q.review_groups.length }} 群审核已暂停待复核</template>
        </span>
        <span v-for="a in state.accounts" :key="a.instance_id">{{ getPlatformInstanceName({ type: "wangshangliao", id: a.instance_id, account_id: a.account, nickname: a.nickname }) }}<template v-if="a.nickname"> · {{ a.account }}</template> · {{ a.state }} · 已启用 {{ a.enabled_groups }} 群</span>
      </div>
      <div class="fields">
        <label class="check"><input v-model="state.settings.paused" type="checkbox" :true-value="1" :false-value="0" />暂停群聊开放服务</label>
      </div>
      <button type="button" :disabled="busy" @click="run(saveLimits)"><Save :size="16" />保存服务状态</button>
      </div>

      <div v-show="['groups', 'rules'].includes(view)" class="tenant-scope">
      <label>群聊<select v-model="selected" aria-label="群聊" :disabled="busy" @change="run(choose)">
        <option value="">选择群聊</option>
        <option v-for="g in selectableGroups" :key="`${g.account}/${g.group_id}`" :value="`${g.account}/${g.group_id}`">
          {{ g.name }} · {{ state.accounts.find((a: any) => a.account === g.account)?.nickname || g.account }} · {{ membershipStatus(g) }}
        </option>
      </select></label>
      <template v-if="tenant">
        <p class="capability" role="status">{{ membershipStatus(tenant) }}</p>
        <p class="capability" :class="{ error: tenant.native_capability?.state === 'missing' }">
          原生群管理权限：{{ tenant.native_role === 'GROUP_ROLE_MEMBER' || tenant.native_capability?.state === 'missing' ? '缺失，配置保留，处罚已暂停' : tenant.native_capability?.state === 'available' ? '已核验' : '待核验' }}
        </p>
      </template>
      </div>
      <div v-show="view === 'groups'">
      <template v-if="tenant">
        <label v-if="tenant.active" class="check"><input v-model="tenant.paused" type="checkbox" :true-value="1" :false-value="0" />暂停本群</label>
        <fieldset v-if="tenant.active || membersReady" class="member-grants">
          <legend>群管理员 · {{ selectedManagers.length }} / 20</legend>
          <label>查找群主或管理员<input v-model="memberSearch" type="search" placeholder="群昵称、旺商号或内部 UID" :disabled="!membersReady || busy" /></label>
          <div v-if="invalidManagers.length" class="confirmation" role="alert">
            <strong>以下旧授权已不符合群管理身份，请移除后保存：</strong>
            <label v-for="uid in invalidManagers" :key="uid" class="check">
              <input v-model="selectedManagers" type="checkbox" :value="uid" :disabled="busy" />
              <span>{{ members.find(m => m.id === uid)?.name || uid }} · 仅可移除</span>
            </label>
          </div>
          <div class="member-list">
            <label v-for="member in visibleManagers" :key="member.id" class="check">
              <input v-model="selectedManagers" type="checkbox" :value="member.id" :disabled="busy || !membersReady || (!selectedManagers.includes(member.id) && selectedManagers.length >= 20)" />
              <span>{{ member.name }} · {{ member.role === 'GROUP_ROLE_OWNER' ? '群主' : '管理员' }}<small v-if="member.account_id">旺商号 {{ member.account_id }}</small><small>内部 UID {{ member.id }}</small></span>
            </label>
            <p v-if="membersReady && !visibleManagers.length">没有符合条件的群主或管理员。</p>
          </div>
        </fieldset>
        <button v-if="tenant.active" type="button" :disabled="busy || Boolean(pendingTenant) || !membersReady || Boolean(invalidManagers.length)" @click="run(saveTenant)"><Save :size="16" />保存本群</button>
        <button v-else-if="membersReady" type="button"
          :disabled="busy || Boolean(pendingTenant) || selectedManagers.length !== 1 || Boolean(invalidManagers.length)"
          @click="run(previewRulesProvision)"><ShieldCheck :size="16" />预览规则开通</button>
        <div v-if="pendingTenant" role="alertdialog" aria-label="确认管理员变更" class="confirmation">
          <strong>{{ pendingTenant.action ? '确认规则开通' : '确认群配置变更' }} · {{ tenant.name }}</strong>
          <p>原管理员：{{ pendingTenant.previous.join('、') }}</p>
          <p>新管理员：{{ (pendingTenant.payload.managers || [pendingTenant.payload.manager]).join('、') || '无' }}</p>
          <p v-if="pendingTenant.action">仅开通群管规则，不授予财务权限</p>
          <div class="actions">
            <button type="button" :disabled="busy" @click="run(async () => {
              await api(pendingTenant.action || 'tenant', { ...pendingTenant.payload, confirmation: pendingTenant.confirmation });
              await reload(); notice = '群授权已确认';
            })"><ShieldCheck :size="16" />确认变更</button>
            <button type="button" :disabled="busy" @click="pendingTenant = null">取消</button>
          </div>
        </div>
        <button v-if="!tenant.active && tenant.admission === 'verified'" type="button" :disabled="busy || !tenant.present || tenant.membership_pending" @click="run(async () => {
          const result = await api('activation_code', { account: tenant.account, group_id: tenant.group_id });
          code = `认领 ${tenant.group_id} ${result.code}`;
        })"><KeyRound :size="16" />生成一次性开通码</button>
        <output v-if="code" class="activation">{{ code }}</output>
      </template>
      <p v-else class="capability">请选择要管理的群聊。</p>
      </div>
      <div v-if="view === 'rules' && pendingTenant && tenant" class="confirmation"
        role="alertdialog" aria-label="确认防袭群变更">
        <strong>{{ tenant.name }} · 防袭群{{ pendingTenant.payload.rules.raid_defense_enabled ? '开启' : '关闭' }}</strong>
        <div class="actions">
          <button type="button" :disabled="busy" @click="run(async () => {
            const draft = pendingTenant; pendingTenant = null;
            await api('tenant', { ...draft.payload, confirmation: draft.confirmation });
            await reload(); notice = '防袭群设置已确认';
          })"><ShieldCheck :size="16" />确认变更</button>
          <button type="button" :disabled="busy" @click="pendingTenant = null">取消</button>
        </div>
      </div>
      <div v-show="view === 'rules'">
      <template v-if="tenant?.active">
        <button v-if="state.queue_health?.some((q: any) => q.account === tenant.account && q.review_groups.includes(tenant.group_id))"
          type="button" :disabled="busy" @click="run(resumeReview)"><ShieldCheck :size="16" />复核并恢复审核</button>
        <div class="fields">
          <label class="check"><input v-model="tenant.rules.advertising" type="checkbox" />广告审核与递进禁言</label>
          <label class="check"><input v-model="tenant.rules.flood" type="checkbox" />防刷屏（图片和表情包合计10秒5张或30秒8张，直接禁言1分钟并撤回）</label>
          <label class="check"><input v-model="tenant.rules.raid_defense_enabled" type="checkbox" />防袭群</label>
          <label class="check"><input v-model="tenant.rules.video_whitelist_only" type="checkbox" />仅白名单成员可发视频</label>
          <label class="check"><input v-model="tenant.rules.recall_forward" type="checkbox" />撤回合并聊天记录（白名单除外）</label>
          <label class="check"><input v-model="tenant.rules.image_qr_recall" type="checkbox" />撤回二维码图片（本地识别）</label>
          <label class="check"><input v-model="tenant.rules.image_digits_recall" type="checkbox" />撤回含数字图片（也包括截图、时间、金额）</label>
          <label>广告审核关键词<textarea v-model="keywordText" rows="4" /></label>
        </div>
        <GroupRulesEditor :model-value="tenant.rules.custom_rules || []" :disabled="busy"
          @update:model-value="tenant.rules.custom_rules = $event" />
        <button type="button" :disabled="busy || !membersReady || Boolean(pendingTenant)" @click="run(saveTenant)"><Save :size="16" />保存规则</button>
        <RaidDefensePanel v-if="view === 'rules'"
          :key="`${tenant.account}/${tenant.group_id}/${tenant.version}`"
          :api="api" :account="tenant.account" :group="tenant.group_id"
          :tenant-version="tenant.version" :disabled="busy" />
        <WelcomePanel v-if="view === 'rules' && state.features?.group_welcome"
          :key="`${tenant.account}/${tenant.group_id}/${tenant.version}`"
          :api="api" :account="tenant.account" :group="tenant.group_id"
          :tenant-version="tenant.version" :disabled="busy" />
        <MemberWhitelistPanel v-if="view === 'rules'"
          :key="`${tenant.account}/${tenant.group_id}/${tenant.version}`"
          :api="api" :account="tenant.account" :group="tenant.group_id"
          :tenant-version="tenant.version" :disabled="busy" />
        <MemberBlacklistPanel v-if="view === 'rules'"
          :key="`${tenant.account}/${tenant.group_id}/${tenant.version}`"
          :api="blacklistApi" :account="tenant.account" :group="tenant.group_id"
          :tenant-version="tenant.version" :disabled="busy" />
        <RuleAutomationPanel v-if="view === 'rules'"
          :key="`${tenant.account}/${tenant.group_id}/${tenant.version}`"
          :api="api" :account="tenant.account" :group="tenant.group_id"
          :tenant-version="tenant.version" :disabled="busy" />
      </template>
      <p v-else class="capability">请选择已开通的群聊。</p>
      </div>
      <div v-show="view === 'audit'">
      <ul class="audit"><li v-for="a in state.audit" :key="a.id">{{ new Date(a.created * 1000).toLocaleString() }} · {{ a.actor }} · {{ a.action }}</li></ul>
      <p v-if="!state.audit.length" class="capability">暂无群管操作记录。</p>
      </div>
    </template>
  </section>
</template>

<style scoped>
.open-service { min-width: 0; }
header, h2, .actions, .runtime { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; }
header { justify-content: space-between; }
h2 { font-size: 16px; margin: 0; }
h3 { font-size: 16px; margin: 28px 0 12px; border-top: 1px solid #dce2e2; padding-top: 20px; }
.runtime { margin: 16px 0; padding: 12px 0; border-bottom: 1px solid #dce2e2; }
.runtime span { min-width: 0; max-width: 100%; overflow-wrap: anywhere; }
.tenant-scope { margin: 20px 0; padding-bottom: 16px; border-bottom: 1px solid #dce2e2; }
.capability { margin-top: 10px; font-size: 13px; }
.capability ul { padding-left: 20px; overflow-wrap: anywhere; }
.rule-outcomes { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 8px 12px; font-size: 13px; }
.rule-outcomes dt { color: #657676; }
.rule-outcomes dd { margin: 0; overflow-wrap: anywhere; }
.local-views { display: flex; gap: 8px; overflow-x: auto; margin: 16px 0; }
.local-views button { flex-shrink: 0; }
.local-views button[aria-pressed="true"] { border-color: #12786b; }
.fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; margin: 16px 0; }
label { display: flex; flex-direction: column; gap: 7px; min-width: 0; font-size: 14px; }
input, select, textarea { width: 100%; box-sizing: border-box; min-width: 0; font: inherit; padding: 9px; border: 1px solid #9daaaa; border-radius: 4px; background: #fff; color: #202828; }
.check { flex-direction: row; align-items: center; }
.check input { width: 18px; height: 18px; flex-shrink: 0; }
button { display: inline-flex; align-items: center; justify-content: center; gap: 7px; min-height: 36px; border: 1px solid #becaca; border-radius: 4px; padding: 7px 12px; color: #164d46; background: #eef5f3; cursor: pointer; white-space: normal; }
button:disabled { opacity: .5; cursor: default; }
.activation { display: block; overflow-wrap: anywhere; padding: 12px 0; user-select: all; }
.confirmation { border-left: 3px solid #12786b; padding: 12px; margin: 12px 0; overflow-wrap: anywhere; }
.member-grants { border: 0; padding: 12px 0; min-width: 0; }
.member-list { max-height: 240px; overflow: auto; padding: 8px 0; }
.member-list label { min-height: 40px; padding: 4px 0; }
.member-list span { overflow-wrap: anywhere; }
.member-list small { display: block; color: #657676; font-size: 12px; }
.error { color: #b52b35; overflow-wrap: anywhere; }
.audit { padding-left: 20px; font-size: 13px; overflow-wrap: anywhere; max-height: 280px; overflow: auto; }
* { letter-spacing: 0; }
@media (max-width: 600px) { .fields { grid-template-columns: minmax(0, 1fr); } }
</style>
