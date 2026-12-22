"""Atomically published gallery snapshots with vectorized batch 1:N lookup."""

from dataclasses import dataclass, replace
from threading import Lock
from time import monotonic

import numpy as np

from .assets import LEGACY_MODEL_ID
from .errors import AppError, unavailable


@dataclass(frozen=True)
class Snapshot:
    employees: tuple[dict, ...]
    matrix: np.ndarray
    identities: tuple[str, ...]
    refreshed_at: float
    revision: int
    model_id: str
    person_ids: tuple[str, ...] = ()
    person_names: tuple[str, ...] = ()
    template_person_idx: np.ndarray | None = None


class Gallery:
    def __init__(self, store, vision, max_age: float = 120):
        self.store, self.vision, self.max_age = store, vision, max_age
        self._refresh_lock = Lock()
        self._snapshot = None

    def _normalize(self, template, model_id: str) -> np.ndarray:
        try:
            vector = np.asarray(template, dtype=np.float32)
        except (TypeError, ValueError, OverflowError) as error:
            raise AppError("invalid_gallery", "Hồ sơ khuôn mặt không hợp lệ.", 503) from error
        if vector.shape != (self.vision.dimensions,) or not np.isfinite(vector).all():
            raise AppError("invalid_gallery", "Hồ sơ khuôn mặt không hợp lệ; cần quản trị viên kiểm tra.", 503)
        if model_id != LEGACY_MODEL_ID:
            norm = np.linalg.norm(vector)
            if not np.isfinite(norm) or norm < 1e-8:
                raise AppError("invalid_gallery", "Hồ sơ khuôn mặt không hợp lệ.", 503)
            vector = vector / norm
        return vector

    def refresh(self):
        with self._refresh_lock:
            previous = self._snapshot
            model_id = self.vision.model_id
            since = previous.revision if previous is not None and previous.model_id == model_id else None
            revision, records = self.store.load_gallery(model_id, since)
            if records is None:
                if previous is None or revision != since:
                    raise unavailable()
                self._snapshot = replace(previous, refreshed_at=monotonic())
                return

            # A changed roster is authoritative, including removals. Reuse only
            # vectors explicitly marked unchanged for this exact model and ID.
            cached: dict[str, list[np.ndarray]] = {}
            if since is not None and revision > since:
                cached = {row["employee_id"]: [] for row in previous.employees}
                for emp_id, vector in zip(previous.identities, previous.matrix, strict=True):
                    cached[emp_id].append(vector)
            matrix, identities, employees = [], [], []
            person_ids, person_names, template_person_idx = [], [], []
            seen = set()
            for employee in records:
                if not isinstance(employee, dict) or "templates" not in employee:
                    raise unavailable()
                emp_id = employee.get("employee_id")
                if not isinstance(emp_id, str) or not emp_id or emp_id in seen:
                    raise unavailable()
                if not isinstance(employee.get("name"), str):
                    raise unavailable()
                seen.add(emp_id)
                reuse = employee["templates"] is None
                templates = cached.get(emp_id) if reuse else employee["templates"]
                if not isinstance(templates, list):
                    raise unavailable()
                employees.append(
                    {
                        "employee_id": emp_id,
                        "name": employee["name"],
                        "department": employee.get("department", ""),
                        "compatible": bool(templates),
                    }
                )
                if not templates:
                    continue
                p_idx = len(person_ids)
                person_ids.append(emp_id)
                person_names.append(employee["name"])
                for template in templates:
                    matrix.append(template if reuse else self._normalize(template, model_id))
                    identities.append(emp_id)
                    template_person_idx.append(p_idx)
            values = np.ascontiguousarray(matrix, dtype=np.float32).reshape(-1, self.vision.dimensions)
            values.flags.writeable = False
            idx_arr = np.asarray(template_person_idx, dtype=np.int32)
            idx_arr.flags.writeable = False
            self._snapshot = Snapshot(
                tuple(employees),
                values,
                tuple(identities),
                monotonic(),
                revision,
                model_id,
                tuple(person_ids),
                tuple(person_names),
                idx_arr,
            )

    def snapshot(self) -> Snapshot:
        value = self._snapshot
        if value is None or value.model_id != self.vision.model_id or monotonic() - value.refreshed_at > self.max_age:
            raise AppError("gallery_unavailable", "Danh sách khuôn mặt chưa được đồng bộ. Vui lòng thử lại.", 503)
        return value

    def match(self, embedding, *, threshold: float, margin: float, exclude: str | None = None):
        snapshot = self.snapshot()
        if not len(snapshot.identities):
            return None, None
        vector = np.asarray(embedding, dtype=np.float32)
        if vector.shape != (self.vision.dimensions,) or not np.isfinite(vector).all():
            raise AppError("model_output", "Bộ nhận diện trả dữ liệu không hợp lệ.", 503)
        legacy = self.vision.model_id == LEGACY_MODEL_ID
        scores = (
            -np.linalg.norm(snapshot.matrix - vector, axis=1)
            if legacy
            else snapshot.matrix @ (vector / max(np.linalg.norm(vector), 1e-8))
        )
        by_person = {}
        for identity, score in zip(snapshot.identities, scores, strict=True):
            if identity != exclude:
                by_person[identity] = max(by_person.get(identity, -float("inf")), float(score))
        ranked = sorted(by_person.items(), key=lambda pair: pair[1], reverse=True)
        if not ranked:
            return None, None
        employee_id, best = ranked[0]
        if not legacy:
            best = float(np.clip(best, -1, 1))
        accepted = best >= (-0.45 if legacy else threshold)
        advantage = 0.05 if legacy else margin
        if len(ranked) > 1 and best - ranked[1][1] < advantage:
            accepted = False
        return (employee_id if accepted else None), (-best if legacy else 1 - best)

    def match_batch(
        self,
        embeddings: list[np.ndarray] | np.ndarray,
        *,
        thresholds: float | list[float],
        margin: float,
    ) -> list[tuple[str | None, str, float, float | None]]:
        """Vectorized 1:N matching for up to dozens of simultaneous faces in one BLAS matmul.

        Returns list of (employee_id_or_None, display_name, confidence, distance_or_None).
        """
        snapshot = self.snapshot()
        if len(embeddings) == 0:
            return []
        batch = np.asarray(embeddings, dtype=np.float32)
        if batch.ndim == 1:
            batch = batch.reshape(1, -1)
        count = batch.shape[0]
        if batch.shape[1] != self.vision.dimensions or not np.isfinite(batch).all():
            raise AppError("model_output", "Bộ nhận diện trả dữ liệu không hợp lệ.", 503)
        if not len(snapshot.person_ids) or snapshot.template_person_idx is None:
            return [(None, "Chưa nhận diện", 0.0, None) for _ in range(count)]

        if isinstance(thresholds, (int, float)):
            threshold_list = [float(thresholds)] * count
        else:
            threshold_list = [float(t) for t in thresholds]

        legacy = self.vision.model_id == LEGACY_MODEL_ID
        if legacy:
            results = []
            for idx in range(count):
                emp_id, dist = self.match(batch[idx], threshold=threshold_list[idx], margin=margin)
                name = next((e["name"] for e in snapshot.employees if e["employee_id"] == emp_id), "Chưa nhận diện")
                conf = max(0.0, 1.0 - dist) if dist is not None else 0.0
                results.append((emp_id, name, conf, dist))
            return results

        norms = np.maximum(np.linalg.norm(batch, axis=1, keepdims=True), 1e-8)
        normed = batch / norms
        # Single BLAS matrix multiply: (M_templates, D) @ (D, N_faces) -> (M_templates, N_faces)
        sim_matrix = snapshot.matrix @ normed.T
        num_people = len(snapshot.person_ids)
        person_scores = np.full((num_people, count), -np.inf, dtype=np.float32)
        np.maximum.at(person_scores, snapshot.template_person_idx, sim_matrix)

        results: list[tuple[str | None, str, float, float | None]] = []
        for idx in range(count):
            col = person_scores[:, idx]
            best_idx = int(np.argmax(col))
            best = float(np.clip(col[best_idx], -1.0, 1.0))
            if num_people > 1:
                second = float(np.partition(col, -2)[-2])
                second = float(np.clip(second, -1.0, 1.0))
            else:
                second = -1.0
            accepted = best >= threshold_list[idx] and (num_people == 1 or (best - second) >= margin)
            distance = 1.0 - best
            if accepted:
                results.append((snapshot.person_ids[best_idx], snapshot.person_names[best_idx], max(0.0, best), distance))
            else:
                results.append((None, "Chưa nhận diện", max(0.0, best), distance))
        return results

    def employees_with_attendance(self, rows: list[dict]):
        by_person = {row["employee_id"]: row for row in rows}
        return [
            dict(
                employee_id=employee["employee_id"],
                name=employee["name"],
                is_arrive=bool(by_person.get(employee["employee_id"], {}).get("arrived_at")),
                arrived_at=by_person.get(employee["employee_id"], {}).get("arrived_at"),
                departed_at=by_person.get(employee["employee_id"], {}).get("departed_at"),
                requires_reenrollment=not employee["compatible"],
            )
            for employee in self.snapshot().employees
        ]
