"""Ban rut gon cua passlib chi dung tren Cloudflare (giam dung luong goi code xuong duoi 3 MB).

POS chi dung CryptContext(schemes=["bcrypt"]).hash/verify -> goi thang thu vien bcrypt.
Hash sinh ra cung dinh dang "$2b$12$..." nhu passlib that -> mat khau cu van dang nhap duoc.
"""
