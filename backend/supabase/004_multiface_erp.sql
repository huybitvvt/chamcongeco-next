-- Run after 003_runtime.sql. Additive migration for multi-face profiles,
-- cameras, immutable raw attendance event ledger, and ERP/HRM webhook outbox.
begin;

alter table public.employees add column if not exists department text not null default '';
alter table public.employees add column if not exists active boolean not null default true;

-- HR directory imports may precede the employee's first enrollment.
alter table public.employees alter column face_encoding drop not null;
alter table public.employees drop constraint if exists face_encoding_model_dimensions;
alter table public.employees add constraint face_encoding_model_dimensions check (
    face_encoding is null
    or (face_model = 'dlib-v1' and cardinality(face_encoding) = 128)
    or (
        (
            face_model like 'buffalo_sc:%'
            or face_model like 'buffalo_l:%'
            or face_model like 'max_mask:%'
            or face_model like 'lvface:%'
            or face_model like 'auraface:%'
        )
        and cardinality(face_encoding) = 512
    )
);

create table if not exists public.cameras (
    camera_id text primary key,
    name text not null,
    source_type text not null check (source_type in ('rtsp', 'usb', 'browser')),
    source_url text not null default '',
    direction text not null default 'auto' check (direction in ('auto', 'in', 'out')),
    liveness_mode text not null default 'crowd_balanced' check (liveness_mode in ('strict', 'crowd_balanced', 'off')),
    enabled boolean not null default true,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists public.attendance_events (
    seq bigserial primary key,
    event_id uuid not null unique,
    employee_id text not null references public.employees(employee_id),
    employee_name text not null,
    camera_id text not null default 'browser-kiosk',
    action text not null check (action in ('in', 'out', 'punch')),
    attendance_date date not null,
    occurred_at timestamptz not null,
    confidence double precision not null,
    distance double precision not null,
    is_masked boolean not null default false,
    liveness_score double precision,
    track_frames integer not null default 1,
    model_id text not null,
    evidence_path text,
    created_at timestamptz not null default now()
);
create index if not exists idx_attendance_events_date_seq
    on public.attendance_events(attendance_date, seq);
create index if not exists idx_attendance_events_emp_occurred
    on public.attendance_events(employee_id, occurred_at desc);

create table if not exists public.webhook_endpoints (
    endpoint_id text primary key,
    name text not null,
    url text not null,
    secret text not null,
    events jsonb not null default '["attendance.recorded"]'::jsonb,
    enabled boolean not null default true,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists public.integration_outbox (
    outbox_id bigserial primary key,
    event_id uuid not null,
    endpoint_id text not null references public.webhook_endpoints(endpoint_id) on delete cascade,
    event_type text not null,
    payload jsonb not null,
    status text not null check (status in ('pending', 'delivered', 'failed', 'dead')),
    attempts integer not null default 0,
    next_retry_epoch double precision not null,
    last_status_code integer,
    last_error text,
    created_at timestamptz not null default now(),
    delivered_at timestamptz,
    unique (event_id, endpoint_id)
);
create index if not exists idx_integration_outbox_due
    on public.integration_outbox(status, next_retry_epoch);

alter table public.cameras enable row level security;
alter table public.attendance_events enable row level security;
alter table public.webhook_endpoints enable row level security;
alter table public.integration_outbox enable row level security;

revoke all on public.cameras, public.attendance_events, public.webhook_endpoints, public.integration_outbox
    from anon, authenticated;
grant all on public.cameras, public.attendance_events, public.webhook_endpoints, public.integration_outbox
    to service_role;
grant usage, select on sequence public.attendance_events_seq_seq, public.integration_outbox_outbox_id_seq
    to service_role;

commit;
