# Nha Co Gu - Video Enhancer (1080p FFmpeg)

Hệ thống tự động nâng chất lượng video Shopee lên **1080p H.264** bằng **FFmpeg** chạy trên **GitHub Actions** (miễn phí 100%, không cần bật máy):

- **Lịch tự động:** 03:00 sáng GMT+7 hằng ngày (`cron: '0 20 * * *'`).
- **Chạy thủ công:** Vào tab **Actions → Enhance Shopee Videos (1080p) → Run workflow** và nhập `batch_size` (mặc định `10`).
- **Cơ chế lưu trữ:** Video sau khi làm nét được đẩy lên nhánh `gh-pages` (dọn dẹp tự động các video đã đăng) và phục vụ qua GitHub Pages CDN (`Content-Type: video/mp4`).
- **Bảo mật:** Không lưu secret hay token Meta trong repo. `BRIDGE_URL` và `BRIDGE_SECRET` được cấu hình trong **Settings → Secrets and variables → Actions**.
