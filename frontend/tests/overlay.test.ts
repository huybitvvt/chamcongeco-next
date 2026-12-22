import { describe, expect, test } from 'bun:test'
import { drawTrackOverlays, interpolateLocation, interpolateTracks } from '../src/enrollment/overlay'
import type { TrackOverlay } from '../src/types/face'

function makeTrack(id: number, left: number, status: TrackOverlay['status'] = 'confirmed'): TrackOverlay {
  return {
    track_id: id,
    location: { top: 100, right: left + 100, bottom: 200, left },
    status,
    employee_id: status === 'confirmed' ? `emp_${id}` : null,
    name: status === 'confirmed' ? `Nhân viên ${id}` : 'Đang nhận diện…',
    action: status === 'confirmed' ? 'in' : null,
    occurred_at: status === 'confirmed' ? '2026-11-14T01:00:00Z' : null,
    confidence: 0.94,
    is_masked: id % 2 === 0,
    quality_hint: null,
    frames_collected: 2,
    frames_required: 2,
  }
}

describe('group overlay helpers', () => {
  test('interpolates bounding boxes smoothly and clamps alpha', () => {
    const mid = interpolateLocation({ top: 0, right: 100, bottom: 100, left: 0 }, { top: 20, right: 140, bottom: 120, left: 40 }, 0.5)
    expect(mid).toEqual({ top: 10, right: 120, bottom: 110, left: 20 })
    const clamped = interpolateLocation({ top: 0, right: 100, bottom: 100, left: 0 }, { top: 20, right: 140, bottom: 120, left: 40 }, 2)
    expect(clamped).toEqual({ top: 20, right: 140, bottom: 120, left: 40 })
  })

  test('interpolates matching track IDs and preserves newly spawned tracks', () => {
    const prev = [makeTrack(1, 50), makeTrack(2, 200)]
    const next = [makeTrack(1, 90), makeTrack(3, 400, 'scanning')]
    const out = interpolateTracks(prev, next, 0.5)
    expect(out[0].location.left).toBe(70)
    expect(out[1].track_id).toBe(3)
    expect(out[1].location.left).toBe(400)
  })

  test('draws 10 simultaneous tracks cleanly onto canvas context', () => {
    const strokes: number[][] = []
    const texts: string[] = []
    const ctx = {
      clearRect: () => {},
      strokeRect: (...args: number[]) => { strokes.push(args) },
      fillRect: () => {},
      fillText: (text: string) => { texts.push(text) },
      measureText: (text: string) => ({ width: text.length * 7 }),
      strokeStyle: '',
      fillStyle: '',
      lineWidth: 1,
      textBaseline: 'middle',
      font: '',
    } as unknown as CanvasRenderingContext2D

    const tenTracks = Array.from({ length: 10 }, (_, idx) => makeTrack(idx + 1, 20 + idx * 120, idx === 9 ? 'scanning' : 'confirmed'))
    drawTrackOverlays(ctx, tenTracks, 1280, 720, 1280, 720, true)
    expect(strokes.length).toBe(10)
    expect(texts.length).toBe(10)
    expect(texts.some(label => label.includes('Khẩu trang'))).toBe(true)
  })
})
