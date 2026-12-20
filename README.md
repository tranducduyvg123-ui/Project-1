# Video Dub Tool 1.0

Ứng dụng Windows chạy hoàn toàn trên máy bạn: thêm link hoặc file video, app tự **tải, nhận lời, dịch, lồng tiếng AI, gắn phụ đề và xuất video**, nhiều video và nhiều ngôn ngữ một lượt. Giao diện tiếng Việt, ngôn ngữ đầu ra gồm Việt, Anh, Tây Ban Nha, Bồ Đào Nha, Đức, Pháp, Nhật, Hàn, Indonesia, Thái, Romania.

## Cách có file cài đặt Setup.exe (chọn một)

**Cách A, không cần cài gì trên máy: dùng GitHub Actions**
1. Đưa toàn bộ thư mục này lên một repo GitHub của bạn (ví dụ Project-1): trên trang repo bấm Add file, Upload files, kéo cả thư mục vào (nhớ kéo cả thư mục ẩn `.github`; nếu trình duyệt không cho, dùng GitHub Desktop hoặc `git push`).
2. Vào tab **Actions**, chọn **Build Windows installer**, bấm **Run workflow**.
3. Chờ khoảng 15 đến 25 phút. Quy trình tự **kiểm tra bản vừa build** (nạp đủ thư viện, ffmpeg, dựng thử video có phụ đề, mở thử cửa sổ ứng dụng); nếu một bước kiểm tra lỗi, build dừng và hiện rõ nguyên nhân. Xong tải mục **Artifacts**: `VideoDubTool-Setup-1.0.0.exe` (trình cài đặt) và `VideoDubTool-portable.zip` (bản không cần cài).

**Cách B, tự build trên máy Windows:** cài Python 3.11, cài Inno Setup 6 (tùy chọn, để tạo Setup.exe), rồi chạy `build.bat`. Bản chạy thử nằm ở `dist\VideoDubTool\VideoDubTool.exe`.

## Dùng lần đầu
1. Cài và mở Video Dub Tool. Hộp **Cài đặt** tự hiện: dán khóa API Anthropic (console.anthropic.com), bấm **Kiểm tra khóa**, rồi **Lưu**.
2. Dán link hoặc chọn file, chọn ngôn ngữ, bấm **Thêm vào hàng đợi**.
3. Lần xử lý đầu tiên, app tải mô hình nhận dạng lời nói (mặc định `large-v3-turbo`, khoảng 1,62 GB; có thể chọn `small` khoảng 480 MB trong Cài đặt), cần có mạng. Từ lần sau không tải lại.
4. Video xong nằm trong thư mục `Documents\VideoDubTool` (đổi được trong Cài đặt). Mỗi video có nút **Mở video** và **Hiện trong thư mục**.

Dữ liệu, mô hình và nhật ký lỗi (`app.log`) nằm trong `%LOCALAPPDATA%\VideoDubTool`. Khóa API lưu ở `config.json` trong thư mục đó, dạng chữ thường, chỉ tài khoản Windows của bạn truy cập được theo mặc định.

## Kiểm tra và xử lý sự cố
- `VideoDubTool.exe --selftest`: tự kiểm tra bản cài đặt, kết quả ghi vào `%LOCALAPPDATA%\VideoDubTool\selftest.txt`.
- `VideoDubTool.exe --serve`: chạy không cửa sổ, địa chỉ ghi ở `server.url` cùng thư mục, mở bằng trình duyệt nếu cửa sổ app có vấn đề.
- Lỗi khi chạy được ghi ở `app.log`; mỗi video có thêm phần Nhật ký ngay trong app.
- Kiểm thử phần lõi từ mã nguồn: `pip install -r requirements.txt -r requirements-dev.txt`, rồi `python tests/test_app.py`.

## Cách hoạt động
Tải (yt-dlp) → nhận lời (faster-whisper; tự dùng GPU NVIDIA CUDA `int8_float16` nếu khả dụng, nếu không chuyển CPU `int8`) → dịch (Claude) → giọng đọc (Microsoft Edge TTS, miễn phí, cần mạng) → xuất video (ffmpeg, đi kèm sẵn trong app).
Giọng đọc tự tăng tốc tối đa 1.5x để khớp từng câu, tiếng gốc được hạ nhỏ theo thanh trượt.

## Giới hạn của bản này
- Một giọng nam hoặc nữ cho cả video; chưa tách người nói, chưa clone giọng, chưa có ElevenLabs.
- Tải theo link từng video; chưa tải theo từ khóa hoặc theo kênh, chưa đăng nhập nền tảng. Một số nền tảng đổi cách phát video có thể làm yt-dlp lỗi.
- Phụ đề gắn cứng, chưa che phụ đề gốc, chưa có kiểu karaoke. Chưa có tự động hóa theo kênh và đăng bài tự động.
- Các tùy chọn lật hình, zoom, đổi màu cố ý không có, vì mục đích của chúng là né hệ thống phát hiện nội dung trùng lặp.
- Máy Windows 10 cũ có thể chưa có Microsoft Edge WebView2. Trình cài đặt tự cài giúp; nếu thiếu, app sẽ mở bằng trình duyệt.

Chỉ xử lý video bạn sở hữu hoặc được phép sử dụng.

## Giấy phép thành phần
Bản đóng gói kèm ffmpeg (bản GPL của BtbN/FFmpeg-Builds) và các DLL suy luận CUDA 12/cuDNN 9 của NVIDIA để nhận dạng bằng GPU. Nếu bạn phân phối app cho người khác, hãy tuân theo giấy phép của ffmpeg và điều khoản NVIDIA.
