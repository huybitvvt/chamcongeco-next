import assert from 'node:assert/strict'
import { test } from 'node:test'
import { chromium } from 'playwright'

const url = process.env.FRONTEND_URL || 'http://127.0.0.1:5173'
const employee = { employee_id: 'TEST', name: 'Mẫu thử', is_arrive: false, requires_reenrollment: false }

async function setup(t) {
  const browser = await chromium.launch({
    channel: process.env.PLAYWRIGHT_CHANNEL,
    args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'],
  })
  t.after(() => browser.close())
  const page = await browser.newPage({ viewport: { width: 1366, height: 920 } })
  const errors = []
  page.on('pageerror', err => errors.push(err.message))
  t.after(() => assert.deepEqual(errors, []))
  await page.addInitScript(() => {
    navigator.mediaDevices.getUserMedia = async () => {
      const canvas = document.createElement('canvas')
      canvas.width = 640
      canvas.height = 360
      const ctx = canvas.getContext('2d')
      const draw = () => {
        ctx.fillStyle = window.motion ? '#ffffff' : '#404040'
        ctx.fillRect(0, 0, 640, 360)
      }
      draw()
      const stream = canvas.captureStream(10)
      const timer = setInterval(() => stream.active ? draw() : clearInterval(timer), 100)
      return stream
    }
    window.samples = 0
    window.Worker = class {
      postMessage({ id, type, bitmap }) {
        bitmap?.close()
        if (type === 'frame') window.samples++
        const data = type === 'presence' ? { id, type: 'ready' }
          : { id, type: 'frame', frame: { faceCount: window.face ? 1 : 0 } }
        queueMicrotask(() => this.onmessage({ data }))
      }
      terminate() { window.terminated = true }
    }
  })
  await page.route('**/api/session', r => r.fulfill({ json: { role: 'admin', authentication_required: false } }))
  await page.route('**/api/employees', r => r.fulfill({ json: [employee] }))
  await page.route('**/api/system/capabilities', r => r.fulfill({ json: { model_profile: 'fast' } }))
  await page.route('**/api/cameras', r => r.fulfill({ json: [] }))
  return page
}

test('quiet group camera wakes on face, handles compact replies and stops its worker', async t => {
  const page = await setup(t)
  let sent = 0
  let config
  let active = false
  let activeFrames = 0
  const empty = {
    type: 'frame_result', camera_id: 'browser-kiosk', tracks: [], events: [],
    frame_size: { width: 640, height: 360 }, metrics: { fps: 5, total_ms: 10, batch_size: 0, active_tracks: 0 },
  }
  await page.routeWebSocket('**/api/ws/kiosk', ws => ws.onMessage(message => {
    if (typeof message === 'string') {
      config = JSON.parse(message)
      return ws.send(JSON.stringify({ type: 'ready' }))
    }
    sent++
    if (!active) return ws.send(sent === 1 ? JSON.stringify(empty) : '0')
    activeFrames++
    if (activeFrames === 1) {
      const track = { ...employee, track_id: 1, confidence: .89, status: 'confirmed', is_masked: true,
        location: { top: 40, right: 180, bottom: 220, left: 20 } }
      const event = { ...employee, track_id: 1, event_id: 'test1', employee_name: employee.name,
        action: 'in', is_masked: true, occurred_at: '2026-11-14T01:00:00Z', confidence: .89 }
      return ws.send(JSON.stringify({ ...empty, tracks: [track], events: [event] }))
    }
    if (activeFrames === 2) return ws.send(JSON.stringify({ type: 'boxes', boxes: [[1, 42, 182, 222, 22, .92]] }))
    ws.send('0')
  }))
  await page.goto(url)
  await page.getByRole('button', { name: 'Chấm công tập thể', exact: true }).click()
  await page.getByRole('button', { name: 'Bắt đầu chấm công tập thể' }).click()
  await page.waitForFunction(() => window.samples >= 2, null, { timeout: 10000 })
  assert.equal(config.updates, 'changes-v1')
  assert.equal(config.direction, 'auto')
  const idle = sent
  assert.ok(idle > 0)
  await page.waitForTimeout(1300)
  assert.equal(sent, idle)
  active = true
  await page.evaluate(() => { window.face = true })
  const confirmed = page.locator('[data-track-count="1"][data-event-count="1"]')
  await confirmed.waitFor({ timeout: 2500 })
  await page.waitForTimeout(900)
  assert.ok(activeFrames >= 3)
  assert.equal(await confirmed.count(), 1)
  await page.getByRole('button', { name: 'Dừng chấm công tập thể' }).click()
  assert.equal(await page.evaluate(() => window.terminated), true)
  const stopped = sent
  await page.waitForTimeout(400)
  assert.equal(sent, stopped)
})

test('individual punch goes through immediately and motion wakes an empty camera', async t => {
  const page = await setup(t)
  let sent = 0
  let active = false
  await page.route('**/api/recognize', r => {
    sent++
    return r.fulfill({ json: active ? {
      faces: [{ ...employee, distance: .2, location: { top: 80, left: 80, right: 200, bottom: 200 } }],
      attendance_updated: ['TEST'], status: 'confirmed', request_id: 'test', action: 'in', replayed: false,
      attendance: [{ ...employee, is_arrive: true, arrived_at: '2026-11-14T01:30:00Z' }],
    } : { faces: [], attendance_updated: [], attendance: [], status: 'pending' } })
  })
  await page.goto(url)
  await page.locator('.attendance-button').click()
  await page.waitForFunction(() => window.samples >= 2)
  const idle = sent
  assert.ok(idle > 0)
  await page.waitForTimeout(850)
  assert.equal(sent, idle)
  active = true
  await page.evaluate(() => { window.motion = true })
  await page.locator('.attendance-confirmation-badge').waitFor({ timeout: 1800 })
  assert.equal(sent, idle + 1)
  assert.equal(await page.evaluate(() => window.terminated), true)
  assert.equal(await page.locator('video').evaluate(video => video.srcObject), null)
})
