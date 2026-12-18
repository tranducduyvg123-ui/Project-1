# Báo cáo kiểm thử (bản 1.0.0)

Môi trường kiểm thử: Linux, không có kết nối mạng ra ngoài. Chưa có lần chạy nào trên Windows.

## Đã chạy thật và đạt
| Hạng mục | Cách kiểm tra |
|---|---|
| Phần lõi (21 mục) | `tests/test_app.py`: cài đặt, không lộ khóa API, thư mục xuất, tên file, tiếng Romania, mở file, chặn tên file lạ, xóa job giữ file đã xuất, máy chủ nội bộ |
| Ghép giọng đọc đúng mốc thời gian | Đo âm lượng: vùng có giọng đọc lớn hơn rõ rệt vùng chỉ có tiếng gốc |
| Phụ đề tiếng Việt có dấu | Trích khung hình, thấy chữ hiển thị đúng |
| Thư viện thật | faster-whisper, edge-tts, anthropic, yt-dlp, uvicorn: nạp được, chữ ký hàm khớp cách gọi |
| Đóng gói bằng PyInstaller (Linux) | Build thành công; `--selftest` đạt toàn bộ 22 mục trong bản đã đóng gói; `--serve` phục vụ giao diện và API (cấu hình, cài đặt, kiểm tra đầu vào) |
| Quy trình GitHub Actions | Tệp YAML hợp lệ về cú pháp |

## Chưa kiểm tra được (cần Windows hoặc mạng)
- Build bằng PyInstaller trên Windows, bộ cài Inno Setup, cài WebView2, cửa sổ ứng dụng. Quy trình GitHub Actions đã có bước tự kiểm tra và mở thử app để phát hiện sớm.
- Tải video từ nền tảng (yt-dlp), tải mô hình Whisper, nhận lời thật, dịch bằng Claude, giọng Edge TTS, nút Kiểm tra khóa.
- Chất lượng thực tế: độ chính xác nhận lời, độ khớp giọng đọc với hình, tốc độ xử lý trên máy của bạn.
