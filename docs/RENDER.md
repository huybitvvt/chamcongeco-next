# Bàn giao bản thử trên Render Free

Nhánh `deploy/render-handover-20261222` gồm giao diện, API chấm công cá nhân và nhóm, quản lý camera RTSP, tích hợp ERP và đồng bộ vector theo phiên bản. `main` là nhánh riêng. Hai dịch vụ dùng chế độ deploy thủ công.

**Chỉ dùng dữ liệu thử.** Với `STORAGE_BACKEND=sqlite`, hồ sơ, vector, lịch sử công, liên kết ảnh, camera và webhook có thể mất khi Render Free ngủ, khởi động lại hoặc triển khai lại. Ảnh đã tải thành công lên CloudFly vẫn còn sau khi mất SQLite. Không thể khôi phục bảng công chỉ từ ảnh.

## Mở ứng dụng

1. Trong Render Dashboard, mở Static Site `chamcongeco` và dùng đường dẫn HTTPS của dịch vụ. Lần đầu sau khi ngủ có thể cần chờ API khởi động. Mở `/readyz` trên Web Service `chamcongeco-api` để kiểm tra. Trạng thái mong đợi là HTTP 200 và `{"status":"ready"}`.
2. Chủ workspace mở **chamcongeco-api → Environment**. `FACE_ADMIN_API_KEY` dành riêng cho quản trị. `FACE_KIOSK_API_KEY` dùng tại trạm. Cấp từng mã qua kênh bảo mật, khóa phiên sau khi quản trị và thay mã khi đổi người phụ trách. Không đưa khóa vào frontend, repository hay tài liệu bàn giao.
3. Kiểm tra mã trạm chỉ mở các chức năng được phép. Dùng trình duyệt có quyền camera để thử chấm cá nhân và nhóm. Camera trong LAN cần đường mạng riêng tới máy chủ xử lý. Không mở camera nội bộ công khai để Render kết nối. ERP chỉ thử với endpoint HTTPS do đơn vị kiểm soát.

## Cấu hình

- API dùng Docker, vùng Singapore, gói Free, Dockerfile `backend/Dockerfile`, build context gốc. Dùng `FACE_DOWNLOAD_MODELS=1`, CPU một luồng và health check `/readyz`. Model tải khi dựng image. Không cần đưa trọng số lên Git.
- Static Site dùng thư mục `frontend`, lệnh `bun install --frozen-lockfile && bun run build`, xuất `dist`. Đặt `VITE_API_URL` bằng URL HTTPS của API. Khi đổi biến phải build lại giao diện. CSP phải cho phép HTTPS và WSS tới API.
- Đặt `FACE_CORS_ORIGINS` trên API đúng bằng URL giao diện, không có dấu gạch chéo cuối. Giữ `APP_ENV=production` để luôn yêu cầu mã truy cập.
- `render.yaml` là mẫu tạo mới. Không chạy lại Blueprint nếu hai dịch vụ đã có. Muốn cập nhật, kiểm tra commit trên đúng nhánh rồi chọn **Manual Deploy** cho từng dịch vụ.

## Giảm lưu lượng camera

- Với webcam của trình duyệt, chọn **Chấm công tập thể** và để tab hiển thị. Khi khung hình yên và bộ dò cục bộ đã sẵn sàng, trạm gửi một ảnh kiểm tra sau mỗi 15 giây. Khuôn mặt hoặc chuyển động sẽ kích hoạt gửi ảnh nhanh hơn, tối đa khoảng 6 ảnh/giây. Nếu bộ dò chưa tải được, trạm vẫn gửi ảnh kiểm tra mỗi giây. Ẩn tab sẽ dừng camera.
- Với **Chấm công**, lần bấm đầu và việc lấy lại biên nhận được xử lý ngay. Nếu máy chủ chưa thấy khuôn mặt, trình duyệt kiểm tra lại sau tối đa khoảng 3 giây khi cảnh đứng yên. Máy chủ vẫn kiểm tra danh tính và chống giả mạo trước khi ghi công.
- Trạm mới dùng WebSocket `changes-v1`. Máy chủ gửi đủ kết quả khi đổi trạng thái hoặc có lượt chấm công, chỉ gửi tọa độ và độ tin cậy khi hai trường này thay đổi. Trạm cũ vẫn nhận đủ kết quả. Ảnh minh chứng cá nhân và nhóm được nén sau nhận diện, tối đa 100.000 byte/ảnh.
- Theo dõi **Usage** trong Render. Tải giao diện, mô hình lần đầu, phản hồi API, ảnh gửi đi CloudFly và luồng xem trước RTSP đều dùng [băng thông đi ra](https://render.com/docs/outbound-bandwidth). Nếu cần xem RTSP cả ngày, dùng máy ở mạng nội bộ. Mở khung xem trước từ Render vẫn tải ảnh liên tục, kể cả khi không có người.

## Chấm công khi đeo khẩu trang

1. Mở **Đăng ký nhân viên** hoặc **Cập nhật ảnh** của đúng nhân viên. Sau khi có sự đồng ý, thu 5 góc hoặc tải ảnh rõ mặt lên. Với hồ sơ cũ, bộ ảnh mới sẽ thay bộ ảnh cùng mô hình.
2. Ở bước 3, chọn **Mở camera chụp khẩu trang** hoặc **Chọn ảnh khẩu trang**. Dùng khẩu trang thường đeo, nhìn thẳng, vùng mắt không bị che. Lưu bộ ảnh và kiểm tra số mẫu. Nếu ảnh không khớp, thử lại ở nơi đủ sáng.
3. Khi chấm, giữ yên đến khi có biên nhận. Nhãn khẩu trang chỉ mô tả trang phục. Cần vượt qua kiểm tra người thật, khớp danh tính, đủ số khung hình và qua thời gian chờ mới ghi công. Chế độ tự động có thể ghi ra khi một người trở lại sau thời gian chờ. Nên kiểm thử riêng trên camera thật khi có và không có khẩu trang, cả với người lạ.
4. Xem [hướng dẫn trạm Windows](../office/README.md) nếu cần nhận diện tại công ty. Không dùng cơ sở dữ liệu tạm trên Render để lưu công chính thức.

## Ảnh minh chứng trên CloudFly

- Trên **Web Service → Environment**, đặt `FACE_PHOTO_BACKEND=cloudfly`, `CLOUDFLY_BUCKET=chamcongeco-photos` cùng hai biến bí mật `CLOUDFLY_ACCESS_KEY_ID` và `CLOUDFLY_SECRET_ACCESS_KEY`. Giữ khóa ở backend. Ưu tiên khóa riêng cho ứng dụng. Endpoint HTTPS là `s3.cloudfly.vn`. Bản mẫu Blueprint chưa có khóa, mặc định `auto` dùng đĩa cục bộ với SQLite.
- Giữ bucket riêng tư, ACL chỉ có chủ sở hữu và không gắn bucket policy. API kiểm tra quyền khi khởi động và trước mỗi lần ghi. Nếu API không khởi động, kiểm tra khóa, quyền đọc ACL, quyền đọc chính sách và kết nối CloudFly. Không mở quyền công khai để xử lý lỗi.
- Mở `/api/system/capabilities` bằng phiên đã xác thực để xem `photo_backend`. Giá trị mong đợi là `cloudfly`. Tệp JPEG nằm ở `YYYY-MM-DD/single|group/in|out|punch/UUID.jpg`. Địa chỉ `s3://` trong cơ sở dữ liệu chỉ là tham chiếu nội bộ. Xem ảnh bằng tài khoản CloudFly được phân quyền.
- Khi lỗi lưu ảnh cá nhân, API trả 503 và giữ lượt chờ. Gửi lại cùng UUID trước khi hết hạn để giữ ảnh đầu tiên. Luồng nhóm ghi công trước, tải ảnh qua hàng đợi. Kiểm tra `evidence_queue.failed` và `dropped` để phát hiện thiếu ảnh. Lượt nhóm đã ghi vẫn có thể thiếu ảnh nếu mạng lỗi hoặc dịch vụ dừng. Lập lịch sao lưu và xóa ảnh theo quy định của đơn vị.

## Theo dõi API

Trong UptimeRobot, chọn **HTTP / website monitoring**, nhập `https://chamcongeco-api.onrender.com/healthz`, đặt 5 phút, giữ vị trí mặc định và chọn người nhận cảnh báo. Không nhập khóa. Endpoint hỗ trợ HEAD và GET, chỉ kiểm tra tiến trình HTTP. Dùng `/readyz` để kiểm tra thêm mô hình và cơ sở dữ liệu. Giám sát không bảo đảm máy chủ luôn chạy hoặc giữ được SQLite.

## Khi có Supabase

1. Người phụ trách Supabase kiểm tra schema, quyền và backup. Nếu dùng chung với ứng dụng khác, đặc biệt kiểm tra `public.employees`, `public.attendance`, trigger, RPC và các lệnh thu hồi quyền. Dừng nếu xung đột. Không chạy script khởi tạo vào bảng nhân sự hiện hữu.
2. Trong schema dành cho ứng dụng này, theo [hướng dẫn chuyển đổi](MIGRATION.md). Dự án trống chạy các tệp trong `backend/supabase/` theo thứ tự `schema.sql` → `003_runtime.sql` → `004_multiface_erp.sql` → `005_gallery_sync.sql` → `006_cloudfly_evidence.sql`. Kiểm tra RPC phiên bản trả về đúng một trường `revision` khi không có thay đổi.
3. Trong **Environment** của API, thêm `SUPABASE_URL`, `SUPABASE_SECRET_KEY` phía máy chủ và chuyển `STORAGE_BACKEND` thành `supabase` trong cùng một lần lưu. Deploy lại API. Chuyển cấu hình không sao chép dữ liệu SQLite tạm.
4. Giữ `FACE_PHOTO_BACKEND=cloudfly` cùng các biến CloudFly khi chuyển database. Backend ghi biên nhận sau khi kiểm tra ảnh trên S3. RPC kiểm tra biên nhận trước khi xác nhận công cá nhân. Nếu chọn `auto` với Supabase, backend dùng bucket riêng tư `attendance-photos` trong Supabase Storage và RPC kiểm tra `storage.objects`.
5. Thử đăng ký hồ sơ có đồng ý, vào/ra, gửi lại cùng UUID và kiểm tra kết quả sau khi restart. Kiểm tra ảnh riêng tư, thu hồi quyền nhân viên và phân quyền trạm. Sao lưu cả DB lẫn ảnh.

## Giới hạn nghiệm thu

Render Free có thể ngủ và có tài nguyên giới hạn. Nghiệm thu lại độ trễ, tỷ lệ nhận nhầm, chống giả mạo, tải nhiều camera và quyền sử dụng trọng số mô hình trước khi chấm công chính thức. Xem [vận hành](OPERATIONS.md), [nhận diện nhóm và ERP](MULTI_FACE_AND_ERP.md) và [nguồn mô hình](../THIRD_PARTY_NOTICES.md).
