-- CloudFly receipts are issued only by the backend after a private S3 HEAD.
-- Never create placeholder rows in storage.objects.
begin;
create table if not exists public.cloudfly_evidence (
    request_id uuid primary key references public.punch_requests(request_id) on delete cascade,
    photo_path text unique not null,
    etag text not null check (length(btrim(etag)) between 1 and 256),
    size_bytes bigint not null check (size_bytes > 0),
    verified_at timestamptz not null default now()
);
alter table public.cloudfly_evidence enable row level security;
revoke all on public.cloudfly_evidence from public, anon, authenticated, service_role;
grant select, insert on public.cloudfly_evidence to service_role;

-- Retain the locks, idempotency and Supabase Storage checks from 003.
create or replace function public.complete_attendance_request(p_request_id uuid,p_photo_path text)
returns jsonb language plpgsql set search_path=public as $$
declare r public.punch_requests; e public.employees; a public.attendance;
        changed boolean; count_changed integer; expected text;
begin
    perform pg_advisory_xact_lock(hashtextextended(p_request_id::text,0));
    select * into r from punch_requests where request_id=p_request_id;
    if not found or r.status='abandoned' then return attendance_error('request_expired','Lượt chấm công không còn hiệu lực.'); end if;
    if r.status='confirmed' then return r.result; end if;
    perform pg_advisory_xact_lock(hashtextextended(r.employee_id||':'||r.attendance_date::text,0));
    -- Re-read AFTER the employee/day lock: expiry from another intent may have
    -- abandoned this request while completion waited. Avoid opposite row-lock order.
    select * into r from punch_requests where request_id=p_request_id for update;
    if r.status='abandoned' then return attendance_error('request_expired','Lượt chấm công không còn hiệu lực.'); end if;
    expected := r.attendance_date::text||'/'||r.employee_id||'/'||r.action||'/'||r.request_id::text||'.jpg';
    if p_photo_path like 's3://%' then
        expected := '/'||r.attendance_date::text||'/single/'||r.action||'/'||r.request_id::text||'.jpg';
        if p_photo_path !~ '^s3://[a-z0-9][a-z0-9-]{1,61}[a-z0-9]/'
           or substring(p_photo_path from '^s3://[^/]+(/.*)$') is distinct from expected
           or not exists(select 1 from public.cloudfly_evidence
                         where request_id=r.request_id and photo_path=p_photo_path) then
            return attendance_error('photo_required','Ảnh minh chứng chưa được lưu.',503);
        end if;
    elsif p_photo_path is distinct from expected
          or not exists(select 1 from storage.objects where bucket_id='attendance-photos' and name=p_photo_path) then
        return attendance_error('photo_required','Ảnh minh chứng chưa được lưu.',503);
    end if;
    if r.action='in' then
        insert into attendance(attendance_date,employee_id,is_arrive,arrived_at,last_distance,checkin_photo)
            values(r.attendance_date,r.employee_id,true,r.occurred_at,(r.context->>'distance')::double precision,p_photo_path)
            on conflict(attendance_date,employee_id) do nothing;
    else
        update attendance set departed_at=r.occurred_at,last_distance=(r.context->>'distance')::double precision,checkout_photo=p_photo_path
            where attendance_date=r.attendance_date and employee_id=r.employee_id and departed_at is null and arrived_at<=r.occurred_at;
    end if;
    get diagnostics count_changed = row_count;
    changed := count_changed>0;
    select * into a from attendance where attendance_date=r.attendance_date and employee_id=r.employee_id;
    if not found then return attendance_error('arrival_required','Chưa có giờ vào hôm nay.',422); end if;
    select * into e from employees where employee_id=r.employee_id;
    update punch_requests set status='confirmed',result=attendance_receipt(r,e,a,changed) where request_id=p_request_id returning * into r;
    return r.result;
end;
$$;
revoke all on function public.complete_attendance_request(uuid,text) from public,anon,authenticated;
grant execute on function public.complete_attendance_request(uuid,text) to service_role;
commit;
