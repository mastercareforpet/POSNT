import os
import sys
import secrets
import logging
import datetime
import subprocess
import time
from fastapi import FastAPI, Response, Request, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from dependencies import get_current_user, require_role

# Bảo mật: tự sinh POS_JWT_SECRET vào .env nếu chưa có, load trước khi import router nào dùng SECRET
_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if not os.path.exists(_env_path):
    try:
        with open(_env_path, "w") as f:
            f.write(f"POS_JWT_SECRET={secrets.token_hex(32)}\n")
    except OSError:
        pass
from dotenv import load_dotenv
load_dotenv(_env_path)
if not os.environ.get("POS_JWT_SECRET"):
    os.environ["POS_JWT_SECRET"] = secrets.token_hex(32)

# Thiết lập ghi log ra file pos_app.log và console
stdout_stream = sys.stdout if sys.stdout is not None else open(os.devnull, "w", encoding="utf-8")
handlers = [logging.StreamHandler(stdout_stream)]
_RUNTIME_ROOT = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
if not os.environ.get("VERCEL"):
    try:
        log_dir = os.path.join(_RUNTIME_ROOT, "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_file = os.path.join(log_dir, "pos_app.log")
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    except OSError:
        pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(name)s]: %(message)s",
    handlers=handlers
)
logger = logging.getLogger("pos_server")

# httpx log mỗi request kèm full URL (có thể chứa token/key nhạy cảm) -> chỉ log WARNING trở lên
logging.getLogger("httpx").setLevel(logging.WARNING)

# Ánh xạ URL prefix sang tên module để dispatch log riêng
PATH_MODULE_MAP = [
    ("/api/products", "products"),
    ("/api/categories", "categories"),
    ("/api/orders", "pos"),
    ("/api/staff", "pos"),
    ("/api/combos", "combos"),
    ("/api/inventory", "inventory"),
    ("/api/ingredients", "inventory"),
    ("/api/warehouses", "inventory"),
    ("/api/bom", "bom"),
    ("/api/contacts", "partners"),
    ("/api/purchases", "purchases"),
    ("/api/production", "production"),
    ("/api/cashbook", "cashbook"),
    ("/api/reports", "cashbook"),
    ("/api/settings", "settings"),
    ("/api/promotions", "promotions"),
    ("/api/pricing", "promotions"),
    ("/api/topup", "pos"),
    ("/api/marketplace", "marketplace"),
]

def resolve_module_name(path: str) -> str:
    for prefix, mod_name in PATH_MODULE_MAP:
        if path.startswith(prefix):
            return mod_name
    return "pos_server"

from logger_config import get_module_logger

from database import init_db

# Import các Router nghiệp vụ
from routers.settings import router as settings_router
from routers.categories import router as categories_router, spa_cat_router
from routers.products import router as products_router
from routers.pos import router as pos_router
from routers.inventory import router as inventory_router
from routers.bom import router as bom_router
from routers.partners import router as partners_router, pets_router, service_router
from routers.purchases import router as purchases_router
from routers.production import router as production_router
from routers.auth import router as auth_router
from routers.shifts import router as shifts_router
from routers.cashbook import router as cashbook_router
from routers.combos import router as combos_router
from routers.price_lists import router as price_lists_router
from routers.price_lists import router_segments
from routers.promotions import router as promotions_router
from routers.oem import router as oem_router
from routers.topup import router as topup_router
from routers.hotel import router as hotel_router
from routers.ai_assistant import router as ai_assistant_router
from routers.marketplace import router as marketplace_router
from routers.hrm import router as hrm_router
from routers.push import router as push_router

if os.environ.get("POS_DB_BACKEND") == "do_fake":
    # Mo phong Cloudflare khi chay pytest: endpoint `def` chay trong transaction nhu ban that
    import do_db as _do_db
    _do_db.install_fastapi_transaction_patch()

_IS_CLOUDFLARE = os.environ.get("POS_RUNTIME") == "cloudflare"
app = FastAPI(
    title="POS KiotViet Offline",
    docs_url=None if _IS_CLOUDFLARE else "/docs",
    redoc_url=None if _IS_CLOUDFLARE else "/redoc",
    openapi_url=None if _IS_CLOUDFLARE else "/openapi.json",
)

_DEFAULT_CORS_ORIGINS = [
    "https://mcare.mastercareforpet.com",
    "https://petnt.mastercareforpet.com",
    "https://mcarepet.vercel.app",
    "https://petnt.vercel.app",
    "http://127.0.0.1:8998",
    "http://localhost:8998",
    "http://127.0.0.1:8997",
    "http://localhost:8997",
]
_EXTRA_CORS = [o.strip() for o in (os.environ.get("POS_CORS_ORIGINS") or "").split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_DEFAULT_CORS_ORIGINS + _EXTRA_CORS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Tren Cloudflare, mang Cloudflare tu nen gzip/brotli; nen them o day lam hong body tra ve.
if os.environ.get("POS_RUNTIME") != "cloudflare":
    app.add_middleware(GZipMiddleware, minimum_size=1000)

# Middleware ghi log tất cả request và bắt lỗi ngoại lệ
@app.middleware("http")
async def log_requests(request: Request, call_next):
    mod_name = resolve_module_name(request.url.path)
    mod_logger = get_module_logger(mod_name)
    try:
        response = await call_next(request)
        if response.status_code >= 400 and request.url.path != "/favicon.ico":
            mod_logger.warning(f"{request.method} {request.url.path} - Status: {response.status_code}")
        return response
    except Exception as exc:
        mod_logger.error(f"Unhandled error on {request.method} {request.url.path}: {exc}", exc_info=True)
        raise exc

# Middleware ghi activity_log: moi request ghi du lieu (POST/PUT/DELETE) thanh cong -> luu lai ai lam gi
@app.middleware("http")
async def activity_log_middleware(request: Request, call_next):
    response = await call_next(request)
    if request.method in ("POST", "PUT", "DELETE") and response.status_code < 400:
        try:
            from activity_logger import log_activity_from_request
            log_activity_from_request(request, response)
        except Exception:
            logger.error("Ghi activity_log that bai", exc_info=True)
    return response

# Thong bao day (Web Push): endpoint tao don chi xep hang; gui o nen SAU khi request thanh cong
@app.middleware("http")
async def push_flush_middleware(request: Request, call_next):
    if request.method not in ("POST", "PUT"):
        return await call_next(request)
    from services import web_push
    token = web_push.begin_request()
    try:
        response = await call_next(request)
    finally:
        items = web_push.end_request(token)
    if items and response.status_code < 400:
        try:
            web_push.dispatch(items)
        except Exception:
            logger.error("Dat lich gui thong bao day that bai", exc_info=True)
    return response

# Khởi tạo database
init_db()

# Khởi động backup tự động (local rotating + cloud Google Drive, mỗi giờ)
if not os.environ.get("VERCEL") and not os.environ.get("POS_DISABLE_BACKGROUND"):
    from backup_service import start_backup_scheduler
    start_backup_scheduler()

# Mount static files
def find_resource_path(relative_path: str) -> str:
    """Tìm đường dẫn tài nguyên (templates, static) tương thích cả khi chạy source Python lẫn khi đóng gói PyInstaller .exe"""
    candidates = []
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(sys.executable)
        # Ưu tiên thư mục tài nguyên bên ngoài do git pull cập nhật
        candidates.append(os.path.join(exe_dir, relative_path))
        candidates.append(os.path.join(exe_dir, "_internal", relative_path))
        if hasattr(sys, '_MEIPASS'):
            candidates.append(os.path.join(sys._MEIPASS, relative_path))
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(script_dir, relative_path))
    candidates.append(os.path.join(os.getcwd(), relative_path))

    for p in candidates:
        if os.path.exists(p):
            return p
    return candidates[0]

def get_base_dir():
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(sys.executable)
        # Ưu tiên thư mục templates thật bên ngoài (do git pull cập nhật)
        if os.path.exists(os.path.join(exe_dir, 'templates')):
            return exe_dir
        if os.path.exists(os.path.join(exe_dir, '_internal', 'templates')):
            return os.path.join(exe_dir, '_internal')
        if hasattr(sys, '_MEIPASS') and os.path.exists(os.path.join(sys._MEIPASS, 'templates')):
            return sys._MEIPASS
        return exe_dir
    return os.path.dirname(os.path.abspath(__file__))

base_dir = get_base_dir()
static_dir = find_resource_path("static")
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

_branding_cache = None

def invalidate_branding_cache(app_name=None, shop_logo=None):
    global _branding_cache
    if app_name is not None or shop_logo is not None:
        _branding_cache = {
            "app_name": app_name or "⚡ POS Offline",
            "shop_logo": shop_logo or "",
        }
    else:
        _branding_cache = None

def get_branding_settings():
    global _branding_cache
    if _branding_cache is not None:
        return _branding_cache
    try:
        from database import get_db
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT key, value FROM settings WHERE key IN ('app_name', 'shop_logo')")
        rows = dict(cur.fetchall())
        conn.close()
        _branding_cache = {
            "app_name": rows.get("app_name") or "⚡ POS Offline",
            "shop_logo": rows.get("shop_logo") or ""
        }
    except Exception:
        _branding_cache = {"app_name": "⚡ POS Offline", "shop_logo": ""}
    return _branding_cache

def get_template_path():
    return find_resource_path(os.path.join("templates", "index.html"))

def get_pos_template_path():
    return find_resource_path(os.path.join("templates", "pos.html"))

def get_pos_mobile_template_path():
    return find_resource_path(os.path.join("templates", "pos_mobile.html"))

from version_helper import get_app_version_info, check_remote_update_available, ROOT as APP_ROOT

APP_VERSION = get_app_version_info()["version"]  # đồng bộ động từ version.json & git
UPDATE_DIR = APP_ROOT / "logs"
_UPDATE_LOCK_STALE = 900  # ponytail: lock quá 15 phút coi như script chết giữa chừng

@app.get("/api/version")
def api_get_version():
    """Trả về chi tiết phiên bản động, ngày build, commit hash và nhật ký cập nhật (Changelog)."""
    return get_app_version_info()

@app.get("/api/system/check-update")
def check_system_update(user=Depends(get_current_user)):
    """Kiểm tra xem hệ thống có bản cập nhật mới trên GitHub không."""
    return check_remote_update_available()

@app.post("/api/system/apply-update")
def apply_system_update(user=Depends(require_role("owner", "admin"))):
    """Máy chủ tự động thực thi cập nhật: Backup DB -> Git Pull -> Migration -> Restart."""
    from pathlib import Path
    root_dir = Path(__file__).parent.resolve()
    deploy_bat = APP_ROOT / "deploy" / "CAP_NHAT.bat"

    # 1. Nếu có deploy/CAP_NHAT.bat trên Windows, kích hoạt file bat chạy độc lập và trả về ngay
    if deploy_bat.exists() and sys.platform.startswith("win"):
        UPDATE_DIR.mkdir(parents=True, exist_ok=True)
        lock = UPDATE_DIR / "update.lock"
        if lock.exists() and time.time() - lock.stat().st_mtime < _UPDATE_LOCK_STALE:
            raise HTTPException(status_code=409, detail="Máy chủ đang cập nhật, vui lòng đợi.")
        username = user.get("username", "admin") if isinstance(user, dict) else getattr(user, "username", "admin")
        lock.write_text(f"{username} {datetime.datetime.now():%Y-%m-%d %H:%M:%S}", encoding="utf-8")
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        log_path = UPDATE_DIR / f"update_{stamp}.log"
        vbs_runner = APP_ROOT / "deploy" / "run_update_hidden.vbs"
        base = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE: triệt tiêu hoàn toàn cửa sổ đen
        if vbs_runner.exists():
            args = ["wscript.exe", "//B", "//NoLogo", str(vbs_runner), str(log_path), str(deploy_bat), "/auto"]
            kw = dict(
                cwd=str(APP_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                startupinfo=si,
                close_fds=True,
            )
        else:
            log = open(log_path, "w", encoding="utf-8", errors="replace")
            args = ["cmd", "/c", str(deploy_bat), "/auto"]
            kw = dict(cwd=str(APP_ROOT), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, startupinfo=si)
        try:
            # Thoát khỏi job object của Task Scheduler để không bị giết khi server tắt
            subprocess.Popen(args, creationflags=base | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
        except OSError:
            try:
                subprocess.Popen(args, creationflags=base, **kw)
            except OSError as e:
                lock.unlink(missing_ok=True)
                raise HTTPException(status_code=500, detail=f"Không thể khởi chạy script cập nhật: {e}")
        return {"success": True, "mode": "windows_batch",
                "message": "Đang sao lưu và cập nhật. Máy chủ sẽ tạm ngắt 1-3 phút."}

    # 2. Ngược lại (Linux/Docker/Server Cloud), chạy trực tiếp git pull & migration
    try:
        # Bước A: Backup database
        from database import get_db_path
        db_path = Path(get_db_path())
        if db_path.exists():
            backup_dir = root_dir / "data" / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            import shutil
            shutil.copy2(str(db_path), str(backup_dir / f"pos_auto_backup_{stamp}.db"))

        # Bước B: Git pull
        pull_res = subprocess.run(
            ["git", "pull", "origin", "main"],
            capture_output=True,
            text=True,
            cwd=str(root_dir),
            timeout=60
        )
        if pull_res.returncode != 0:
            # Thử git pull github main nếu origin không có
            pull_res = subprocess.run(
                ["git", "pull", "github", "main"],
                capture_output=True,
                text=True,
                cwd=str(root_dir),
                timeout=60
            )

        # Bước C: Chạy migration nếu có
        db_script = root_dir / "database.py"
        if db_script.exists():
            subprocess.run([sys.executable, str(db_script)], capture_output=True, cwd=str(root_dir), timeout=30)

        return {
            "success": True,
            "mode": "server_git",
            "message": "Đã cập nhật mã nguồn và nâng cấp database thành công!",
            "output": pull_res.stdout
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi khi thực thi cập nhật máy chủ: {e}")

@app.get("/api/system/update-status")
def system_update_status(user=Depends(require_role("owner", "admin"))):
    """Kết quả lần cập nhật cuối + đuôi log, để anh xem từ xa."""
    lock = UPDATE_DIR / "update.lock"
    in_progress = lock.exists() and time.time() - lock.stat().st_mtime < _UPDATE_LOCK_STALE
    last = None
    st = UPDATE_DIR / "update_status.txt"
    if st.exists():
        last = dict(l.split("=", 1) for l in st.read_text(encoding="utf-8", errors="replace").splitlines() if "=" in l)
    logs = sorted(UPDATE_DIR.glob("update_*.log")) if UPDATE_DIR.exists() else []
    tail = "\n".join(logs[-1].read_text(encoding="utf-8", errors="replace").splitlines()[-40:]) if logs else ""
    return {"in_progress": in_progress, "last": last, "log_tail": tail}


@app.get("/api/system/server-overview")
def system_server_overview(
    request: Request,
    check_vercel: bool = False,
    user=Depends(require_role("owner", "admin")),
):
    """Tổng quan sức khỏe 2 máy chủ POS (8998 & 8997), Tailscale Funnel, Vercel Bridge và QR."""
    from services.server_status_service import collect_server_overview
    cur_port = request.url.port or int(os.environ.get("POS_PORT", "8998"))
    return collect_server_overview(current_port=cur_port, check_vercel=check_vercel)


@app.post("/api/system/sync-tunnel")
def system_sync_tunnel(
    request: Request,
    user=Depends(require_role("owner", "admin")),
):
    """Khởi động lại cổng song song 8997 (nếu đang tắt) và đồng bộ lại 2 link Tailscale lên Vercel."""
    from services.server_status_service import collect_server_overview
    from scripts.share_online import ensure_server_running
    from scripts.setup_tailscale_dual import sync_vercel_url

    db2 = os.path.join(str(APP_ROOT), "data", "pos_instance2.db")
    ok_8997 = ensure_server_running(port=8997, db_path=db2, sibling=True, headless=True)

    cur_port = request.url.port or int(os.environ.get("POS_PORT", "8998"))
    ov = collect_server_overview(current_port=cur_port, check_vercel=False)
    ts = ov.get("tailscale") or {}
    synced_mcare = False
    synced_petnt = False
    if ts.get("url_mcare"):
        synced_mcare = sync_vercel_url("mcarepet.vercel.app", ts["url_mcare"], retries=2)
    if ts.get("url_petnt"):
        synced_petnt = sync_vercel_url("petnt.vercel.app", ts["url_petnt"], retries=2)

    return {
        "success": True,
        "port_8997_ok": ok_8997,
        "synced_mcare": synced_mcare,
        "synced_petnt": synced_petnt,
        "overview": collect_server_overview(current_port=cur_port, check_vercel=True),
    }

@app.get("/api/ping", include_in_schema=False)
def ping():
    """Máy con quét LAN gọi endpoint này để nhận diện đúng máy chủ POS.

    Cố ý KHÔNG yêu cầu auth: máy con phải dò được server trước khi có ai
    đăng nhập. An toàn vì chỉ trả tên app + version + hostname, tuyệt đối
    không có dữ liệu kinh doanh (test_ping_endpoint.py canh điều này).
    """
    import socket
    return {"app": "pos-offline-petcare", "version": get_app_version_info()["version"],
            "hostname": socket.gethostname()}

_client_logger = logging.getLogger("pos_client")
_client_logger.propagate = False
try:
    from logging.handlers import RotatingFileHandler
    _cl_dir = os.path.join(_RUNTIME_ROOT, "logs")
    os.makedirs(_cl_dir, exist_ok=True)
    _h = RotatingFileHandler(os.path.join(_cl_dir, "client.log"), maxBytes=2_000_000, backupCount=2, encoding="utf-8")
    _h.setFormatter(logging.Formatter("%(message)s"))
    _client_logger.addHandler(_h)
    _client_logger.setLevel(logging.INFO)
except OSError:
    pass

@app.post("/api/client-log", include_in_schema=False)
async def client_log(request: Request, user=Depends(get_current_user)):
    """Nhận log thao tác/lỗi từ trình duyệt (static/js/clientlog.js) -> logs/client.log."""
    try:
        data = await request.json()
        lines = [str(l)[:400] for l in (data.get("lines") or [])[:200]]
    except Exception:
        raise HTTPException(status_code=400, detail="bad payload")
    who = (user or {}).get("username") or (user or {}).get("name") or "?"
    for l in lines:
        _client_logger.info(f"{datetime.date.today()} [{who}] {l}")
    return {"ok": True}

@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)

_live_tunnel_cache = {"url": "", "checked_at": 0.0, "last_registered_at": 0.0}

def get_active_live_tunnel_url() -> str:
    """Trên Vercel: kiểm tra xem máy chủ Local (8998 / 8997) có đang bật Cloudflare Tunnel không."""
    if not os.environ.get("VERCEL"):
        return ""
    now = time.time()
    if now - _live_tunnel_cache["checked_at"] < 15.0:
        return _live_tunnel_cache["url"]
    tunnel_url = ""
    try:
        from database import get_db
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT value FROM settings WHERE key = 'live_tunnel_url'")
        row = cur.fetchone()
        conn.close()
        candidate = (row[0] if row else "") or ""
        candidate = str(candidate).strip().rstrip("/")
        if candidate.startswith("https://"):
            # Nếu mới đăng ký trong vòng 5 phút, tin cậy ngay không cần block ping
            if now - _live_tunnel_cache.get("last_registered_at", 0.0) < 300.0 and candidate == _live_tunnel_cache.get("url"):
                tunnel_url = candidate
            else:
                import urllib.request
                req = urllib.request.Request(f"{candidate}/api/ping", headers={"User-Agent": "POS-Tunnel-Check"})
                with urllib.request.urlopen(req, timeout=4.0) as resp:
                    if resp.status == 200:
                        tunnel_url = candidate
    except Exception:
        tunnel_url = ""
    _live_tunnel_cache["url"] = tunnel_url
    _live_tunnel_cache["checked_at"] = now
    return tunnel_url

@app.post("/api/tunnel/register", include_in_schema=False)
async def register_tunnel(request: Request):
    """Máy chủ Windows gọi endpoint này để đăng ký link Tunnel trực tiếp lên Vercel/D1 mà không cần file .cf_auth.json.

    Bảo mật: trang chủ "/" sẽ chuyển hướng (307) sang link đăng ký ở đây, nên BẮT BUỘC có khóa:
    - X-Tunnel-Key khớp POS_TUNNEL_REGISTER_KEY (>= 24 ký tự), hoặc
    - X-Bridge-Secret / X-Tunnel-Secret / Bearer khớp BRIDGE_SECRET / TUNNEL_REGISTER_SECRET / CF_D1_WORKER_SECRET.
    Chưa đặt khóa nào -> từ chối mọi yêu cầu (không để mở cho kẻ lạ chuyển hướng khách sang trang giả mạo).
    """
    import hmac
    tunnel_key = os.environ.get("POS_TUNNEL_REGISTER_KEY") or ""
    bridge_secret = (
        os.environ.get("BRIDGE_SECRET")
        or os.environ.get("TUNNEL_REGISTER_SECRET")
        or os.environ.get("CF_D1_WORKER_SECRET")
        or ""
    )
    auth_hdr = request.headers.get("authorization", "")
    bearer = auth_hdr[7:].strip() if auth_hdr.startswith("Bearer ") else ""
    custom_hdr = request.headers.get("x-bridge-secret", "") or request.headers.get("x-tunnel-secret", "")
    ok_tunnel_key = len(tunnel_key) >= 24 and hmac.compare_digest(tunnel_key, request.headers.get("x-tunnel-key") or "")
    ok_bridge = bool(bridge_secret) and (
        hmac.compare_digest(bridge_secret, bearer) or hmac.compare_digest(bridge_secret, custom_hdr)
    )
    if not (ok_tunnel_key or ok_bridge):
        if bridge_secret:
            raise HTTPException(status_code=401, detail="Sai hoặc thiếu secret xác thực bridge")
        raise HTTPException(status_code=403, detail="Thiếu hoặc sai khóa đăng ký tunnel")

    try:
        payload = await request.json()
    except Exception:
        payload = {}
    tunnel_url = str(payload.get("tunnel_url", "")).strip().rstrip("/")
    if tunnel_url and not tunnel_url.startswith("https://"):
        raise HTTPException(status_code=400, detail="Tunnel URL phải bắt đầu bằng https://")
    try:
        from database import get_db
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO settings (key, value) VALUES ('live_tunnel_url', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (tunnel_url,),
        )
        if hasattr(conn, "commit"):
            conn.commit()
        conn.close()
        now = time.time()
        _live_tunnel_cache["url"] = tunnel_url
        _live_tunnel_cache["checked_at"] = now if tunnel_url else 0.0
        _live_tunnel_cache["last_registered_at"] = now if tunnel_url else 0.0
        return {"ok": True, "registered_url": tunnel_url}
    except Exception as e:
        logger.error(f"Lỗi đăng ký tunnel URL: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/tunnel/status", include_in_schema=False)
def tunnel_status():
    """Kiểm tra URL tunnel hiện tại đang hoạt động trên Vercel."""
    active_url = get_active_live_tunnel_url()
    return {"live_tunnel_url": active_url, "is_online": bool(active_url)}

@app.get("/sw.js", include_in_schema=False)
def service_worker():
    """Service worker cua PWA phai nam o goc "/" de dieu khien ca app (tren Cloudflare do Assets tra)."""
    from fastapi.responses import FileResponse
    return FileResponse(find_resource_path(os.path.join("static", "sw.js")), media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})


@app.get("/", response_class=HTMLResponse)
def index(request: Request = None):
    if request is not None and request.query_params.get("cloud") != "1":
        live_tunnel = get_active_live_tunnel_url()
        if live_tunnel:
            from fastapi.responses import RedirectResponse
            return RedirectResponse(url=live_tunnel, status_code=307)
    path = get_template_path()
    if os.path.exists(path):
        branding = get_branding_settings()
        app_name = branding.get("app_name") or "⚡ POS Offline"
        shop_logo = branding.get("shop_logo") or ""
        v_info = get_app_version_info()
        cache_id = f"{v_info['commit_hash']}_{_latest_js_mtime()}"
        cache_key = (path, os.path.getmtime(path), app_name, shop_logo, cache_id, v_info["version"])
        html = _index_html_cache.get(cache_key)
        if html is None:
            html = _render_index_html(path, app_name, shop_logo, v_info, cache_id)
            _index_html_cache.clear()
            _index_html_cache[cache_key] = html
        resp = HTMLResponse(content=html)
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp
    return "<h1>UI template not found</h1>"


# Trang chu ~1,4 MB: chay regex moi lan rat cham (nhat la tren Cloudflare/Pyodide) -> nho ban da dung.
_index_html_cache: dict = {}


def _latest_js_mtime():
    """Tu dong bust cache trinh duyet bang mtime cao nhat cua static/js."""
    js_dir = find_resource_path(os.path.join("static", "js"))
    try:
        mtimes = [os.path.getmtime(os.path.join(r, f)) for r, _, fs in os.walk(js_dir) for f in fs if f.endswith(".js")]
        return int(max(mtimes)) if mtimes else int(time.time())
    except Exception:
        return int(time.time())


def _render_index_html(path, app_name, shop_logo, v_info, cache_id):
    import re

    with open(path, "r", encoding="utf-8") as f:
        html = f.read()

    # Inject app_name vào title và login-store-name
    html = re.sub(r'<title>.*?</title>', f'<title>{app_name}</title>', html, count=1)
    html = re.sub(
        r'(<div\s+id="login-store-name"[^>]*>)(.*?)(</div>)',
        rf'\g<1>{app_name}\g<3>',
        html,
        count=1
    )

    if shop_logo:
        # Ẩn icon mặc định và hiện logo
        html = re.sub(
            r'(<span\s+id="login-store-icon"[^>]*style=")([^"]*)(")',
            r'\g<1>display:none;\g<2>\g<3>',
            html,
            count=1
        )
        html = re.sub(
            r'(<img\s+id="login-store-logo"[^>]*src=")([^"]*)("[^>]*style=")([^"]*)(")',
            rf'\g<1>{shop_logo}\g<3>display:block;max-height:64px;max-width:200px;object-fit:contain\g<5>',
            html,
            count=1
        )

    # Inject thông tin phiên bản động & Tự động làm mới cache (Cache-Busting)
    ver_text = f"{v_info['version']} • {v_info['build_date']}"
    short_ver = v_info['short_version']
    html = re.sub(r'id="sidebar-version-tag"[^>]*>([^<]*)<', f'id="sidebar-version-tag">{ver_text}<', html)
    html = re.sub(r'id="sidebar-version-collapsed"[^>]*>([^<]*)<', f'id="sidebar-version-collapsed" title="{v_info["version"]}">{short_ver}<', html)
    html = re.sub(r'(\.js\?v=)[0-9a-zA-Z_]+', rf'\g<1>{cache_id}', html)
    return html

@app.get("/pos", response_class=HTMLResponse)
def pos_page():
    path = get_pos_template_path()
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>POS template not found</h1>"

@app.get("/pos/m", response_class=HTMLResponse)
def pos_mobile_page():
    path = get_pos_mobile_template_path()
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>POS Mobile template not found</h1>"

@app.get("/server-status", response_class=HTMLResponse, include_in_schema=False)
def local_server_status_page(request: Request):
    """Bảng điều khiển máy chủ cục bộ mở trên trình duyệt thay cho cửa sổ CMD đen.
    Chỉ hoạt động trên máy chủ local/LAN/Tailnet; không tin header X-Forwarded-For do client gửi lên.
    """
    if _IS_CLOUDFLARE:
        raise HTTPException(status_code=404, detail="Not Found")
    import ipaddress
    from fastapi.responses import RedirectResponse
    from services.server_status_service import collect_server_overview, render_local_server_status_html

    # Nếu đi qua reverse proxy công khai có X-Forwarded-For thì chặn luôn (chống giả mạo 127.0.0.1)
    if request.headers.get("x-forwarded-for") or request.headers.get("cf-connecting-ip"):
        return RedirectResponse(url="/", status_code=302)
    effective_ip = (request.client.host if request.client else "") or ""
    allowed = effective_ip in ("127.0.0.1", "::1", "localhost", "testclient")
    if not allowed:
        try:
            ip_obj = ipaddress.ip_address(effective_ip)
            allowed = ip_obj.is_loopback or ip_obj.is_private or (ip_obj in ipaddress.ip_network("100.64.0.0/10"))
        except ValueError:
            allowed = False
    if not allowed:
        return RedirectResponse(url="/", status_code=302)
    cur_port = request.url.port or int(os.environ.get("POS_PORT", "8998"))
    ov = collect_server_overview(current_port=cur_port, check_vercel=False)
    return HTMLResponse(render_local_server_status_html(ov))


@app.get("/project-map", response_class=HTMLResponse, include_in_schema=False)
@app.get("/roadmap", response_class=HTMLResponse, include_in_schema=False)
def project_map_page(user=Depends(require_role("owner"))):
    if _IS_CLOUDFLARE:
        raise HTTPException(status_code=404, detail="Not Found")
    map_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ai", "MAP.html")
    if os.path.exists(map_path):
        with open(map_path, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>.ai/MAP.html not found</h1>"

# Đăng ký toàn bộ các sub-routers
# auth_router tự quản lý quyền từng endpoint (/login phải mở) -> không gắn dependency chung.
app.include_router(auth_router)

# Mọi router nghiệp vụ: BẮT BUỘC đăng nhập. Phân quyền chi tiết (require_permission) nằm trong từng endpoint.
_LOGIN_REQUIRED = [Depends(get_current_user)]
for _r in (
    shifts_router, combos_router, settings_router, categories_router, spa_cat_router,
    products_router, pos_router, inventory_router, bom_router, partners_router,
    pets_router, service_router, purchases_router, production_router, cashbook_router,
    price_lists_router, router_segments, promotions_router, oem_router, topup_router,
    hotel_router, ai_assistant_router, marketplace_router, hrm_router, push_router,
):
    app.include_router(_r, dependencies=_LOGIN_REQUIRED)

if os.environ.get("POS_RUNTIME") == "cloudflare" or os.environ.get("POS_DB_BACKEND") in ("do", "do_fake"):
    from routers.cf_admin import router as cf_admin_router
    app.include_router(cf_admin_router)  # tu kiem tra quyen (khoa nhap du lieu hoac owner)
 
