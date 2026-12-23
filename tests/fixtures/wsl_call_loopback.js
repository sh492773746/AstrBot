// Offline only. Keep the SDK screen stream, replace service signaling with local WebRTC.
() => {
  const sdk = window.NERTC;
  const client = sdk.createClient({appkey:"offline-check", debug:false});
  const sender = new RTCPeerConnection({iceServers:[]});
  const receiver = new RTCPeerConnection({iceServers:[]});
  const video = document.createElement("video");
  video.id = "receiver";
  video.muted = true;
  document.body.append(video);
  const incoming = new Promise(resolve => {
    receiver.ontrack = event => resolve(event.track);
  });
  const signal = async (from, to, description) => {
    const finished = new Promise(resolve => {
      from.onicecandidate = event => { if (!event.candidate) resolve(); };
    });
    await from.setLocalDescription(description);
    if (from.iceGatheringState !== "complete") await finished;
    await to.setRemoteDescription(from.localDescription);
  };
  let source;
  Object.assign(client, {
    join: async () => {},
    getConnectionState: () => "CONNECTED",
    getChannelInfo: () => ({channelName:"1459282", uid:1}),
    async publish(stream, kind) {
      if (kind !== "screen" || stream.hasAudio() || stream.hasVideo()) throw Error("wrong tracks");
      source = stream.getVideoTrack("screen");
      sender.addTransceiver(source, {direction:"sendonly"});
      await signal(sender, receiver, await sender.createOffer());
      await signal(receiver, sender, await receiver.createAnswer());
      video.srcObject = new MediaStream([await incoming]);
      await video.play();
    },
    unpublish: async () => { sender.close(); receiver.close(); },
    leave: async () => {},
  });
  window.NERTC = {...sdk, createClient: () => client};
  window.loopbackStopped = () => source.readyState === "ended" &&
    sender.connectionState === "closed" && receiver.connectionState === "closed";
  window.checkLoopback = async () => {
    if (!await hostCall.join({channel:"1459282", uid:1, appKey:"offline-check", token:"fixture"}))
      throw Error("local join");
    if (!await hostCall.share({mode:"webpage", until:Date.now()+3600000, duration:3600}))
      throw Error("local share");
    const canvas = document.createElement("canvas");
    canvas.width = 320;
    canvas.height = 180;
    const ctx = canvas.getContext("2d", {willReadFrequently:true});
    const sample = () => {
      ctx.drawImage(video, 0, 0, 320, 180);
      return ctx.getImageData(0, 0, 320, 180).data;
    };
    const first = sample();
    await new Promise(resolve => setTimeout(resolve, 2200));
    const second = sample();
    let changed = 0, light = 0, dark = 0;
    for (let i=0; i<second.length; i+=4) {
      if (second[i] > 225) light++;
      if (second[i] < 65) dark++;
      const y = Math.floor(i / (320 * 4));
      if (y >= 73 && y < 111 && Math.abs(first[i]-second[i]) > 75) changed++;
    }
    const stats = [...(await receiver.getStats()).values()];
    const inbound = stats.find(row => row.type === "inbound-rtp" && row.kind === "video");
    return {decoded:inbound.framesDecoded, size:[video.videoWidth,video.videoHeight],
      changed, contrast:Math.min(light, dark)};
  };
}
