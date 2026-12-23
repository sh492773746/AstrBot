async () => {
  const version = NERTC.VERSION;
  if (!["5.6.30", "5.8.35"].includes(version)) throw Error("Unexpected RTC SDK");
  let phase = "tab capture", raw, client, stream, sender, receiver, timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(Error(`Timeout: ${phase}`)), 15000);
  });
  const bounded = op => Promise.race([op, timeout]);
  const video = document.createElement("video");
  video.muted = true;
  try {
    raw = await bounded(navigator.mediaDevices.getDisplayMedia({video:true, audio:false}));
    const [track] = raw.getVideoTracks();
    if (raw.getTracks().length !== 1 || track?.getSettings().displaySurface !== "browser") {
      throw Error("Expected one browser video track");
    }
    phase = "RTC stream initialization";
    client = NERTC.createClient({appkey:"offline-check-not-for-login", debug:false});
    stream = NERTC.createStream({
      client, uid:1, audio:false, video:false, screen:true, screenAudio:false,
      screenVideoSource:track,
    });
    await bounded(stream.init());
    const output = stream.getVideoTrack("screen");
    if (!stream.hasScreen() || stream.hasAudio() || stream.hasVideo() ||
        output?.readyState !== "live" || output.getSettings().displaySurface !== "browser") {
      throw Error("Unexpected SDK output tracks");
    }
    // Decode a second peer's RTP stream, not a local preview of the capture track.
    phase = "local WebRTC negotiation";
    sender = new RTCPeerConnection({iceServers:[]});
    receiver = new RTCPeerConnection({iceServers:[]});
    const incoming = new Promise(resolve => {
      receiver.ontrack = event => resolve(event.track);
    });
    sender.addTransceiver(output, {direction:"sendonly"});
    const signal = async (from, to, description) => {
      const gathered = new Promise(resolve => {
        from.onicecandidate = ({candidate}) => { if (!candidate) resolve(); };
      });
      await from.setLocalDescription(description);
      if (from.iceGatheringState !== "complete") await gathered;
      await to.setRemoteDescription(from.localDescription);
    };
    await bounded(signal(sender, receiver, await bounded(sender.createOffer())));
    await bounded(signal(receiver, sender, await bounded(receiver.createAnswer())));
    phase = "remote frame verification";
    const trackIn = await bounded(incoming);
    if (trackIn.kind !== "video" || receiver.getReceivers().length !== 1) {
      throw Error("Expected one remote video track");
    }
    video.srcObject = new MediaStream([trackIn]);
    await bounded(video.play());
    const canvas = document.createElement("canvas");
    canvas.width = 320;
    canvas.height = 180;
    const ctx = canvas.getContext("2d", {willReadFrequently:true});
    const sample = () => {
      ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
      return ctx.getImageData(0, 0, canvas.width, canvas.height).data;
    };
    const before = sample();
    await bounded(new Promise(resolve => setTimeout(resolve, 1250)));
    const after = sample();
    let changed = 0, cyan = 0, red = 0;
    for (let i = 0; i < before.length; i += 4) {
      if (Math.abs(before[i] - after[i]) > 55) changed++;
      if (after[i] < 110 && after[i+1] > 185 && after[i+2] > 185) cyan++;
      if (after[i] > 190 && after[i+1] < 120 && after[i+2] < 120) red++;
    }
    const stats = await bounded(receiver.getStats(trackIn));
    const inbound = [...stats.values()].find(s => s.type === "inbound-rtp" && s.kind === "video");
    if (receiver.connectionState !== "connected" || !(inbound?.framesDecoded >= 2) ||
        changed < 10 || cyan < 100 || red < 100) throw Error("Frozen or wrong source");
    return {version, transport:"local-webrtc", joined:false, framesDecoded:inbound.framesDecoded,
      width:video.videoWidth, height:video.videoHeight, changed,
      audio:stream.hasAudio(), camera:stream.hasVideo(), screen:stream.hasScreen()};
  } finally {
    video.srcObject = null;
    receiver?.close();
    sender?.close();
    raw?.getTracks().forEach(track => track.stop());
    stream?.destroy();
    clearTimeout(timer);
    if (client) await client.destroy();
  }
}
