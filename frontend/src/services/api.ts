import type {
  AttendanceEventRecord,
  CameraConfig,
  CameraProbeResult,
  EmployeeAttendance,
  EmployeeCreated,
  EmployeeDirectoryItem,
  EmployeeSyncResult,
  GateDirection,
  GroupFrameResult,
  LivenessMode,
  OutboxEntry,
  RecognitionResponse,
  RequestStatus,
  Session,
  SystemCapabilities,
  WebhookEndpoint,
  WebhookTestResult,
} from '../types/face'
import type { EnrollmentValidation, PoseId, QualityPolicy } from '../enrollment/types'

const API_URL = (import.meta.env.VITE_API_URL ?? '').replace(/\/$/, '')
const KEY = 'attendly.access-key'
export const getAccessKey = () => sessionStorage.getItem(KEY) ?? ''
export const setAccessKey = (key: string) => key ? sessionStorage.setItem(KEY, key) : sessionStorage.removeItem(KEY)

export class ApiError extends Error {
  status: number
  code: string
  imageIndex: number | null
  constructor(message: string, status: number, code = '', imageIndex: number | null = null) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
    this.imageIndex = imageIndex
  }
}

export function buildWebSocketUrl(path: string): string {
  const base = API_URL || window.location.origin
  const url = new URL(path, base)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  return url.toString()
}

async function rawRequest(path: string, options: RequestInit = {}, timeoutMs = 15_000): Promise<Response> {
  const timeout = AbortSignal.timeout(timeoutMs)
  const signal = options.signal ? AbortSignal.any([options.signal, timeout]) : timeout
  const headers = new Headers(options.headers)
  const key = getAccessKey()
  if (key) headers.set('Authorization', `Bearer ${key}`)
  let response: Response
  try {
    response = await fetch(`${API_URL}${path}`, { ...options, headers, signal, cache: 'no-store' })
  } catch {
    if (options.signal?.aborted) throw new DOMException('Đã hủy yêu cầu.', 'AbortError')
    throw new ApiError(timeout.aborted
      ? 'Máy chủ phản hồi chậm. Kiểm tra kết nối rồi thử lại.'
      : 'Không kết nối được máy chủ chấm công. Kiểm tra kết nối.', 0, timeout.aborted ? 'timeout' : 'network')
  }
  if (!response.ok) {
    let message = `Yêu cầu thất bại (mã ${response.status}).`
    let code = ''
    let imageIndex: number | null = null
    try {
      const body = await response.json() as { detail?: unknown; code?: string; image_index?: number }
      if (typeof body.detail === 'string') message = body.detail
      code = body.code ?? ''
      if (Number.isInteger(body.image_index) && body.image_index! >= 0 && body.image_index! < 6) imageIndex = body.image_index!
    } catch { /* Keep the HTTP fallback for non-JSON proxy errors. */ }
    if (response.status === 401 && path !== '/api/session') window.dispatchEvent(new Event('attendly:authentication-required'))
    throw new ApiError(message, response.status, code, imageIndex)
  }
  return response
}

async function request<T>(path: string, options: RequestInit = {}, timeoutMs = 15_000): Promise<T> {
  const response = await rawRequest(path, options, timeoutMs)
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}

// Allow time for the first request to wake a sleeping Render Free instance.
export const getSession = (signal?: AbortSignal) => request<Session>('/api/session', { signal }, 100_000)
export const getCapabilities = (signal?: AbortSignal) => request<SystemCapabilities>('/api/system/capabilities', { signal })
export const getEnrollmentPolicy = (signal?: AbortSignal) => request<QualityPolicy>('/api/enrollment/policy', { signal })
export const getEmployees = (signal?: AbortSignal) => request<EmployeeAttendance[]>('/api/employees', { signal })
export const getRequestStatus = (id: string, signal?: AbortSignal) => request<RequestStatus>(`/api/recognition-requests/${encodeURIComponent(id)}`, { signal })

export function validateEnrollmentPhoto(image: File, pose: PoseId, signal: AbortSignal, reference?: File) {
  const body = new FormData()
  body.append('consent', 'true')
  body.append('pose', pose)
  body.append('image', image)
  if (reference) body.append('reference', reference)
  return request<EnrollmentValidation>('/api/enrollment/validate', { method: 'POST', body, signal }, 10_000)
}

export function enrollEmployee(name: string, images: File[], employeeId?: string, signal?: AbortSignal, poses?: readonly string[], guided = !!poses): Promise<EmployeeCreated> {
  const body = new FormData()
  body.append('name', name)
  body.append('consent', 'true')
  body.append('capture_mode', guided ? 'guided' : 'upload')
  if (poses) body.append('pose_labels', JSON.stringify(poses))
  images.forEach(image => body.append('image', image))
  return request<EmployeeCreated>(employeeId ? `/api/employees/${encodeURIComponent(employeeId)}/face` : '/api/employees', {
    method: employeeId ? 'PUT' : 'POST', body, signal,
  }, 60_000)
}

export function recognizeFrame(image: Blob, requestId: string, signal?: AbortSignal): Promise<RecognitionResponse> {
  const body = new FormData()
  body.append('image', image, 'camera-frame.jpg')
  body.append('request_id', requestId)
  body.append('action', 'auto')
  return request<RecognitionResponse>('/api/recognize', { method: 'POST', body, signal })
}

// --- Group Kiosk HTTP Fallback & Edge Cameras ---

export function createKioskSession(
  config: { camera_id?: string; direction?: GateDirection; liveness_mode?: LivenessMode },
  signal?: AbortSignal,
) {
  return request<{ session_id: string; camera_id: string; direction: GateDirection; liveness_mode: LivenessMode }>(
    '/api/kiosk/sessions',
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(config), signal },
  )
}

export function sendKioskFrame(sessionId: string, image: Blob, signal?: AbortSignal): Promise<GroupFrameResult> {
  const body = new FormData()
  body.append('image', image, 'frame.jpg')
  return request<GroupFrameResult>(`/api/kiosk/sessions/${encodeURIComponent(sessionId)}/frame`, {
    method: 'POST', body, signal,
  }, 10_000)
}

export function closeKioskSession(sessionId: string) {
  return request<void>(`/api/kiosk/sessions/${encodeURIComponent(sessionId)}`, { method: 'DELETE' }, 5_000)
}

export const listCameras = (signal?: AbortSignal) => request<CameraConfig[]>('/api/cameras', { signal })

export function saveCamera(
  payload: {
    camera_id?: string | null
    name: string
    source_type: 'rtsp' | 'usb' | 'browser'
    source_url: string
    direction: GateDirection
    liveness_mode: LivenessMode
    enabled: boolean
  },
  signal?: AbortSignal,
) {
  const path = payload.camera_id ? `/api/cameras/${encodeURIComponent(payload.camera_id)}` : '/api/cameras'
  return request<CameraConfig>(path, {
    method: payload.camera_id ? 'PUT' : 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal,
  })
}

export const deleteCamera = (cameraId: string, signal?: AbortSignal) =>
  request<void>(`/api/cameras/${encodeURIComponent(cameraId)}`, { method: 'DELETE', signal })

export const probeCamera = (payload: { source_type: 'rtsp' | 'usb'; source_url: string }, signal?: AbortSignal) =>
  request<CameraProbeResult>(
    '/api/cameras/probe',
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload), signal },
    15_000,
  )

export const listEmployeeDirectory = (signal?: AbortSignal) =>
  request<EmployeeDirectoryItem[]>('/api/v2/employees', { signal })

export const syncEmployeeDirectory = (
  employees: Array<{ employee_id: string; name: string; department?: string; active?: boolean }>,
  signal?: AbortSignal,
) =>
  request<EmployeeSyncResult>(
    '/api/v2/employees/sync',
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ employees }), signal },
  )

export const setEmployeeActive = (employeeId: string, active: boolean, signal?: AbortSignal) =>
  request<{ employee_id: string; active: boolean }>(
    `/api/v2/employees/${encodeURIComponent(employeeId)}/active`,
    { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ active }), signal },
  )

export async function fetchCameraSnapshot(cameraId: string, signal?: AbortSignal): Promise<Blob> {
  const response = await rawRequest(`/api/cameras/${encodeURIComponent(cameraId)}/snapshot`, { signal }, 8_000)
  return response.blob()
}

// --- ERP / HRM Integration API v2 ---

export function listAttendanceEvents(
  params: { date?: string; camera_id?: string; masked_only?: boolean; limit?: number; order?: 'asc' | 'desc' } = {},
  signal?: AbortSignal,
) {
  const search = new URLSearchParams()
  if (params.date) search.set('date', params.date)
  if (params.camera_id) search.set('camera_id', params.camera_id)
  if (params.masked_only) search.set('masked_only', 'true')
  if (params.limit) search.set('limit', String(params.limit))
  if (params.order) search.set('order', params.order)
  const qs = search.toString()
  return request<AttendanceEventRecord[]>(`/api/v2/attendance-events${qs ? `?${qs}` : ''}`, { signal })
}

export async function exportAttendanceEventsCsv(params: { date?: string; camera_id?: string } = {}): Promise<Blob> {
  const search = new URLSearchParams()
  if (params.date) search.set('date', params.date)
  if (params.camera_id) search.set('camera_id', params.camera_id)
  const qs = search.toString()
  const response = await rawRequest(`/api/v2/attendance-events/export${qs ? `?${qs}` : ''}`, {}, 20_000)
  return response.blob()
}

export const listWebhooks = (signal?: AbortSignal) => request<WebhookEndpoint[]>('/api/v2/webhooks', { signal })

export function createWebhook(
  payload: { name: string; url: string; secret: string; events?: string[]; enabled?: boolean },
  signal?: AbortSignal,
) {
  return request<WebhookEndpoint>('/api/v2/webhooks', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal,
  })
}

export function updateWebhook(
  endpointId: string,
  payload: { name?: string; url?: string; secret?: string; enabled?: boolean },
  signal?: AbortSignal,
) {
  return request<WebhookEndpoint>(`/api/v2/webhooks/${encodeURIComponent(endpointId)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal,
  })
}

export const deleteWebhook = (endpointId: string, signal?: AbortSignal) =>
  request<void>(`/api/v2/webhooks/${encodeURIComponent(endpointId)}`, { method: 'DELETE', signal })

export const testWebhook = (endpointId: string, signal?: AbortSignal) =>
  request<WebhookTestResult>(`/api/v2/webhooks/${encodeURIComponent(endpointId)}/test`, { method: 'POST', signal }, 15_000)

export function listOutbox(status?: 'pending' | 'delivered' | 'failed' | 'dead', signal?: AbortSignal) {
  const qs = status ? `?status=${encodeURIComponent(status)}` : ''
  return request<OutboxEntry[]>(`/api/v2/outbox${qs}`, { signal })
}

export const retryOutbox = (outboxId: number, signal?: AbortSignal) =>
  request<OutboxEntry>(`/api/v2/outbox/${outboxId}/retry`, { method: 'POST', signal })
