import {
  Button,
  Checkbox,
  InlineNotification,
  PasswordInput,
  Select,
  SelectItem,
  Tab,
  TabList,
  TabPanel,
  TabPanels,
  Tabs,
  Tag,
  TextArea,
  TextInput,
} from '@carbon/react'
import { Add, Download, Renew, SendAlt, TrashCan } from '@carbon/icons-react'
import { useCallback, useEffect, useState } from 'react'
import {
  createWebhook,
  deleteCamera,
  deleteWebhook,
  exportAttendanceEventsCsv,
  getCapabilities,
  listAttendanceEvents,
  listCameras,
  listEmployeeDirectory,
  listOutbox,
  listWebhooks,
  probeCamera,
  retryOutbox,
  saveCamera,
  setEmployeeActive,
  syncEmployeeDirectory,
  testWebhook,
  updateWebhook,
} from '../services/api'
import type {
  AttendanceEventRecord,
  CameraConfig,
  EmployeeDirectoryItem,
  GateDirection,
  LivenessMode,
  OutboxEntry,
  SystemCapabilities,
  WebhookEndpoint,
} from '../types/face'

const formatDateTime = (value: string) => new Intl.DateTimeFormat('vi-VN', {
  day: '2-digit',
  month: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  timeZone: 'Asia/Ho_Chi_Minh',
}).format(new Date(value))

const CAMERA_STATE_TAG: Record<string, { label: string; type: 'green' | 'warm-gray' | 'red' | 'gray' }> = {
  running: { label: 'Đang chạy', type: 'green' },
  starting: { label: 'Đang khởi động', type: 'warm-gray' },
  reconnecting: { label: 'Đang kết nối lại', type: 'red' },
  stopped: { label: 'Đã dừng', type: 'gray' },
  error: { label: 'Lỗi luồng', type: 'red' },
}

const OUTBOX_TAG: Record<OutboxEntry['status'], { label: string; type: 'green' | 'warm-gray' | 'red' | 'gray' }> = {
  delivered: { label: 'Đã gửi', type: 'green' },
  pending: { label: 'Chờ gửi', type: 'warm-gray' },
  failed: { label: 'Sẽ thử lại', type: 'red' },
  dead: { label: 'Lỗi dừng (DLQ)', type: 'red' },
}

export function IntegrationsTab() {
  const [cameras, setCameras] = useState<CameraConfig[]>([])
  const [events, setEvents] = useState<AttendanceEventRecord[]>([])
  const [webhooks, setWebhooks] = useState<WebhookEndpoint[]>([])
  const [outbox, setOutbox] = useState<OutboxEntry[]>([])
  const [directory, setDirectory] = useState<EmployeeDirectoryItem[]>([])
  const [capabilities, setCapabilities] = useState<SystemCapabilities | null>(null)
  const [feedback, setFeedback] = useState<{ kind: 'success' | 'error'; title: string; subtitle: string } | null>(null)
  const [hrCsvText, setHrCsvText] = useState('')

  // Camera form state
  const [camName, setCamName] = useState('')
  const [camId, setCamId] = useState('')
  const [camSourceType, setCamSourceType] = useState<'rtsp' | 'usb'>('rtsp')
  const [camUrl, setCamUrl] = useState('')
  const [camDirection, setCamDirection] = useState<GateDirection>('auto')
  const [camLiveness, setCamLiveness] = useState<LivenessMode>('crowd_balanced')

  // Event filter state
  const [filterDate, setFilterDate] = useState('')
  const [maskedOnly, setMaskedOnly] = useState(false)

  // Webhook form state
  const [whName, setWhName] = useState('')
  const [whUrl, setWhUrl] = useState('')
  const [whSecret, setWhSecret] = useState('')
  const [busy, setBusy] = useState(false)

  const refreshAll = useCallback(async () => {
    try {
      const [cams, evs, whs, obx, caps, dir] = await Promise.all([
        listCameras(),
        listAttendanceEvents({ date: filterDate || undefined, masked_only: maskedOnly, limit: 100, order: 'desc' }),
        listWebhooks(),
        listOutbox(),
        getCapabilities(),
        listEmployeeDirectory().catch(() => [] as EmployeeDirectoryItem[]),
      ])
      setCameras(cams)
      setEvents(evs)
      setWebhooks(whs)
      setOutbox(obx)
      setCapabilities(caps)
      setDirectory(dir)
    } catch (err) {
      setFeedback({
        kind: 'error',
        title: 'Chưa tải được dữ liệu quản trị',
        subtitle: err instanceof Error ? err.message : 'Vui lòng thử lại.',
      })
    }
  }, [filterDate, maskedOnly])

  useEffect(() => {
    let cancelled = false
    const load = async () => {
      try {
        const [cams, evs, whs, obx, caps, dir] = await Promise.all([
          listCameras(),
          listAttendanceEvents({ date: filterDate || undefined, masked_only: maskedOnly, limit: 100, order: 'desc' }),
          listWebhooks(),
          listOutbox(),
          getCapabilities(),
          listEmployeeDirectory().catch(() => [] as EmployeeDirectoryItem[]),
        ])
        if (cancelled) return
        setCameras(cams)
        setEvents(evs)
        setWebhooks(whs)
        setOutbox(obx)
        setCapabilities(caps)
        setDirectory(dir)
      } catch (err) {
        if (!cancelled) {
          setFeedback({
            kind: 'error',
            title: 'Chưa tải được dữ liệu quản trị',
            subtitle: err instanceof Error ? err.message : 'Vui lòng thử lại.',
          })
        }
      }
    }
    void load()
    return () => { cancelled = true }
  }, [filterDate, maskedOnly])

  const submitCamera = async (event: React.FormEvent) => {
    event.preventDefault()
    if (!camName.trim() || busy) return
    setBusy(true); setFeedback(null)
    try {
      const saved = await saveCamera({
        camera_id: camId.trim() || null,
        name: camName.trim(),
        source_type: camSourceType,
        source_url: camUrl.trim(),
        direction: camDirection,
        liveness_mode: camLiveness,
        enabled: true,
      })
      setCamName(''); setCamId(''); setCamUrl('')
      setFeedback({ kind: 'success', title: 'Đã lưu cổng camera', subtitle: `${saved.name} (${saved.camera_id})` })
      await refreshAll()
    } catch (err) {
      setFeedback({ kind: 'error', title: 'Không lưu được camera', subtitle: err instanceof Error ? err.message : 'Lỗi kết nối.' })
    } finally { setBusy(false) }
  }

  const runCameraProbe = async () => {
    if (busy) return
    setBusy(true); setFeedback(null)
    try {
      const result = await probeCamera({ source_type: camSourceType, source_url: camUrl.trim() })
      setFeedback({
        kind: result.ok ? 'success' : 'error',
        title: result.ok ? 'Kết nối luồng camera thành công' : 'Không đọc được luồng camera',
        subtitle: result.ok
          ? `Độ phân giải ${result.width}×${result.height} · ${result.duration_ms} ms`
          : `${result.error ?? 'Lỗi kết nối.'} (${result.duration_ms} ms)`,
      })
    } catch (err) {
      setFeedback({ kind: 'error', title: 'Lỗi kiểm tra luồng', subtitle: err instanceof Error ? err.message : 'Lỗi kết nối.' })
    } finally { setBusy(false) }
  }

  const submitHrSync = async (event: React.FormEvent) => {
    event.preventDefault()
    if (!hrCsvText.trim() || busy) return
    const items = hrCsvText
      .split(/\r?\n/)
      .map(line => line.trim())
      .filter(Boolean)
      .map(line => line.split(',').map(part => part.trim()))
      .filter(parts => parts.length >= 2 && parts[0] && parts[1])
      .map(([employee_id, name, department = '']) => ({ employee_id, name, department, active: true }))
    if (!items.length) {
      setFeedback({ kind: 'error', title: 'Dữ liệu đồng bộ chưa đúng định dạng', subtitle: 'Nhập mỗi dòng dạng: MA_NV, Họ và tên, Phòng ban' })
      return
    }
    setBusy(true); setFeedback(null)
    try {
      const res = await syncEmployeeDirectory(items)
      setHrCsvText('')
      setFeedback({
        kind: 'success',
        title: 'Đồng bộ nhân sự thành công',
        subtitle: `Tạo mới ${res.created}, cập nhật ${res.updated} (giữ nguyên toàn bộ vector khuôn mặt).`,
      })
      await refreshAll()
    } catch (err) {
      setFeedback({ kind: 'error', title: 'Không đồng bộ được nhân sự', subtitle: err instanceof Error ? err.message : 'Lỗi kết nối.' })
    } finally { setBusy(false) }
  }

  const toggleEmployeeActive = async (emp: EmployeeDirectoryItem) => {
    if (busy) return
    setBusy(true); setFeedback(null)
    try {
      await setEmployeeActive(emp.employee_id, !emp.active)
      setFeedback({
        kind: 'success',
        title: emp.active ? 'Đã khóa nhân viên khỏi bộ nhận diện' : 'Đã kích hoạt lại nhân viên',
        subtitle: `${emp.name} (${emp.employee_id})`,
      })
      await refreshAll()
    } catch (err) {
      setFeedback({ kind: 'error', title: 'Không cập nhật được trạng thái', subtitle: err instanceof Error ? err.message : 'Lỗi kết nối.' })
    } finally { setBusy(false) }
  }

  const removeCamera = async (cameraId: string) => {
    setBusy(true); setFeedback(null)
    try {
      await deleteCamera(cameraId)
      setFeedback({ kind: 'success', title: 'Đã xóa camera', subtitle: cameraId })
      await refreshAll()
    } catch (err) {
      setFeedback({ kind: 'error', title: 'Không xóa được camera', subtitle: err instanceof Error ? err.message : 'Lỗi kết nối.' })
    } finally { setBusy(false) }
  }

  const downloadCsv = async () => {
    setBusy(true); setFeedback(null)
    try {
      const blob = await exportAttendanceEventsCsv({ date: filterDate || undefined })
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = `attendance-events-${filterDate || 'all'}.csv`
      anchor.click()
      URL.revokeObjectURL(url)
    } catch (err) {
      setFeedback({ kind: 'error', title: 'Không xuất được CSV', subtitle: err instanceof Error ? err.message : 'Lỗi kết nối.' })
    } finally { setBusy(false) }
  }

  const submitWebhook = async (event: React.FormEvent) => {
    event.preventDefault()
    if (!whName.trim() || !whUrl.trim() || !whSecret.trim() || busy) return
    setBusy(true); setFeedback(null)
    try {
      const created = await createWebhook({
        name: whName.trim(),
        url: whUrl.trim(),
        secret: whSecret.trim(),
        events: ['attendance.recorded'],
        enabled: true,
      })
      setWhName(''); setWhUrl(''); setWhSecret('')
      setFeedback({ kind: 'success', title: 'Đã thêm đích Webhook ERP', subtitle: `${created.name} · Ký HMAC-SHA256` })
      await refreshAll()
    } catch (err) {
      setFeedback({ kind: 'error', title: 'Không thêm được webhook', subtitle: err instanceof Error ? err.message : 'Lỗi kết nối.' })
    } finally { setBusy(false) }
  }

  const runWebhookTest = async (endpointId: string) => {
    setBusy(true); setFeedback(null)
    try {
      const result = await testWebhook(endpointId)
      setFeedback({
        kind: result.ok ? 'success' : 'error',
        title: result.ok ? 'Kết nối Webhook thành công' : 'Webhook chưa phản hồi thành công',
        subtitle: result.ok
          ? `HTTP ${result.status_code} · ${result.duration_ms} ms`
          : `${result.error ?? 'Lỗi không xác định'} (${result.duration_ms} ms)`,
      })
    } catch (err) {
      setFeedback({ kind: 'error', title: 'Không kiểm tra được webhook', subtitle: err instanceof Error ? err.message : 'Lỗi kết nối.' })
    } finally { setBusy(false) }
  }

  const toggleWebhook = async (wh: WebhookEndpoint) => {
    setBusy(true); setFeedback(null)
    try {
      await updateWebhook(wh.endpoint_id, { enabled: !wh.enabled })
      await refreshAll()
    } finally { setBusy(false) }
  }

  const removeWebhook = async (endpointId: string) => {
    setBusy(true); setFeedback(null)
    try {
      await deleteWebhook(endpointId)
      await refreshAll()
    } finally { setBusy(false) }
  }

  const handleRetryOutbox = async (outboxId: number) => {
    setBusy(true); setFeedback(null)
    try {
      await retryOutbox(outboxId)
      setFeedback({ kind: 'success', title: 'Đã đưa sự kiện vào hàng đợi gửi lại', subtitle: `Outbox #${outboxId}` })
      await refreshAll()
    } finally { setBusy(false) }
  }

  return (
    <section className="panel" aria-labelledby="integrations-title">
      <div className="panel-header">
        <div>
          <h2 id="integrations-title">Cổng Camera & Tích hợp ERP / HRM</h2>
          <p>Quản lý camera cổng RTSP, nhật ký chấm công thô (Raw Punch Ledger) và hàng đợi đồng bộ Webhook chịu mất mạng.</p>
        </div>
        <Button kind="ghost" size="sm" renderIcon={Renew} type="button" onClick={() => void refreshAll()}>
          Làm mới
        </Button>
      </div>

      {capabilities ? (
        <div className="capability-summary">
          <div className="capability-tile">
            <span>Hồ sơ AI</span>
            <strong>{capabilities.model_profile}</strong>
          </div>
          <div className="capability-tile">
            <span>Tăng tốc phần cứng</span>
            <strong>{capabilities.providers[0] ?? 'CPUExecutionProvider'}</strong>
          </div>
          <div className="capability-tile">
            <span>Camera RTSP đang chạy</span>
            <strong>{capabilities.cameras_running}</strong>
          </div>
          <div className="capability-tile">
            <span>Outbox ERP (Đã gửi / Chờ / Lỗi)</span>
            <strong>{capabilities.outbox.delivered} / {capabilities.outbox.pending} / {capabilities.outbox.failed + capabilities.outbox.dead}</strong>
          </div>
        </div>
      ) : null}

      {feedback ? (
        <div className="admin-feedback">
          <InlineNotification
            kind={feedback.kind}
            role={feedback.kind === 'error' ? 'alert' : 'status'}
            title={feedback.title}
            subtitle={feedback.subtitle}
            onCloseButtonClick={() => setFeedback(null)}
            lowContrast
          />
        </div>
      ) : null}

      <Tabs>
        <TabList aria-label="Nhóm cấu hình hệ thống">
          <Tab>Camera / Cổng RTSP ({cameras.length})</Tab>
          <Tab>Nhật ký chấm công thô ({events.length})</Tab>
          <Tab>Webhook ERP & Outbox ({webhooks.length})</Tab>
          <Tab>Nhân sự & HR Sync ({directory.length})</Tab>
        </TabList>
        <TabPanels>
          <TabPanel>
            <div className="admin-split-grid">
              <form className="admin-card" onSubmit={e => void submitCamera(e)}>
                <h3>Thêm hoặc cập nhật cổng camera</h3>
                <TextInput id="cam-name" labelText="Tên cổng" placeholder="Ví dụ: Cổng chính xưởng A" value={camName} onChange={e => setCamName(e.target.value)} required />
                <TextInput id="cam-id" labelText="Mã cổng (tùy chọn)" placeholder="Ví dụ: gate_a" value={camId} onChange={e => setCamId(e.target.value)} />
                <Select id="cam-type" labelText="Loại nguồn" value={camSourceType} onChange={e => setCamSourceType(e.target.value as 'rtsp' | 'usb')}>
                  <SelectItem value="rtsp" text="Camera IP RTSP (1080p / 4K)" />
                  <SelectItem value="usb" text="Camera laptop / USB gắn trực tiếp" />
                </Select>
                <TextInput
                  id="cam-url"
                  labelText={camSourceType === 'rtsp' ? 'Địa chỉ luồng RTSP' : 'Chỉ số thiết bị USB'}
                  placeholder={camSourceType === 'rtsp' ? 'rtsp://user:pass@192.168.1.50:554/stream1' : '0'}
                  value={camUrl}
                  onChange={e => setCamUrl(e.target.value)}
                  required={camSourceType === 'rtsp'}
                />
                <Select id="cam-dir" labelText="Chiều chấm công" value={camDirection} onChange={e => setCamDirection(e.target.value as GateDirection)}>
                  <SelectItem value="auto" text="Tự động vào / ra" />
                  <SelectItem value="in" text="Chỉ ghi giờ vào" />
                  <SelectItem value="out" text="Chỉ ghi giờ ra" />
                </Select>
                <Select id="cam-live" labelText="Chế độ chống giả mạo" value={camLiveness} onChange={e => setCamLiveness(e.target.value as LivenessMode)}>
                  <SelectItem value="crowd_balanced" text="Cân bằng đám đông" />
                  <SelectItem value="strict" text="Chặt chẽ" />
                  <SelectItem value="off" text="Tắt PAD phần mềm" />
                </Select>
                <div className="camera-form-actions">
                  <Button type="submit" renderIcon={Add} disabled={busy || !camName.trim()}>Lưu camera cổng</Button>
                  <Button kind="tertiary" type="button" disabled={busy || (camSourceType === 'rtsp' && !camUrl.trim())} onClick={() => void runCameraProbe()}>
                    Kiểm tra luồng
                  </Button>
                </div>
              </form>

              <div className="admin-card">
                <h3>Danh sách camera đã cấu hình</h3>
                {cameras.length === 0 ? (
                  <p className="empty-list">Chưa cấu hình camera RTSP/USB. Vẫn có thể dùng Webcam trực tiếp ở mục Chấm công tập thể.</p>
                ) : (
                  <ul className="admin-list">
                    {cameras.map(cam => {
                      const stateInfo = CAMERA_STATE_TAG[cam.runtime?.state ?? 'stopped'] ?? CAMERA_STATE_TAG.stopped
                      return (
                        <li key={cam.camera_id} className="admin-list-row">
                          <div className="admin-list-main">
                            <strong>{cam.name}</strong>
                            <span>{cam.camera_id} · {cam.source_type.toUpperCase()} · {cam.direction}</span>
                            {cam.runtime ? (
                              <span>{cam.runtime.fps.toFixed(1)} FPS · {cam.runtime.active_tracks} mặt · {cam.runtime.frames_processed} frame</span>
                            ) : null}
                            {cam.runtime?.last_error ? <span className="inline-error-text">{cam.runtime.last_error}</span> : null}
                          </div>
                          <div className="admin-list-actions">
                            <Tag type={stateInfo.type} size="sm">{stateInfo.label}</Tag>
                            <Button kind="danger--ghost" size="sm" hasIconOnly iconDescription={`Xóa ${cam.name}`} renderIcon={TrashCan} onClick={() => void removeCamera(cam.camera_id)} />
                          </div>
                        </li>
                      )
                    })}
                  </ul>
                )}
              </div>
            </div>
          </TabPanel>

          <TabPanel>
            <div className="events-toolbar">
              <TextInput
                id="events-date-filter"
                type="date"
                labelText="Lọc theo ngày"
                value={filterDate}
                onChange={e => setFilterDate(e.target.value)}
              />
              <Checkbox
                id="events-masked-filter"
                labelText="Chỉ hiện lượt đeo khẩu trang"
                checked={maskedOnly}
                onChange={(_, { checked }) => setMaskedOnly(checked)}
              />
              <Button kind="tertiary" size="md" renderIcon={Download} type="button" disabled={busy} onClick={() => void downloadCsv()}>
                Xuất CSV chuẩn HR
              </Button>
            </div>
            <div className="table-scroll">
              {events.length === 0 ? (
                <p className="empty-list">Chưa có sự kiện chấm công phù hợp bộ lọc.</p>
              ) : (
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>#</th>
                      <th>Nhân viên</th>
                      <th>Thời gian</th>
                      <th>Loại</th>
                      <th>Cổng</th>
                      <th>Khẩu trang</th>
                      <th>Độ khớp</th>
                      <th>Ảnh</th>
                    </tr>
                  </thead>
                  <tbody>
                    {events.map(ev => (
                      <tr key={ev.event_id}>
                        <td>{ev.seq}</td>
                        <td><strong>{ev.employee_name}</strong><span className="table-sub">{ev.employee_id}</span></td>
                        <td>{formatDateTime(ev.occurred_at)}</td>
                        <td><Tag type="green" size="sm">{ev.action}</Tag></td>
                        <td>{ev.camera_id}</td>
                        <td>{ev.is_masked ? <Tag type="teal" size="sm">Có</Tag> : 'Không'}</td>
                        <td>{Math.round(ev.confidence * 100)}%</td>
                        <td>{ev.has_evidence ? 'Đã lưu' : 'Đang ghi'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          </TabPanel>

          <TabPanel>
            <div className="admin-split-grid">
              <form className="admin-card" onSubmit={e => void submitWebhook(e)}>
                <h3>Thêm đích Webhook ERP / HRM</h3>
                <TextInput id="wh-name" labelText="Tên hệ thống nhận" placeholder="Ví dụ: HRM Nội bộ / MISA AMIS / Odoo" value={whName} onChange={e => setWhName(e.target.value)} required />
                <TextInput id="wh-url" labelText="URL nhận sự kiện" placeholder="https://erp.company.local/api/attendance/webhook" value={whUrl} onChange={e => setWhUrl(e.target.value)} required />
                <PasswordInput id="wh-secret" labelText="Khóa ký HMAC-SHA256 (≥ 8 ký tự)" value={whSecret} onChange={e => setWhSecret(e.target.value)} hidePasswordLabel="Ẩn khóa" showPasswordLabel="Hiện khóa" required />
                <Button type="submit" renderIcon={Add} disabled={busy || !whName.trim() || !whUrl.trim() || whSecret.trim().length < 8}>Thêm đích Webhook</Button>
              </form>

              <div className="admin-card">
                <h3>Đích Webhook đang kết nối</h3>
                {webhooks.length === 0 ? (
                  <p className="empty-list">Chưa có webhook ERP nào. Khi thêm, mọi lượt chấm công sẽ tự đẩy theo cơ chế Outbox chịu mất mạng.</p>
                ) : (
                  <ul className="admin-list">
                    {webhooks.map(wh => (
                      <li key={wh.endpoint_id} className="admin-list-row">
                        <div className="admin-list-main">
                          <strong>{wh.name}</strong>
                          <span>{wh.url}</span>
                        </div>
                        <div className="admin-list-actions">
                          <Tag type={wh.enabled ? 'green' : 'gray'} size="sm">{wh.enabled ? 'Đang bật' : 'Tạm tắt'}</Tag>
                          <Button kind="ghost" size="sm" renderIcon={SendAlt} onClick={() => void runWebhookTest(wh.endpoint_id)}>Kiểm tra</Button>
                          <Button kind="ghost" size="sm" onClick={() => void toggleWebhook(wh)}>{wh.enabled ? 'Tắt' : 'Bật'}</Button>
                          <Button kind="danger--ghost" size="sm" hasIconOnly iconDescription={`Xóa ${wh.name}`} renderIcon={TrashCan} onClick={() => void removeWebhook(wh.endpoint_id)} />
                        </div>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>

            <div className="outbox-section">
              <h3>Hàng đợi đồng bộ Outbox (Offline-First)</h3>
              <div className="table-scroll">
                {outbox.length === 0 ? (
                  <p className="empty-list">Chưa có bản ghi đồng bộ nào trong hàng đợi Outbox.</p>
                ) : (
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>ID</th>
                        <th>Đích ERP</th>
                        <th>Mã sự kiện</th>
                        <th>Trạng thái</th>
                        <th>Số lần thử</th>
                        <th>Phản hồi</th>
                        <th>Thao tác</th>
                      </tr>
                    </thead>
                    <tbody>
                      {outbox.map(item => {
                        const info = OUTBOX_TAG[item.status]
                        return (
                          <tr key={item.outbox_id}>
                            <td>#{item.outbox_id}</td>
                            <td>{item.endpoint_name}</td>
                            <td><span className="table-sub">{item.event_id}</span></td>
                            <td><Tag type={info.type} size="sm">{info.label}</Tag></td>
                            <td>{item.attempts}</td>
                            <td>{item.last_status_code ? `HTTP ${item.last_status_code}` : item.last_error ?? '—'}</td>
                            <td>
                              {item.status === 'failed' || item.status === 'dead' ? (
                                <Button kind="ghost" size="sm" onClick={() => void handleRetryOutbox(item.outbox_id)}>Gửi lại</Button>
                              ) : '—'}
                            </td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>
                )}
              </div>
            </div>
          </TabPanel>

          <TabPanel>
            <div className="admin-split-grid">
              <form className="admin-card" onSubmit={e => void submitHrSync(e)}>
                <h3>Đồng bộ nhanh danh mục HR</h3>
                <TextArea
                  id="hr-sync-csv"
                  labelText="Danh sách nhân viên (mỗi dòng: Mã NV, Họ và tên, Phòng ban)"
                  placeholder={'NV001, Nguyễn Văn An, Xưởng Cơ khí\nNV002, Trần Thị Bình, Phòng Kho'}
                  rows={5}
                  value={hrCsvText}
                  onChange={e => setHrCsvText(e.target.value)}
                />
                <Button type="submit" renderIcon={Add} disabled={busy || !hrCsvText.trim()}>Đồng bộ danh mục HR</Button>
              </form>

              <div className="admin-card">
                <h3>Danh mục nhân sự & trạng thái nhận diện</h3>
                <div className="table-scroll">
                  {directory.length === 0 ? (
                    <p className="empty-list">Chưa có nhân viên nào trong hệ thống.</p>
                  ) : (
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Nhân viên</th>
                          <th>Phòng ban</th>
                          <th>Mẫu mặt</th>
                          <th>Trạng thái</th>
                          <th>Thao tác</th>
                        </tr>
                      </thead>
                      <tbody>
                        {directory.map(emp => (
                          <tr key={emp.employee_id}>
                            <td><strong>{emp.name}</strong><span className="table-sub">{emp.employee_id}</span></td>
                            <td>{emp.department || '—'}</td>
                            <td>{emp.has_biometrics ? `${emp.template_count} ảnh` : 'Chưa đăng ký'}</td>
                            <td><Tag type={emp.active ? 'green' : 'gray'} size="sm">{emp.active ? 'Hoạt động' : 'Đã khóa'}</Tag></td>
                            <td>
                              <Button kind="ghost" size="sm" disabled={busy} onClick={() => void toggleEmployeeActive(emp)}>
                                {emp.active ? 'Khóa' : 'Mở lại'}
                              </Button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}
                </div>
              </div>
            </div>
          </TabPanel>
        </TabPanels>
      </Tabs>
    </section>
  )
}
