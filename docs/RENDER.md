# Bàn giao bản thử trên Render Free

Nhánh `deploy/render-handover-20261222` gồm giao diện, API chấm công cá nhân và nhóm, quản lý camera RTSP, tích hợp ERP và đồng bộ vector theo phiên bản. `main` là nhánh riêng. Hai dịch vụ dùng chế độ deploy thủ công.

**Chỉ dùng dữ liệu thử.** Khi `STORAGE_BACKEND=sqlite`, ảnh, hồ sơ, cấu hình camera, webhook và lịch sử công nằm trên đĩa tạm. Render Free có thể mất toàn bộ dữ liệu này khi ngủ, restart hoặc deploy lại. Mọi thay đổi quan trọng phải chờ kết nối kho lưu trữ bền vững. Không đưa ảnh nhân viên thật vào môi trường này.

## Mở ứng dụng

1. Trong Render Dashboard, mở Static Site `chamcongeco` và dùng đường dẫn HTTPS của dịch vụ. Lần đầu sau khi ngủ có thể cần chờ API khởi động. Mở `/readyz` trên Web Service `chamcongeco-api` để kiểm tra. Trạng thái mong đợi là HTTP 200 và `{"status":"ready"}`.
2. Chủ workspace mở **chamcongeco-api → Environment**. `FACE_ADMIN_API_KEY` dành riêng cho quản trị. `FACE_KIOSK_API_KEY` dùng tại trạm. Cấp từng mã qua kênh bảo mật, khóa phiên sau khi quản trị và thay mã khi đổi người phụ trách. Không đưa khóa vào frontend, repository hay tài liệu bàn giao.
3. Kiểm tra mã trạm chỉ mở các chức năng được phép. Dùng trình duyệt có quyền camera để thử chấm cá nhân và nhóm. Camera trong LAN cần đường mạng riêng tới máy chủ xử lý. Không mở camera nội bộ công khai để Render kết nối. ERP chỉ thử với endpoint HTTPS do đơn vị kiểm soát.

## Cấu hình

- API dùng Docker, vùng Singapore, gói Free, Dockerfile `backend/Dockerfile`, build context gốc. Dùng `FACE_DOWNLOAD_MODELS=1`, CPU một luồng và health check `/readyz`. Model tải khi dựng image. Không cần đưa trọng số lên Git.
- Static Site dùng thư mục `frontend`, lệnh `bun install --frozen-lockfile && bun run build`, xuất `dist`. Đặt `VITE_API_URL` bằng URL HTTPS của API. Khi đổi biến phải build lại giao diện. CSP phải cho phép HTTPS và WSS tới API.
- Đặt `FACE_CORS_ORIGINS` trên API đúng bằng URL giao diện, không có dấu gạch chéo cuối. Giữ `APP_ENV=production` để luôn yêu cầu mã truy cập.
- `render.yaml` là mẫu tạo mới. Không chạy lại Blueprint nếu hai dịch vụ đã có. Muốn cập nhật, kiểm tra commit trên đúng nhánh rồi chọn **Manual Deploy** cho từng dịch vụ.

## Khi có Supabase

1. Người phụ trách Supabase kiểm tra schema, quyền và backup. Nếu dùng chung với ứng dụng khác, đặc biệt kiểm tra `public.employees`, `public.attendance`, trigger, RPC và các lệnh thu hồi quyền. Dừng nếu xung đột. Không chạy script khởi tạo vào bảng nhân sự hiện hữu.
2. Trong schema dành cho ứng dụng này, theo [hướng dẫn chuyển đổi](MIGRATION.md). Dự án trống chạy các tệp trong `backend/supabase/` theo thứ tự `schema.sql` → `003_runtime.sql` → `004_multiface_erp.sql` → `005_gallery_sync.sql`. Kiểm tra RPC phiên bản trả về đúng một trường `revision` khi không có thay đổi.
3. Trong **Environment** của API, thêm `SUPABASE_URL`, `SUPABASE_SECRET_KEY` phía máy chủ và chuyển `STORAGE_BACKEND` thành `supabase` trong cùng một lần lưu. Deploy lại API. Chuyển cấu hình không sao chép dữ liệu SQLite tạm.
4. Ở chế độ Supabase, backend kiểm tra hoặc tạo bucket riêng tư `attendance-photos` trong Supabase Storage. CloudFly chưa gắn vào ứng dụng. RPC xác nhận công đang kiểm tra ảnh trong `storage.objects`. Không điền khóa S3 vào biến Supabase.
5. Thử đăng ký hồ sơ có đồng ý, vào/ra, gửi lại cùng UUID và kiểm tra kết quả sau khi restart. Kiểm tra ảnh riêng tư, thu hồi quyền nhân viên và phân quyền trạm. Sao lưu cả DB lẫn ảnh.

## Giới hạn nghiệm thu

Render Free có thể ngủ và có tài nguyên giới hạn. Nghiệm thu lại độ trễ, tỷ lệ nhận nhầm, chống giả mạo, tải nhiều camera và quyền sử dụng trọng số mô hình trước khi chấm công chính thức. Xem [vận hành](OPERATIONS.md), [nhận diện nhóm và ERP](MULTI_FACE_AND_ERP.md) và [nguồn mô hình](../THIRD_PARTY_NOTICES.md).
