export interface EmployeeCreated {
  employee_id: string
  name: string
  image_filename: string
  template_count: number
}

export interface EmployeeAttendance {
  employee_id: string
  name: string
  is_arrive: boolean
  arrived_at: string | null
  departed_at: string | null
  requires_reenrollment?: boolean
}

export interface FaceLocation {
  top: number
  right: number
  bottom: number
  left: number
}

export interface RecognizedFace {
  is_masked?: boolean
  frames_collected?: number
  frames_required?: number
  employee_id: string | null
  name: string
  distance: number | null
  location: FaceLocation
}

export interface RecognitionResponse {
  faces: RecognizedFace[]
  attendance_updated: string[]
  attendance: EmployeeAttendance[]
  request_id: string
  status: 'confirmed' | 'unmatched'
  action: 'in' | 'out' | null
  replayed: boolean
}

export type RequestStatus = RecognitionResponse | { request_id: string; status: 'pending' | 'abandoned' | 'not_found' }
export interface Session { role: 'admin' | 'kiosk'; authentication_required: boolean }

export type CameraState =
  | 'idle'
  | 'requesting'
  | 'active'
  | 'permission-denied'
  | 'unavailable'

export type RecognitionState =
  | 'idle'
  | 'recognizing'
  | 'recognized'
  | 'unknown'
  | 'no-face'
  | 'spoof-detected'
  | 'backend-error'

// --- Group Multi-Face, Edge Cameras & ERP/HRM Integration Types ---

export type LivenessMode = 'strict' | 'crowd_balanced' | 'off'
export type GateDirection = 'auto' | 'in' | 'out'

export interface OutboxSummary {
  pending: number
  delivered: number
  failed: number
  dead: number
}

export interface SystemCapabilities {
  model_profile: 'fast' | 'balanced' | 'lvface_t' | 'max_mask'
  model_id: string
  providers: string[]
  mask_detector_ready: boolean
  group_detector_size: number
  max_faces_per_frame: number
  liveness_mode: LivenessMode
  consensus_frames: number
  masked_consensus_frames: number
  group_cooldown_seconds: number
  cameras_running: number
  evidence_queue: { enqueued: number; saved: number; dropped: number; failed: number; pending: number }
  outbox: OutboxSummary
}

export interface CameraRuntimeStatus {
  state: 'starting' | 'running' | 'reconnecting' | 'stopped' | 'error'
  fps: number
  active_tracks: number
  frames_processed: number
  reconnects: number
  last_error: string | null
}

export interface CameraConfig {
  camera_id: string
  name: string
  source_type: 'rtsp' | 'usb' | 'browser'
  source_url: string
  direction: GateDirection
  liveness_mode: LivenessMode
  enabled: boolean
  created_at: string
  updated_at: string
  runtime: CameraRuntimeStatus | null
}

export interface TrackOverlay {
  track_id: number
  location: FaceLocation
  status: 'scanning' | 'confirmed' | 'cooldown' | 'spoof' | 'unknown'
  employee_id: string | null
  name: string
  action: 'in' | 'out' | 'punch' | null
  occurred_at: string | null
  confidence: number
  is_masked: boolean
  quality_hint: string | null
  frames_collected: number
  frames_required: number
}

export interface GroupAttendanceEvent {
  seq: number
  event_id: string
  employee_id: string
  employee_name: string
  camera_id: string
  action: 'in' | 'out' | 'punch'
  attendance_date: string
  occurred_at: string
  confidence: number
  distance: number
  is_masked: boolean
  liveness_score: number | null
  track_frames: number
  track_id?: number
  thumbnail?: string
  attendance?: EmployeeAttendance
}

export interface GroupFrameMetrics {
  detect_ms: number
  batch_ms: number
  total_ms: number
  fps: number
  active_tracks: number
  batch_size: number
}

export interface GroupFrameResult {
  type: 'frame_result'
  camera_id: string
  frame_size: { width: number; height: number }
  tracks: TrackOverlay[]
  events: GroupAttendanceEvent[]
  metrics: GroupFrameMetrics
}

export interface AttendanceEventRecord {
  seq: number
  event_id: string
  employee_id: string
  employee_name: string
  camera_id: string
  action: 'in' | 'out' | 'punch'
  attendance_date: string
  occurred_at: string
  confidence: number
  distance: number
  is_masked: boolean
  liveness_score: number | null
  track_frames: number
  model_id: string
  has_evidence: boolean
}

export interface WebhookEndpoint {
  endpoint_id: string
  name: string
  url: string
  events: string[]
  enabled: boolean
  has_secret: boolean
  created_at: string
  updated_at: string
}

export interface WebhookTestResult {
  ok: boolean
  status_code: number | null
  duration_ms: number
  error: string | null
}

export interface OutboxEntry {
  outbox_id: number
  event_id: string
  endpoint_id: string
  endpoint_name: string
  endpoint_url: string
  event_type: string
  status: 'pending' | 'delivered' | 'failed' | 'dead'
  attempts: number
  last_status_code: number | null
  last_error: string | null
  created_at: string
  delivered_at: string | null
}

export interface CameraProbeResult {
  ok: boolean
  width: number | null
  height: number | null
  duration_ms: number
  error: string | null
}

export interface EmployeeDirectoryItem {
  employee_id: string
  name: string
  department: string
  active: boolean
  has_biometrics: boolean
  template_count: number
  face_model: string | null
  updated_at: string | null
}

export interface EmployeeSyncResult {
  created: number
  updated: number
  deactivated: number
  total: number
}
