"""Ban passlib rut gon (cloudflare/shims) phai tuong thich hash cua passlib that."""
import importlib.util
from pathlib import Path

from passlib.context import CryptContext as RealCtx

_p = Path(__file__).resolve().parent.parent / "cloudflare" / "shims" / "passlib" / "context.py"
_spec = importlib.util.spec_from_file_location("passlib_shim_context", _p)
shim = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shim)


def test_shim_verifies_real_passlib_hash_and_vice_versa():
    real = RealCtx(schemes=["bcrypt"], deprecated="auto")
    fake = shim.CryptContext(schemes=["bcrypt"], deprecated="auto")
    h_real = real.hash("Mật khẩu 123!")
    assert fake.verify("Mật khẩu 123!", h_real)
    assert not fake.verify("sai", h_real)
    h_fake = fake.hash("admin123")
    assert h_fake.startswith("$2b$12$")
    assert real.verify("admin123", h_fake)
    assert not fake.verify("x", None)
    assert not fake.verify("x", "khong-phai-hash")
