/**
 * An AudioWorklet processor that hands the microphone's raw samples to the page.
 *
 * It runs on the audio thread, where the browser delivers 128 samples at a time. Sending
 * every one of those small blocks to the page would mean hundreds of messages a second,
 * so the processor collects about 20 ms of audio and sends it as one Float32Array.
 * Several channels are averaged into one, because the Whisper server wants mono.
 */
class PcmForwarder extends AudioWorkletProcessor {
  constructor() {
    super();
    // `sampleRate` is a global of the worklet scope: the rate of the AudioContext.
    this.size = Math.max(128, Math.round(sampleRate / 50));
    this.block = new Float32Array(this.size);
    this.used = 0;
  }

  /**
   * Called by the browser for every block of audio. Returns true to stay alive while
   * no audio arrives, for example while the microphone is muted.
   */
  process(inputs) {
    const channels = inputs[0];
    if (!channels || channels.length === 0 || !channels[0] || channels[0].length === 0) return true;
    const frames = channels[0].length;
    for (let i = 0; i < frames; i++) {
      let sample = 0;
      for (let c = 0; c < channels.length; c++) sample += channels[c][i];
      this.block[this.used++] = sample / channels.length;
      if (this.used === this.size) {
        const full = this.block;
        this.port.postMessage(full, [full.buffer]);
        this.block = new Float32Array(this.size);
        this.used = 0;
      }
    }
    return true;
  }
}

registerProcessor("jevacation-pcm", PcmForwarder);
