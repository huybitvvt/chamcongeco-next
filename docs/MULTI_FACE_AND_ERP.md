# Chấm công Tập thể Hàng loạt, Camera RTSP & Tích hợp ERP / HRM

Tài liệu kỹ thuật và vận hành cho bản nâng cấp đa khuôn mặt của `chamcongeco-next`.

## 1. Các hồ sơ Model AI (`FACE_MODEL_PROFILE`)

Hệ thống hỗ trợ 4 hồ sơ ONNX dùng chung một pipeline alignment 5 điểm và gallery 512 chiều (không bao giờ trộn vector khác model nhờ `face_model = "<prefix>:<sha256>"`):

| Biến `FACE_MODEL_PROFILE` | Detector | Recognizer (512-D) | Khuyến nghị triển khai |
|---|---|---|---|
| `fast` *(mặc định dev/CI)* | `det_500m.onnx` (SCRFD-500MF) | `w600k_mbf.onnx` (MobileFaceNet) | Laptop CPU, CI, demo nhanh |
| `balanced` *(khuyên dùng sản xuất)* | `det_10g.onnx` (SCRFD-10G `buffalo_l`) | `w600k_r50.onnx` (ArcFace ResNet-50) | Mini PC Intel (OpenVINO) / GPU tầm trung, 1.000+ nhân viên |
| `lvface_t` *(tối ưu khẩu trang, nhẹ 76 MB)* | `det_10g.onnx` (SCRFD-10G) | `lvface_t.onnx` (ByteDance LVFace-T ViT) | Xưởng đeo khẩu trang, chạy tốt cả CPU đa nhân / OpenVINO |
| `max_mask` *(tối đa khẩu trang, GPU)* | `det_10g.onnx` (SCRFD-10G) | `lvface_s.onnx` (ByteDance LVFace-S ViT) | Nhà máy đeo khẩu trang nhiều + NVIDIA GPU (CUDA/TensorRT) |

Tải model và tùy chọn bộ phân loại khẩu trang `mask_detector.onnx`:

```bash
python backend/scripts/download_models.py --profile balanced --with-mask
```

### Tự động tăng tốc phần cứng (`FACE_EXECUTION_PROVIDER`)
- `auto` *(mặc định)*: tự chọn theo thứ tự `TensorrtExecutionProvider` → `CUDAExecutionProvider` → `OpenVINOExecutionProvider` → `CPUExecutionProvider`.
- Có thể ép thủ công `cpu`, `openvino`, `cuda`, `tensorrt` và chỉnh `FACE_CPU_THREADS` (ví dụ `4` hoặc `8` trên Mini PC).

## 2. Kiến trúc Chấm công Dòng người (10+ người đồng thời, 6 người/giây)

1. **Fast Loop (Detector 640px + ByteTrack Pure-NumPy):** phát hiện tối đa `FACE_MAX_FACES_PER_FRAME=15` khuôn mặt/frame, duy trì `track_id` xuyên suốt khi người đi bộ hoặc bị che thoáng qua.
2. **Per-Track Best-Shot Quality Gate:** kiểm tra kích thước mặt (`>= FACE_MIN_FACE_PIXELS`), chất lượng `face-quality-v2`, và ước lượng góc đầu từ 5 landmarks trước khi đưa vào lô nhận diện.
3. **Slow Loop Batched AI:** gom các track đạt chuẩn chưa chốt vào **1 lượt batch** (`Mask Detector` + `PAD` + `Recognizer`) rồi nhân ma trận 1 phát với Gallery RAM `(5000 × 512)`.
4. **Đồng thuận đa khung hình & Khóa Track:** yêu cầu `FACE_CONSENSUS_FRAMES=2` (hoặc `FACE_MASKED_CONSENSUS_FRAMES=3` khi đeo khẩu trang với `FACE_MASKED_COSINE_THRESHOLD=0.42` và giữ nguyên margin `0.08`). Ngay khi xác nhận, track bị **khóa** (`confirmed`/`cooldown`) — không infer lại khi nhân viên đi qua hết khung hình.
5. **Ghi bền vững bất đồng bộ:** giao dịch SQLite WAL ghi nguyên tử đồng thời vào `attendance_events` (Raw Punch Ledger), `attendance` (bảng ngày) và `integration_outbox`; ảnh minh chứng JPEG được ghi trên luồng nền `EvidenceQueue` không làm nghẽn video.

## 3. Hai chế độ luồng Video

- **Webcam trình duyệt (Full HD 1080p):** kết nối `WS /api/ws/kiosk` (1-in-flight binary JPEG). Nếu proxy/runtime không hỗ trợ nâng cấp WebSocket, giao diện **tự động chuyển sang phiên HTTP bền vững** `POST /api/kiosk/sessions` + `POST /api/kiosk/sessions/{id}/frame` chạy cùng một `ByteTrack` phía server.
- **Camera IP RTSP / USB Edge:** cấu hình tại tab **Cổng & Tích hợp ERP** (`POST /api/cameras`). `RTSPManager` tự đọc luồng camera với buffer 1 frame, tự kết nối lại khi mất mạng và phát trực tiếp trạng thái tới `WS /api/ws/cameras/{camera_id}` và `GET /api/cameras/{camera_id}/snapshot`.

### Lưu ý lắp đặt thực địa cho 1.000 công nhân / 10 phút
- Dùng Camera IP **1080p hoặc 4K @ 30 FPS**, **WDR ≥ 120 dB**, khóa màn trập **shutter ≥ 1/250s** để chống nhòe khi đi bộ.
- Làn đi rộng 2–2,5 m để mỗi khuôn mặt đạt tối thiểu 80–120 px chiều rộng; đặt TV 32–43 inch ở chế độ **Toàn màn hình TV** ngay tầm mắt.

## 4. Hợp đồng Tích hợp ERP / HRM (API v2)

### A. Webhook đẩy thời gian thực (Offline-First Outbox)
- Mọi sự kiện `attendance.recorded` được lưu vào bảng `integration_outbox` ngay trong cùng transaction với bản ghi công — mất mạng không mất dữ liệu, có mạng tự đẩy bù theo exponential backoff (`5s → 10s → 20s ... → 1h`) và chuyển `dead` (DLQ) cho phép quản trị bấm **Gửi lại**.
- Mỗi request gửi tới ERP gồm các header:
  - `X-Attendly-Event: attendance.recorded`
  - `X-Attendly-Delivery: <event_id>`
  - `X-Attendly-Timestamp: <unix_seconds>`
  - `X-Attendly-Signature-256: sha256=<HMAC_SHA256(secret, "<timestamp>.<raw_json_body>")>`

### B. Pull API, HR Sync & Xuất CSV
- `GET /api/v2/attendance-events?after_seq=0&limit=500&order=asc` — kéo sự kiện theo con trỏ tăng dần `seq`.
- `GET /api/v2/attendance-events/export?date=YYYY-MM-DD` — tải file CSV UTF-8 BOM mở trực tiếp trên Excel/HRM.
- `POST /api/v2/employees/sync` — đồng bộ danh mục nhân sự từ ERP/HRM (tạo mới, cập nhật phòng ban/tên, vô hiệu hóa nhân viên nghỉ việc) mà **giữ nguyên toàn bộ vector khuôn mặt** đã đăng ký.
- `PUT /api/v2/employees/{employee_id}/active` — kích hoạt/khóa nhân viên; nhân viên bị khóa sẽ rời khỏi Gallery RAM ngay lập tức.
