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
EMBED_FILES = ["templates/index.html", "templates/pos.html", "templates/pos_mobile.html", "version.json"]

DEPS = [
    "fastapi", "pydantic", "starlette", "pyjwt", "passlib", "bcrypt", "openpyxl",
    "pillow", "qrcode", "httpx", "python-dotenv", "python-multipart", "workers-runtime-sdk",
]
PYODIDE_INDEX = "https://index.pyodide.org/0.28.3"


def build_src():
    if SRC.exists():
        shutil.rmtree(SRC)
    SRC.mkdir(parents=True)
    shutil.copy2(CF / "entry.py", SRC / "entry.py")
    for f in APP_FILES:
        shutil.copy2(ROOT / f, SRC / f)
    for d in APP_DIRS:
        shutil.copytree(ROOT / d, SRC / d, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    files = {}
    for rel in EMBED_FILES:
        p = ROOT / rel
        if p.exists():
            files[rel] = p.read_text(encoding="utf-8")
    # Danh sach file js de server.py tinh cache-busting theo mtime (noi dung rong la du)
    for js in sorted((ROOT / "static" / "js").rglob("*.js")):
        files.setdefault(js.relative_to(ROOT).as_posix(), "")
    (SRC / "cf_files.py").write_text(
        "# Tu sinh boi cloudflare/build.py - khong sua tay\nFILES = " + json.dumps(files, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def build_public():
    if PUBLIC.exists():
        shutil.rmtree(PUBLIC)
    shutil.copytree(ROOT / "static", PUBLIC / "static", ignore=shutil.ignore_patterns("mockups"))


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


if __name__ == "__main__":
    build_src()
    build_public()
    if "--deps" in sys.argv:
        build_deps()
    print("Da dong goi xong vao", CF)
