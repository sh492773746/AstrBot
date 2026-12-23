// One isolated server tab in the authorized ARTWSLBOt workspace. Presence only.
async ({origin, confirm}) => {
  const report = {status:"scope_unverified", joined:false, clean:true, verifiedByReceiver:false};
  const group = "1459282", account = "43506527", action = "join_group_call";
  const uuid = value => typeof value === "string" &&
    /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(value);
  if (!isSecureContext || location.origin !== origin || location.protocol !== "https:" ||
      confirm !== true || globalThis.__wslParticipantAttempted) return report;
  globalThis.__wslParticipantAttempted = true;
  const api = async (path, body, key, timeout = 8000) => {
    const headers = {"X-Workspace":"wsl"};
    if (body) {
      // Use the portal's normal same-origin CSRF contract, never export a session.
      const csrf = document.cookie.split("; ").find(item => item.startsWith("wsl_csrf="));
      if (!csrf) throw Error();
      headers["X-CSRF-Token"] = csrf.slice("wsl_csrf=".length);
      headers["Content-Type"] = "application/json";
      if (key) headers["Idempotency-Key"] = key;
    }
    const response = await fetch(`/api/v1${path}`, {
      method:body ? "POST" : "GET", headers, credentials:"same-origin", mode:"same-origin",
      cache:"no-store", redirect:"error", referrerPolicy:"no-referrer",
      body:body ? JSON.stringify(body) : undefined, signal:AbortSignal.timeout(timeout),
    });
    if (!response.ok) throw Error();
    const result = await response.json();
    if (result.code !== 0) throw Error();
    return result.data;
  };
  const bounded = async (fn, ms) => {
    if (ms <= 0) throw Error();
    let timer;
    try {
      return await Promise.race([fn(), new Promise((_, reject) => {
        timer = setTimeout(() => reject(Error()), ms);
      })]);
    } finally { clearTimeout(timer); }
  };
  let client, admission, connected = false, lost = false;
  try {
    const [groups, accounts] = await Promise.all([api("/groups"), api("/accounts")]);
    const matches = groups.filter(g => g.platform === "wsl" && g.native_id === group && g.active === true);
    if (matches.length !== 1) return report;
    const binding = matches[0];
    if (!uuid(binding.group_id) || !uuid(binding.primary_account_id) ||
        !Number.isSafeInteger(binding.version) || binding.version < 1 ||
        !accounts.some(a => a.id === binding.primary_account_id && a.platform === "wsl" &&
          a.workspace === "wsl" && a.purpose === "management" && a.native_uid === account &&
          a.connection_enabled === true && a.auth_state === "authenticated")) return report;
    const base = `/groups/${binding.group_id}/group-call`;
    const eligible = view => view?.active === true && view.started_here === false &&
      view.actions?.[action] === true && !view.pending_start_id && !view.pending_close_id &&
      view.binding_version === binding.version && typeof view.join_target === "string" &&
      /^[0-9a-f]{64}$/.test(view.join_target) &&
      Math.abs(Date.now() - Date.parse(view.sampled_at)) < 15000;
    report.status = "join_unavailable";
    const first = await api(base);
    if (!eligible(first)) return report;
    report.status = "sdk_unavailable";
    if (NERTC.VERSION !== "5.8.35" || !NERTC.checkSystemRequirements()) return report;
    NERTC.Logger.setLogLevel(NERTC.Logger.NONE);
    report.status = "room_changed";
    if (!(await globalThis.confirmWslTestScope())) return report;
    const current = await api(base);
    if (!eligible(current) || current.join_target !== first.join_target) return report;

    report.status = "admission_unknown";
    admission = await api(`${base}/join`, {
      target_id:current.join_target, binding_version:binding.version, confirm:true,
    }, crypto.randomUUID(), 25000);
    const op = admission?.operation, media = admission?.media;
    const expires = Date.parse(op?.expires_at);
    if (op?.status === "failed") {
      report.status = "admission_rejected";
      return report;
    }
    if (op?.status !== "succeeded") return report;
    report.status = "admission_invalid";
    if (op.kind !== action || !uuid(op.id) || op.stage !== "admitted" ||
        op.result_code !== "native_group_call_admitted" || op.room_confirmed !== true ||
        !Number.isFinite(expires) || expires <= Date.now() + 4000 || expires > Date.now() + 48000 ||
        admission.screen_permit || typeof admission.browser_receipt !== "string" ||
        !/^[a-zA-Z0-9_-]{43}$/.test(admission.browser_receipt) ||
        media?.channel !== group || !Number.isSafeInteger(media.uid) || media.uid < 1 ||
        typeof media.app_key !== "string" || !/^[a-zA-Z0-9_-]{1,128}$/.test(media.app_key) ||
        typeof media.token !== "string" || !media.token || media.token.length > 16384) return report;
    const token = atob(media.token);
    media.token = "";
    if (!token.trim()) return report;
    report.status = "media_unknown";
    client = NERTC.createClient({appkey:media.app_key, debug:false});
    NERTC.Logger.setLogLevel(NERTC.Logger.NONE);
    client.on("connection-state-change", ({curState}) => {
      if (connected && curState !== "CONNECTED") lost = true;
    });
    await bounded(() => client.join({channelName:group, uid:media.uid, token}),
      Math.min(25000, expires - Date.now() - 3500));
    connected = true;
    const matchesChannel = () => {
      const info = client.getChannelInfo();
      return !lost && client.getConnectionState() === "CONNECTED" &&
        info?.channelName === group && String(info.uid) === String(media.uid);
    };
    report.status = "media_unverified";
    if (!matchesChannel() || Date.now() >= expires - 3000) return report;
    report.status = "receipt_unknown";
    const receipt = await api(`${base}/${op.id}/joined`, {
      browser_receipt:admission.browser_receipt,
    }, undefined, Math.min(8000, expires - Date.now() - 3000));
    admission.browser_receipt = "";
    const result = receipt?.operation;
    if (!matchesChannel() || result?.id !== op.id || result.kind !== action ||
        result.status !== "succeeded" || result.result_code !== "native_group_call_joined") return report;
    report.joined = true;
    report.status = "presence_interrupted";
    for (let i = 0; i < 2; i++) {
      await new Promise(resolve => setTimeout(resolve, 5000));
      if (!matchesChannel()) return report;
      const state = await api(`${base}/${op.id}/media-status`, undefined, undefined, 3000);
      if (state?.share_allowed !== false || !matchesChannel()) return report;
    }
    report.status = "presence_confirmed";
  } catch {
    // Unknown admissions and receipts must never trigger an automatic retry.
    if (report.status.endsWith("_unknown")) report.clean = false;
  } finally {
    if (typeof admission?.media?.token === "string") admission.media.token = "";
    if (typeof admission?.browser_receipt === "string") admission.browser_receipt = "";
    if (client) {
      if (connected) {
        try { await bounded(() => client.leave(), 2000); } catch { report.clean = false; }
      }
      try { await bounded(() => client.destroy(), 2000); } catch { report.clean = false; }
    }
  }
  return report;
}
