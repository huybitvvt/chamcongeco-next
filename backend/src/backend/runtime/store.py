"""SQLite WAL store: each reservation/commit/event+outbox is an atomic transaction."""

from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from .errors import AppError, unavailable


def templates_for(employee: dict, model_id: str) -> list:
    if employee.get("active", True) is False:
        return []
    profiles = employee.get("face_profiles") or {}
    if model_id in profiles:
        return profiles[model_id]
    if employee.get("face_model", "dlib-v1") == model_id:
        if employee.get("face_templates"):
            return employee["face_templates"]
        if employee.get("face_encoding"):
            return [employee["face_encoding"]]
    return []


def replace_profile(previous: dict, changes: dict) -> dict:
    profiles = dict(previous.get("face_profiles") or {})
    old_model = previous.get("face_model", "dlib-v1")
    if previous.get("face_encoding"):
        profiles.setdefault(old_model, previous.get("face_templates") or [previous["face_encoding"]])
    profiles[changes["face_model"]] = changes["face_templates"]
    return {**previous, **changes, "face_profiles": profiles}


def public_employee(employee: dict, attendance: dict | None, model_id: str) -> dict:
    attendance = attendance or {}
    return dict(
        employee_id=employee["employee_id"],
        name=employee["name"],
        is_arrive=bool(attendance.get("arrived_at")),
        arrived_at=attendance.get("arrived_at"),
        departed_at=attendance.get("departed_at"),
        requires_reenrollment=not bool(templates_for(employee, model_id)),
    )


def receipt_result(request: dict, employee: dict, row: dict, model_id: str, *, changed: bool) -> dict:
    return dict(
        faces=request["context"]["faces"],
        attendance_updated=[employee["employee_id"]] if changed else [],
        attendance=[public_employee(employee, row, model_id)],
        request_id=request["request_id"],
        status="confirmed",
        action=request["action"],
        replayed=not changed,
    )


def _event_row(row) -> dict:
    value = dict(row)
    value["is_masked"] = bool(value["is_masked"])
    return value


def _camera_row(row) -> dict:
    value = dict(row)
    value["enabled"] = bool(value["enabled"])
    return value


def _webhook_row(row, *, include_secret: bool = False) -> dict:
    value = dict(row)
    value["events"] = json.loads(value["events"])
    value["enabled"] = bool(value["enabled"])
    if not include_secret:
        value.pop("secret", None)
        value["has_secret"] = True
    return value


def _outbox_row(row) -> dict:
    value = dict(row)
    value["payload"] = json.loads(value["payload"])
    return value


def _erp_payload(event: dict, employee: dict) -> dict:
    return {
        "event": "attendance.recorded",
        "event_id": event["event_id"],
        "seq": event["seq"],
        "employee_id": event["employee_id"],
        "employee_name": event["employee_name"],
        "department": employee.get("department") or "",
        "camera_id": event["camera_id"],
        "action": event["action"],
        "attendance_date": event["attendance_date"],
        "occurred_at": event["occurred_at"],
        "confidence": round(float(event["confidence"]), 4),
        "is_masked": bool(event["is_masked"]),
        "liveness_score": round(float(event["liveness_score"]), 4) if event["liveness_score"] is not None else None,
        "track_frames": int(event["track_frames"]),
    }


class SqliteStore:
    def __init__(self, path: Path, *, cooldown: int = 30, pending_timeout: int = 120, group_cooldown: int = 60):
        self.path = path
        self.cooldown = cooldown
        self.pending_timeout = pending_timeout
        self.group_cooldown = group_cooldown
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS employees (
                    number INTEGER PRIMARY KEY AUTOINCREMENT,
                    employee_id TEXT UNIQUE,
                    name_key TEXT NOT NULL UNIQUE,
                    profile TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attendance_gallery_state (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    revision INTEGER NOT NULL DEFAULT 0
                );
                INSERT OR IGNORE INTO attendance_gallery_state(singleton) VALUES (1);
                CREATE TRIGGER IF NOT EXISTS attendance_gallery_insert AFTER INSERT ON employees
                BEGIN UPDATE attendance_gallery_state SET revision = revision + 1; END;
                CREATE TRIGGER IF NOT EXISTS attendance_gallery_update AFTER UPDATE ON employees
                BEGIN UPDATE attendance_gallery_state SET revision = revision + 1; END;
                CREATE TRIGGER IF NOT EXISTS attendance_gallery_delete AFTER DELETE ON employees
                BEGIN UPDATE attendance_gallery_state SET revision = revision + 1; END;
                CREATE TABLE IF NOT EXISTS attendance (
                    attendance_date TEXT NOT NULL,
                    employee_id TEXT NOT NULL REFERENCES employees(employee_id),
                    arrived_at TEXT NOT NULL,
                    departed_at TEXT,
                    last_distance REAL NOT NULL,
                    checkin_photo TEXT,
                    checkout_photo TEXT,
                    PRIMARY KEY(attendance_date,employee_id),
                    CHECK(departed_at IS NULL OR julianday(departed_at) >= julianday(arrived_at))
                );
                CREATE TABLE IF NOT EXISTS punch_requests (
                    request_id TEXT PRIMARY KEY,
                    employee_id TEXT NOT NULL REFERENCES employees(employee_id),
                    attendance_date TEXT NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('in','out')),
                    status TEXT NOT NULL CHECK(status IN ('pending','confirmed','abandoned')),
                    occurred_at TEXT NOT NULL,
                    created_epoch REAL NOT NULL,
                    model_id TEXT NOT NULL,
                    context TEXT NOT NULL,
                    result TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_pending_punch
                    ON punch_requests(employee_id,attendance_date) WHERE status='pending';

                CREATE TABLE IF NOT EXISTS cameras (
                    camera_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    source_type TEXT NOT NULL CHECK(source_type IN ('rtsp', 'usb', 'browser')),
                    source_url TEXT NOT NULL DEFAULT '',
                    direction TEXT NOT NULL DEFAULT 'auto' CHECK(direction IN ('auto', 'in', 'out')),
                    liveness_mode TEXT NOT NULL DEFAULT 'crowd_balanced'
                        CHECK(liveness_mode IN ('strict', 'crowd_balanced', 'off')),
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS attendance_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    employee_id TEXT NOT NULL REFERENCES employees(employee_id),
                    employee_name TEXT NOT NULL,
                    camera_id TEXT NOT NULL DEFAULT 'browser-kiosk',
                    action TEXT NOT NULL CHECK(action IN ('in', 'out', 'punch')),
                    attendance_date TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    occurred_epoch REAL NOT NULL,
                    confidence REAL NOT NULL,
                    distance REAL NOT NULL,
                    is_masked INTEGER NOT NULL DEFAULT 0,
                    liveness_score REAL,
                    track_frames INTEGER NOT NULL DEFAULT 1,
                    model_id TEXT NOT NULL,
                    evidence_path TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_attendance_events_date_seq
                    ON attendance_events(attendance_date, seq);
                CREATE INDEX IF NOT EXISTS idx_attendance_events_emp_epoch
                    ON attendance_events(employee_id, occurred_epoch);

                CREATE TABLE IF NOT EXISTS webhook_endpoints (
                    endpoint_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    secret TEXT NOT NULL,
                    events TEXT NOT NULL DEFAULT '["attendance.recorded"]',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS integration_outbox (
                    outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL,
                    endpoint_id TEXT NOT NULL REFERENCES webhook_endpoints(endpoint_id) ON DELETE CASCADE,
                    event_type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending', 'delivered', 'failed', 'dead')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_epoch REAL NOT NULL,
                    last_status_code INTEGER,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    delivered_at TEXT,
                    UNIQUE(event_id, endpoint_id)
                );
                CREATE INDEX IF NOT EXISTS idx_outbox_due
                    ON integration_outbox(status, next_retry_epoch);
            """)

    @contextmanager
    def connection(self, *, write: bool = False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=10000")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except sqlite3.Error as error:
            db.rollback()
            raise unavailable() from error
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def close(self):
        pass

    def check_health(self):
        with self.connection() as db:
            db.execute("SELECT 1").fetchone()

    def _enqueue_outbox(self, db: sqlite3.Connection, event: dict, employee: dict, now_epoch: float, now_iso: str):
        payload = json.dumps(_erp_payload(event, employee), ensure_ascii=False, allow_nan=False)
        endpoints = db.execute(
            "SELECT endpoint_id, events FROM webhook_endpoints WHERE enabled=1"
        ).fetchall()
        for ep in endpoints:
            subscribed = json.loads(ep["events"])
            if "attendance.recorded" not in subscribed and "*" not in subscribed:
                continue
            db.execute(
                """
                INSERT OR IGNORE INTO integration_outbox(
                    event_id, endpoint_id, event_type, payload, status, attempts, next_retry_epoch, created_at
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (event["event_id"], ep["endpoint_id"], "attendance.recorded", payload, "pending", 0, now_epoch, now_iso),
            )

    def list_employees(self) -> list[dict]:
        with self.connection() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT profile FROM employees ORDER BY number")]

    def load_gallery(self, model_id: str, since: int | None) -> tuple[int, list[dict] | None]:
        with self.connection() as db:
            db.execute("BEGIN")  # Read revision and profiles from one WAL snapshot.
            revision = db.execute("SELECT revision FROM attendance_gallery_state WHERE singleton=1").fetchone()[0]
            if since == revision:
                return revision, None
            employees = []
            for row in db.execute("SELECT profile FROM employees ORDER BY number"):
                employee = json.loads(row[0])
                if employee.get("active", True) is not False:
                    employees.append(
                        {
                            "employee_id": employee["employee_id"],
                            "name": employee["name"],
                            "department": employee.get("department", ""),
                            "templates": templates_for(employee, model_id),
                        }
                    )
            return revision, employees

    def create_employee(self, employee: dict) -> dict:
        with self.connection(write=True) as db:
            try:
                supplied_id = employee.get("employee_id")
                numeric = (
                    int(supplied_id[4:])
                    if supplied_id and supplied_id.startswith("emp_") and supplied_id[4:].isdigit()
                    else None
                )
                cursor = db.execute(
                    "INSERT INTO employees(number,employee_id,name_key,profile) VALUES(?,?,?,?)",
                    (numeric, supplied_id, employee["name"].casefold(), "{}"),
                )
                employee = {
                    "active": True,
                    **employee,
                    "employee_id": supplied_id or f"emp_{cursor.lastrowid:03d}",
                }
                db.execute(
                    "UPDATE employees SET employee_id=?,profile=? WHERE number=?",
                    (employee["employee_id"], json.dumps(employee, allow_nan=False), cursor.lastrowid),
                )
                return employee
            except sqlite3.IntegrityError as error:
                raise AppError("duplicate_employee", "Tên hoặc mã nhân viên đã tồn tại.", 409) from error

    def update_face(self, employee_id: str, changes: dict) -> dict:
        with self.connection(write=True) as db:
            row = db.execute("SELECT profile FROM employees WHERE employee_id=?", (employee_id,)).fetchone()
            if row is None:
                raise AppError("employee_not_found", "Không tìm thấy nhân viên.", 404)
            employee = replace_profile(json.loads(row[0]), changes)
            employee["active"] = True
            db.execute(
                "UPDATE employees SET profile=? WHERE employee_id=?",
                (json.dumps(employee, allow_nan=False), employee_id),
            )
            return employee

    def sync_employees(self, items: list[dict], now_iso: str) -> dict:
        """Upsert HR directory records while strictly preserving enrolled biometrics."""
        created = 0
        updated = 0
        deactivated = 0
        with self.connection(write=True) as db:
            for item in items:
                emp_id = item["employee_id"].strip()
                name = " ".join(item["name"].split())
                department = (item.get("department") or "").strip()
                active = bool(item.get("active", True))
                row = db.execute("SELECT profile FROM employees WHERE employee_id=?", (emp_id,)).fetchone()
                if row is None:
                    profile = {
                        "employee_id": emp_id,
                        "name": name,
                        "department": department,
                        "active": active,
                        "created_at": now_iso,
                        "face_profiles": {},
                    }
                    try:
                        db.execute(
                            "INSERT INTO employees(employee_id,name_key,profile) VALUES(?,?,?)",
                            (emp_id, name.casefold(), json.dumps(profile, allow_nan=False)),
                        )
                    except sqlite3.IntegrityError as error:
                        raise AppError(
                            "duplicate_employee", f"Trùng tên nhân viên khi đồng bộ: {name}", 409
                        ) from error
                    created += 1
                    if not active:
                        deactivated += 1
                else:
                    profile = json.loads(row[0])
                    was_active = profile.get("active", True)
                    profile["name"] = name
                    profile["department"] = department
                    profile["active"] = active
                    profile["updated_at"] = now_iso
                    try:
                        db.execute(
                            "UPDATE employees SET name_key=?, profile=? WHERE employee_id=?",
                            (name.casefold(), json.dumps(profile, allow_nan=False), emp_id),
                        )
                    except sqlite3.IntegrityError as error:
                        raise AppError(
                            "duplicate_employee", f"Trùng tên nhân viên khi cập nhật: {name}", 409
                        ) from error
                    updated += 1
                    if was_active and not active:
                        deactivated += 1
        return {"created": created, "updated": updated, "deactivated": deactivated, "total": len(items)}

    def set_employee_active(self, employee_id: str, active: bool, now_iso: str) -> dict:
        with self.connection(write=True) as db:
            row = db.execute("SELECT profile FROM employees WHERE employee_id=?", (employee_id,)).fetchone()
            if row is None:
                raise AppError("employee_not_found", "Không tìm thấy nhân viên.", 404)
            profile = json.loads(row[0])
            profile["active"] = bool(active)
            profile["updated_at"] = now_iso
            db.execute(
                "UPDATE employees SET profile=? WHERE employee_id=?",
                (json.dumps(profile, allow_nan=False), employee_id),
            )
            return profile

    def list_attendance(self, day: str) -> list[dict]:
        with self.connection() as db:
            return [
                dict(row)
                for row in db.execute("SELECT * FROM attendance WHERE attendance_date=? ORDER BY arrived_at", (day,))
            ]

    @staticmethod
    def _request(row) -> dict | None:
        if row is None:
            return None
        value = dict(row)
        value["context"] = json.loads(value["context"])
        value["result"] = json.loads(value["result"]) if value["result"] else None
        return value

    def get_request(self, request_id: str) -> dict | None:
        with self.connection() as db:
            return self._request(
                db.execute("SELECT * FROM punch_requests WHERE request_id=?", (request_id,)).fetchone()
            )

    def expire_request(self, request_id: str, now: datetime) -> dict:
        with self.connection(write=True) as db:
            db.execute(
                "UPDATE punch_requests SET status='abandoned' WHERE request_id=? AND status='pending' AND created_epoch<?",
                (request_id, now.timestamp() - self.pending_timeout),
            )
            return self._request(
                db.execute("SELECT * FROM punch_requests WHERE request_id=?", (request_id,)).fetchone()
            )

    def reserve(
        self, request_id: str, employee_id: str, action: str, now: datetime, model_id: str, context: dict
    ) -> dict:
        day, timestamp, epoch = now.date().isoformat(), now.isoformat(), now.timestamp()
        with self.connection(write=True) as db:
            previous = self._request(
                db.execute("SELECT * FROM punch_requests WHERE request_id=?", (request_id,)).fetchone()
            )
            if previous:
                if previous["employee_id"] != employee_id:
                    raise AppError("request_conflict", "Lượt chấm công đã thuộc nhân viên khác.", 409)
                if previous["status"] == "pending" and previous["created_epoch"] < epoch - self.pending_timeout:
                    db.execute("UPDATE punch_requests SET status='abandoned' WHERE request_id=?", (request_id,))
                    previous["status"] = "abandoned"
                    return previous
                if previous["status"] == "abandoned":
                    raise AppError("request_expired", "Lượt trước đã hết hạn. Hãy bắt đầu lượt mới.", 409)
                return previous
            db.execute(
                "UPDATE punch_requests SET status='abandoned' WHERE employee_id=? AND attendance_date=? AND status='pending' AND created_epoch<?",
                (employee_id, day, epoch - self.pending_timeout),
            )
            if db.execute(
                "SELECT 1 FROM punch_requests WHERE employee_id=? AND attendance_date=? AND status='pending'",
                (employee_id, day),
            ).fetchone():
                raise AppError(
                    "punch_pending", "Nhân viên đang có lượt chấm công chưa hoàn tất. Vui lòng thử lại.", 409
                )
            employee = db.execute("SELECT profile FROM employees WHERE employee_id=?", (employee_id,)).fetchone()
            if employee is None:
                raise AppError("employee_not_found", "Không tìm thấy nhân viên.", 404)
            employee = json.loads(employee[0])
            row = db.execute(
                "SELECT * FROM attendance WHERE attendance_date=? AND employee_id=?", (day, employee_id)
            ).fetchone()
            saved = dict(row) if row else None
            selected = ("out" if saved else "in") if action == "auto" else action
            if selected == "out" and saved is None:
                raise AppError("arrival_required", "Chưa có giờ vào hôm nay.")
            duplicate = bool(saved and ((selected == "in") or saved["departed_at"]))
            if (
                action == "auto"
                and saved
                and not saved["departed_at"]
                and epoch - datetime.fromisoformat(saved["arrived_at"]).timestamp() < self.cooldown
            ):
                selected, duplicate = "in", True
            request = dict(
                request_id=request_id,
                employee_id=employee_id,
                attendance_date=day,
                action=selected,
                status="confirmed" if duplicate else "pending",
                occurred_at=timestamp,
                created_epoch=epoch,
                model_id=model_id,
                context=context,
                result=None,
            )
            if duplicate:
                request["result"] = receipt_result(request, employee, saved, model_id, changed=False)
            db.execute(
                "INSERT INTO punch_requests VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    request_id,
                    employee_id,
                    day,
                    selected,
                    request["status"],
                    timestamp,
                    epoch,
                    model_id,
                    json.dumps(context, allow_nan=False),
                    json.dumps(request["result"]) if duplicate else None,
                ),
            )
            return request

    def complete(self, request_id: str, photo_path: str) -> dict:
        with self.connection(write=True) as db:
            request = self._request(
                db.execute("SELECT * FROM punch_requests WHERE request_id=?", (request_id,)).fetchone()
            )
            if request is None or request["status"] == "abandoned":
                raise AppError("request_expired", "Lượt chấm công không còn hiệu lực.", 409)
            if request["status"] == "confirmed":
                return request["result"]
            day, emp, at = request["attendance_date"], request["employee_id"], request["occurred_at"]
            distance = float(request["context"]["distance"])
            if request["action"] == "in":
                cursor = db.execute(
                    "INSERT OR IGNORE INTO attendance(attendance_date,employee_id,arrived_at,last_distance,checkin_photo) VALUES(?,?,?,?,?)",
                    (day, emp, at, distance, photo_path),
                )
            else:
                cursor = db.execute(
                    "UPDATE attendance SET departed_at=?,last_distance=?,checkout_photo=? WHERE attendance_date=? AND employee_id=? AND departed_at IS NULL AND julianday(arrived_at)<=julianday(?)",
                    (at, distance, photo_path, day, emp, at),
                )
            changed = cursor.rowcount > 0
            row = db.execute(
                "SELECT * FROM attendance WHERE attendance_date=? AND employee_id=?", (day, emp)
            ).fetchone()
            if row is None:
                raise AppError("arrival_required", "Chưa có giờ vào hôm nay.")
            employee = json.loads(db.execute("SELECT profile FROM employees WHERE employee_id=?", (emp,)).fetchone()[0])
            result = receipt_result(request, employee, dict(row), request["model_id"], changed=changed)
            db.execute(
                "UPDATE punch_requests SET status='confirmed',result=? WHERE request_id=?",
                (json.dumps(result, allow_nan=False), request_id),
            )
            if changed:
                epoch = request["created_epoch"]
                ev_cursor = db.execute(
                    """
                    INSERT OR IGNORE INTO attendance_events(
                        event_id, employee_id, employee_name, camera_id, action, attendance_date,
                        occurred_at, occurred_epoch, confidence, distance, is_masked, liveness_score,
                        track_frames, model_id, evidence_path, created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        request_id,
                        emp,
                        employee["name"],
                        "single-kiosk",
                        request["action"],
                        day,
                        at,
                        epoch,
                        max(0.0, min(1.0, 1.0 - distance)),
                        distance,
                        int(request["context"].get("is_masked", False)),
                        request["context"].get("liveness_score"),
                        request["context"].get("track_frames", 1),
                        request["model_id"],
                        photo_path,
                        at,
                    ),
                )
                if ev_cursor.rowcount > 0:
                    ev_row = _event_row(
                        db.execute("SELECT * FROM attendance_events WHERE event_id=?", (request_id,)).fetchone()
                    )
                    self._enqueue_outbox(db, ev_row, employee, epoch, at)
            return result

    def record_group_event(
        self,
        *,
        event_id: str,
        employee_id: str,
        camera_id: str,
        direction: str,
        now: datetime,
        model_id: str,
        confidence: float,
        distance: float,
        is_masked: bool = False,
        liveness_score: float | None = None,
        track_frames: int = 1,
        cooldown_seconds: int | None = None,
    ) -> dict:
        """Atomically record a walk-through attendance event + daily summary + ERP outbox."""
        day, timestamp, epoch = now.date().isoformat(), now.isoformat(), now.timestamp()
        cd = self.group_cooldown if cooldown_seconds is None else cooldown_seconds
        with self.connection(write=True) as db:
            existing = db.execute("SELECT * FROM attendance_events WHERE event_id=?", (event_id,)).fetchone()
            if existing is not None:
                emp_row = db.execute("SELECT profile FROM employees WHERE employee_id=?", (employee_id,)).fetchone()
                employee = json.loads(emp_row[0]) if emp_row else {"employee_id": employee_id, "name": existing["employee_name"]}
                att_row = db.execute(
                    "SELECT * FROM attendance WHERE attendance_date=? AND employee_id=?", (day, employee_id)
                ).fetchone()
                return {
                    "recorded": False,
                    "cooldown": True,
                    "event": _event_row(existing),
                    "attendance": public_employee(employee, dict(att_row) if att_row else None, model_id),
                }

            emp_row = db.execute("SELECT profile FROM employees WHERE employee_id=?", (employee_id,)).fetchone()
            if emp_row is None:
                raise AppError("employee_not_found", "Không tìm thấy nhân viên.", 404)
            employee = json.loads(emp_row[0])
            if employee.get("active", True) is False:
                raise AppError("employee_inactive", "Nhân viên đã ngừng hoạt động.", 403)

            recent = db.execute(
                "SELECT * FROM attendance_events WHERE employee_id=? ORDER BY occurred_epoch DESC LIMIT 1",
                (employee_id,),
            ).fetchone()
            att_row = db.execute(
                "SELECT * FROM attendance WHERE attendance_date=? AND employee_id=?", (day, employee_id)
            ).fetchone()
            saved = dict(att_row) if att_row else None

            if recent is not None and cd > 0 and (epoch - float(recent["occurred_epoch"])) < cd:
                return {
                    "recorded": False,
                    "cooldown": True,
                    "event": _event_row(recent),
                    "attendance": public_employee(employee, saved, model_id),
                }

            if direction in {"in", "out"}:
                selected = direction
            elif saved is None:
                selected = "in"
            elif saved["departed_at"] is None:
                arrived_epoch = datetime.fromisoformat(saved["arrived_at"]).timestamp()
                if epoch - arrived_epoch < self.cooldown:
                    return {
                        "recorded": False,
                        "cooldown": True,
                        "event": _event_row(recent) if recent else None,
                        "attendance": public_employee(employee, saved, model_id),
                    }
                selected = "out"
            else:
                selected = "punch"

            db.execute(
                """
                INSERT INTO attendance_events(
                    event_id, employee_id, employee_name, camera_id, action, attendance_date,
                    occurred_at, occurred_epoch, confidence, distance, is_masked, liveness_score,
                    track_frames, model_id, evidence_path, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    event_id,
                    employee_id,
                    employee["name"],
                    camera_id,
                    selected,
                    day,
                    timestamp,
                    epoch,
                    float(confidence),
                    float(distance),
                    1 if is_masked else 0,
                    float(liveness_score) if liveness_score is not None else None,
                    int(track_frames),
                    model_id,
                    None,
                    timestamp,
                ),
            )
            if selected == "in":
                db.execute(
                    "INSERT OR IGNORE INTO attendance(attendance_date,employee_id,arrived_at,last_distance) VALUES(?,?,?,?)",
                    (day, employee_id, timestamp, float(distance)),
                )
            elif selected == "out" and saved is not None and saved["departed_at"] is None:
                db.execute(
                    "UPDATE attendance SET departed_at=?,last_distance=? WHERE attendance_date=? AND employee_id=? AND departed_at IS NULL AND julianday(arrived_at)<=julianday(?)",
                    (timestamp, float(distance), day, employee_id, timestamp),
                )

            updated_att = db.execute(
                "SELECT * FROM attendance WHERE attendance_date=? AND employee_id=?", (day, employee_id)
            ).fetchone()
            event = _event_row(db.execute("SELECT * FROM attendance_events WHERE event_id=?", (event_id,)).fetchone())
            self._enqueue_outbox(db, event, employee, epoch, timestamp)
            return {
                "recorded": True,
                "cooldown": False,
                "event": event,
                "attendance": public_employee(employee, dict(updated_att) if updated_att else None, model_id),
            }

    def update_event_evidence(self, event_id: str, evidence_path: str) -> None:
        with self.connection(write=True) as db:
            row = db.execute(
                "SELECT employee_id, attendance_date, action FROM attendance_events WHERE event_id=?", (event_id,)
            ).fetchone()
            if row is None:
                return
            db.execute("UPDATE attendance_events SET evidence_path=? WHERE event_id=?", (evidence_path, event_id))
            if row["action"] == "in":
                db.execute(
                    "UPDATE attendance SET checkin_photo=? WHERE attendance_date=? AND employee_id=? AND checkin_photo IS NULL",
                    (evidence_path, row["attendance_date"], row["employee_id"]),
                )
            elif row["action"] == "out":
                db.execute(
                    "UPDATE attendance SET checkout_photo=? WHERE attendance_date=? AND employee_id=? AND checkout_photo IS NULL",
                    (evidence_path, row["attendance_date"], row["employee_id"]),
                )

    def list_events(
        self,
        *,
        after_seq: int = 0,
        day: str | None = None,
        camera_id: str | None = None,
        employee_id: str | None = None,
        masked_only: bool = False,
        limit: int = 200,
        descending: bool = False,
    ) -> list[dict]:
        clauses = ["seq > ?"]
        params: list = [max(0, int(after_seq))]
        if day:
            clauses.append("attendance_date = ?")
            params.append(day)
        if camera_id:
            clauses.append("camera_id = ?")
            params.append(camera_id)
        if employee_id:
            clauses.append("employee_id = ?")
            params.append(employee_id)
        if masked_only:
            clauses.append("is_masked = 1")
        order = "DESC" if descending else "ASC"
        params.append(max(1, min(1000, int(limit))))
        sql = f"SELECT * FROM attendance_events WHERE {' AND '.join(clauses)} ORDER BY seq {order} LIMIT ?"
        with self.connection() as db:
            return [_event_row(row) for row in db.execute(sql, params).fetchall()]

    # --- Cameras CRUD ---

    def list_cameras(self) -> list[dict]:
        with self.connection() as db:
            return [_camera_row(row) for row in db.execute("SELECT * FROM cameras ORDER BY created_at, camera_id").fetchall()]

    def get_camera(self, camera_id: str) -> dict | None:
        with self.connection() as db:
            row = db.execute("SELECT * FROM cameras WHERE camera_id=?", (camera_id,)).fetchone()
            return _camera_row(row) if row else None

    def upsert_camera(
        self,
        *,
        camera_id: str | None,
        name: str,
        source_type: str,
        source_url: str,
        direction: str,
        liveness_mode: str,
        enabled: bool,
        now_iso: str,
    ) -> dict:
        cid = (camera_id or f"cam_{uuid4().hex[:8]}").strip()
        with self.connection(write=True) as db:
            existing = db.execute("SELECT created_at FROM cameras WHERE camera_id=?", (cid,)).fetchone()
            created = existing["created_at"] if existing else now_iso
            db.execute(
                """
                INSERT INTO cameras(camera_id,name,source_type,source_url,direction,liveness_mode,enabled,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(camera_id) DO UPDATE SET
                    name=excluded.name,
                    source_type=excluded.source_type,
                    source_url=excluded.source_url,
                    direction=excluded.direction,
                    liveness_mode=excluded.liveness_mode,
                    enabled=excluded.enabled,
                    updated_at=excluded.updated_at
                """,
                (cid, name, source_type, source_url, direction, liveness_mode, 1 if enabled else 0, created, now_iso),
            )
            return _camera_row(db.execute("SELECT * FROM cameras WHERE camera_id=?", (cid,)).fetchone())

    def delete_camera(self, camera_id: str) -> bool:
        with self.connection(write=True) as db:
            cursor = db.execute("DELETE FROM cameras WHERE camera_id=?", (camera_id,))
            return cursor.rowcount > 0

    # --- Webhooks & ERP Outbox ---

    def list_webhooks(self) -> list[dict]:
        with self.connection() as db:
            return [
                _webhook_row(row)
                for row in db.execute("SELECT * FROM webhook_endpoints ORDER BY created_at, endpoint_id").fetchall()
            ]

    def get_webhook(self, endpoint_id: str, *, include_secret: bool = False) -> dict | None:
        with self.connection() as db:
            row = db.execute("SELECT * FROM webhook_endpoints WHERE endpoint_id=?", (endpoint_id,)).fetchone()
            return _webhook_row(row, include_secret=include_secret) if row else None

    def create_webhook(
        self, *, name: str, url: str, secret: str, events: list[str], enabled: bool, now_iso: str
    ) -> dict:
        eid = f"wh_{uuid4().hex[:10]}"
        with self.connection(write=True) as db:
            db.execute(
                "INSERT INTO webhook_endpoints VALUES(?,?,?,?,?,?,?,?)",
                (eid, name, url, secret, json.dumps(events), 1 if enabled else 0, now_iso, now_iso),
            )
            return _webhook_row(db.execute("SELECT * FROM webhook_endpoints WHERE endpoint_id=?", (eid,)).fetchone())

    def update_webhook(
        self,
        endpoint_id: str,
        *,
        name: str | None = None,
        url: str | None = None,
        secret: str | None = None,
        events: list[str] | None = None,
        enabled: bool | None = None,
        now_iso: str,
    ) -> dict:
        with self.connection(write=True) as db:
            row = db.execute("SELECT * FROM webhook_endpoints WHERE endpoint_id=?", (endpoint_id,)).fetchone()
            if row is None:
                raise AppError("webhook_not_found", "Không tìm thấy webhook.", 404)
            current = _webhook_row(row, include_secret=True)
            db.execute(
                """
                UPDATE webhook_endpoints
                SET name=?, url=?, secret=?, events=?, enabled=?, updated_at=?
                WHERE endpoint_id=?
                """,
                (
                    current["name"] if name is None else name,
                    current["url"] if url is None else url,
                    current["secret"] if secret is None else secret,
                    json.dumps(current["events"] if events is None else events),
                    1 if (current["enabled"] if enabled is None else enabled) else 0,
                    now_iso,
                    endpoint_id,
                ),
            )
            return _webhook_row(
                db.execute("SELECT * FROM webhook_endpoints WHERE endpoint_id=?", (endpoint_id,)).fetchone()
            )

    def delete_webhook(self, endpoint_id: str) -> bool:
        with self.connection(write=True) as db:
            cursor = db.execute("DELETE FROM webhook_endpoints WHERE endpoint_id=?", (endpoint_id,))
            return cursor.rowcount > 0

    def list_outbox(self, *, status: str | None = None, limit: int = 100) -> list[dict]:
        sql = """
            SELECT o.*, w.name AS endpoint_name, w.url AS endpoint_url
            FROM integration_outbox o
            JOIN webhook_endpoints w ON w.endpoint_id = o.endpoint_id
        """
        params: list = []
        if status:
            sql += " WHERE o.status = ?"
            params.append(status)
        sql += " ORDER BY o.outbox_id DESC LIMIT ?"
        params.append(max(1, min(500, int(limit))))
        with self.connection() as db:
            return [_outbox_row(row) for row in db.execute(sql, params).fetchall()]

    def outbox_summary(self) -> dict:
        counts = {"pending": 0, "delivered": 0, "failed": 0, "dead": 0}
        with self.connection() as db:
            for row in db.execute("SELECT status, COUNT(*) AS n FROM integration_outbox GROUP BY status").fetchall():
                if row["status"] in counts:
                    counts[row["status"]] = int(row["n"])
        return counts

    def claim_due_outbox(self, now_epoch: float, *, limit: int = 20) -> list[dict]:
        with self.connection() as db:
            rows = db.execute(
                """
                SELECT o.*, w.url, w.secret
                FROM integration_outbox o
                JOIN webhook_endpoints w ON w.endpoint_id = o.endpoint_id
                WHERE w.enabled = 1 AND o.status IN ('pending', 'failed') AND o.next_retry_epoch <= ?
                ORDER BY o.outbox_id ASC
                LIMIT ?
                """,
                (now_epoch, max(1, int(limit))),
            ).fetchall()
            return [_outbox_row(row) for row in rows]

    def mark_outbox_delivered(self, outbox_id: int, status_code: int, delivered_at: str) -> None:
        with self.connection(write=True) as db:
            db.execute(
                """
                UPDATE integration_outbox
                SET status='delivered', attempts=attempts+1, last_status_code=?, last_error=NULL, delivered_at=?
                WHERE outbox_id=?
                """,
                (status_code, delivered_at, outbox_id),
            )

    def mark_outbox_failed(
        self,
        outbox_id: int,
        *,
        attempts: int,
        next_retry_epoch: float,
        status_code: int | None,
        error: str,
        dead: bool,
    ) -> None:
        with self.connection(write=True) as db:
            db.execute(
                """
                UPDATE integration_outbox
                SET status=?, attempts=?, next_retry_epoch=?, last_status_code=?, last_error=?
                WHERE outbox_id=? AND status != 'delivered'
                """,
                ("dead" if dead else "failed", attempts, next_retry_epoch, status_code, error[:240], outbox_id),
            )

    def retry_outbox(self, outbox_id: int, now_epoch: float) -> dict:
        with self.connection(write=True) as db:
            row = db.execute("SELECT outbox_id FROM integration_outbox WHERE outbox_id=?", (outbox_id,)).fetchone()
            if row is None:
                raise AppError("outbox_not_found", "Không tìm thấy sự kiện đồng bộ.", 404)
            db.execute(
                "UPDATE integration_outbox SET status='pending', attempts=0, next_retry_epoch=?, last_error=NULL WHERE outbox_id=?",
                (now_epoch, outbox_id),
            )
            updated = db.execute(
                """
                SELECT o.*, w.name AS endpoint_name, w.url AS endpoint_url
                FROM integration_outbox o
                JOIN webhook_endpoints w ON w.endpoint_id = o.endpoint_id
                WHERE o.outbox_id=?
                """,
                (outbox_id,),
            ).fetchone()
            return _outbox_row(updated)
