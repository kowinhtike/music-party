// PartyPlayer — AudioWorkletProcessor used only in secure contexts (https or
// localhost). The main thread posts {playAt, pcm:Float32Array} (playAt in
// AudioContext seconds); process() copies the exact samples to the output when
// currentTime reaches each chunk's playAt, and reports played/late counters.
// On plain http LAN pages this file is not used (see app.js "buffers" mode).
class PartyPlayer extends AudioWorkletProcessor {
  constructor() {
    super();
    this.queue = [];
    this.played = 0;
    this.late = 0;
    this.lastReport = 0;
    this.port.onmessage = (e) => {
      const { playAt, pcm } = e.data;
      // float32 PCM is already in [-1, 1]; legacy int16 fallback kept just in case
      const data = pcm instanceof Float32Array ? pcm : Float32Array.from(pcm, (v) => v / 32768);
      const dur = data.length / 2 / sampleRate;
      this.queue.push({ playAt, data, dur, started: false });
      if (this.queue.length > 300) this.queue.splice(0, this.queue.length - 300);
    };
  }

  process(inputs, outputs) {
    const out = outputs[0];
    const left = out[0];
    const right = out[1] || out[0];
    const n = left.length;
    const sr = sampleRate;
    const t0 = currentTime;
    const q = this.queue;

    for (let i = 0; i < n; i++) {
      const t = t0 + i / sr;
      while (q.length && t >= q[0].playAt + q[0].dur) q.shift();
      if (q.length && t >= q[0].playAt) {
        const c = q[0];
        if (!c.started) {
          c.started = true;
          this.played++;
          if (t - c.playAt > 0.05) this.late++;
        }
        const idx = Math.floor((t - c.playAt) * sr) * 2;
        if (idx + 1 < c.data.length) {
          left[i] = c.data[idx];
          right[i] = c.data[idx + 1];
        } else {
          left[i] = 0;
          right[i] = 0;
        }
      } else {
        left[i] = 0;
        right[i] = 0;
      }
    }

    if (t0 - this.lastReport > 0.5) {
      this.lastReport = t0;
      this.port.postMessage({ type: "stats", played: this.played, late: this.late, queued: q.length });
    }
    return true;
  }
}

registerProcessor("party-player", PartyPlayer);
