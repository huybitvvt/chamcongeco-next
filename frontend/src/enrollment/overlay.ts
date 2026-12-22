/** Smooth 60 FPS Canvas overlay rendering and debounced check-in audio chime. */
import type { FaceLocation, TrackOverlay } from '../types/face'

export function interpolateLocation(from: FaceLocation, to: FaceLocation, alpha: number): FaceLocation {
  const t = Math.max(0, Math.min(1, alpha))
  return {
    top: from.top + (to.top - from.top) * t,
    right: from.right + (to.right - from.right) * t,
    bottom: from.bottom + (to.bottom - from.bottom) * t,
    left: from.left + (to.left - from.left) * t,
  }
}

export function interpolateTracks(previous: readonly TrackOverlay[], target: readonly TrackOverlay[], alpha: number): TrackOverlay[] {
  const byId = new Map(previous.map(track => [track.track_id, track]))
  return target.map(track => {
    const prev = byId.get(track.track_id)
    if (!prev) return track
    return { ...track, location: interpolateLocation(prev.location, track.location, alpha) }
  })
}

const COLORS: Record<TrackOverlay['status'], { stroke: string; bg: string; text: string }> = {
  confirmed: { stroke: '#24a148', bg: '#198038', text: '#ffffff' },
  cooldown: { stroke: '#6fdc8c', bg: '#236344', text: '#ffffff' },
  scanning: { stroke: '#a7f0ba', bg: '#163e2c', text: '#f4f7f5' },
  unknown: { stroke: '#f1c21b', bg: '#392512', text: '#ffffff' },
  spoof: { stroke: '#da1e28', bg: '#da1e28', text: '#ffffff' },
}

export function drawTrackOverlays(
  ctx: CanvasRenderingContext2D,
  tracks: readonly TrackOverlay[],
  frameWidth: number,
  frameHeight: number,
  canvasWidth: number,
  canvasHeight: number,
  mirrored: boolean,
) {
  ctx.clearRect(0, 0, canvasWidth, canvasHeight)
  if (!tracks.length || frameWidth <= 0 || frameHeight <= 0) return

  const scale = Math.min(canvasWidth / frameWidth, canvasHeight / frameHeight)
  const renderW = frameWidth * scale
  const renderH = frameHeight * scale
  const offsetX = (canvasWidth - renderW) / 2
  const offsetY = (canvasHeight - renderH) / 2

  ctx.textBaseline = 'middle'
  ctx.font = '600 13px Inter, "Segoe UI", sans-serif'

  for (const track of tracks) {
    const palette = COLORS[track.status]
    const x1Raw = track.location.left * scale
    const x2Raw = track.location.right * scale
    const x = mirrored ? offsetX + (renderW - x2Raw) : offsetX + x1Raw
    const y = offsetY + track.location.top * scale
    const w = Math.max(20, (track.location.right - track.location.left) * scale)
    const h = Math.max(20, (track.location.bottom - track.location.top) * scale)

    // Crisp corner-accented bounding box (Carbon geometric style).
    ctx.strokeStyle = palette.stroke
    ctx.lineWidth = track.status === 'confirmed' || track.status === 'spoof' ? 3 : 2
    ctx.strokeRect(x, y, w, h)

    // Consensus progress bar along bottom edge while scanning.
    if (track.status === 'scanning' && track.frames_required > 0) {
      const ratio = Math.max(0.08, Math.min(1, track.frames_collected / track.frames_required))
      ctx.fillStyle = 'rgba(22, 62, 44, 0.7)'
      ctx.fillRect(x, y + h - 5, w, 5)
      ctx.fillStyle = '#42be65'
      ctx.fillRect(x, y + h - 5, w * ratio, 5)
    }

    // Label pill above box (falls inside top if near upper edge).
    const parts = [track.name]
    if (track.is_masked) parts.push('Khẩu trang')
    else if (track.status === 'scanning' && track.quality_hint) parts.push(track.quality_hint)
    const label = parts.join(' · ')
    const textWidth = ctx.measureText(label).width
    const pillW = Math.min(canvasWidth - 8, textWidth + 16)
    const pillH = 24
    const pillX = Math.max(4, Math.min(canvasWidth - pillW - 4, x))
    const pillY = y >= pillH + 6 ? y - pillH - 4 : y + 4

    ctx.fillStyle = palette.bg
    ctx.fillRect(pillX, pillY, pillW, pillH)
    ctx.fillStyle = palette.text
    ctx.fillText(label, pillX + 8, pillY + pillH / 2, pillW - 16)
  }
}

let audioCtx: AudioContext | null = null
let lastChimeAt = 0

export function playCheckinChime() {
  const now = performance.now()
  if (now - lastChimeAt < 350) return
  lastChimeAt = now
  try {
    const AudioCtor = window.AudioContext || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext
    if (!AudioCtor) return
    audioCtx ??= new AudioCtor()
    if (audioCtx.state === 'suspended') void audioCtx.resume()
    const osc = audioCtx.createOscillator()
    const gain = audioCtx.createGain()
    osc.type = 'sine'
    osc.frequency.setValueAtTime(880, audioCtx.currentTime)
    osc.frequency.setValueAtTime(1174.66, audioCtx.currentTime + 0.06)
    gain.gain.setValueAtTime(0.08, audioCtx.currentTime)
    gain.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime + 0.18)
    osc.connect(gain)
    gain.connect(audioCtx.destination)
    osc.start()
    osc.stop(audioCtx.currentTime + 0.19)
  } catch { /* Audio cue is optional and must never interrupt recognition. */ }
}
