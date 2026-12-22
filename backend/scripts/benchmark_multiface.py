"""Multi-face stress benchmark: 1,000 employees (5,000 templates), 10 simultaneous faces, SQLite WAL + EvidenceQueue.

Run with --image <public_face.jpg> to measure real ONNX detection + batched embedding/PAD on a tiled
10-face 1920x1080 frame, or without --image to measure Gallery 5000x512 batch matching, ByteTrack,
SQLite WAL raw ledger + ERP Outbox throughput for 1,000 simulated workers.
"""

import argparse
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
from time import perf_counter
from zoneinfo import ZoneInfo

import cv2
import numpy as np

from backend.runtime.assets import MODEL_ID
from backend.runtime.service import AttendanceApplication
from backend.runtime.settings import Settings
from backend.runtime.photos import LocalPhotos
from backend.runtime.store import SqliteStore, replace_profile
from backend.runtime.stream_session import GroupRecognitionSession
from backend.runtime.tracker import ByteTrack
from backend.runtime.vision import DetectedFace, Vision


def build_tiled_frame(face_bgr: np.ndarray, count: int = 10) -> np.ndarray:
    canvas = np.full((1080, 1920, 3), 210, dtype=np.uint8)
    tile_w, tile_h = 320, 420
    resized = cv2.resize(face_bgr, (tile_w, tile_h))
    for idx in range(count):
        col = idx % 5
        row = idx // 5
        x = 60 + col * 360
        y = 80 + row * 480
        canvas[y : y + tile_h, x : x + tile_w] = resized
    return canvas


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", type=Path, help="Optional public face image for real ONNX 10-face tiled benchmark.")
    parser.add_argument("--employees", type=int, default=1000)
    parser.add_argument("--templates", type=int, default=5)
    parser.add_argument("--faces", type=int, default=10)
    parser.add_argument("--profile", choices=["fast", "balanced", "lvface_t", "max_mask"], default="fast")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="attendly-multiface-bench-") as temp:
        settings = Settings(
            data_dir=Path(temp),
            model_profile=args.profile,
            cpu_threads=args.threads,
            group_detector_size=640,
            max_faces_per_frame=max(15, args.faces),
            liveness_mode="crowd_balanced",
            consensus_frames=2,
            group_cooldown_seconds=60,
        )
        store = SqliteStore(Path(temp) / "bench.sqlite3", group_cooldown=60)
        photos = LocalPhotos(Path(temp) / "photos")
        vision = Vision(settings)

        real_onnx_stats = None
        base_vector = None
        if args.image and args.image.is_file():
            warm_start = perf_counter()
            vision.warm_up()
            warm_ms = (perf_counter() - warm_start) * 1000.0
            single_img = cv2.imdecode(np.frombuffer(args.image.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
            tiled = build_tiled_frame(single_img, count=args.faces)

            # Warm single pass then measure 15 multi-face frames.
            faces_detected = vision.detect_faces(tiled, detector_size=settings.group_detector_size, max_faces=args.faces)
            if faces_detected:
                sample_res = vision.evaluate_faces_batch(tiled, faces_detected[:1], liveness_mode=settings.liveness_mode)
                base_vector = sample_res[0].embedding

            det_times, batch_times = [], []
            for _ in range(15):
                t0 = perf_counter()
                det = vision.detect_faces(tiled, detector_size=settings.group_detector_size, max_faces=args.faces)
                det_times.append((perf_counter() - t0) * 1000.0)
                if det:
                    t1 = perf_counter()
                    vision.evaluate_faces_batch(tiled, det, liveness_mode=settings.liveness_mode)
                    batch_times.append((perf_counter() - t1) * 1000.0)

            real_onnx_stats = {
                "profile": args.profile,
                "model_id": vision.model_id,
                "providers": vision.active_providers,
                "cpu_threads": args.threads,
                "warm_up_ms": round(warm_ms, 1),
                "tiled_frame": "1920x1080",
                "faces_detected": len(faces_detected),
                "detect_640_p50_ms": round(float(np.percentile(det_times, 50)), 2),
                "detect_640_p95_ms": round(float(np.percentile(det_times, 95)), 2),
                "batch_pad_embed_p50_ms": round(float(np.percentile(batch_times, 50)), 2) if batch_times else None,
                "batch_pad_embed_p95_ms": round(float(np.percentile(batch_times, 95)), 2) if batch_times else None,
            }
        else:
            vision.ready = True
            vision.model_id = MODEL_ID

        # Seed 1,000 employees x 5 templates = 5,000 float32 normalized vectors into SQLite WAL.
        rng = np.random.default_rng(20261203)
        now = [datetime(2026, 12, 3, 7, 50, tzinfo=ZoneInfo(settings.timezone))]
        query_vectors = []
        with store.connection(write=True) as db:
            for idx in range(args.employees):
                vecs = rng.normal(size=(args.templates, 512)).astype(np.float32)
                if idx == 0 and base_vector is not None:
                    vecs[0] = base_vector
                vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
                if idx < args.faces:
                    query_vectors.append(vecs[0])
                emp_id = f"emp_{idx + 1:04d}"
                profile = replace_profile(
                    {"employee_id": emp_id, "name": f"Công nhân {idx + 1:04d}", "department": "Xưởng 1", "active": True, "created_at": now[0].isoformat()},
                    {
                        "image_filename": f"{emp_id}.jpg",
                        "face_model": vision.model_id,
                        "face_encoding": vecs[0].tolist(),
                        "face_templates": vecs.tolist(),
                    },
                )
                db.execute(
                    "INSERT INTO employees(employee_id,name_key,profile) VALUES(?,?,?)",
                    (emp_id, profile["name"].casefold(), json.dumps(profile)),
                )

        app = AttendanceApplication(settings, store, photos, vision, clock=lambda: now[0])
        app.outbox_worker.close()
        app.gallery.refresh()
        app.evidence_queue.start()
        app.create_webhook(
            name="ERP Bench",
            url="https://erp.example.local/hook",
            secret="benchmark-secret-key",
            events=["attendance.recorded"],
            enabled=True,
        )

        # 1. Benchmark Gallery 10-face batch lookup against 1,000 employees x 5 templates.
        batch_queries = np.stack(query_vectors, axis=0)
        match_times = []
        for _ in range(200):
            t0 = perf_counter()
            matched = app.gallery.match_batch(batch_queries, thresholds=0.50, margin=0.08)
            match_times.append((perf_counter() - t0) * 1000.0)
            assert len(matched) == args.faces and all(m[0] is not None for m in matched)

        # 2. Benchmark Pure-NumPy ByteTrack with 10 simultaneous walking faces across 100 frames.
        tracker = ByteTrack()
        track_times = []
        for step in range(100):
            dets = [
                DetectedFace(
                    location=(120 + (i % 2) * 260, 140 + i * 170 + step, 240 + (i % 2) * 260, 40 + i * 170 + step),
                    box=np.array([40.0 + i * 170 + step, 120.0 + (i % 2) * 260, 100.0, 120.0], dtype=np.float32),
                    score=0.92,
                    landmarks=None,
                )
                for i in range(args.faces)
            ]
            t0 = perf_counter()
            active = tracker.update(dets, 1920, 1080)
            track_times.append((perf_counter() - t0) * 1000.0)
            assert len(active) == args.faces

        # 3. Benchmark recording 1,000 workers (Raw Ledger + Attendance + ERP Outbox + Async Evidence Queue).
        dummy_frame = np.full((720, 1280, 3), 128, dtype=np.uint8)
        t_1000 = perf_counter()
        for idx in range(args.employees):
            now[0] += timedelta(milliseconds=150)
            res = app.record_group_punch(
                event_id=f"bench-ev-{idx + 1:04d}",
                employee_id=f"emp_{idx + 1:04d}",
                camera_id="gate-main",
                direction="in",
                confidence=0.95,
                distance=0.05,
                is_masked=(idx % 4 == 0),
                liveness_score=0.94,
                track_frames=2,
                image=dummy_frame if idx < 50 else None,
                box=(100, 220, 220, 100),
            )
            assert res["recorded"]
        record_1000_s = perf_counter() - t_1000
        app.evidence_queue.flush(timeout=10.0)
        evidence_stats = app.evidence_queue.stats()
        outbox_summary = store.outbox_summary()
        app.close()

        # Verify GroupRecognitionSession class imports cleanly.
        assert GroupRecognitionSession is not None

        report = {
            "employees": args.employees,
            "templates_per_employee": args.templates,
            "total_gallery_vectors": args.employees * args.templates,
            "simultaneous_faces": args.faces,
            "gallery_batch_match_10_faces_p50_ms": round(float(np.percentile(match_times, 50)), 3),
            "gallery_batch_match_10_faces_p95_ms": round(float(np.percentile(match_times, 95)), 3),
            "bytetrack_10_faces_p50_ms": round(float(np.percentile(track_times, 50)), 3),
            "bytetrack_10_faces_p95_ms": round(float(np.percentile(track_times, 95)), 3),
            "record_1000_workers_total_s": round(record_1000_s, 3),
            "record_1000_workers_per_sec": round(args.employees / max(record_1000_s, 1e-6), 1),
            "evidence_queue": evidence_stats,
            "outbox_enqueued": outbox_summary["pending"],
            "real_onnx_10_face_tiled": real_onnx_stats,
        }
        print(json.dumps(report, indent=2, ensure_ascii=False))
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
