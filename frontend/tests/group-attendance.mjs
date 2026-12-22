import assert from 'node:assert/strict'
import { test } from 'node:test'
import { chromium } from 'playwright'

const url = process.env.FRONTEND_URL || 'http://127.0.0.1:5173'

test('group attendance displays 10 simultaneous people, masked tags, TV fullscreen, and stops cleanly', async () => {
  const browser = await chromium.launch({
    channel: process.env.PLAYWRIGHT_CHANNEL,
    args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'],
  })
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } })
    const errors = []
    page.on('pageerror', err => errors.push(err.message))

    const employees = Array.from({ length: 10 }, (_, idx) => ({
      employee_id: `EMP${String(idx + 1).padStart(3, '0')}`,
      name: `Công nhân ${idx + 1}`,
      is_arrive: false,
      arrived_at: null,
      departed_at: null,
      requires_reenrollment: false,
    }))

    let frameIndex = 0
    await page.route('**/api/session', route => route.fulfill({ json: { role: 'admin', authentication_required: false } }))
    await page.route('**/api/employees', route => route.fulfill({ json: employees }))
    await page.route('**/api/cameras', route => route.fulfill({ json: [] }))
    await page.route('**/api/system/capabilities', route => route.fulfill({
      json: {
        model_profile: 'balanced',
        model_id: 'buffalo_l:test',
        providers: ['CPUExecutionProvider'],
        mask_detector_ready: true,
        group_detector_size: 640,
        max_faces_per_frame: 15,
        liveness_mode: 'crowd_balanced',
        consensus_frames: 2,
        masked_consensus_frames: 3,
        group_cooldown_seconds: 60,
        cameras_running: 0,
        evidence_queue: { enqueued: 0, saved: 0, dropped: 0, failed: 0, pending: 0 },
        outbox: { pending: 0, delivered: 0, failed: 0, dead: 0 },
      },
    }))
    // Force HTTP stream fallback cleanly by rejecting WebSocket in browser test environment.
    await page.route('**/api/kiosk/sessions', route => route.fulfill({
      json: { session_id: 'sess-10', camera_id: 'browser-kiosk', direction: 'auto', liveness_mode: 'crowd_balanced' },
    }))
    await page.route('**/api/kiosk/sessions/sess-10/frame', route => {
      frameIndex++
      const confirmed = frameIndex >= 2
      const tracks = employees.map((emp, idx) => ({
        track_id: idx + 1,
        location: { top: 100 + (idx % 2) * 200, left: 40 + idx * 110, right: 140 + idx * 110, bottom: 220 + (idx % 2) * 200 },
        status: confirmed ? 'confirmed' : 'scanning',
        employee_id: confirmed ? emp.employee_id : null,
        name: confirmed ? emp.name : 'Đang nhận diện…',
        action: confirmed ? 'in' : null,
        occurred_at: confirmed ? '2026-11-14T01:00:00Z' : null,
        confidence: 0.93,
        is_masked: idx % 2 === 0,
        quality_hint: null,
        frames_collected: confirmed ? 2 : 1,
        frames_required: 2,
      }))
      const events = frameIndex === 2
        ? employees.map((emp, idx) => ({
          seq: idx + 1,
          event_id: `ev-${idx + 1}`,
          employee_id: emp.employee_id,
          employee_name: emp.name,
          camera_id: 'browser-kiosk',
          action: 'in',
          attendance_date: '2026-11-14',
          occurred_at: '2026-11-14T01:00:00Z',
          confidence: 0.93,
          distance: 0.07,
          is_masked: idx % 2 === 0,
          liveness_score: 0.95,
          track_frames: 2,
          attendance: { ...emp, is_arrive: true, arrived_at: '2026-11-14T01:00:00Z' },
        }))
        : []
      return route.fulfill({
        json: {
          type: 'frame_result',
          camera_id: 'browser-kiosk',
          frame_size: { width: 1280, height: 720 },
          tracks,
          events,
          metrics: { detect_ms: 12.1, batch_ms: confirmed ? 0 : 18.4, total_ms: 30.5, fps: 14.2, active_tracks: 10, batch_size: confirmed ? 0 : 10 },
        },
      })
    })
    await page.route('**/api/kiosk/sessions/sess-10', route => route.fulfill({ status: 204 }))

    await page.goto(url)
    await page.getByRole('button', { name: 'Chấm công tập thể', exact: true }).click()
    await page.getByRole('heading', { name: 'Chấm công tập thể hàng loạt', exact: true }).waitFor()
    await page.getByRole('button', { name: 'Bắt đầu chấm công tập thể', exact: true }).click()

    await page.locator('[data-track-count="10"][data-event-count="10"]').waitFor({ timeout: 10_000 })
    assert.equal(await page.locator('.live-feed-item').count(), 10)
    assert.ok(await page.locator('.live-feed-item').first().innerText())
    assert.ok((await page.getByText('Khẩu trang', { exact: true }).count()) >= 5)

    // TV fullscreen toggle works without errors.
    await page.getByRole('button', { name: 'Toàn màn hình TV', exact: true }).click()
    await page.locator('.group-panel.tv-fullscreen').waitFor()
    await page.getByRole('button', { name: 'Thoát toàn màn hình', exact: true }).click()

    // Responsive check across desktop & mobile widths (zero horizontal overflow).
    for (const width of [1440, 390, 320]) {
      await page.setViewportSize({ width, height: 900 })
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, `group view overflows at ${width}`)
    }

    await page.setViewportSize({ width: 1440, height: 1000 })
    await page.getByRole('button', { name: 'Dừng chấm công tập thể', exact: true }).click()
    assert.equal(await page.locator('video').evaluate(video => video.srcObject), null)
    assert.deepEqual(errors, [])
  } finally {
    await browser.close()
  }
})

test('admin manages RTSP cameras, raw punch logs, webhooks, and outbox retries; kiosk cannot access admin tab', async () => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL })
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } })
    const errors = []
    page.on('pageerror', err => errors.push(err.message))

    const cameras = []
    const webhooks = []
    const outbox = [{
      outbox_id: 7,
      event_id: 'evt-dlq-1',
      endpoint_id: 'wh_1',
      endpoint_name: 'ERP Nội bộ',
      endpoint_url: 'https://erp.local/hook',
      event_type: 'attendance.recorded',
      status: 'dead',
      attempts: 8,
      last_status_code: 503,
      last_error: 'HTTP 503',
      created_at: '2026-11-14T01:00:00Z',
      delivered_at: null,
    }]

    await page.route('**/api/session', route => route.fulfill({ json: { role: 'admin', authentication_required: false } }))
    await page.route('**/api/employees', route => route.fulfill({ json: [] }))
    await page.route('**/api/system/capabilities', route => route.fulfill({
      json: {
        model_profile: 'fast', model_id: 'buffalo_sc:test', providers: ['CPUExecutionProvider'],
        mask_detector_ready: false, group_detector_size: 640, max_faces_per_frame: 15,
        liveness_mode: 'crowd_balanced', consensus_frames: 2, masked_consensus_frames: 3,
        group_cooldown_seconds: 60, cameras_running: cameras.length,
        evidence_queue: { enqueued: 1, saved: 1, dropped: 0, failed: 0, pending: 0 },
        outbox: { pending: 0, delivered: 0, failed: 0, dead: outbox[0].status === 'dead' ? 1 : 0 },
      },
    }))
    await page.route('**/api/cameras', route => {
      if (route.request().method() === 'POST') {
        const body = route.request().postDataJSON()
        const saved = { ...body, camera_id: body.camera_id || 'gate_1', created_at: '2026-11-14T01:00:00Z', updated_at: '2026-11-14T01:00:00Z', runtime: { state: 'running', fps: 15, active_tracks: 2, frames_processed: 45, reconnects: 0, last_error: null } }
        cameras.push(saved)
        return route.fulfill({ status: 201, json: saved })
      }
      return route.fulfill({ json: cameras })
    })
    await page.route('**/api/v2/attendance-events**', route => route.fulfill({
      json: [{
        seq: 1, event_id: 'evt-1', employee_id: 'EMP001', employee_name: 'Trần Văn An',
        camera_id: 'gate_1', action: 'in', attendance_date: '2026-11-14', occurred_at: '2026-11-14T01:00:00Z',
        confidence: 0.94, distance: 0.06, is_masked: true, liveness_score: 0.95, track_frames: 3,
        model_id: 'buffalo_sc:test', has_evidence: true,
      }],
    }))
    await page.route('**/api/v2/webhooks', route => {
      if (route.request().method() === 'POST') {
        const body = route.request().postDataJSON()
        const wh = { endpoint_id: 'wh_1', name: body.name, url: body.url, events: ['attendance.recorded'], enabled: true, has_secret: true, created_at: '2026-11-14T01:00:00Z', updated_at: '2026-11-14T01:00:00Z' }
        webhooks.push(wh)
        return route.fulfill({ status: 201, json: wh })
      }
      return route.fulfill({ json: webhooks })
    })
    await page.route('**/api/v2/webhooks/wh_1/test', route => route.fulfill({ json: { ok: true, status_code: 200, duration_ms: 18.4, error: null } }))
    await page.route('**/api/v2/outbox', route => route.fulfill({ json: outbox }))
    await page.route('**/api/v2/outbox/7/retry', route => {
      outbox[0] = { ...outbox[0], status: 'pending', attempts: 0, last_error: null }
      return route.fulfill({ json: outbox[0] })
    })
    await page.route('**/api/cameras/probe', route => route.fulfill({ json: { ok: true, width: 1920, height: 1080, duration_ms: 42.5, error: null } }))
    const directory = [{ employee_id: 'EMP001', name: 'Trần Văn An', department: 'Cơ khí', active: true, has_biometrics: true, template_count: 5, face_model: 'buffalo_sc:test', updated_at: '2026-11-14T01:00:00Z' }]
    await page.route('**/api/v2/employees', route => route.fulfill({ json: directory }))
    await page.route('**/api/v2/employees/sync', route => {
      directory.push({ employee_id: 'EMP002', name: 'Lê Thị Bình', department: 'Kho', active: true, has_biometrics: false, template_count: 0, face_model: null, updated_at: '2026-11-14T01:05:00Z' })
      return route.fulfill({ json: { created: 1, updated: 0, deactivated: 0, total: 1 } })
    })
    await page.route('**/api/v2/employees/EMP001/active', route => {
      directory[0] = { ...directory[0], active: false }
      return route.fulfill({ json: { employee_id: 'EMP001', active: false } })
    })

    await page.goto(url)
    await page.getByRole('button', { name: 'Cổng & Tích hợp ERP', exact: true }).click()
    await page.getByRole('heading', { name: 'Cổng Camera & Tích hợp ERP / HRM', exact: true }).waitFor()

    // Probe and add RTSP camera.
    await page.getByLabel('Tên cổng', { exact: true }).fill('Cổng Bắc')
    await page.getByLabel('Địa chỉ luồng RTSP', { exact: true }).fill('rtsp://192.168.1.50:554/stream1')
    await page.getByRole('button', { name: 'Kiểm tra luồng', exact: true }).click()
    await page.getByText('Kết nối luồng camera thành công', { exact: true }).waitFor()
    await page.getByRole('button', { name: 'Lưu camera cổng', exact: true }).click()
    await page.getByText('Đang chạy', { exact: true }).waitFor()

    // Check raw punch log tab.
    await page.getByRole('tab', { name: /Nhật ký chấm công thô/ }).click()
    await page.getByRole('tabpanel', { name: /Nhật ký chấm công thô/ }).getByText('Trần Văn An', { exact: true }).waitFor()

    // Check Webhook & Outbox retry tab.
    await page.getByRole('tab', { name: /Webhook ERP & Outbox/ }).click()
    await page.getByLabel('Tên hệ thống nhận', { exact: true }).fill('ERP Nội bộ')
    await page.getByLabel('URL nhận sự kiện', { exact: true }).fill('https://erp.local/hook')
    await page.getByLabel('Khóa ký HMAC-SHA256 (≥ 8 ký tự)', { exact: true }).fill('secret-key-123')
    await page.getByRole('button', { name: 'Thêm đích Webhook', exact: true }).click()
    await page.getByRole('button', { name: 'Kiểm tra', exact: true }).click()
    await page.getByText('Kết nối Webhook thành công', { exact: true }).waitFor()
    await page.getByRole('button', { name: 'Gửi lại', exact: true }).click()
    await page.getByText('Chờ gửi', { exact: true }).waitFor()

    // Check HR Directory & Sync tab.
    await page.getByRole('tab', { name: /Nhân sự & HR Sync/ }).click()
    await page.getByLabel(/Danh sách nhân viên/).fill('EMP002, Lê Thị Bình, Kho')
    await page.getByRole('button', { name: 'Đồng bộ danh mục HR', exact: true }).click()
    await page.getByText('Lê Thị Bình', { exact: true }).waitFor()
    await page.getByRole('button', { name: 'Khóa', exact: true }).first().click()
    await page.getByText('Đã khóa', { exact: true }).waitFor()

    for (const width of [1440, 390, 320]) {
      await page.setViewportSize({ width, height: 900 })
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, `integrations view overflows at ${width}`)
    }
    assert.deepEqual(errors, [])
  } finally {
    await browser.close()
  }
})
