import unittest

import numpy as np

from backend.runtime.tracker import ByteTrack, iou_matrix
from backend.runtime.vision import DetectedFace, estimate_head_pose, select_providers


def make_det(x: int, y: int, size: int = 100, score: float = 0.92) -> DetectedFace:
    return DetectedFace(
        location=(y, x + size, y + size, x),
        box=np.array([float(x), float(y), float(size), float(size)], dtype=np.float32),
        score=score,
        landmarks=np.array(
            [
                [x + size * 0.35, y + size * 0.38],
                [x + size * 0.65, y + size * 0.38],
                [x + size * 0.50, y + size * 0.56],
                [x + size * 0.38, y + size * 0.74],
                [x + size * 0.62, y + size * 0.74],
            ],
            dtype=np.float32,
        ),
        frontal_score=0.95,
    )


class TrackerTests(unittest.TestCase):
    def test_tracks_ten_simultaneous_faces_with_stable_ids(self):
        tracker = ByteTrack()
        dets_frame1 = [make_det(40 + i * 180, 120 + (i % 2) * 200, 110) for i in range(10)]
        active1 = tracker.update(dets_frame1, 1920, 1080)
        self.assertEqual(len(active1), 10)
        ids_frame1 = [t.track_id for t in active1]
        self.assertEqual(len(set(ids_frame1)), 10)

        # Shift all 10 people slightly as they walk across the frame.
        dets_frame2 = [make_det(52 + i * 180, 124 + (i % 2) * 200, 110) for i in range(10)]
        active2 = tracker.update(dets_frame2, 1920, 1080)
        self.assertEqual([t.track_id for t in active2], ids_frame1)

    def test_stage_two_low_confidence_association_preserves_id_during_partial_occlusion(self):
        tracker = ByteTrack(high_thresh=0.60, low_thresh=0.35)
        t1 = tracker.update([make_det(200, 200, 120, score=0.95)], 1280, 720)
        original_id = t1[0].track_id

        # Temporary drop in confidence (e.g. partial occlusion or turn) still matches via ByteTrack stage 2.
        t2 = tracker.update([make_det(212, 204, 120, score=0.42)], 1280, 720)
        self.assertEqual(len(t2), 1)
        self.assertEqual(t2[0].track_id, original_id)

        # Complete occlusion for 3 frames then reappearance recovers same track ID.
        for _ in range(3):
            self.assertEqual(tracker.update([], 1280, 720), [])
        t_back = tracker.update([make_det(230, 210, 120, score=0.90)], 1280, 720)
        self.assertEqual(len(t_back), 1)
        self.assertEqual(t_back[0].track_id, original_id)

    def test_stale_tracks_expire_after_max_lost_frames(self):
        tracker = ByteTrack(max_lost_frames=3)
        tracker.update([make_det(100, 100, 100)], 640, 480)
        for _ in range(4):
            tracker.update([], 640, 480)
        self.assertEqual(tracker.tracks, [])

    def test_head_pose_distinguishes_frontal_and_turned_profiles(self):
        frontal_pts = np.array([[35, 40], [65, 40], [50, 56], [38, 74], [62, 74]], dtype=np.float32)
        yaw_f, _, _, score_f = estimate_head_pose(frontal_pts)
        self.assertLess(abs(yaw_f), 5.0)
        self.assertGreater(score_f, 0.85)

        turned_pts = np.array([[35, 40], [65, 40], [72, 56], [42, 74], [66, 74]], dtype=np.float32)
        yaw_t, _, _, score_t = estimate_head_pose(turned_pts)
        self.assertGreater(abs(yaw_t), 40.0)
        self.assertLess(score_t, 0.50)

    def test_provider_selection_prioritizes_accelerators_with_cpu_fallback(self):
        avail = ["CPUExecutionProvider", "OpenVINOExecutionProvider", "CUDAExecutionProvider"]
        self.assertEqual(
            select_providers("auto", avail),
            ["CUDAExecutionProvider", "OpenVINOExecutionProvider", "CPUExecutionProvider"],
        )
        self.assertEqual(select_providers("cpu", avail), ["CPUExecutionProvider"])
        self.assertEqual(select_providers("tensorrt", avail), ["CUDAExecutionProvider", "CPUExecutionProvider"])
        self.assertEqual(select_providers("openvino", ["CPUExecutionProvider"]), ["CPUExecutionProvider"])

    def test_iou_matrix_exact(self):
        a = np.array([[0, 0, 10, 10]], dtype=np.float64)
        b = np.array([[0, 0, 10, 10], [5, 0, 15, 10], [20, 20, 30, 30]], dtype=np.float64)
        mat = iou_matrix(a, b)
        self.assertAlmostEqual(mat[0, 0], 1.0)
        self.assertAlmostEqual(mat[0, 1], 50.0 / 150.0, places=5)
        self.assertAlmostEqual(mat[0, 2], 0.0)


if __name__ == "__main__":
    unittest.main()
