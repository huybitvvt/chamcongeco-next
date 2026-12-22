# Trạm chấm công tại công ty

Trạm dùng máy tính Windows tại công ty để nhận diện. Mặc định trạm giữ hồ sơ, lịch sử và ảnh trên máy. Dữ liệu tách biệt với bản Render. Dùng một nơi để chấm công trong cùng một ca cho đến khi đã cấu hình chung cơ sở dữ liệu.

## Cài đặt

1. Giải nén toàn bộ gói vào thư mục riêng của người vận hành. Cài [uv](https://docs.astral.sh/uv/getting-started/installation/) trên Windows 64 bit. Lần đầu cần Internet để tải Python 3.12, các thư viện và mô hình. Kiểm tra quyền sử dụng mô hình trong `THIRD_PARTY_NOTICES.md` trước khi triển khai thực tế.
2. Mở `office\Setup.cmd`. Bước này chưa mở camera. Hai mã riêng của trạm được tạo trong `%LOCALAPPDATA%\ChamCongEco\Station\station.env`. Chỉ chủ trạm được giữ tệp này. Không chia sẻ tài khoản Windows với người dùng kiosk.
3. Chạy `office\Start.cmd`. Khi máy chủ báo sẵn sàng, mở http://127.0.0.1:8765 bằng Edge hoặc Chrome. Dùng mã quản trị để đăng ký và cấu hình. Dùng mã kiosk khi chấm công. Giữ cửa sổ máy chủ mở, nhấn Ctrl+C để dừng.
4. Sau khi thử xong, nếu muốn tự chạy khi đăng nhập, tạo **shortcut** tới `Start.cmd` trong thư mục mở bằng `Win+R` → `shell:startup`. Xóa shortcut để ngừng tự chạy. Chỉ thiết lập sau khi đã thống nhất quyền sử dụng camera. Máy cần có điện và không ở chế độ ngủ.

## Camera và khẩu trang

- Để camera chạy khi đóng trình duyệt, vào **Cổng & Tích hợp ERP → Camera**. Chọn USB với số thiết bị 0 hoặc RTSP với địa chỉ nội bộ. Kiểm tra trước khi bật. Khi khởi động lại, máy chủ tự mở cổng đã bật. Dừng xem trực tiếp chỉ tắt màn hình xem. Để dừng ghi công, tắt hoặc xóa cổng hoặc dừng máy chủ. Tránh mở cùng webcam đồng thời trong trình duyệt và máy chủ.
- Mặc định giữ tự động vào/ra. Lượt nhận diện mới sau thời gian chờ có thể ghi giờ ra ngay cả khi người đó chỉ quay lại cổng. Thử cả hai chiều và kiểm tra nhật ký. Chế độ này không đo hướng đi.
- Sau khi có sự đồng ý, đăng ký ảnh rõ mặt trước, rồi chọn **Mở camera chụp khẩu trang** hoặc **Chọn ảnh khẩu trang** ở bước 3. Giữ vùng mắt rõ, ánh sáng chiếu từ trước. Kiểm tra cả hai chế độ với người đã đăng ký và người lạ. Chỉ tính thành công khi có biên nhận. Nếu hệ thống chưa khớp hoặc chưa xác minh được người thật, kiểm tra ảnh, ánh sáng và dùng quy trình chấm công dự phòng của đơn vị.
- Khi không có người trong 3 giây, máy chủ xử lý khoảng 1 khung hình/giây. Khi có người, tốc độ mục tiêu tối đa 6 khung hình/giây. Kiểm tra khả năng bắt kịp người đi qua thực tế trước khi mở rộng.

## Vận hành

Sao lưu thư mục `%LOCALAPPDATA%\ChamCongEco\Station\data` sau khi dừng trạm. Hạn chế người có quyền đọc thư mục này. Chế độ cục bộ hoạt động khi mất Internet sau khi cài đặt. Nếu cấu hình Webhook ERP, kiểm tra hàng đợi gửi lại và xử lý bản ghi hết số lần thử.

Chưa có đồng bộ hai chiều với SQLite trên Render. Khi đã có Supabase của công ty, xem `docs/RENDER.md` và `docs/MIGRATION.md` trước khi thay cấu hình. Đổi nơi lưu không tự chuyển hồ sơ cũ. Khi dùng Supabase hoặc CloudFly trực tiếp, trạm cần kết nối mạng tới các dịch vụ đó.
