import { createApp, h } from "vue";
import GroupCallPanel from "../../plugin-pages/wangshangliao/GroupCallPanel.vue";
import "../../plugin-pages/wangshangliao/style.css";

const bridge = {
  async apiGet(_endpoint: string, params: Record<string, string>) {
    if (params.operation === "groups") {
      return {
        groups: [
          { id: "1459282", name: "测试群", role: "GROUP_ROLE_ADMIN" },
          { id: "1517858", name: "测试群二", role: "GROUP_ROLE_OWNER" },
        ],
      };
    }
    return {
      group_id: params.group_id,
      active_group_id: "",
      state: "inactive",
      seconds: 0,
      screen: "none",
      started_at: null,
      ends_at: null,
      remaining_seconds: 0,
      sharing: false,
      cleanup: "",
      peer_observed: false,
      run_id: "",
    };
  },
  async apiPost() {
    return {
      confirmation: "fixture-confirmation-only",
      group_name: "测试群",
      account_name: "小满",
      minutes: 60,
      screen: "none",
    };
  },
};

createApp({
  render: () =>
    h(GroupCallPanel, {
      botId: "wangshangliao_f79c5b81",
      groupId: "1459282",
      locale: "zh-CN",
      bridge,
    }),
}).mount("#app");
