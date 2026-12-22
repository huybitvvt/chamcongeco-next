# Kiến trúc bản tối ưu

Luồng phục vụ: `backend.main` → `runtime.app` → `AttendanceApplication`. Không import dlib/DeepFace/PyTorch khi chạy engine mặc định.

```mermaid
sequenceDiagram
    participant UI as Camera trình duyệt
    participant API as FastAPI
    participant AI as ONNX + gallery RAM
    participant DB as SQLite / Supabase RPC
    participant Photo as Kho ảnh riêng
    UI->>API: POST image + request_id UUID
    API->>DB: Tra biên nhận của UUID
    alt Đã xác nhận
        DB-->>API: Biên nhận gốc
    else Lượt mới hoặc đang chờ
        API->>AI: Decode → SCRFD → chất lượng → MiniFASNet → embedding → match
        AI-->>API: Nhân viên hoặc từ chối
        API->>DB: Reserve UUID, nhân viên/ngày, action, thời gian
        DB-->>API: Pending / biên nhận trùng / lỗi
        API->>Photo: Ghi JPEG riêng, không ghi đè
        API->>DB: Complete với đường dẫn ảnh
        DB-->>API: Biên nhận confirmed đã lưu
    end
    API-->>UI: Biên nhận + giờ vào/ra
```

## Model và quyết định nhận diện

SCRFD-500MF ở 320×320, letterbox; 5 landmark căn chỉnh về 112×112; MobileFaceNet xuất vector 512 chiều chuẩn hóa. Hai MiniFASNet dùng vùng có ngữ cảnh ×2.7/×4, BGR 0–255, NHWC; softmax đã có trong ONNX. Không đưa crop đã align cho PAD vì làm mất ngữ cảnh màn hình/ảnh in.

Mỗi ảnh được giải mã/phát hiện một lần. Từ chối nhiều người, mặt quá nhỏ/mờ/tối/quá sáng trước khi match. Chất lượng `face-quality-v2` đo trên ROI chuẩn hóa 128×128; ngưỡng do server cung cấp cho camera worker. Crop chỉ dùng để đo chất lượng, không thay ảnh gốc đưa vào PAD/recognizer. Liveness mặc định 0.85; cosine 0.50 và khoảng cách với **người thứ hai** 0.08. Nhiều template của cùng một người không bị coi là ứng viên cạnh tranh. Các ngưỡng là cấu hình ban đầu, cần hiệu chỉnh trên camera thật; không phải ngưỡng bảo đảm sai số.

Đăng ký camera có preflight admin + consent cho từng ảnh được chọn; kiểm tra chất lượng và so embedding với ảnh thẳng tham chiếu trong cùng request. Không ghi profile/ảnh/lượt công hoặc trả vector về client. Một preflight mỗi process, dùng chung khóa inference, trả 429 khi bận. Cuối luồng vẫn kiểm tra cả bộ và ghi nguyên tử. Xem [AUTO_ENROLLMENT.md](AUTO_ENROLLMENT.md) về giới hạn retry và việc nhãn pose không thay cho liveness.

Không ghép OR nhiều engine. `face_model` gồm tên pack và SHA-256 của recognizer; gallery chỉ dùng template thuộc model đó. Hồ sơ dlib 128 chiều được giữ riêng trong `face_profiles`. Đổi detector/căn chỉnh/ngưỡng vẫn cần nghiệm thu lại dù recognizer giữ nguyên.

ONNX sessions nạp một lần, CPU mặc định 1 luồng/session, OpenCL và busy spinning tắt. Có khóa inference với chờ tối đa 50 ms, quá tải trả 429 để trạm backoff; không tích lũy vô hạn ảnh cũ. Mặc định một worker; nhiều worker sẽ nhân RAM/model và cần đo lại.

## Gallery và I/O

Gallery lưu ma trận float32 chỉ đọc trong RAM. Đăng ký, cập nhật và khóa hồ sơ qua API đồng bộ ngay trên tiến trình ghi. Mỗi tiến trình kiểm tra phiên bản mỗi 30 giây để nhận thay đổi từ nguồn khác. Nếu phiên bản giữ nguyên, backend chỉ cập nhật mốc kiểm tra thành công và dùng lại ma trận. Ghi công không làm đổi phiên bản hồ sơ.

Supabase dùng RPC `sync_attendance_gallery` từ [migration 005](../backend/supabase/005_gallery_sync.sql). Lần đầu nạp các mẫu của model đang chạy. Khi phiên bản thay đổi, RPC trả danh sách nhân viên đang hoạt động cùng các mẫu cần thay. Trường `templates` bằng `null` cho phép dùng lại mẫu cùng mã nhân viên, mảng rỗng xóa mẫu cũ. Nhân viên đã xóa hoặc bị khóa biến mất khỏi danh sách. SQLite đọc phiên bản và hồ sơ trong cùng giao dịch, chỉ đọc lại hồ sơ trên đĩa khi có thay đổi.

Backend chỉ công bố ma trận mới sau khi kiểm tra xong toàn bộ kết quả. Lỗi đồng bộ không gia hạn dữ liệu cũ. Sau 120 giây chưa xác minh được phiên bản, nhận diện, danh sách chấm công và `/readyz` trả lỗi 503. Với thay đổi khẩn cấp từ bên ngoài, khởi động lại các tiến trình để xóa cache ngay.

SQLite dùng WAL, foreign keys và `BEGIN IMMEDIATE` cho ghi. Giao dịch ngắn, không giữ khóa DB trong lúc ONNX hoặc lưu ảnh. Supabase dùng một HTTPX Client pooling; reserve/complete là RPC với khóa giao dịch theo UUID và nhân viên/ngày. Không retry ghi tự động ở transport.

## Nhất quán và khôi phục lỗi

UUID tồn tại xuyên retry/reload của tab; biên nhận confirmed bất biến. Máy chủ chọn giờ và loại vào/ra khi reserve lần đầu. Ảnh lưu theo `ngày/employee_id/in|out/uuid.jpg`; local fsync + tạo file nguyên tử, remote không upsert. Sau ảnh mới commit công và biên nhận. Supabase RPC kiểm tra object tương ứng trong `storage.objects`.

Ảnh và DB không có giao dịch phân tán chung: nếu chết sau khi ghi ảnh có thể còn ảnh mồ côi/pending, nhưng không báo thành công trước commit. Retry cùng UUID giữ ảnh đầu và hoàn tất. Pending quá 120 giây được abandon khi truy vấn lại hoặc có lượt mới; UUID cũ không được dùng lại. Giữ ảnh mồ côi để kiểm tra trước khi dọn, không tự xóa dữ liệu.

Hai ý định khác nhau cùng lúc được điều phối; mặc định auto trong 30 giây sau giờ vào trả lại giờ vào. Explicit `out` không áp dụng cooldown; endpoint dành cho tích hợp có chủ đích. Muốn nhiều ca/ca qua đêm cần mở rộng mô hình nghiệp vụ, không chỉ chỉnh cooldown.

## Bảo vệ dữ liệu

Production bắt buộc admin key ≥32 ký tự; kiosk key khác admin và không được đăng ký/cập nhật mặt. Mỗi API nghiệp vụ kiểm tra bearer; consent kiểm tra phía server. SQLite/ảnh không được phục vụ như static files. Supabase chỉ server giữ secret, bảng/RPC khóa quyền anon/authenticated, bucket riêng tư.

CORS là danh sách origin rõ ràng; không thay thế xác thực. UI giữ key ở sessionStorage, nhập riêng khi chạy; không có secret trong Vite bundle. Backend chỉ log tên route, trạng thái và thời gian; không log ảnh/vector/mã truy cập. Hạn chế tiếp cận máy trạm, dùng HTTPS và phân quyền thư mục dữ liệu khi vận hành.

## Mở rộng chấm công tập thể, RTSP & ERP/HRM

Kiến trúc đa khuôn mặt (3 hồ sơ model `fast`/`balanced`/`max_mask`, tự chọn Execution Provider, Pure-NumPy ByteTrack, đồng thuận đa khung hình, WebSocket + HTTP fallback, RTSP Edge Worker, `attendance_events` và Outbox Webhook HMAC-SHA256) được mô tả chi tiết tại [MULTI_FACE_AND_ERP.md](MULTI_FACE_AND_ERP.md).
