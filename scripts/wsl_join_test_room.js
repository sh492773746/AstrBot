// Only run in the isolated server browser with a trusted application-issued grant.
async grant => {
  const now = Date.now();
  const required = ["appKey", "userUuid", "roomToken", "roomUuid", "role"];
  if (grant?.account !== "43506527" || grant.group !== "1459282" || grant.canShare !== true ||
      !Number.isSafeInteger(grant.issuedAtMs) || !Number.isSafeInteger(grant.expiresAtMs) ||
      grant.issuedAtMs > now || grant.issuedAtMs < now - 60000 ||
      grant.expiresAtMs <= now + 30000 || grant.expiresAtMs > grant.issuedAtMs + 300000 ||
      required.some(k => typeof grant[k] !== "string" || !grant[k].trim()) ||
      [grant.group, "64031167010"].includes(grant.roomUuid.trim()) ||
      (grant.password !== undefined && typeof grant.password !== "string")) {
    return {status:"grant_invalid", clean:true};
  }
  const Room = Neroom.default || Neroom;
  const kit = new Room({debug:false, eventTracking:false});
  const deadline = Math.min(now + 45000, grant.expiresAtMs - 5000);
  let room, rtc, loggedIn = false, joined = false, sharing = false, ended = false;
  const report = {status:"initializing", clean:true, verifiedByReceiver:false};
  const step = async (name, action, cleanup = false) => {
    const ms = cleanup ? 1800 : Math.min(8000, deadline - Date.now());
    if (!cleanup && (ended || ms <= 0)) throw Error("inactive");
    if (!cleanup) report.status = `${name}_unknown`;
    let timer;
    try {
      const result = await Promise.race([action(), new Promise((_,reject) => {
        timer = setTimeout(() => reject(Error("timeout")), ms);
      })]);
      if (result?.code !== 0) {
        if (!cleanup && Number.isInteger(result?.code)) {
          report.status = `${name}_rejected`;
          report.code = result.code;
        }
        throw Error("not accepted");
      }
      return result.data;
    } catch {
      if (cleanup) report.clean = false;
      else throw Error("stopped");
    } finally {
      clearTimeout(timer);
    }
  };
  try {
    await step("initialize", () => kit.initialize({
      appKey:grant.appKey, debug:false, eventTracking:false,
    }));
    if (kit.sdkVersions.roomKitVersion !== "1.31.5") {
      report.status = "version_mismatch";
      return report;
    }
    await step("login", () => kit.authService.login(grant.userUuid, grant.roomToken));
    loggedIn = true;
    room = await step("join_room", () => kit.roomService.joinRoom({
      roomUuid:grant.roomUuid, role:grant.role, userName:"小满 · 画面测试",
      initialProperties:{}, ...(grant.password ? {password:grant.password} : {}),
    }, {}));
    const active = () => !ended && Date.now() < deadline &&
      room?.roomUuid === grant.roomUuid && room.localMember?.uuid === grant.userUuid &&
      room.localMember.role?.name === grant.role &&
      room.remoteMembers?.some(m => m.isInRtcChannel === true && m.uuid && m.uuid !== grant.userUuid) &&
      !room.remoteMembers.some(m => m.isSharingScreen) &&
      room.localMember.isAudioOn === false && room.localMember.isVideoOn === false &&
      room.localMember.isSharingSystemAudio === false && room.isCloudRecording === false;
    report.status = "room_not_eligible";
    if (!active() || !room.rtcController || room.rtcController.getScreenSharingUserUuid()) return report;
    const stop = () => { ended = true; };
    room.addRoomListener({onRoomEnded:stop, onRtcChannelError:stop, onRtcChannelDisconnect:stop});
    rtc = room.rtcController;
    await step("join_rtc", () => rtc.joinRtcChannel());
    joined = true;
    report.status = "share_blocked";
    if (!active() || !room.localMember.isInRtcChannel || rtc.getScreenSharingUserUuid() ||
        deadline - Date.now() < 10000) return report;
    await step("share", () => rtc.startScreenShare());
    sharing = true;
    const until = Math.min(Date.now() + 15000, deadline);
    report.status = "share_interrupted";
    while (Date.now() < until) {
      if (!active() || !room.localMember.isInRtcChannel || !room.localMember.isSharingScreen) return report;
      await new Promise(resolve => setTimeout(resolve, 250));
    }
    if (active() && room.localMember.isSharingScreen) report.status = "share_accepted";
  } catch {
    if (report.status.endsWith("_unknown")) report.clean = false;
  } finally {
    if (sharing) await step("stop", () => rtc.stopScreenShare(), true);
    if (joined) await step("leave_rtc", () => rtc.leaveRtcChannel(), true);
    if (room) await step("leave_room", () => room.leaveRoom(), true);
    if (loggedIn) await step("logout", () => kit.authService.logout(), true);
    await step("release", () => kit.release(), true);
  }
  return report;
}
