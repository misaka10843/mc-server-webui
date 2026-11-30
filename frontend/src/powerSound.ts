import connecting from "./assets/power/connecting.mp3"
import error from "./assets/power/error.mp3"
import complete from "./assets/power/complete.mp3"

const sounds = { connecting, error, complete }
type Cue = keyof typeof sounds

export function powerSound() {
  let context: AudioContext | undefined
  let source: AudioBufferSourceNode | undefined
  let generation = 0
  const buffers = new Map<Cue, Promise<AudioBuffer>>()

  function stop() {
    generation++
    source?.stop()
    source = undefined
  }

  function unlock() {
    if (!window.AudioContext) return
    context ??= new AudioContext()
    void context.resume().catch(() => {})
  }

  async function play(cue: Cue) {
    stop()
    const audio = context
    if (!audio) return
    const request = generation
    try {
      let buffer = buffers.get(cue)
      if (!buffer) {
        buffer = fetch(sounds[cue]).then(response => {
          if (!response.ok) throw new Error("Unable to load power sound")
          return response.arrayBuffer()
        }).then(data => audio.decodeAudioData(data))
        buffers.set(cue, buffer)
      }
      const decoded = await buffer
      if (request !== generation || audio.state !== "running") return
      const node = audio.createBufferSource()
      const gain = audio.createGain()
      gain.gain.value = .32
      node.buffer = decoded
      node.loop = cue === "connecting"
      node.connect(gain).connect(audio.destination)
      node.onended = () => { node.disconnect(); gain.disconnect(); if (source === node) source = undefined }
      source = node
      node.start()
    } catch {
      buffers.delete(cue)
    }
  }

  return { unlock, play, stop, close() { stop(); if (context) void context.close() } }
}
