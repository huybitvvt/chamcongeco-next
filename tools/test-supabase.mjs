// PostgreSQL/PLpgSQL contract checks. PGlite is single-connection; this does not
// certify real Supabase Storage, network behavior, or cross-session advisory locks.
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { randomUUID } from 'node:crypto'
import { PGlite } from '@electric-sql/pglite'

const db = new PGlite()
let checks = 0
const check = (actual, expected) => { assert.deepEqual(actual, expected); checks++ }
const scalar = async (sql, params = []) => (await db.query(sql, params)).rows[0].value
const model = 'buffalo_sc:sql-fixture'
const day = '2026-11-14'
const context = { distance: 0.1, faces: [{ employee_id: 'emp_001', name: 'Synthetic SQL', location: { top: 0, right: 100, bottom: 100, left: 0 }, distance: 0.1 }] }
const reserve = (id, now, action = 'auto', employee = 'emp_001') => scalar('select public.reserve_attendance_request($1,$2,$3,$4,$5,$6,$7) as value', [id, employee, action, now, day, model, context])
const complete = (id, path) => scalar('select public.complete_attendance_request($1,$2) as value', [id, path])
const gallery = (since = null, modelId = model) =>
  scalar('select public.sync_attendance_gallery($1,$2) as value', [modelId, since])
const photo = async (request) => {
  const path = `${day}/${request.employee_id}/${request.action}/${request.request_id}.jpg`
  await db.query('insert into storage.objects(bucket_id,name) values($1,$2) on conflict do nothing', ['attendance-photos', path])
  return path
}
try {
  await db.exec(`create role anon; create role authenticated; create role service_role bypassrls;
    create schema storage; create table storage.objects(bucket_id text, name text, primary key(bucket_id,name));
    grant usage on schema public,storage to service_role; grant all on storage.objects to service_role;`)
  const base = await readFile(new URL('../backend/supabase/schema.sql', import.meta.url), 'utf8')
  const migration = await readFile(new URL('../backend/supabase/003_runtime.sql', import.meta.url), 'utf8')
  const migrationV4 = await readFile(new URL('../backend/supabase/004_multiface_erp.sql', import.meta.url), 'utf8')
  const migrationV5 = await readFile(new URL('../backend/supabase/005_gallery_sync.sql', import.meta.url), 'utf8')
  const migrationV6 = await readFile(new URL('../backend/supabase/006_cloudfly_evidence.sql', import.meta.url), 'utf8')
  await db.exec(base)
  await db.exec(migration)
  await db.exec(migration)
  await db.exec(migrationV4)
  await db.exec(migrationV4)
  await db.exec('set role service_role')
  await db.query('insert into public.employees(name,image_filename,face_encoding,face_model,face_templates) values($1,$2,$3,$4,$5)', ['Synthetic SQL', 'synthetic.jpg', Array(512).fill(0.1), model, [Array(512).fill(0.1)]])
  await db.exec('reset role')
  await db.exec(migrationV5)
  await db.exec(migrationV5)
  await db.exec(migrationV6)
  await db.exec(migrationV6)
  await db.exec('set role service_role')
  const initial = await gallery()
  check(initial.employees[0].templates, [Array(512).fill(0.1)])
  check(await gallery(initial.revision), { revision: initial.revision })
  const firstId = randomUUID()
  let first = await reserve(firstId, '2026-11-14T08:30:00+07:00')
  check(first.status, 'pending')
  check((await complete(firstId, 'missing.jpg')).error.code, 'photo_required')
  check(await scalar('select count(*)::int as value from attendance'), 0)
  const conflict = await reserve(randomUUID(), '2026-11-14T08:30:01+07:00')
  check(conflict.error.code, 'punch_pending')
  const arrived = await complete(firstId, await photo(first))
  check(arrived.status, 'confirmed')
  check(arrived.action, 'in')
  check(arrived.attendance_updated, ['emp_001'])
  check(await complete(firstId, 'ignored-on-retry'), arrived)
  check((await reserve(firstId, '2026-11-14T17:30:00+07:00')).result, arrived)
  check((await reserve(firstId, '2026-11-14T17:30:00+07:00', 'auto', 'other')).error.code, 'request_conflict')
  const doubleClick = await reserve(randomUUID(), '2026-11-14T08:30:03+07:00')
  check(doubleClick.status, 'confirmed')
  check(doubleClick.action, 'in')
  check(doubleClick.result.attendance[0].departed_at, null)
  const leavingId = randomUUID()
  const leaving = await reserve(leavingId, '2026-11-14T17:30:00+07:00')
  check(leaving.action, 'out')
  const departed = await complete(leavingId, await photo(leaving))
  check(departed.attendance[0].arrived_at, arrived.attendance[0].arrived_at)
  check(new Date(departed.attendance[0].departed_at).toISOString(), '2026-11-14T10:30:00.000Z')
  const repeat = await reserve(randomUUID(), '2026-11-14T18:30:00+07:00')
  check(repeat.status, 'confirmed')
  check(repeat.result.attendance_updated, [])
  check(await scalar('select count(*)::int as value from attendance'), 1)
  check(await gallery(initial.revision), { revision: initial.revision })
  await db.query('insert into employees(name,image_filename,face_encoding) values($1,$2,$3)', ['Legacy SQL', 'legacy.jpg', Array(128).fill(0.2)])
  const added = await gallery(initial.revision)
  check(added.employees.map(e => e.templates), [null, []])
  check((await gallery(null, 'dlib-v1')).employees[1].templates, [Array(128).fill(0.2)])
  const updated = await scalar('select update_employee_face($1,$2) as value', ['emp_002', { face_encoding: Array(512).fill(0.2), face_model: model, face_templates: [Array(512).fill(0.2)], image_filename: 'new.jpg', face_updated_at: '2026-11-14T01:30:00Z', consented_at: '2026-11-14T01:30:00Z' }])
  check(updated.face_encoding.length, 512)
  check(updated.face_profiles['dlib-v1'][0].length, 128)
  const changed = await gallery(added.revision)
  check(changed.employees.map(e => e.templates), [null, [Array(512).fill(0.2)]])
  check((await gallery(null, 'dlib-v1')).employees[1].templates, [Array(128).fill(0.2)])
  await db.exec("update public.employees set name='Renamed', department='Test' where employee_id='emp_002'")
  const renamed = await gallery(changed.revision)
  check(renamed.employees[1], { employee_id: 'emp_002', name: 'Renamed', department: 'Test', templates: null })
  await db.exec("update public.employees set active=false where employee_id='emp_002'")
  const inactive = await gallery(renamed.revision)
  check(inactive.employees.map(e => e.employee_id), ['emp_001'])
  await db.exec("update public.employees set active=true where employee_id='emp_002'")
  check((await gallery(inactive.revision)).employees[1].templates, [Array(512).fill(0.2)])
  check((await reserve(randomUUID(), '2026-11-14T08:30:00+07:00', 'out', 'emp_002')).error.code, 'arrival_required')
  const expiredId = randomUUID()
  const expired = await reserve(expiredId, '2026-11-14T08:30:00+07:00', 'auto', 'emp_002')
  await reserve(randomUUID(), '2026-11-14T08:33:00+07:00', 'auto', 'emp_002')
  check((await complete(expiredId, await photo(expired))).error.code, 'request_expired')
  const pendingId = (await scalar("select request_id as value from punch_requests where employee_id='emp_002' and status='pending'"))
  const abandoned = await scalar('select expire_attendance_request($1,$2) as value', [pendingId, '2026-11-14T08:36:00+07:00'])
  check(abandoned.status, 'abandoned')
  check((await reserve(pendingId, '2026-11-14T08:36:01+07:00', 'auto', 'emp_002')).error.code, 'request_expired')
  await db.query('insert into public.employees(name,image_filename,face_encoding,face_model,face_templates,department) values($1,$2,$3,$4,$5,$6)', ['Balanced Profile', 'bal.jpg', Array(512).fill(0.3), 'buffalo_l:r50-fixture', [Array(512).fill(0.3)], 'Production'])
  await db.query('insert into public.cameras(camera_id,name,source_type,source_url) values($1,$2,$3,$4)', ['gate_a', 'Cổng chính A', 'rtsp', 'rtsp://127.0.0.1/stream'])
  await db.query('insert into public.attendance_events(event_id,employee_id,employee_name,camera_id,action,attendance_date,occurred_at,confidence,distance,is_masked,model_id) values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)', [randomUUID(), 'emp_001', 'Synthetic SQL', 'gate_a', 'in', day, '2026-11-14T08:30:00+07:00', 0.91, 0.09, true, model])
  await db.query('insert into public.webhook_endpoints(endpoint_id,name,url,secret) values($1,$2,$3,$4)', ['wh_01', 'ERP Test', 'https://erp.example.local/hook', 'secret-key'])
  check(await scalar('select count(*)::int as value from public.attendance_events'), 1)
  const beforeDelete = await gallery()
  await db.exec("begin; delete from public.employees where employee_id='emp_003'; rollback")
  check(await gallery(beforeDelete.revision), { revision: beforeDelete.revision })
  await db.exec("delete from public.employees where employee_id='emp_003'")
  const removed = await gallery(beforeDelete.revision)
  check(removed.employees.map(e => e.employee_id), ['emp_001', 'emp_002'])
  check(removed.employees.map(e => e.templates), [null, null])
  await db.query('update employees set face_profiles = $1 where employee_id = $2', [{ [model]: [] }, 'emp_001'])
  const cleared = await gallery(removed.revision)
  check(cleared.employees[0].templates, [])
  await db.query('update employees set face_profiles = $1 where employee_id = $2', [{ [model]: null }, 'emp_002'])
  const noProfile = await gallery(cleared.revision)
  check(noProfile.employees[1].templates, [])
  await db.exec("insert into employees(employee_id, name, image_filename) values ('HR1', 'HR import', '')")
  check((await gallery()).employees.find(e => e.employee_id === 'HR1').templates, [])
  const enrolled = await scalar('select update_employee_face($1,$2) as value', ['HR1', {
    face_encoding: Array(512).fill(0.4), face_templates: [Array(512).fill(0.4)],
    face_model: model, image_filename: 'hr.jpg', face_updated_at: day, consented_at: day,
  }])
  check(enrolled.face_profiles['dlib-v1'], [])
  check((await gallery()).employees.find(e => e.employee_id === 'HR1').templates.length, 1)
  const cloudId = randomUUID()
  const cloud = await reserve(cloudId, '2026-11-14T09:00:00+07:00', 'in', 'emp_002')
  check(cloud.status, 'pending')
  const key = `s3://test-photos/${day}/single/in/${cloudId}.jpg`
  check((await complete(cloudId, key)).error.code, 'photo_required')
  await db.query('insert into cloudfly_evidence(request_id,photo_path,etag,size_bytes) values($1,$2,$3,$4)', [cloudId, key, 'stub-etag', 211])
  check((await complete(cloudId, key.replace('test-photos', 'another-bucket'))).error.code, 'photo_required')
  check((await complete(cloudId, key)).status, 'confirmed')
  check((await complete(cloudId, key)).status, 'confirmed')
  check(await scalar("select checkin_photo as value from attendance where employee_id='emp_002'"), key)
  const invalidId = randomUUID()
  await reserve(invalidId, '2026-11-14T10:00:00+07:00', 'out', 'emp_002')
  const wrongPath = key.replace('single/in', 'group/out').replace(cloudId, invalidId)
  await db.query('insert into cloudfly_evidence(request_id,photo_path,etag,size_bytes) values($1,$2,$3,$4)', [invalidId, wrongPath, 'stub-etag', 211])
  check((await complete(invalidId, wrongPath)).error.code, 'photo_required')
  await db.exec('reset role; begin; truncate public.employees cascade')
  check((await gallery(noProfile.revision)).employees, [])
  await db.exec('rollback; set role authenticated')
  await assert.rejects(() => db.query('select * from public.cloudfly_evidence'), /permission denied/); checks++
  check(await scalar("select has_table_privilege('authenticated','public.cloudfly_evidence','INSERT') as value"), false)
  await assert.rejects(() => gallery(), /permission denied/); checks++
  await db.exec('reset role; set role anon')
  check(await scalar("select has_table_privilege('anon','public.cloudfly_evidence','INSERT') as value"), false)
  await assert.rejects(() => gallery(), /permission denied/); checks++
  await assert.rejects(() => db.query('select * from public.attendance_gallery_state'), /permission denied/); checks++
  await assert.rejects(() => db.query('select * from public.employees'), /permission denied/); checks++
  await assert.rejects(() => db.query('select * from public.attendance_events'), /permission denied/); checks++
  await assert.rejects(() => db.query('select * from public.webhook_endpoints'), /permission denied/); checks++
  await assert.rejects(() => complete(firstId, 'unauthorized'), /permission denied/); checks++
  console.log(`PASS: ${checks} PostgreSQL migration/RPC checks (PGlite, synthetic data).`)
} finally { await db.close() }
