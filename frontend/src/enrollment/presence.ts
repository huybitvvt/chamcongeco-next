import { VisionTracker } from './tracker'

// Motion can wake the server even when a mask or an oblique face confuses
// the local detector. Never use this signal to identify someone or grant a punch.
export function sceneChanged(previous: Uint8ClampedArray | undefined, next: Uint8ClampedArray) {
  if (!previous || previous.length !== next.length) return false
  let changed = 0
  const limit = next.length / 4 * 0.01
  for (let i = 0; i < next.length; i += 4) {
    const delta = next[i] + 2 * next[i + 1] + next[i + 2]
      - previous[i] - 2 * previous[i + 1] - previous[i + 2]
    if (Math.abs(delta) > 96 && ++changed >= limit) return true
  }
  return false
}

export class PresenceGate {
  private tracker?: VisionTracker
  private context?: CanvasRenderingContext2D | null
  private previous?: Uint8ClampedArray
  private busy = false
  private failed = false
  private ready = false
  private closed = false
  private sampleAt = 0
  private wakeUntil = 0
  private lastSent = -Infinity
  private readonly probeMs: number

  constructor(probeMs = 15_000) { this.probeMs = probeMs }

  // Motion stays responsive while the model loads or if the worker fails.
  private checkMotion(video: HTMLVideoElement, now: number) {
    if (this.context === null) return
    try {
      if (!this.context) {
        const canvas = document.createElement('canvas')
        canvas.width = 64
        canvas.height = 36
        this.context = canvas.getContext('2d', { willReadFrequently: true })
        if (!this.context) return
      }
      this.context.drawImage(video, 0, 0, 64, 36)
      const pixels = this.context.getImageData(0, 0, 64, 36).data
      if (sceneChanged(this.previous, pixels)) this.wakeUntil = now + 1000
      this.previous = pixels
    } catch {
      this.context = null
    }
  }

  private async sample(video: HTMLVideoElement) {
    this.busy = true
    try {
      if (!this.tracker) {
        this.tracker = new VisionTracker()
        await this.tracker.initializePresence()
      }
      if (this.closed || !video.videoWidth) return
      const width = Math.min(video.videoWidth, 480)
      const bitmap = await createImageBitmap(video, {
        resizeWidth: width, resizeHeight: Math.max(1, Math.round(width * video.videoHeight / video.videoWidth)),
      })
      const tracker = this.tracker
      if (this.closed || !tracker) { bitmap.close(); return }
      const frame = await tracker.analyze(bitmap, performance.now())
      if (this.closed) return
      this.ready = true
      if (frame.faceCount > 0) this.wakeUntil = performance.now() + 1000
    } catch {
      this.failed = true
      this.tracker?.close()
      this.tracker = undefined
    } finally {
      this.busy = false
    }
  }

  shouldSend(video: HTMLVideoElement, active: boolean, now = performance.now()) {
    if (this.closed || !video.videoWidth || video.readyState < 2) return false
    if (!active && now >= this.sampleAt) {
      this.sampleAt = now + 240
      this.checkMotion(video, now)
      if (!this.failed && !this.busy) void this.sample(video)
    }
    const interval = active || now < this.wakeUntil ? 167
      : this.ready && !this.failed ? this.probeMs : 1000
    if (now - this.lastSent < interval) return false
    this.lastSent = now
    return true
  }

  close() {
    this.closed = true
    this.tracker?.close()
    this.tracker = undefined
    this.previous = undefined
    this.context = undefined
  }
}
