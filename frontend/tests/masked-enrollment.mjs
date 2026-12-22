import assert from 'node:assert/strict'
import { test } from 'node:test'
import { chromium } from 'playwright'
import { cameraArgs, consent, instrumentCamera, openEnrollment, png } from './helpers/enrollment.mjs'

test('capture, release, correct an invalid mask and save without discarding the clear face', async () => {
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL, args: cameraArgs })
  try {
    const page = await browser.newPage()
    page.setDefaultTimeout(10000)
    const errors = []
    page.on('pageerror', err => errors.push(err.message))
    await instrumentCamera(page)
    await openEnrollment(page)
    await consent(page)
    const button = name => page.getByRole('button', { name, exact: true })
    await button('Tải ảnh lên').click()
    await page.locator('#face-image').setInputFiles(png)
    await button('Mở camera chụp khẩu trang').focus()
    await page.keyboard.press('Enter')
    await button('Chụp ảnh khẩu trang').click()
    await page.waitForFunction(() => window.cameraStreams.every(s => !s.active))
    const posts = []
    await page.route('**/api/employees', route => {
      posts.push(route.request().postDataBuffer().toString())
      if (posts.length === 1) return route.fulfill({ status: 422, json: {
        code: 'mask_not_detected', image_index: 1, detail: 'Chụp lại ảnh khẩu trang.',
      } })
      return route.fulfill({ status: 201, json: { name: 'Test', employee_id: 'test1', template_count: 2 } })
    })
    await button('Lưu nhân viên').click()
    await page.getByText('Chụp lại ảnh khẩu trang.').waitFor()
    await button('Xóa ảnh khẩu trang').click()
    await page.locator('#masked-face-image').setInputFiles(png)
    await page.setViewportSize({ width: 390, height: 850 })
    await button('Lưu nhân viên').click()
    await page.getByText('Đăng ký thành công').waitFor()
    assert.equal(posts.length, 2)
    for (const post of posts) {
      assert.match(post, /\["front","masked"\]/)
      assert.equal(post.match(/name="image"/g)?.length, 2)
    }
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1))
    assert.deepEqual(errors, [])
  } finally {
    await browser.close()
  }
})
