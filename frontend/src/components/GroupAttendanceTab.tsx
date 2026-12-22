import { Button, InlineNotification, Select, SelectItem, Tag } from '@carbon/react'
import { CheckmarkFilled, Maximize, Minimize, Video, VolumeMute, VolumeUp, WarningAlt } from '@carbon/icons-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { drawTrackOverlays, interpolateTracks } from '../enrollment/overlay'
import { useGroupAttendance } from '../hooks/useGroupAttendance'
import { getCapabilities, getEmployees, listCameras } from '../services/api'
import type {
  CameraConfig,
  EmployeeAttendance,
  GateDirection,
  GroupAttendanceEvent,
  LivenessMode,
  SystemCapabilities,
  TrackOverlay,
} from '../types/face'

const formatTime = (value: string) => new Intl.DateTimeFormat('vi-VN', {
  hour: '2-digit', minute: '2-digit', second: '2-digit', timeZone: 'Asia/Ho_Chi_Minh',
}).format(new Date(value))

const ACTION_LABELS: Record<GroupAttendanceEvent['action'], string> = {
  in: 'Vào ca',
  out: 'Ra ca',
  punch: 'Lượt quét',
}

const PROFILE_LABELS: Record<SystemCapabilities['model_profile'], string> = {
  fast: 'Hồ sơ Nhanh (CPU)',
  balanced: 'Hồ sơ Cân bằng (R50)',
  lvface_t: 'Hồ sơ LVFace-T (Khẩu trang)',
  max_mask: 'Hồ sơ LVFace-S (Khẩu trang tối đa)',
}

export function GroupAttendanceTab({ onGoToEnrollment }: { onGoToEnrollment?: () => void }) {
  const [employees, setEmployees] = useState<EmployeeAttendance[]>([])
  const [cameras, setCameras] = useState<CameraConfig[]>([])
  const [capabilities, setCapabilities] = useState<SystemCapabilities | null>(null)
  const [loading, setLoading] = useState(true)
  const [fullscreen, setFullscreen] = useState(false)

  const stageRef = useRef<HTMLDivElement>(null)
  const overlayCanvasRef = useRef<HTMLCanvasElement>(null)
  const prevTracksRef = useRef<TrackOverlay[]>([])
  const targetTracksRef = useRef<TrackOverlay[]>([])
  const lastUpdateRef = useRef(0)

  const handleEvents = useCallback((events: GroupAttendanceEvent[]) => {
    setEmployees(prev => {
      const updates = new Map<string, EmployeeAttendance>()
      for (const ev of events) {
        if (ev.attendance) updates.set(ev.attendance.employee_id, ev.attendance)
      }
      if (!updates.size) return prev
      return prev.map(emp => updates.get(emp.employee_id) ?? emp)
    })
  }, [])

  const compatible = employees.some(emp => !emp.requires_reenrollment)
  const {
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
    error: groupError,
    start,
    stop,
  } = useGroupAttendance({ enabled: true, onEvents: handleEvents })

  useEffect(() => {
    const controller = new AbortController()
    let active = true
    const load = async () => {
      try {
        const [empList, camList, cap] = await Promise.all([
          getEmployees(controller.signal),
          listCameras(controller.signal).catch(() => [] as CameraConfig[]),
          getCapabilities(controller.signal).catch(() => null),
        ])
        if (!active) return
        setEmployees(empList)
        setCameras(camList.filter(cam => cam.enabled && cam.source_type !== 'browser'))
        setCapabilities(cap)
      } catch (err) {
        if (err instanceof DOMException && err.name === 'AbortError') return
      } finally {
        if (active) setLoading(false)
      }
    }
    void load()
    return () => { active = false; controller.abort() }
  }, [])

  // Update interpolation targets whenever new WebSocket/HTTP tracks arrive.
  useEffect(() => {
    prevTracksRef.current = targetTracksRef.current
    targetTracksRef.current = tracks
    lastUpdateRef.current = performance.now()
  }, [tracks])

  // Smooth 60 FPS Canvas renderer for 10+ simultaneous face overlays.
  useEffect(() => {
    if (cameraState !== 'active') {
      const canvas = overlayCanvasRef.current
      if (canvas) canvas.getContext('2d')?.clearRect(0, 0, canvas.width, canvas.height)
      return
    }
    let rafId = 0
    const isBrowserSource = !source.startsWith('camera:')
    const render = () => {
      const canvas = overlayCanvasRef.current
      if (canvas) {
        const rect = canvas.getBoundingClientRect()
        const dpr = Math.min(window.devicePixelRatio || 1, 2)
        const targetW = Math.max(1, Math.round(rect.width * dpr))
        const targetH = Math.max(1, Math.round(rect.height * dpr))
        if (canvas.width !== targetW || canvas.height !== targetH) {
          canvas.width = targetW
          canvas.height = targetH
        }
        const ctx = canvas.getContext('2d')
        if (ctx) {
          ctx.save()
          ctx.scale(dpr, dpr)
          const alpha = Math.min(1, (performance.now() - lastUpdateRef.current) / 80)
          const smoothed = interpolateTracks(prevTracksRef.current, targetTracksRef.current, alpha)
          drawTrackOverlays(
            ctx,
            smoothed,
            frameSize.width,
            frameSize.height,
            rect.width,
            rect.height,
            isBrowserSource,
          )
          ctx.restore()
        }
      }
      rafId = window.requestAnimationFrame(render)
    }
    rafId = window.requestAnimationFrame(render)
    return () => window.cancelAnimationFrame(rafId)
  }, [cameraState, frameSize.height, frameSize.width, source])

  useEffect(() => {
    const onFsChange = () => setFullscreen(Boolean(document.fullscreenElement))
    document.addEventListener('fullscreenchange', onFsChange)
    return () => document.removeEventListener('fullscreenchange', onFsChange)
  }, [])

  const toggleFullscreen = async () => {
    const node = stageRef.current
    if (!node) return
    if (!fullscreen) {
      try {
        if (node.requestFullscreen) await node.requestFullscreen()
        setFullscreen(true)
      } catch {
        setFullscreen(true)
      }
    } else {
      try {
        if (document.fullscreenElement) await document.exitFullscreen()
      } catch { /* ignore */ }
      setFullscreen(false)
    }
  }

  const running = cameraState === 'active' || cameraState === 'requesting'
  const arrivedCount = employees.filter(emp => emp.is_arrive).length
  const spoofActive = tracks.some(track => track.status === 'spoof')
  const isBrowser = !source.startsWith('camera:')

  return (
    <section
      ref={stageRef}
      className={`panel group-panel${fullscreen ? ' tv-fullscreen' : ''}`}
      aria-labelledby="group-attendance-title"
      data-track-count={tracks.length}
      data-event-count={recentEvents.length}
    >
      <div className="panel-header">
        <div>
          <h2 id="group-attendance-title">Chấm công tập thể hàng loạt</h2>
          <p>Nhận diện liên tục dòng người đi qua, hiển thị đồng thời 10+ khuôn mặt và hỗ trợ đeo khẩu trang, mũ, kính.</p>
        </div>
        <div className="group-header-pills">
          {capabilities ? (
            <Tag type="green" size="md">{PROFILE_LABELS[capabilities.model_profile]}</Tag>
          ) : null}
          <span className="step-pill">Hôm nay: {arrivedCount}/{employees.length} vào ca</span>
        </div>
      </div>

      <div className="group-controls">
        {running ? (
          <Button kind="tertiary" type="button" onClick={stop}>
            Dừng chấm công tập thể
          </Button>
        ) : (
          <Button
            className="group-start-button"
            type="button"
            disabled={loading}
            onClick={() => void start()}
          >
            Bắt đầu chấm công tập thể
          </Button>
        )}

        <Select
          id="group-source"
          labelText="Nguồn camera"
          hideLabel
          size="md"
          disabled={running}
          value={source}
          onChange={e => setSource(e.target.value)}
        >
          <SelectItem value="browser" text="Camera laptop / Webcam mặc định" />
          {videoDevices.map(dev => (
            <SelectItem key={dev.deviceId} value={`device:${dev.deviceId}`} text={`Camera · ${dev.label}`} />
          ))}
          {cameras.map(cam => (
            <SelectItem key={cam.camera_id} value={`camera:${cam.camera_id}`} text={`RTSP · ${cam.name}`} />
          ))}
        </Select>

        <Select
          id="group-direction"
          labelText="Chiều chấm công"
          hideLabel
          size="md"
          disabled={running || !isBrowser}
          value={direction}
          onChange={e => setDirection(e.target.value as GateDirection)}
        >
          <SelectItem value="auto" text="Tự động vào/ra" />
          <SelectItem value="in" text="Chỉ cổng vào" />
          <SelectItem value="out" text="Chỉ cổng ra" />
        </Select>

        <Select
          id="group-liveness"
          labelText="Chế độ chống giả mạo"
          hideLabel
          size="md"
          disabled={running || !isBrowser}
          value={livenessMode}
          onChange={e => setLivenessMode(e.target.value as LivenessMode)}
        >
          <SelectItem value="crowd_balanced" text="PAD đám đông" />
          <SelectItem value="strict" text="PAD chặt chẽ" />
          <SelectItem value="off" text="Tắt PAD phần mềm" />
        </Select>

        <Button
          kind="ghost"
          size="md"
          type="button"
          renderIcon={soundEnabled ? VolumeUp : VolumeMute}
          onClick={() => setSoundEnabled(!soundEnabled)}
          aria-pressed={soundEnabled}
        >
          {soundEnabled ? 'Âm báo bật' : 'Âm báo tắt'}
        </Button>

        <Button
          kind="ghost"
          size="md"
          type="button"
          renderIcon={fullscreen ? Minimize : Maximize}
          onClick={() => void toggleFullscreen()}
        >
          {fullscreen ? 'Thoát toàn màn hình' : 'Toàn màn hình TV'}
        </Button>
      </div>

      {!loading && !compatible ? (
        <div className="group-empty-notice">
          <InlineNotification
            kind="info"
            lowContrast
            hideCloseButton
            title="Chưa có hồ sơ khuôn mặt tương thích"
            subtitle="Bạn vẫn có thể bấm Bắt đầu để thử nhận khung mặt bằng camera laptop, hoặc đăng ký nhân viên trước để hệ thống khớp tên và ghi công."
          />
          {onGoToEnrollment ? (
            <Button kind="tertiary" size="sm" type="button" onClick={onGoToEnrollment}>
              Đăng ký nhân viên ngay
            </Button>
          ) : null}
        </div>
      ) : null}

      {groupError ? (
        <InlineNotification
          kind="error"
          role="alert"
          lowContrast
          hideCloseButton
          title="Cảnh báo kết nối luồng camera"
          subtitle={groupError}
        />
      ) : null}

      <div className="group-kiosk-layout">
        <div className="group-stage-column">
          <div
            className={`camera-frame group-camera-frame${spoofActive ? ' spoof-detected' : ''}`}
            style={{ aspectRatio: `${frameSize.width} / ${frameSize.height}` }}
          >
            {isBrowser ? (
              <video
                ref={videoRef}
                muted
                playsInline
                aria-label="Camera chấm công tập thể trực tiếp"
                className="mirrored-preview"
              />
            ) : rtspPreviewUrl ? (
              <img
                src={rtspPreviewUrl}
                alt="Khung hình camera cổng RTSP"
                className="rtsp-preview-image"
              />
            ) : null}

            <canvas
              ref={overlayCanvasRef}
              className="group-overlay-canvas"
              aria-hidden="true"
            />

            {cameraState !== 'active' ? (
              <div className="camera-placeholder">
                <div>
                  <span className="placeholder-icon" aria-hidden="true">
                    <Video size={28} />
                  </span>
                  <strong>{cameraState === 'requesting' ? 'Đang mở luồng camera…' : 'Sẵn sàng chấm công dòng người'}</strong>
                  <p>
                    Bấm Bắt đầu chấm công tập thể để theo dõi đồng thời 10+ khuôn mặt. Mỗi nhân viên đi qua được tự động chốt công và không quét lại trong thời gian chờ.
                  </p>
                </div>
              </div>
            ) : null}

            {cameraState === 'active' && spoofActive ? (
              <div className="spoof-warning" role="alert">
                <strong><WarningAlt size={16} aria-hidden="true" /> Chưa xác minh được người thật</strong>
                <span>Để rõ vùng mắt và tránh ngược sáng. Chưa ghi công cho người này.</span>
              </div>
            ) : null}
          </div>

          <div className="recognition-strip group-metrics-strip" role="status" aria-live="polite">
            <strong>{cameraState === 'active' ? 'Đang hoạt động' : 'Đang dừng'}</strong>
            <span>Theo dõi: {metrics.active_tracks} mặt</span>
            <span>Tốc độ: {metrics.fps.toFixed(1)} FPS</span>
            <span>Xử lý: {metrics.total_ms.toFixed(0)} ms</span>
            {transport !== 'idle' ? (
              <Tag type="outline" size="sm">
                {transport === 'websocket' || transport === 'rtsp-ws' ? 'WebSocket' : 'HTTP Stream'}
              </Tag>
            ) : null}
          </div>

          {tracks.length > 0 ? (
            <ul className="track-pill-bar" aria-label="Khuôn mặt đang hiển thị">
              {tracks.map(track => (
                <li key={track.track_id} className={`track-pill status-${track.status}`}>
                  <span>{track.name}</span>
                  {track.is_masked ? <Tag type="teal" size="sm">Khẩu trang</Tag> : null}
                  {track.status === 'cooldown' ? <span>Vừa chấm, đang chờ</span>
                    : track.quality_hint ? <span>{track.quality_hint}</span>
                    : track.status === 'scanning' && track.is_masked
                      ? <span>Xác nhận {track.frames_collected}/{track.frames_required}</span> : null}
                </li>
              ))}
            </ul>
          ) : null}
        </div>

        <aside className="live-feed-card" aria-labelledby="live-feed-heading">
          <div className="employee-card-header">
            <div>
              <h3 id="live-feed-heading">Vừa chấm công</h3>
              <p>Hiển thị 10 lượt xác nhận mới nhất theo thời gian thực</p>
            </div>
            <span className="count-badge">{recentEvents.length}</span>
          </div>

          {recentEvents.length === 0 ? (
            <div className="empty-list">
              Chưa có lượt chấm công tập thể nào trong phiên này.
            </div>
          ) : (
            <ol className="live-feed-list" aria-live="polite">
              {recentEvents.map(ev => (
                <li key={ev.event_id} className="live-feed-item">
                  {ev.thumbnail ? (
                    <img className="live-feed-avatar" src={ev.thumbnail} alt="" aria-hidden="true" />
                  ) : (
                    <span className="live-feed-icon" aria-hidden="true">
                      <CheckmarkFilled size={20} />
                    </span>
                  )}
                  <div className="live-feed-copy">
                    <strong>{ev.employee_name}</strong>
                    <span className="live-feed-meta">
                      {ev.employee_id} · {ACTION_LABELS[ev.action]} · {formatTime(ev.occurred_at)}
                    </span>
                  </div>
                  <div className="live-feed-tags">
                    {ev.is_masked ? <Tag type="teal" size="sm">Khẩu trang</Tag> : null}
                    <Tag type="green" size="sm">{Math.round(ev.confidence * 100)}%</Tag>
                  </div>
                </li>
              ))}
            </ol>
          )}
        </aside>
      </div>
    </section>
  )
}
