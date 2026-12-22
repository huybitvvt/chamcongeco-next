-- Run after 004_multiface_erp.sql. Only employee writes invalidate the gallery.
begin;

create table if not exists public.attendance_gallery_state (
    singleton boolean primary key default true check (singleton),
    revision bigint not null default 0 check (revision >= 0)
);
insert into public.attendance_gallery_state (singleton) values (true) on conflict do nothing;
alter table public.attendance_gallery_state enable row level security;
revoke all on public.attendance_gallery_state from public, anon, authenticated, service_role;
grant select, update (revision) on public.attendance_gallery_state to service_role;

alter table public.employees add column if not exists gallery_face_revision bigint not null default 0;

create or replace function public.advance_attendance_gallery()
returns trigger language plpgsql set search_path = '' as $$
declare next_revision bigint;
begin
    -- A transactional row lock orders revisions by commit, including concurrent
    -- writers. A sequence or wall clock alone could skip a late commit.
    update public.attendance_gallery_state set revision = revision + 1
        where singleton returning revision into strict next_revision;
    if tg_op = 'TRUNCATE' then return null; end if;
    if tg_op = 'DELETE' then return old; end if;
    new.gallery_face_revision := next_revision;
    if tg_op = 'UPDATE' and new.employee_id = old.employee_id and new.active = old.active
        and new.face_model = old.face_model
        and new.face_encoding is not distinct from old.face_encoding
        and new.face_templates = old.face_templates and new.face_profiles = old.face_profiles then
        -- Directory-only edits need new metadata but can reuse the cached vectors.
        new.gallery_face_revision := old.gallery_face_revision;
    end if;
    return new;
end;
$$;
revoke all on function public.advance_attendance_gallery() from public, anon, authenticated;
drop trigger if exists attendance_gallery_change on public.employees;
create trigger attendance_gallery_change before insert or update or delete on public.employees
    for each row execute function public.advance_attendance_gallery();
drop trigger if exists attendance_gallery_clear on public.employees;
create trigger attendance_gallery_clear after truncate on public.employees
    for each statement execute function public.advance_attendance_gallery();

-- STABLE gives the version and all rows the same MVCC snapshot. Return one
-- JSON value so the PostgREST row limit cannot silently truncate the roster.
create or replace function public.sync_attendance_gallery(p_model_id text, p_since bigint)
returns jsonb language plpgsql stable set search_path = '' as $$
declare current_revision bigint;
begin
    select revision into strict current_revision from public.attendance_gallery_state where singleton;
    if p_since = current_revision then
        return jsonb_build_object('revision', current_revision);
    end if;
    return jsonb_build_object('revision', current_revision, 'employees', (
        select coalesce(jsonb_agg(jsonb_build_object(
            'employee_id', e.employee_id, 'name', e.name, 'department', e.department,
            'templates', case
                -- null means reuse. An empty array explicitly removes any old vectors.
                when p_since < current_revision and e.gallery_face_revision <= p_since then null
                when e.face_profiles ? p_model_id then
                    coalesce(nullif(e.face_profiles -> p_model_id, 'null'::jsonb), '[]'::jsonb)
                when e.face_model <> p_model_id then '[]'::jsonb
                when jsonb_array_length(e.face_templates) > 0 then e.face_templates
                when e.face_encoding is not null then jsonb_build_array(e.face_encoding)
                else '[]'::jsonb
            end
        ) order by e.created_at, e.employee_id), '[]'::jsonb)
        from public.employees e where e.active
    ));
end;
$$;
revoke all on function public.sync_attendance_gallery(text,bigint) from public, anon, authenticated;
grant execute on function public.sync_attendance_gallery(text,bigint) to service_role;

commit;
