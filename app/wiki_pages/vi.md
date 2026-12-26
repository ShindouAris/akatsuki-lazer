# Kết nối máy chủ

## Cài client

Tải [bản osu!lazer tùy chỉnh của dự án](https://github.com/ShindouAris/osu/releases) phù hợp với thiết bị của bạn. Bản osu!lazer chính thức cần bản vá endpoint thì mới kết nối được với máy chủ này.

## Thiết lập kết nối

1. Mở osu!lazer và đăng xuất khỏi tài khoản đang dùng.
2. Vào **Settings → Debug → Server** rồi bật **Use custom server**.
3. Điền địa chỉ `{{SERVER_URL}}` vào **Server URL**. Khi máy chủ dùng một hostname cho các dịch vụ, điền cùng địa chỉ đó vào **Spectator socket URL**, **Multiplayer socket URL** và **Metadata socket URL**. Nếu quản trị viên cấp địa chỉ riêng cho từng dịch vụ, dùng các địa chỉ được cấp.
4. Đặt **Client ID** thành `{{CLIENT_ID}}`. Nếu bản client yêu cầu **Client secret**, dùng mã kết nối do quản trị viên cung cấp.
5. Chọn **Restart to apply**. Sau khi mở lại, đăng nhập bằng tài khoản của máy chủ này hoặc tạo tài khoản trong client.

## Khi chưa kết nối được

- Nếu đăng nhập được nhưng không vào được phòng hoặc xem spectator, kiểm tra lại ba địa chỉ socket rồi khởi động lại client.
- Nếu nhận lỗi xác thực, đối chiếu **Server URL**, **Client ID** và **Client secret** với thông tin máy chủ đã cấp.
