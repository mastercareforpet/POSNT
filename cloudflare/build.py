"""Dong goi POS de chay tren Cloudflare.

Chay: .venv\\Scripts\\python.exe cloudflare\\build.py [--deps]
  - Chep code Python (server, database, routers, services...) vao cloudflare/src/
  - Nhung templates/*.html vao cloudflare/src/cf_files.py (ghi ra bo nho luc khoi dong)
  - Chep static/ vao cloudflare/public/static/ (Workers Assets phuc vu truc tiep)
  - --deps: cai thu vien Python ban Pyodide vao cloudflare/python_modules/
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CF = ROOT / "cloudflare"
SRC = CF / "src"
PUBLIC = CF / "public"

APP_FILES = [
    "server.py", "database.py", "do_db.py", "dependencies.py", "schemas.py",
    "logger_config.py", "activity_logger.py", "version_helper.py", "backup_service.py",
]
APP_DIRS = ["routers", "services"]
APP_SCRIPTS = ["scripts/import_hrm_from_sheets.py"]
EMBED_FILES = ["version.json"]
# Giao dien HTML lon (index.html 1,4 MB) dat o Workers Assets (khong tinh vao gioi han 3 MB code),
# Durable Object tai ve bo nho luc khoi dong (cloudflare/entry.py).
ASSET_TEMPLATES = ["templates/index.html", "templates/pos.html", "templates/pos_mobile.html"]

DEPS = [
    "fastapi", "pydantic", "starlette", "pyjwt", "bcrypt", "openpyxl",
    "httpx", "python-dotenv", "python-multipart", "workers-runtime-sdk",
]
PYODIDE_INDEX = "https://index.pyodide.org/0.28.3"


def _write_if_changed(dst: Path, data: bytes):
    if dst.exists() and dst.read_bytes() == data:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)


def build_src():
    """Ghi de tung file (khong xoa ca thu muc) de `wrangler dev` tu nap lai khi code doi."""
    SRC.mkdir(parents=True, exist_ok=True)
    wanted = {SRC / "entry.py": CF / "entry.py"}
    for f in APP_FILES:
        wanted[SRC / f] = ROOT / f
    for d in APP_DIRS:
        for p in (ROOT / d).rglob("*.py"):
            if "__pycache__" not in p.parts:
                wanted[SRC / p.relative_to(ROOT)] = p
    # Vai module trong scripts/ duoc app goi truc tiep (nhap NV tu Google Sheets)
    for rel in APP_SCRIPTS:
        wanted[SRC / rel] = ROOT / rel
    for dst, src in wanted.items():
        _write_if_changed(dst, src.read_bytes())
    # passlib rut gon (chi bcrypt) thay goi passlib day du -> tiet kiem ~280 KB
    for p in (CF / "shims").rglob("*.py"):
        dst = SRC / p.relative_to(CF / "shims")
        wanted[dst] = p
        _write_if_changed(dst, p.read_bytes())
    keep = set(wanted) | {SRC / "cf_files.py"}
    for p in list(SRC.rglob("*.py")):
        if p not in keep:
            p.unlink()
    files = {}
    for rel in EMBED_FILES:
        p = ROOT / rel
        if p.exists():
            files[rel] = p.read_text(encoding="utf-8")
    # Danh sach file js de server.py tinh cache-busting theo mtime (noi dung rong la du)
    js_files = sorted((ROOT / "static" / "js").rglob("*.js"))
    for js in js_files:
        files.setdefault(js.relative_to(ROOT).as_posix(), "")
    build_mtime = int(max((p.stat().st_mtime for p in js_files), default=0))
    _write_if_changed(SRC / "cf_files.py", (
        "# Tu sinh boi cloudflare/build.py - khong sua tay\n"
        f"BUILD_MTIME = {build_mtime}\n"
        "FILES = " + json.dumps(files, ensure_ascii=False) + "\n"
    ).encode("utf-8"))


def build_public():
    if PUBLIC.exists():
        shutil.rmtree(PUBLIC)
    shutil.copytree(ROOT / "static", PUBLIC / "static", ignore=shutil.ignore_patterns("mockups"))
    for rel in ASSET_TEMPLATES:
        dst = PUBLIC / "_tpl" / Path(rel).name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)
    # Cho trinh duyet giu file tinh 1 gio (sau do dung ban cu va cap nhat ngam) thay vi hoi lai
    # tung file (~26 file JS/CSS) moi lan mo trang. JS da co ?v=<ban build> nen deploy moi van nhan ngay.
    # Service worker cua PWA phai nam o goc "/" (Assets tra truc tiep, khong qua Python)
    shutil.copy2(ROOT / "static" / "sw.js", PUBLIC / "sw.js")
    (PUBLIC / "_headers").write_text(
        "/sw.js\n"
        "  Cache-Control: no-cache\n"
        "/static/*\n"
        "  Cache-Control: public, max-age=3600, stale-while-revalidate=86400\n"
        "/_tpl/*\n"
        "  Cache-Control: no-store\n",
        encoding="utf-8",
    )


def build_deps():
    target = CF / "python_modules"
    if target.exists():
        shutil.rmtree(target)
    subprocess.run([
        "uv", "pip", "install", "--target", str(target),
        "--python-platform", "wasm32-pyodide2025", "--python-version", "3.13",
        "--extra-index-url", PYODIDE_INDEX, "--index-strategy", "unsafe-best-match",
        "--only-binary", ":all:", *DEPS,
    ], check=True, cwd=str(CF))
    (target / "pyvenv.cfg").touch()
    trim_deps(target)


# Goi Workers Free gioi han code 3 MB (nen gzip) -> bo phan thu vien khong dung tren Cloudflare.
TRIM_DIRS = [
    "PIL", "pillow.libs",          # chi dung nen logo (co fallback giu anh goc)
    "qrcode",                       # chi dung o trang trang thai may chu tai tiem
    "bin",                          # file chay dong lenh cua cac goi, Workers khong dung
]


def trim_deps(target: Path):
    for rel in TRIM_DIRS:
        p = target / rel
        if p.exists():
            shutil.rmtree(p)
    for p in list(target.rglob("*")):
        if p.is_dir() and p.name in ("tests", "__pycache__") and p.exists():
            shutil.rmtree(p, ignore_errors=True)
        elif p.is_file() and p.suffix in (".pyi", ".pyc"):
            p.unlink()


if __name__ == "__main__":
    build_src()
    build_public()
    if "--deps" in sys.argv:
        build_deps()
    print("Da dong goi xong vao", CF)
