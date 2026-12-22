import { useCallback, useEffect, useRef, useState } from 'react'
import { configureCamera } from '../enrollment/camera'
import { playCheckinChime } from '../enrollment/overlay'
import {
  ApiError,
  buildWebSocketUrl,
  closeKioskSession,
  createKioskSession,
  fetchCameraSnapshot,
  getAccessKey,
  sendKioskFrame,
} from '../services/api'
import type {
  CameraState,
  GateDirection,
  GroupAttendanceEvent,
  GroupFrameMetrics,
  GroupFrameResult,
  LivenessMode,
  TrackOverlay,
} from '../types/face'

export type TransportMode = 'idle' | 'websocket' | 'http-stream' | 'rtsp-ws' | 'rtsp-poll'

type WsMessage =
  | { type: 'ready' }
  | { type: 'ping' }
  | { type: 'pong' }
  | { type: 'error'; detail?: string }
  | GroupFrameResult

interface UseGroupAttendanceOptions {
  enabled: boolean
  onEvents: (events: GroupAttendanceEvent[]) => void
}

const EMPTY_METRICS: GroupFrameMetrics = {
  detect_ms: 0,
  batch_ms: 0,
  total_ms: 0,
  fps: 0,
  active_tracks: 0,
  batch_size: 0,
}

export function useGroupAttendance({ enabled, onEvents }: UseGroupAttendanceOptions) {
  const videoRef = useRef<HTMLVideoElement>(null)
  const streamRef = useRef<MediaStream | null>(null)
  const wsRef = useRef<WebSocket | null>(null)
  const sessionIdRef = useRef<string | null>(null)
  const controllerRef = useRef<AbortController | null>(null)
  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const generationRef = useRef(0)
  const activeUntilRef = useRef(0)
  const onEventsRef = useRef(onEvents)
  const soundRef = useRef(true)

  const [source, setSource] = useState<string>('browser')
  const [videoDevices, setVideoDevices] = useState<Array<{ deviceId: string; label: string }>>([])
  const [direction, setDirection] = useState<GateDirection>('auto')
  const [livenessMode, setLivenessMode] = useState<LivenessMode>('crowd_balanced')
  const [soundEnabled, setSoundEnabled] = useState(true)
  const [cameraState, setCameraState] = useState<CameraState>('idle')
  const [transport, setTransport] = useState<TransportMode>('idle')
  const [tracks, setTracks] = useState<TrackOverlay[]>([])
  const [recentEvents, setRecentEvents] = useState<GroupAttendanceEvent[]>([])
  const [metrics, setMetrics] = useState<GroupFrameMetrics>(EMPTY_METRICS)
  const [frameSize, setFrameSize] = useState({ width: 1280, height: 720 })
  const [rtspPreviewUrl, setRtspPreviewUrl] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => { onEventsRef.current = onEvents }, [onEvents])
  useEffect(() => { soundRef.current = soundEnabled }, [soundEnabled])

  const refreshDevices = useCallback(async () => {
    if (!navigator.mediaDevices?.enumerateDevices) return
    try {
      const devices = await navigator.mediaDevices.enumerateDevices()
      const cams = devices
        .filter(d => d.kind === 'videoinput' && d.deviceId)
        .map((d, idx) => ({
          deviceId: d.deviceId,
          label: d.label.trim() || `Camera thiết bị ${idx + 1}`,
        }))
      setVideoDevices(cams)
    } catch { /* Ignore if browser restricts enumeration before permission. */ }
  }, [])

  useEffect(() => {
    let cancelled = false
    const syncDevices = async () => {
      if (!navigator.mediaDevices?.enumerateDevices) return
      try {
        const devices = await navigator.mediaDevices.enumerateDevices()
        if (cancelled) return
        setVideoDevices(
          devices
            .filter(d => d.kind === 'videoinput' && d.deviceId)
            .map((d, idx) => ({ deviceId: d.deviceId, label: d.label.trim() || `Camera thiết bị ${idx + 1}` })),
        )
      } catch { /* Ignore if browser restricts enumeration before permission. */ }
    }
    void syncDevices()
    const media = navigator.mediaDevices
    if (!media?.addEventListener) return () => { cancelled = true }
    const onChange = () => { void syncDevices() }
    media.addEventListener('devicechange', onChange)
    return () => { cancelled = true; media.removeEventListener('devicechange', onChange) }
  }, [])

  const releaseResources = useCallback(() => {
    controllerRef.current?.abort()
    controllerRef.current = null
    if (wsRef.current) {
      try { wsRef.current.close() } catch { /* ignore */ }
      wsRef.current = null
    }
    if (sessionIdRef.current) {
      const sid = sessionIdRef.current
      sessionIdRef.current = null
      void closeKioskSession(sid).catch(() => {})
    }
    streamRef.current?.getTracks().forEach(track => track.stop())
    streamRef.current = null
    if (videoRef.current) videoRef.current.srcObject = null
    setRtspPreviewUrl(prev => { if (prev) URL.revokeObjectURL(prev); return null })
  }, [])

  const stop = useCallback(() => {
    generationRef.current += 1
    releaseResources()
    setTracks([])
    setMetrics(EMPTY_METRICS)
    setTransport('idle')
    setCameraState('idle')
    setError(null)
  }, [releaseResources])

  const handleResult = useCallback((result: GroupFrameResult) => {
    if (result.tracks.length) activeUntilRef.current = performance.now() + 3000
    setFrameSize(result.frame_size)
    setTracks(result.tracks)
    setMetrics(result.metrics)
    setError(null)
    if (result.events.length > 0) {
      if (soundRef.current) playCheckinChime()
      const video = videoRef.current
      const byTrack = new Map(result.tracks.map(t => [t.track_id, t]))
      const enriched = result.events.map(ev => {
        if (!video || !video.videoWidth || ev.track_id === undefined) return ev
        const tr = byTrack.get(ev.track_id)
        if (!tr) return ev
        try {
          const scaleX = video.videoWidth / Math.max(1, result.frame_size.width)
          const scaleY = video.videoHeight / Math.max(1, result.frame_size.height)
          const w = Math.max(20, (tr.location.right - tr.location.left) * scaleX)
          const h = Math.max(20, (tr.location.bottom - tr.location.top) * scaleY)
          const pad = Math.max(w, h) * 0.25
          const sx = Math.max(0, tr.location.left * scaleX - pad)
          const sy = Math.max(0, tr.location.top * scaleY - pad)
          const sw = Math.min(video.videoWidth - sx, w + pad * 2)
          const sh = Math.min(video.videoHeight - sy, h + pad * 2)
          const thumb = document.createElement('canvas')
          thumb.width = 72
          thumb.height = 72
          const tctx = thumb.getContext('2d')
          if (!tctx || sw < 8 || sh < 8) return ev
          tctx.drawImage(video, sx, sy, sw, sh, 0, 0, 72, 72)
          return { ...ev, thumbnail: thumb.toDataURL('image/jpeg', 0.72) }
        } catch {
          return ev
        }
      })
      setRecentEvents(prev => {
        const seen = new Set(prev.map(ev => ev.event_id))
        const fresh = enriched.filter(ev => !seen.has(ev.event_id))
        return [...fresh, ...prev].slice(0, 10)
      })
      onEventsRef.current(enriched)
    }
  }, [])

  const captureFrameBlob = useCallback(async (): Promise<Blob | null> => {
    const video = videoRef.current
    if (!video || video.readyState < 2 || !video.videoWidth) return null
    const width = Math.min(video.videoWidth, 1280)
    const height = Math.round((width * video.videoHeight) / video.videoWidth)
    const canvas = canvasRef.current ?? (canvasRef.current = document.createElement('canvas'))
    canvas.width = width
    canvas.height = height
    const ctx = canvas.getContext('2d')
    if (!ctx) return null
    ctx.drawImage(video, 0, 0, width, height)
    return new Promise<Blob | null>(resolve => canvas.toBlob(resolve, 'image/jpeg', 0.78))
  }, [])

  const startHttpFallback = useCallback(async (generation: number, signal: AbortSignal, dir: GateDirection, live: LivenessMode) => {
    let retry = 750
    setTransport('http-stream')
    while (generation === generationRef.current && !signal.aborted && streamRef.current?.active) {
      const started = performance.now()
      try {
        if (!sessionIdRef.current) {
          const created = await createKioskSession({ camera_id: 'browser-kiosk', direction: dir, liveness_mode: live }, signal)
          if (generation !== generationRef.current || signal.aborted) {
            void closeKioskSession(created.session_id).catch(() => {})
            return
          }
          sessionIdRef.current = created.session_id
        }
        const sessionId = sessionIdRef.current
        const blob = await captureFrameBlob()
        if (!blob || generation !== generationRef.current || signal.aborted) break
        const result = await sendKioskFrame(sessionId, blob, signal)
        if (generation !== generationRef.current || signal.aborted) break
        handleResult(result)
        retry = 750
      } catch (err) {
        if (generation !== generationRef.current || signal.aborted) break
        if (err instanceof ApiError && [401, 403].includes(err.status)) throw err
        if (err instanceof ApiError && err.status === 404) sessionIdRef.current = null
        setError(err instanceof Error ? err.message : 'Mất kết nối tạm thời với máy chủ.')
        await new Promise(resolve => window.setTimeout(resolve, retry))
        retry = Math.min(12000, retry * 2)
        continue
      }
      const interval = performance.now() < activeUntilRef.current ? 167 : 1000
      const wait = Math.max(20, interval - (performance.now() - started))
      await new Promise(resolve => window.setTimeout(resolve, wait))
    }
  }, [captureFrameBlob, handleResult])

  const startBrowserStream = useCallback(async (
    generation: number,
    controller: AbortController,
    dir: GateDirection,
    live: LivenessMode,
    deviceId?: string,
  ) => {
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error('Camera cần HTTPS hoặc địa chỉ localhost và trình duyệt hỗ trợ camera.')
    }
    const videoConstraints: MediaTrackConstraints = deviceId
      ? { deviceId: { exact: deviceId }, width: { ideal: 1280 }, height: { ideal: 720 } }
      : { facingMode: 'user', width: { ideal: 1280 }, height: { ideal: 720 } }
    const stream = await navigator.mediaDevices.getUserMedia({
      video: videoConstraints,
      audio: false,
    })
    void refreshDevices()
    if (generation !== generationRef.current || controller.signal.aborted) {
      stream.getTracks().forEach(track => track.stop())
      return
    }
    streamRef.current = stream
    const track = stream.getVideoTracks()[0]
    if (track) await configureCamera(track, controller.signal)
    if (generation !== generationRef.current || controller.signal.aborted) return
    if (videoRef.current) {
      videoRef.current.srcObject = stream
      await videoRef.current.play()
      if (generation !== generationRef.current) return
      if (videoRef.current.videoWidth) {
        setFrameSize({ width: videoRef.current.videoWidth, height: videoRef.current.videoHeight })
      }
    }
    setCameraState('active')

    // Prefer native WebSocket with 1-in-flight framing; automatically fall back to persistent HTTP session if WS is unavailable.
    const wsReady = await new Promise<boolean>(resolve => {
      let settled = false
      const finish = (ok: boolean) => { if (!settled) { settled = true; resolve(ok) } }
      const timeout = window.setTimeout(() => finish(false), 1500)
      try {
        const ws = new WebSocket(buildWebSocketUrl('/api/ws/kiosk'))
        wsRef.current = ws
        ws.onopen = () => {
          ws.send(JSON.stringify({
            type: 'config',
            token: getAccessKey() || undefined,
            camera_id: 'browser-kiosk',
            direction: dir,
            liveness_mode: live,
          }))
        }
        ws.onmessage = event => {
          if (generation !== generationRef.current) return
          try {
            const msg = JSON.parse(String(event.data)) as WsMessage
            if (msg.type === 'ready') {
              window.clearTimeout(timeout)
              setTransport('websocket')
              finish(true)
            } else if (msg.type === 'frame_result') {
              handleResult(msg)
            } else if (msg.type === 'error' && msg.detail) {
              setError(msg.detail)
            }
          } catch { /* ignore malformed message */ }
        }
        ws.onerror = () => { window.clearTimeout(timeout); finish(false) }
        ws.onclose = () => { window.clearTimeout(timeout); finish(false) }
      } catch {
        window.clearTimeout(timeout)
        finish(false)
      }
    })

    if (generation !== generationRef.current || controller.signal.aborted) return
    if (!wsReady) {
      if (wsRef.current) { try { wsRef.current.close() } catch { /* ignore */ } wsRef.current = null }
      await startHttpFallback(generation, controller.signal, dir, live)
      return
    }

    // 1-in-flight WebSocket frame loop prevents buffer bloat under slow links.
    const ws = wsRef.current!
    let waitingReply = false
    let sentAt = -1000
    const previousHandler = ws.onmessage
    ws.onmessage = event => {
      waitingReply = false
      previousHandler?.call(ws, event)
    }
    while (generation === generationRef.current && !controller.signal.aborted && ws.readyState === WebSocket.OPEN) {
      const now = performance.now()
      if (waitingReply && now - sentAt > 10000) break
      if (!waitingReply && now - sentAt >= (now < activeUntilRef.current ? 167 : 1000)) {
        const blob = await captureFrameBlob()
        if (blob && ws.readyState === WebSocket.OPEN && generation === generationRef.current) {
          const buffer = await blob.arrayBuffer()
          if (ws.readyState !== WebSocket.OPEN || controller.signal.aborted) break
          sentAt = performance.now()
          waitingReply = true
          ws.send(buffer)
        }
      }
      await new Promise(resolve => window.setTimeout(resolve, 35))
    }
    if (generation !== generationRef.current || controller.signal.aborted) return
    ws.close()
    wsRef.current = null
    setError('Mất kết nối trực tiếp. Đang nối lại phiên chấm công…')
    await startHttpFallback(generation, controller.signal, dir, live)
  }, [captureFrameBlob, handleResult, refreshDevices, startHttpFallback])

  const startRtspStream = useCallback(async (cameraId: string, generation: number, controller: AbortController) => {
    setCameraState('active')
    setTransport('rtsp-ws')
    let reconnect = 0
    const connect = () => {
      if (generation !== generationRef.current || controller.signal.aborted) return
      const ws = new WebSocket(buildWebSocketUrl(`/api/ws/cameras/${encodeURIComponent(cameraId)}`))
      wsRef.current = ws
      ws.onopen = () => {
        if (generation !== generationRef.current || controller.signal.aborted) { ws.close(); return }
        reconnect = 0
        setTransport('rtsp-ws')
        const key = getAccessKey()
        if (key) ws.send(JSON.stringify({ type: 'auth', token: key }))
      }
      ws.onmessage = event => {
        if (generation !== generationRef.current) return
        try {
          const msg = JSON.parse(String(event.data)) as WsMessage
          if (msg.type === 'frame_result') handleResult(msg)
          else if (msg.type === 'error' && msg.detail) setError(msg.detail)
        } catch { /* ignore */ }
      }
      ws.onerror = () => { if (generation === generationRef.current) setTransport('rtsp-poll') }
      ws.onclose = () => {
        if (generation !== generationRef.current || controller.signal.aborted) return
        setTransport('rtsp-poll')
        window.setTimeout(connect, Math.min(15000, 1000 * 2 ** reconnect++))
      }
    }
    try {
      connect()
    } catch {
      setTransport('rtsp-poll')
    }

    // Authenticated JPEG preview loop works with Bearer keys (native <img src> cannot send headers).
    while (generation === generationRef.current && !controller.signal.aborted) {
      try {
        const blob = await fetchCameraSnapshot(cameraId, controller.signal)
        if (generation !== generationRef.current || controller.signal.aborted) break
        const nextUrl = URL.createObjectURL(blob)
        setRtspPreviewUrl(prev => { if (prev) URL.revokeObjectURL(prev); return nextUrl })
      } catch (err) {
        if (generation !== generationRef.current || controller.signal.aborted) break
        setError(err instanceof Error ? err.message : 'Đang chờ khung hình từ camera RTSP…')
        await new Promise(resolve => window.setTimeout(resolve, 1000))
        continue
      }
      await new Promise(resolve => window.setTimeout(resolve, performance.now() < activeUntilRef.current ? 200 : 1000))
    }
  }, [handleResult])

  const start = useCallback(async () => {
    if (!enabled) return
    stop()
    const generation = generationRef.current
    const controller = new AbortController()
    activeUntilRef.current = performance.now() + 3000
    controllerRef.current = controller
    setCameraState('requesting')
    setError(null)
    try {
      if (source.startsWith('camera:')) {
        await startRtspStream(source.slice(7), generation, controller)
      } else if (source.startsWith('device:')) {
        await startBrowserStream(generation, controller, direction, livenessMode, source.slice(7))
      } else {
        await startBrowserStream(generation, controller, direction, livenessMode)
      }
    } catch (err) {
      if (generation !== generationRef.current || controller.signal.aborted) return
      releaseResources()
      const denied = err instanceof DOMException && ['NotAllowedError', 'SecurityError'].includes(err.name)
      setCameraState(denied ? 'permission-denied' : 'unavailable')
      setError(denied
        ? 'Quyền camera bị từ chối. Cho phép truy cập trong cài đặt trình duyệt.'
        : err instanceof Error ? err.message : 'Không mở được nguồn camera.')
    }
  }, [direction, enabled, livenessMode, releaseResources, source, startBrowserStream, startRtspStream, stop])

  useEffect(() => {
    const hidden = () => { if (document.hidden) stop() }
    document.addEventListener('visibilitychange', hidden)
    return () => { document.removeEventListener('visibilitychange', hidden); stop() }
  }, [stop])

  return {
    videoRef,
    source,
    setSource,
    videoDevices,
    direction,
    setDirection,
    livenessMode,
    setLivenessMode,
    soundEnabled,
    setSoundEnabled,
    cameraState,
    transport,
    tracks,
    recentEvents,
    metrics,
    frameSize,
    rtspPreviewUrl,
    error,
    start,
    stop,
  }
}
