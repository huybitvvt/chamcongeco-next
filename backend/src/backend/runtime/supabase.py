"""Pooled server-only REST transport for Supabase/PostgREST including v2 multi-face & ERP tables."""

from datetime import datetime
from uuid import uuid4

import httpx

from .errors import AppError, unavailable
from .store import _erp_payload, public_employee


def create_client(url: str, secret: str) -> httpx.Client:
    return httpx.Client(
        base_url=url.rstrip("/"),
        headers={"apikey": secret, "Authorization": f"Bearer {secret}"},
        timeout=httpx.Timeout(10, connect=3, pool=2),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        follow_redirects=False,
    )


class SupabaseStore:
    def __init__(self, client: httpx.Client, *, cooldown=30, pending_timeout=120, group_cooldown=60):
        self.client = client
        self.cooldown = cooldown
        self.pending_timeout = pending_timeout
        self.group_cooldown = group_cooldown

    def _call(self, method: str, path: str, *, params=None, payload=None, extra_headers=None):
        headers = {"Prefer": "return=representation"}
        if extra_headers:
            headers.update(extra_headers)
        try:
            response = self.client.request(
                method, "/rest/v1/" + path, params=params, json=payload, headers=headers
            )
            if response.status_code == 409 and path == "employees":
                raise AppError("duplicate_employee", "Tên hoặc mã nhân viên đã tồn tại.", 409)
            response.raise_for_status()
            if response.status_code == 204 or not response.content:
                return []
            body = response.json()
            if isinstance(body, dict) and "error" in body:
                error = body["error"]
                raise AppError(error["code"], error["message"], int(error.get("status", 409)))
            return body
        except (httpx.HTTPError, ValueError) as error:
            raise unavailable() from error

    def close(self):
        self.client.close()

    def check_health(self):
        self._call("GET", "employees", params={"select": "employee_id", "limit": "1"})

    def load_gallery(self, model_id: str, since: int | None) -> tuple[int, list[dict] | None]:
        result = self._call("POST", "rpc/sync_attendance_gallery", payload={"p_model_id": model_id, "p_since": since})
        if not isinstance(result, dict) or type(result.get("revision")) is not int or result["revision"] < 0:
            raise unavailable()
        revision = result["revision"]
        if revision == since:
            if "employees" in result:
                raise unavailable()
            return revision, None
        rows = result.get("employees")
        if not isinstance(rows, list):
            raise unavailable()
        return revision, rows

    def list_employees(self):
        result, offset = [], 0
        while True:
            rows = self._call(
                "GET",
                "employees",
                params={
                    "select": "employee_id,name,image_filename,created_at,face_encoding,face_templates,face_profiles,face_model,face_updated_at,consented_at,department,active",
                    "order": "created_at.asc,employee_id.asc",
                    "limit": "500",
                    "offset": str(offset),
                },
            )
            if not isinstance(rows, list):
                raise unavailable()
            result.extend(rows)
            if len(rows) < 500:
                return result
            offset += 500

    def create_employee(self, employee):
        rows = self._call("POST", "employees", payload=employee)
        if not isinstance(rows, list) or len(rows) != 1:
            raise unavailable()
        return rows[0]

    def update_face(self, employee_id, changes):
        return self._call(
            "POST", "rpc/update_employee_face", payload={"p_employee_id": employee_id, "p_changes": changes}
        )

    def sync_employees(self, items: list[dict], now_iso: str) -> dict:
        created = 0
        updated = 0
        deactivated = 0
        for item in items:
            emp_id = item["employee_id"].strip()
            name = " ".join(item["name"].split())
            department = (item.get("department") or "").strip()
            active = bool(item.get("active", True))
            existing = self._call(
                "GET", "employees", params={"select": "employee_id,active", "employee_id": f"eq.{emp_id}", "limit": "1"}
            )
            if not existing:
                self._call(
                    "POST",
                    "employees",
                    payload={
                        "employee_id": emp_id,
                        "name": name,
                        "department": department,
                        "active": active,
                        "image_filename": "",
                        "created_at": now_iso,
                    },
                )
                created += 1
                if not active:
                    deactivated += 1
            else:
                was_active = existing[0].get("active", True) is not False
                self._call(
                    "PATCH",
                    "employees",
                    params={"employee_id": f"eq.{emp_id}"},
                    payload={"name": name, "department": department, "active": active},
                )
                updated += 1
                if was_active and not active:
                    deactivated += 1
        return {"created": created, "updated": updated, "deactivated": deactivated, "total": len(items)}

    def set_employee_active(self, employee_id: str, active: bool, now_iso: str) -> dict:
        rows = self._call(
            "PATCH",
            "employees",
            params={"employee_id": f"eq.{employee_id}"},
            payload={"active": bool(active)},
        )
        if not isinstance(rows, list) or not rows:
            raise AppError("employee_not_found", "Không tìm thấy nhân viên.", 404)
        return rows[0]

    def list_attendance(self, day):
        rows = self._call(
            "GET",
            "attendance",
            params={
                "select": "attendance_date,employee_id,arrived_at,departed_at",
                "attendance_date": f"eq.{day}",
                "order": "arrived_at.asc",
                "limit": "1000",
            },
        )
        if not isinstance(rows, list):
            raise unavailable()
        return rows

    def get_request(self, request_id):
        rows = self._call(
            "GET", "punch_requests", params={"select": "*", "request_id": f"eq.{request_id}", "limit": "1"}
        )
        if not isinstance(rows, list):
            raise unavailable()
        return rows[0] if rows else None

    def reserve(self, request_id: str, employee_id: str, action: str, now: datetime, model_id: str, context: dict):
        return self._call(
            "POST",
            "rpc/reserve_attendance_request",
            payload=dict(
                p_request_id=request_id,
                p_employee_id=employee_id,
                p_action=action,
                p_now=now.isoformat(),
                p_day=now.date().isoformat(),
                p_model_id=model_id,
                p_context=context,
                p_cooldown=self.cooldown,
                p_pending_timeout=self.pending_timeout,
            ),
        )

    def expire_request(self, request_id, now):
        return self._call(
            "POST",
            "rpc/expire_attendance_request",
            payload={"p_request_id": request_id, "p_now": now.isoformat(), "p_timeout": self.pending_timeout},
        )

    def record_cloudfly_receipt(self, request_id, path, etag, size):
        # Only the backend can attest an S3 HEAD. Retries retain the first receipt.
        self._call(
            "POST",
            "cloudfly_evidence",
            payload={"request_id": request_id, "photo_path": path, "etag": etag, "size_bytes": size},
            extra_headers={"Prefer": "resolution=ignore-duplicates,return=minimal"},
        )

    def complete(self, request_id, photo_path):
        return self._call(
            "POST", "rpc/complete_attendance_request", payload={"p_request_id": request_id, "p_photo_path": photo_path}
        )

    # --- V2 Multi-Face Events, Cameras & ERP Outbox (requires 004_multiface_erp.sql) ---

    def _enqueue_outbox(self, event: dict, employee: dict, now_epoch: float, now_iso: str):
        endpoints = self._call(
            "GET", "webhook_endpoints", params={"select": "endpoint_id,events", "enabled": "eq.true"}
        )
        payload = _erp_payload(event, employee)
        for ep in endpoints:
            events = ep.get("events") or []
            if "attendance.recorded" not in events and "*" not in events:
                continue
            self._call(
                "POST",
                "integration_outbox",
                payload={
                    "event_id": event["event_id"],
                    "endpoint_id": ep["endpoint_id"],
                    "event_type": "attendance.recorded",
                    "payload": payload,
                    "status": "pending",
                    "attempts": 0,
                    "next_retry_epoch": now_epoch,
                    "created_at": now_iso,
                },
                extra_headers={"Prefer": "resolution=ignore-duplicates,return=minimal"},
            )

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
        day, timestamp, epoch = now.date().isoformat(), now.isoformat(), now.timestamp()
        cd = self.group_cooldown if cooldown_seconds is None else cooldown_seconds
        emps = self._call(
            "GET",
            "employees",
            params={
                "select": "employee_id,name,department,active,face_model,face_profiles,face_templates,face_encoding",
                "employee_id": f"eq.{employee_id}",
                "limit": "1",
            },
        )
        if not emps:
            raise AppError("employee_not_found", "Không tìm thấy nhân viên.", 404)
        employee = emps[0]
        if employee.get("active", True) is False:
            raise AppError("employee_inactive", "Nhân viên đã ngừng hoạt động.", 403)

        existing = self._call(
            "GET", "attendance_events", params={"select": "*", "event_id": f"eq.{event_id}", "limit": "1"}
        )
        att_rows = self._call(
            "GET",
            "attendance",
            params={"select": "*", "attendance_date": f"eq.{day}", "employee_id": f"eq.{employee_id}", "limit": "1"},
        )
        saved = att_rows[0] if att_rows else None
        if existing:
            return {
                "recorded": False,
                "cooldown": True,
                "event": existing[0],
                "attendance": public_employee(employee, saved, model_id),
            }

        recent = self._call(
            "GET",
            "attendance_events",
            params={"select": "*", "employee_id": f"eq.{employee_id}", "order": "occurred_at.desc", "limit": "1"},
        )
        if recent and cd > 0:
            last_epoch = datetime.fromisoformat(recent[0]["occurred_at"].replace("Z", "+00:00")).timestamp()
            if (epoch - last_epoch) < cd:
                return {
                    "recorded": False,
                    "cooldown": True,
                    "event": recent[0],
                    "attendance": public_employee(employee, saved, model_id),
                }

        if direction in {"in", "out"}:
            selected = direction
        elif saved is None:
            selected = "in"
        elif saved.get("departed_at") is None:
            arrived_epoch = datetime.fromisoformat(saved["arrived_at"].replace("Z", "+00:00")).timestamp()
            if epoch - arrived_epoch < self.cooldown:
                return {
                    "recorded": False,
                    "cooldown": True,
                    "event": recent[0] if recent else None,
                    "attendance": public_employee(employee, saved, model_id),
                }
            selected = "out"
        else:
            selected = "punch"

        inserted = self._call(
            "POST",
            "attendance_events",
            payload={
                "event_id": event_id,
                "employee_id": employee_id,
                "employee_name": employee["name"],
                "camera_id": camera_id,
                "action": selected,
                "attendance_date": day,
                "occurred_at": timestamp,
                "confidence": float(confidence),
                "distance": float(distance),
                "is_masked": bool(is_masked),
                "liveness_score": float(liveness_score) if liveness_score is not None else None,
                "track_frames": int(track_frames),
                "model_id": model_id,
            },
        )
        event = inserted[0]
        if selected == "in" and saved is None:
            saved_rows = self._call(
                "POST",
                "attendance",
                payload={
                    "attendance_date": day,
                    "employee_id": employee_id,
                    "is_arrive": True,
                    "arrived_at": timestamp,
                    "last_distance": float(distance),
                },
                extra_headers={"Prefer": "resolution=ignore-duplicates,return=representation"},
            )
            if saved_rows:
                saved = saved_rows[0]
        elif selected == "out" and saved is not None and saved.get("departed_at") is None:
            updated_rows = self._call(
                "PATCH",
                "attendance",
                params={"attendance_date": f"eq.{day}", "employee_id": f"eq.{employee_id}", "departed_at": "is.null"},
                payload={"departed_at": timestamp, "last_distance": float(distance)},
            )
            if updated_rows:
                saved = updated_rows[0]
        self._enqueue_outbox(event, employee, epoch, timestamp)
        return {
            "recorded": True,
            "cooldown": False,
            "event": event,
            "attendance": public_employee(employee, saved, model_id),
        }

    def update_event_evidence(self, event_id: str, evidence_path: str) -> None:
        self._call(
            "PATCH",
            "attendance_events",
            params={"event_id": f"eq.{event_id}"},
            payload={"evidence_path": evidence_path},
            extra_headers={"Prefer": "return=minimal"},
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
        params = {
            "select": "*",
            "seq": f"gt.{max(0, int(after_seq))}",
            "order": "seq.desc" if descending else "seq.asc",
            "limit": str(max(1, min(1000, int(limit)))),
        }
        if day:
            params["attendance_date"] = f"eq.{day}"
        if camera_id:
            params["camera_id"] = f"eq.{camera_id}"
        if employee_id:
            params["employee_id"] = f"eq.{employee_id}"
        if masked_only:
            params["is_masked"] = "eq.true"
        rows = self._call("GET", "attendance_events", params=params)
        return list(rows) if isinstance(rows, list) else []

    def list_cameras(self) -> list[dict]:
        rows = self._call("GET", "cameras", params={"select": "*", "order": "created_at.asc,camera_id.asc"})
        return list(rows) if isinstance(rows, list) else []

    def get_camera(self, camera_id: str) -> dict | None:
        rows = self._call("GET", "cameras", params={"select": "*", "camera_id": f"eq.{camera_id}", "limit": "1"})
        return rows[0] if rows else None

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
        rows = self._call(
            "POST",
            "cameras",
            payload={
                "camera_id": cid,
                "name": name,
                "source_type": source_type,
                "source_url": source_url,
                "direction": direction,
                "liveness_mode": liveness_mode,
                "enabled": bool(enabled),
                "updated_at": now_iso,
            },
            extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
        )
        return rows[0]

    def delete_camera(self, camera_id: str) -> bool:
        rows = self._call("DELETE", "cameras", params={"camera_id": f"eq.{camera_id}"})
        return bool(rows)

    def list_webhooks(self) -> list[dict]:
        rows = self._call(
            "GET",
            "webhook_endpoints",
            params={"select": "endpoint_id,name,url,events,enabled,created_at,updated_at", "order": "created_at.asc"},
        )
        return [{**row, "has_secret": True} for row in rows] if isinstance(rows, list) else []

    def get_webhook(self, endpoint_id: str, *, include_secret: bool = False) -> dict | None:
        cols = "*" if include_secret else "endpoint_id,name,url,events,enabled,created_at,updated_at"
        rows = self._call(
            "GET", "webhook_endpoints", params={"select": cols, "endpoint_id": f"eq.{endpoint_id}", "limit": "1"}
        )
        if not rows:
            return None
        return rows[0] if include_secret else {**rows[0], "has_secret": True}

    def create_webhook(
        self, *, name: str, url: str, secret: str, events: list[str], enabled: bool, now_iso: str
    ) -> dict:
        eid = f"wh_{uuid4().hex[:10]}"
        rows = self._call(
            "POST",
            "webhook_endpoints",
            payload={
                "endpoint_id": eid,
                "name": name,
                "url": url,
                "secret": secret,
                "events": events,
                "enabled": bool(enabled),
                "created_at": now_iso,
                "updated_at": now_iso,
            },
        )
        row = dict(rows[0])
        row.pop("secret", None)
        row["has_secret"] = True
        return row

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
        patch: dict = {"updated_at": now_iso}
        if name is not None:
            patch["name"] = name
        if url is not None:
            patch["url"] = url
        if secret is not None:
            patch["secret"] = secret
        if events is not None:
            patch["events"] = events
        if enabled is not None:
            patch["enabled"] = bool(enabled)
        rows = self._call("PATCH", "webhook_endpoints", params={"endpoint_id": f"eq.{endpoint_id}"}, payload=patch)
        if not rows:
            raise AppError("webhook_not_found", "Không tìm thấy webhook.", 404)
        row = dict(rows[0])
        row.pop("secret", None)
        row["has_secret"] = True
        return row

    def delete_webhook(self, endpoint_id: str) -> bool:
        rows = self._call("DELETE", "webhook_endpoints", params={"endpoint_id": f"eq.{endpoint_id}"})
        return bool(rows)

    def list_outbox(self, *, status: str | None = None, limit: int = 100) -> list[dict]:
        params = {
            "select": "*,webhook_endpoints(name,url)",
            "order": "outbox_id.desc",
            "limit": str(max(1, min(500, int(limit)))),
        }
        if status:
            params["status"] = f"eq.{status}"
        rows = self._call("GET", "integration_outbox", params=params)
        result = []
        for row in rows:
            ep = row.pop("webhook_endpoints", None) or {}
            result.append({**row, "endpoint_name": ep.get("name", ""), "endpoint_url": ep.get("url", "")})
        return result

    def outbox_summary(self) -> dict:
        counts = {"pending": 0, "delivered": 0, "failed": 0, "dead": 0}
        rows = self._call("GET", "integration_outbox", params={"select": "status", "limit": "5000"})
        for row in rows:
            st = row.get("status")
            if st in counts:
                counts[st] += 1
        return counts

    def claim_due_outbox(self, now_epoch: float, *, limit: int = 20) -> list[dict]:
        rows = self._call(
            "GET",
            "integration_outbox",
            params={
                "select": "*,webhook_endpoints!inner(url,secret,enabled)",
                "status": "in.(pending,failed)",
                "next_retry_epoch": f"lte.{now_epoch}",
                "webhook_endpoints.enabled": "eq.true",
                "order": "outbox_id.asc",
                "limit": str(max(1, int(limit))),
            },
        )
        result = []
        for row in rows:
            ep = row.pop("webhook_endpoints", None) or {}
            result.append({**row, "url": ep.get("url", ""), "secret": ep.get("secret", "")})
        return result

    def mark_outbox_delivered(self, outbox_id: int, status_code: int, delivered_at: str) -> None:
        current = self._call(
            "GET", "integration_outbox", params={"select": "attempts", "outbox_id": f"eq.{outbox_id}", "limit": "1"}
        )
        attempts = int(current[0]["attempts"]) + 1 if current else 1
        self._call(
            "PATCH",
            "integration_outbox",
            params={"outbox_id": f"eq.{outbox_id}"},
            payload={
                "status": "delivered",
                "attempts": attempts,
                "last_status_code": status_code,
                "last_error": None,
                "delivered_at": delivered_at,
            },
            extra_headers={"Prefer": "return=minimal"},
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
        self._call(
            "PATCH",
            "integration_outbox",
            params={"outbox_id": f"eq.{outbox_id}", "status": "neq.delivered"},
            payload={
                "status": "dead" if dead else "failed",
                "attempts": attempts,
                "next_retry_epoch": next_retry_epoch,
                "last_status_code": status_code,
                "last_error": error[:240],
            },
            extra_headers={"Prefer": "return=minimal"},
        )

    def retry_outbox(self, outbox_id: int, now_epoch: float) -> dict:
        rows = self._call(
            "PATCH",
            "integration_outbox",
            params={"outbox_id": f"eq.{outbox_id}"},
            payload={"status": "pending", "attempts": 0, "next_retry_epoch": now_epoch, "last_error": None},
        )
        if not rows:
            raise AppError("outbox_not_found", "Không tìm thấy sự kiện đồng bộ.", 404)
        ep = self.get_webhook(rows[0]["endpoint_id"]) or {}
        return {**rows[0], "endpoint_name": ep.get("name", ""), "endpoint_url": ep.get("url", "")}
