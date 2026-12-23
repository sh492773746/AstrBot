// Only the temporary RTC admission for the verified, newly created room.
async (group = "1459282") => {
  if (!isSecureContext || location.origin !== "https://wsl-test.invalid" ||
      typeof group !== "string" || !/^[1-9][0-9]{0,9}$/.test(group) ||
      NERTC.VERSION !== "5.8.35" || !NERTC.checkSystemRequirements() || globalThis.hostCall) {
    return false;
  }
  NERTC.Logger.setLogLevel(NERTC.Logger.NONE);
  let client, uid, connected = false, lost = false, peer = false;
  let screen, track, timer, sharing = false, publishAttempted = false, denied = false;
  let draws = 0;
  const active = () => {
    if (!client || lost || !connected || client.getConnectionState() !== "CONNECTED") return false;
    const info = client.getChannelInfo();
    return info?.channelName === group && String(info.uid) === String(uid);
  };
  // Only render this isolated browser canvas. No display, microphone or camera permissions.
  const render = (mode, until, duration) => {
    if (!["clock", "countdown", "webpage"].includes(mode) || !Number.isFinite(until) ||
        (mode === "webpage" && (!Number.isFinite(duration) || duration < 1))) throw Error("screen");
    const canvas = document.createElement("canvas");
    const scale = mode === "webpage" ? 0.75 : 1;
    canvas.width = 1280 * scale;
    canvas.height = 720 * scale;
    const ctx = canvas.getContext("2d", {alpha:false});
    ctx.scale(scale, scale);
    const clock = new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Shanghai", hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit",
    });
    const draw = () => {
      const now = Date.now();
      const left = Math.max(0, Math.ceil((until - now) / 1000));
      const durationText = [Math.floor(left / 3600), Math.floor(left / 60) % 60, left % 60]
        .map(value => String(value).padStart(2, "0")).join(":");
      if (mode === "webpage") {
        const progress = Math.min(1, Math.max(0, (until - now) / (duration * 1000)));
        ctx.fillStyle = "#edf2f0";
        ctx.fillRect(0, 0, 1280, 720);
        ctx.fillStyle = "#18302e";
        ctx.fillRect(0, 0, 1280, 92);
        ctx.textAlign = "left";
        ctx.fillStyle = "#ffffff";
        ctx.font = "600 30px sans-serif";
        ctx.fillText("群通话 · 动态画面", 64, 58);
        ctx.fillStyle = "#bfe6d8";
        ctx.textAlign = "right";
        ctx.font = "500 22px sans-serif";
        ctx.fillText("服务器轻量共享", 1216, 55);
        ctx.textAlign = "left";
        ctx.fillStyle = "#ffffff";
        ctx.fillRect(64, 132, 1152, 500);
        ctx.fillStyle = "#51615e";
        ctx.font = "500 24px sans-serif";
        ctx.fillText("实时状态", 112, 205);
        ctx.fillStyle = "#21866c";
        ctx.beginPath();
        ctx.arc(112, 254, 8, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = "#18302e";
        ctx.font = "600 26px sans-serif";
        ctx.fillText("通话进行中", 136, 263);
        ctx.textAlign = "center";
        ctx.fillStyle = "#18302e";
        ctx.font = "700 128px monospace";
        ctx.fillText(clock.format(now), 640, 430);
        ctx.fillStyle = "#51615e";
        ctx.font = "500 22px sans-serif";
        ctx.fillText("北京时间 UTC+8", 640, 478);
        ctx.textAlign = "left";
        ctx.fillStyle = "#73817e";
        ctx.font = "500 22px sans-serif";
        ctx.fillText("距自动结束", 112, 560);
        ctx.textAlign = "right";
        ctx.fillStyle = "#18302e";
        ctx.font = "600 24px monospace";
        ctx.fillText(durationText, 1168, 562);
        ctx.fillStyle = "#dfe8e4";
        ctx.fillRect(112, 586, 1056, 8);
        ctx.fillStyle = "#21866c";
        ctx.fillRect(112, 586, 1056 * progress, 8);
        draws++;
        return;
      }
      ctx.fillStyle = "#101e21";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.textAlign = "center";
      ctx.fillStyle = "#77ddbe";
      ctx.font = "500 42px sans-serif";
      ctx.fillText(mode === "clock" ? "北京时间  UTC+8" : "通话剩余时间", 640, 215);
      ctx.fillStyle = "#ffffff";
      ctx.font = "bold 186px monospace";
      ctx.fillText(mode === "clock" ? clock.format(now) : durationText, 640, 445);
      draws++;
    };
    const frameRate = mode === "webpage" ? 2 : 4;
    const source = canvas.captureStream(frameRate).getVideoTracks()[0];
    // At low frame rates an unhinted camera encoder can downscale text to 180p.
    source.contentHint = "text";
    draw();
    timer = setInterval(draw, 1000 / frameRate);
    return source;
  };
  const sharingLive = () => sharing && !denied && track?.readyState === "live";
  globalThis.hostCall = {
    async join(media) {
      if (client || media?.channel !== group || !Number.isSafeInteger(media.uid) ||
          media.uid < 1 || typeof media.token !== "string" || !media.token ||
          typeof media.appKey !== "string" || !/^[a-zA-Z0-9_-]{1,128}$/.test(media.appKey)) return false;
      uid = media.uid;
      client = NERTC.createClient({appkey:media.appKey, debug:false});
      NERTC.Logger.setLogLevel(NERTC.Logger.NONE);
      client.on("connection-state-change", ({curState}) => {
        if (connected && curState !== "CONNECTED") lost = true;
      });
      client.on("peer-online", () => { peer = true; });
      client.on("stream-added", () => { peer = true; });
      client.on("error", type => {
        if (type === "no-publish-screen-permission") denied = true;
      });
      try {
        await client.join({channelName:media.channel, uid, token:media.token});
        connected = true;
        return active();
      } finally {
        media.token = "";
      }
    },
    async share({mode, until, duration}) {
      if (!active() || screen || denied) return false;
      track = render(mode, until, duration);
      screen = NERTC.createStream({
        client, uid, audio:false, video:false, screen:true, screenAudio:false, screenVideoSource:track,
      });
      await screen.init();
      if (!screen.hasScreen() || screen.hasAudio() || screen.hasAudioSlave() || screen.hasVideo() ||
          screen.getVideoTrack("screen") !== track || !active()) return false;
      publishAttempted = true;
      await client.publish(screen, "screen");
      sharing = true;
      return sharingLive();
    },
    state() { return {active:active(), peer, ...(screen ? {sharing:sharingLive()} : {})}; },
    async stats() {
      if (!active() || !sharingLive()) return null;
      const [screens, session] = await Promise.all([
        client.getLocalVideoStats("screen"), client.getSessionStats(),
      ]);
      const sent = screens.find(row => row.SendFrameRate > 0) || screens[0];
      return {
        draws, bytes: session.SendBytes,
        width: sent?.SendResolutionWidth || 0, height: sent?.SendResolutionHeight || 0,
        fps: sent?.SendFrameRate || 0, kbps: sent?.SendBitrate || 0,
      };
    },
    async leave() {
      if (!client) return;
      clearInterval(timer);
      track?.stop();
      try {
        if (sharing || publishAttempted) await client.unpublish(screen, "screen");
        if (connected) await client.leave();
      } finally {
        sharing = false;
        publishAttempted = false;
        screen?.destroy();
        connected = false;
        await client.destroy();
      }
    },
  };
  return true;
}
