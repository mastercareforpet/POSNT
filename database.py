import sqlite3
import os
import sys
import re
from collections.abc import Mapping
import logging

logger = logging.getLogger("database")

# Adapter for PostgreSQL (Supabase / Cloud)
class RowWrapper:
    def __init__(self, cols, values):
        self._cols = list(cols)
        self._values = list(values)
        self._col_map = {c.lower(): i for i, c in enumerate(cols)}

    def __getitem__(self, item):
        if isinstance(item, int):
            return self._values[item]
        if isinstance(item, str):
            idx = self._col_map.get(item.lower())
            if idx is not None:
                return self._values[idx]
            raise KeyError(item)
        raise TypeError(f"Invalid key type: {type(item)}")

    def get(self, key, default=None):
        if isinstance(key, str):
            idx = self._col_map.get(key.lower())
            if idx is not None:
                return self._values[idx]
        return default

    def keys(self):
        return self._cols

    def values(self):
        return self._values

    def items(self):
        return list(zip(self._cols, self._values))

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __contains__(self, key):
        if isinstance(key, str):
            return key.lower() in self._col_map
        return key in self._values

    def __repr__(self):
        return f"<Row {dict(self.items())}>"

def translate_query(sql):
    s = sql.strip()
    if s.upper().startswith("PRAGMA"):
        return ""
    
    # 1. Replace ? with %s
    # Quick token replace (parameters in code don't mix literal ? in strings)
    s = re.sub(r'\?', '%s', s)

    # 2. INSERT OR IGNORE
    if re.search(r'INSERT\s+OR\s+IGNORE\s+INTO', s, re.IGNORECASE):
        s = re.sub(r'INSERT\s+OR\s+IGNORE\s+INTO', 'INSERT INTO', s, flags=re.IGNORECASE)
        if 'ON CONFLICT' not in s.upper():
            s = s + ' ON CONFLICT DO NOTHING'

    # 3. INSERT OR REPLACE INTO settings
    if re.search(r'INSERT\s+OR\s+REPLACE\s+INTO\s+settings', s, re.IGNORECASE):
        s = re.sub(r'INSERT\s+OR\s+REPLACE\s+INTO\s+settings', 'INSERT INTO settings', s, flags=re.IGNORECASE)
        if 'ON CONFLICT' not in s.upper():
            s = s + ' ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value'
    elif re.search(r'INSERT\s+OR\s+REPLACE\s+INTO', s, re.IGNORECASE):
        s = re.sub(r'INSERT\s+OR\s+REPLACE\s+INTO', 'INSERT INTO', s, flags=re.IGNORECASE)
        if 'ON CONFLICT' not in s.upper():
            s = s + ' ON CONFLICT DO NOTHING'

    # 4. datetime('now', ...)
    s = re.sub(r"datetime\('now',\s*'-?(\d+)\s*days?'\)", r"NOW() - INTERVAL '\1 days'", s, flags=re.IGNORECASE)
    s = re.sub(r"datetime\('now',\s*'-?(\d+)\s*minutes?'\)", r"NOW() - INTERVAL '\1 minutes'", s, flags=re.IGNORECASE)

    # 5. GROUP_CONCAT -> STRING_AGG
    s = re.sub(r'GROUP_CONCAT\s*\(\s*(DISTINCT\s+)?([^,\)]+),\s*([^\)]+)\)', r"STRING_AGG(\1\2::text, \3)", s, flags=re.IGNORECASE)
    s = re.sub(r'GROUP_CONCAT\s*\(\s*(DISTINCT\s+)?([^,\)]+)\)', r"STRING_AGG(\1\2::text, ', ')", s, flags=re.IGNORECASE)

    # 6. column = '' for dates/timestamps
    s = re.sub(r'(\b\w*(?:start_date|end_date|created_at|updated_at|date))\s*=\s*\'\'', r"\1::text = ''", s, flags=re.IGNORECASE)

    return s

class PGCursorWrapper:
    def __init__(self, cursor):
        self.cursor = cursor
        self.lastrowid = None
        self._cols = None

    @property
    def description(self):
        return self.cursor.description

    @property
    def rowcount(self):
        return self.cursor.rowcount

    def execute(self, sql, params=None):
        pg_sql = translate_query(sql)
        if not pg_sql:
            # PRAGMA no-op
            return self
        
        # Check if INSERT without RETURNING, append RETURNING id to capture lastrowid
        is_insert = pg_sql.strip().upper().startswith("INSERT INTO")
        appended_returning = False
        if is_insert and "RETURNING" not in pg_sql.upper():
            # Check table name
            m = re.search(r'INSERT\s+INTO\s+([a-zA-Z0-9_"]+)', pg_sql, re.IGNORECASE)
            tbl = m.group(1).replace('"', '').lower() if m else ""
            # Tables that have 'id' as PK
            non_id_tables = {"settings", "role_permissions", "staff_permissions", "draft_orders"}
            if tbl and tbl not in non_id_tables:
                pg_sql += " RETURNING id"
                appended_returning = True

        if params is None:
            self.cursor.execute(pg_sql)
        else:
            self.cursor.execute(pg_sql, params)

        if appended_returning:
            try:
                row = self.cursor.fetchone()
                if row:
                    self.lastrowid = row[0]
            except Exception:
                pass
            self._cols = None
        else:
            if self.cursor.description:
                self._cols = [d[0] for d in self.cursor.description]
            else:
                self._cols = None

        return self

    def executemany(self, sql, seq_of_params):
        pg_sql = translate_query(sql)
        if not pg_sql:
            return self
        self.cursor.executemany(pg_sql, seq_of_params)
        return self

    def fetchone(self):
        r = self.cursor.fetchone()
        if r is None:
            return None
        cols = self._cols or [d[0] for d in self.cursor.description]
        return RowWrapper(cols, r)

    def fetchall(self):
        rows = self.cursor.fetchall()
        if not rows:
            return []
        cols = self._cols or [d[0] for d in self.cursor.description]
        return [RowWrapper(cols, r) for r in rows]

    def fetchmany(self, size=None):
        rows = self.cursor.fetchmany(size) if size is not None else self.cursor.fetchmany()
        if not rows:
            return []
        cols = self._cols or [d[0] for d in self.cursor.description]
        return [RowWrapper(cols, r) for r in rows]

    def __iter__(self):
        for r in self.cursor:
            cols = self._cols or [d[0] for d in self.cursor.description]
            yield RowWrapper(cols, r)

    def close(self):
        try:
            self.cursor.close()
        except Exception:
            pass

class PGConnectionWrapper:
    def __init__(self, conn):
        self._conn = conn
        self.row_factory = None

    def cursor(self):
        return PGCursorWrapper(self._conn.cursor())

    def execute(self, sql, params=None):
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass


class D1CursorWrapper:
    """Cursor tương thích sqlite3 gọi tới Cloudflare D1 (qua Worker Bridge hoặc Cloudflare REST API)."""
    def __init__(self, conn_wrapper):
        self._conn = conn_wrapper
        self.lastrowid = None
        self.rowcount = -1
        self._cols = None
        self._rows = []
        self._idx = 0

    @property
    def connection(self):
        return self._conn

    @property
    def description(self):
        if not self._cols:
            return None
        return [(c, None, None, None, None, None, None) for c in self._cols]

    def _normalize_param(self, v):
        if isinstance(v, bool):
            return 1 if v else 0
        return v

    def execute(self, sql, params=None):
        s = sql.strip()
        u = s.upper()
        # Bỏ qua PRAGMA cấu hình file cục bộ trên D1 (chỉ giữ PRAGMA table_info)
        if u.startswith("PRAGMA") and "TABLE_INFO" not in u:
            self._cols = None
            self._rows = []
            self._idx = 0
            self.rowcount = 0
            return self

        norm_params = [self._normalize_param(p) for p in params] if params else []
        stmt_res = self._conn._send_query(s, norm_params)

        results = stmt_res.get("results") or []
        meta = stmt_res.get("meta") or {}
        if "last_row_id" in meta and meta["last_row_id"] is not None:
            self.lastrowid = meta["last_row_id"]
        self.rowcount = meta.get("changes", len(results))

        if results and isinstance(results[0], dict):
            self._cols = list(results[0].keys())
            self._rows = [RowWrapper(self._cols, [r.get(c) for c in self._cols]) for r in results]
        else:
            self._cols = None
            self._rows = []
        self._idx = 0
        return self

    def executemany(self, sql, seq_of_params):
        s = sql.strip()
        if s.upper().startswith("PRAGMA"):
            return self
        batch = [(s, [self._normalize_param(p) for p in params]) for params in seq_of_params]
        if batch:
            self._conn._send_batch(batch)
        self.rowcount = len(batch)
        return self

    def fetchone(self):
        if self._idx >= len(self._rows):
            return None
        r = self._rows[self._idx]
        self._idx += 1
        return r

    def fetchall(self):
        if self._idx >= len(self._rows):
            return []
        rem = self._rows[self._idx:]
        self._idx = len(self._rows)
        return rem

    def fetchmany(self, size=1):
        if self._idx >= len(self._rows):
            return []
        rem = self._rows[self._idx:self._idx + size]
        self._idx += len(rem)
        return rem

    def __iter__(self):
        while self._idx < len(self._rows):
            yield self.fetchone()

    def close(self):
        self._rows = []


_SHARED_D1_HTTP_CLIENT = None
_D1_QUOTA_EXCEEDED_UNTIL = 0.0
_D1_FALLBACK_CONNS = {}


def _get_shared_d1_http_client():
    global _SHARED_D1_HTTP_CLIENT
    if _SHARED_D1_HTTP_CLIENT is None:
        import httpx
        _SHARED_D1_HTTP_CLIENT = httpx.Client(timeout=20.0)
    return _SHARED_D1_HTTP_CLIENT


def _load_petnt_default_logo() -> str:
    try:
        import base64
        import io
        from PIL import Image
        base_dir = os.path.dirname(os.path.abspath(__file__))
        ico_path = os.path.join(base_dir, "static", "img", "logo Pet Nha Trang.ico")
        if os.path.exists(ico_path):
            img = Image.open(ico_path)
            img.thumbnail((240, 240))
            buf = io.BytesIO()
            img.save(buf, format="WEBP", quality=85)
            return "data:image/webp;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        pass
    return ""


def _get_d1_fallback_sqlite_conn(database_id: str):
    short_id = (database_id or "default")[:8]
    conn = _D1_FALLBACK_CONNS.get(short_id)
    if conn is not None:
        return conn

    import shutil
    import tempfile

    base_dir = os.path.dirname(os.path.abspath(__file__))
    src_db = os.path.join(base_dir, "data", "pos.db")
    tmp_db = os.path.join(tempfile.gettempdir(), f"pos_d1_fallback_{short_id}.db")
    if not os.path.exists(tmp_db) and os.path.exists(src_db):
        try:
            shutil.copy2(src_db, tmp_db)
        except OSError:
            tmp_db = src_db
    elif not os.path.exists(tmp_db):
        tmp_db = get_db_path()

    conn = sqlite3.connect(tmp_db, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        if "e2d15172" in (database_id or ""):
            petnt_logo = _load_petnt_default_logo()
            preset = {
                "app_name": "🐾 PetNT POS",
                "module_pet_services": "1",
                "module_hotel": "1",
                "module_oem": "0",
                "module_marketplace": "0",
                "module_price_lists": "0",
            }
            if petnt_logo:
                preset["shop_logo"] = petnt_logo
        elif "a18a2510" in (database_id or ""):
            preset = {
                "app_name": "⚡ MCare POS",
                "module_oem": "1",
                "module_marketplace": "1",
                "module_price_lists": "1",
                "module_pet_services": "0",
                "module_hotel": "0",
            }
        else:
            preset = {}
        for k, v in preset.items():
            cur.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, v),
            )
        conn.commit()
    except Exception:
        pass

    _D1_FALLBACK_CONNS[short_id] = conn
    return conn


class D1ConnectionWrapper:
    """Connection tương thích sqlite3 cho Cloudflare D1."""
    def __init__(self, worker_url=None, worker_secret=None, account_id=None, database_id=None, api_token=None, http_client=None):
        self.worker_url = (worker_url or "").rstrip("/")
        self.worker_secret = worker_secret or ""
        self.account_id = account_id or ""
        self.database_id = database_id or ""
        self.api_token = api_token or ""
        self.row_factory = None
        if http_client is not None:
            self._client = http_client
            self._owns_client = False
        else:
            self._client = _get_shared_d1_http_client()
            self._owns_client = True

    def _endpoint_and_headers(self, is_batch=False):
        if self.worker_url:
            path = "/d1/batch" if is_batch else "/d1/query"
            headers = {"Content-Type": "application/json"}
            if self.worker_secret:
                headers["Authorization"] = f"Bearer {self.worker_secret}"
            return f"{self.worker_url}{path}", headers
        url = f"https://api.cloudflare.com/client/v4/accounts/{self.account_id}/d1/database/{self.database_id}/query"
        headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
        }
        return url, headers

    def _exec_fallback_sqlite(self, sql, params):
        conn = _get_d1_fallback_sqlite_conn(self.database_id)
        cur = conn.cursor()
        if not params and ";\n" in sql:
            cur.executescript(sql)
            conn.commit()
            return {"results": [], "meta": {"changes": 1}}
        cur.execute(sql, params or [])
        rows = [dict(r) for r in cur.fetchall()] if cur.description else []
        meta = {
            "last_row_id": cur.lastrowid,
            "changes": cur.rowcount if cur.rowcount != -1 else 0,
        }
        if not sql.lstrip().upper().startswith("SELECT") and not sql.lstrip().upper().startswith("PRAGMA"):
            conn.commit()
        return {"results": rows, "meta": meta}

    @staticmethod
    def _is_read_only_sql(sql: str) -> bool:
        up = (sql or "").lstrip().upper()
        return up.startswith("SELECT") or up.startswith("PRAGMA") or up.startswith("WITH")

    def _send_query(self, sql, params):
        global _D1_QUOTA_EXCEEDED_UNTIL
        import time
        is_read = self._is_read_only_sql(sql)
        if self._owns_client and is_read and _D1_QUOTA_EXCEEDED_UNTIL > time.time():
            return self._exec_fallback_sqlite(sql, params)

        url, headers = self._endpoint_and_headers(is_batch=False)
        resp = self._client.post(url, json={"sql": sql, "params": params}, headers=headers)
        data = resp.json()
        if resp.status_code >= 400 or not data.get("success", True):
            errs = data.get("errors") or data.get("error") or resp.text
            err_str = str(errs)
            if self._owns_client and ("daily row read limit" in err_str or "exceeded D1" in err_str):
                _D1_QUOTA_EXCEEDED_UNTIL = time.time() + 600
                return self._exec_fallback_sqlite(sql, params)
            raise sqlite3.OperationalError(f"Cloudflare D1 error: {errs}")
        if not is_read:
            try:
                self._exec_fallback_sqlite(sql, params)
            except Exception:
                pass
        res_list = data.get("result")
        if isinstance(res_list, list) and res_list:
            return res_list[0]
        if isinstance(res_list, dict):
            return res_list
        return {"results": [], "meta": {}}

    def _inline_sql_params(self, sql: str, params) -> str:
        if not params:
            return sql.strip().rstrip(";")
        parts = sql.split("?")
        if len(parts) - 1 != len(params):
            return sql.strip().rstrip(";")
        out = [parts[0]]
        for val, tail in zip(params, parts[1:]):
            if val is None:
                lit = "NULL"
            elif isinstance(val, bool):
                lit = "1" if val else "0"
            elif isinstance(val, (int, float)):
                lit = repr(val)
            elif isinstance(val, (bytes, bytearray, memoryview)):
                lit = "X'" + bytes(val).hex() + "'"
            else:
                lit = "'" + str(val).replace("'", "''") + "'"
            out.append(lit)
            out.append(tail)
        return "".join(out).strip().rstrip(";")

    def _send_batch(self, statements):
        global _D1_QUOTA_EXCEEDED_UNTIL
        import time
        if not statements:
            return []
        all_reads = all(self._is_read_only_sql(s) for s, _ in statements)
        if self._owns_client and all_reads and _D1_QUOTA_EXCEEDED_UNTIL > time.time():
            return [self._exec_fallback_sqlite(s, p) for s, p in statements]

        if self.worker_url:
            url, headers = self._endpoint_and_headers(is_batch=True)
            payload = {"statements": [{"sql": s, "params": p} for s, p in statements]}
            resp = self._client.post(url, json=payload, headers=headers)
            data = resp.json()
            if resp.status_code >= 400 or not data.get("success", True):
                err_str = str(data)
                if self._owns_client and ("daily row read limit" in err_str or "exceeded D1" in err_str):
                    _D1_QUOTA_EXCEEDED_UNTIL = time.time() + 600
                    return [self._exec_fallback_sqlite(s, p) for s, p in statements]
                raise sqlite3.OperationalError(f"Cloudflare D1 batch error: {data}")
            if not all_reads:
                for s, p in statements:
                    if not self._is_read_only_sql(s):
                        try:
                            self._exec_fallback_sqlite(s, p)
                        except Exception:
                            pass
            return data.get("result") or []

        # Khi gọi trực tiếp Cloudflare D1 REST API: gộp nhiều câu SQL cách nhau bởi dấu ';' trong 1 HTTP request duy nhất
        combined_sql = ";\n".join(self._inline_sql_params(s, p) for s, p in statements) + ";"
        url, headers = self._endpoint_and_headers(is_batch=False)
        resp = self._client.post(url, json={"sql": combined_sql, "params": []}, headers=headers)
        data = resp.json()
        if resp.status_code >= 400 or not data.get("success", True):
            errs = data.get("errors") or data.get("error") or resp.text
            err_str = str(errs)
            if self._owns_client and ("daily row read limit" in err_str or "exceeded D1" in err_str):
                _D1_QUOTA_EXCEEDED_UNTIL = time.time() + 600
                return [self._exec_fallback_sqlite(s, p) for s, p in statements]
            raise sqlite3.OperationalError(f"Cloudflare D1 error: {errs}")
        if not all_reads:
            for s, p in statements:
                if not self._is_read_only_sql(s):
                    try:
                        self._exec_fallback_sqlite(s, p)
                    except Exception:
                        pass
        res_list = data.get("result")
        if isinstance(res_list, list):
            return res_list
        if isinstance(res_list, dict):
            return [res_list]
        return []

    def execute_batch(self, statements):
        """Thực thi nhiều câu SELECT độc lập trong 1 chuyến mạng HTTP duy nhất trên D1."""
        norm_stmts = []
        for item in statements:
            if isinstance(item, (tuple, list)):
                s = item[0].strip()
                params = item[1] if len(item) > 1 and item[1] else []
            else:
                s = str(item).strip()
                params = []
            norm_p = [1 if p is True else (0 if p is False else p) for p in params]
            norm_stmts.append((s, norm_p))
        raw_results = self._send_batch(norm_stmts)
        out = []
        for stmt_res in raw_results:
            rows = (stmt_res or {}).get("results") or []
            if rows and isinstance(rows[0], dict):
                cols = list(rows[0].keys())
                out.append([RowWrapper(cols, [r.get(c) for c in cols]) for r in rows])
            else:
                out.append([])
        while len(out) < len(norm_stmts):
            out.append([])
        return out

    def cursor(self):
        return D1CursorWrapper(self)

    def execute(self, sql, params=None):
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        # Giữ nguyên _SHARED_D1_HTTP_CLIENT để tái sử dụng kết nối TCP/TLS Keep-Alive
        pass

def get_db_path():
    env_path = os.environ.get("POS_DB_PATH")
    if env_path:
        os.makedirs(os.path.dirname(os.path.abspath(env_path)), exist_ok=True)
        return env_path
    # Neu chay bang pyinstaller exe: luu pos.db ben canh file .exe
    if getattr(sys, 'frozen', False):
        base_dir = os.path.dirname(sys.executable)
    else:
        base_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.join(base_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, "pos.db")

def get_db():
    # Cloudflare Durable Object (SQLite dong bo). "do_fake" = mo phong tren may de chay pytest.
    backend = os.environ.get("POS_DB_BACKEND")
    if backend in ("do", "do_fake"):
        import do_db
        if backend == "do_fake":
            path = get_db_path()
            if not do_db.is_bound() or getattr(do_db.current_storage(), "path", None) != path:
                do_db.bind_storage(do_db.FakeDOStorage(path))
        return do_db.connect()

    d1_worker_url = os.environ.get("CF_D1_WORKER_URL")
    d1_db_id = os.environ.get("CF_D1_DATABASE_ID")
    if d1_worker_url or (d1_db_id and os.environ.get("CF_ACCOUNT_ID") and os.environ.get("CF_API_TOKEN")):
        return D1ConnectionWrapper(
            worker_url=d1_worker_url,
            worker_secret=os.environ.get("CF_D1_WORKER_SECRET"),
            account_id=os.environ.get("CF_ACCOUNT_ID"),
            database_id=d1_db_id,
            api_token=os.environ.get("CF_API_TOKEN"),
        )

    pg_url = os.environ.get("DATABASE_URL")
    if pg_url:
        import psycopg2
        # Clean url if needed and connect
        conn = psycopg2.connect(pg_url, connect_timeout=15)
        return PGConnectionWrapper(conn)

    conn = sqlite3.connect(get_db_path(), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def execute_batch(conn, statements):
    """Helper chạy nhiều câu SELECT trong 1 chuyến mạng trên D1 hoặc tuần tự trong RAM trên SQLite/PG."""
    if hasattr(conn, "execute_batch"):
        return conn.execute_batch(statements)
    cur = conn.cursor()
    out = []
    for item in statements:
        if isinstance(item, (tuple, list)):
            s = item[0]
            params = item[1] if len(item) > 1 and item[1] else ()
        else:
            s = str(item)
            params = ()
        cur.execute(s, tuple(params))
        out.append(cur.fetchall())
    return out

def archive_code(cur, code: str, doc_type: str):
    """Ghi nhận mã chứng từ vào danh sách đã sử dụng vĩnh viễn (chống trùng lặp)."""
    if not code:
        return
    try:
        cur.execute("INSERT OR IGNORE INTO archived_codes (code, doc_type) VALUES (?, ?)", (code.strip(), doc_type))
    except Exception:
        pass

def is_code_archived(cur, code: str) -> bool:
    """Kiểm tra mã chứng từ đã từng được sử dụng (hoặc đã bị xóa/hủy) hay chưa."""
    if not code:
        return False
    try:
        cur.execute("SELECT 1 FROM archived_codes WHERE code = ?", (code.strip(),))
        return cur.fetchone() is not None
    except Exception:
        return False


DOC_CODE_DEFAULTS = {
    "order": ("orders", "code_prefix_order", "HD", "code_mode_order", "seq", "code_digits_order", 6),
    "spa": ("pet_service_tickets", "code_prefix_spa", "GS-", "code_mode_spa", "seq", "code_digits_spa", 5),
    "return": ("order_returns", "code_prefix_return", "RET", "code_mode_return", "date_seq", "code_digits_return", 4),
    "purchase": ("purchases", "code_prefix_purchase", "PN", "code_mode_purchase", "seq", "code_digits_purchase", 6),
    "receipt": ("cashbook", "code_prefix_receipt", "PT", "code_mode_cashbook", "date_seq", "code_digits_cashbook", 3),
    "payment": ("cashbook", "code_prefix_payment", "PC", "code_mode_cashbook", "date_seq", "code_digits_cashbook", 3),
}


def generate_document_code(cur, doc_type: str, custom_prefix: str = None) -> str:
    """
    Sinh mã hóa đơn / phiếu tự động theo quy tắc người dùng cấu hình trong bảng settings:
    - mode = 'seq': Tăng dần liên tiếp ({Prefix}{STT:0{digits}d}, VD: HD208231, GS-24565, PN000001)
    - mode = 'date_seq': Theo ngày + STT ({Prefix}-{YYMMDD}-{STT:0{digits}d}, VD: HD-261031-001, RET-20261031-0001)
    - mode = 'datetime': Theo ngày giờ giây ({Prefix}{YYMMDDHHMMSS}, VD: HD261031143000)
    """
    import datetime as _dt

    cfg = DOC_CODE_DEFAULTS.get(doc_type, DOC_CODE_DEFAULTS["order"])
    table_name, pfx_key, def_pfx, mode_key, def_mode, dig_key, def_digits = cfg

    settings_map = {}
    try:
        cur.execute(
            "SELECT key, value FROM settings WHERE key IN (?, ?, ?)",
            (pfx_key, mode_key, dig_key),
        )
        for r in cur.fetchall():
            k = r[0] if not isinstance(r, dict) else r["key"]
            v = r[1] if not isinstance(r, dict) else r["value"]
            if k:
                settings_map[str(k)] = str(v or "").strip()
    except Exception:
        pass

    prefix = (custom_prefix if custom_prefix is not None else (settings_map.get(pfx_key) or def_pfx)).strip()
    if not prefix:
        prefix = def_pfx
    mode = (settings_map.get(mode_key) or def_mode).strip().lower()
    if mode not in ("seq", "date_seq", "datetime"):
        mode = def_mode
    try:
        digits = int(settings_map.get(dig_key) or def_digits)
        digits = max(2, min(digits, 10))
    except Exception:
        digits = def_digits

    now = _dt.datetime.now()

    if mode == "datetime":
        base_code = f"{prefix}{now.strftime('%y%m%d%H%M%S')}"
        candidate = base_code
        seq = 1
        while True:
            cur.execute(f"SELECT 1 FROM {table_name} WHERE code = ?", (candidate,))
            if not cur.fetchone() and not is_code_archived(cur, candidate):
                archive_code(cur, candidate, doc_type)
                return candidate
            candidate = f"{base_code}_{seq}"
            seq += 1

    if mode == "date_seq":
        clean_pfx = prefix.rstrip("-")
        if doc_type == "return" and clean_pfx.upper() == "RET":
            date_str = now.strftime("%Y%m%d")
        else:
            date_str = now.strftime("%y%m%d")
        base_prefix = f"{clean_pfx}-{date_str}-"
        pattern = f"{base_prefix}%"
        cur.execute(
            f"""
            SELECT MAX(CAST(SUBSTR(code, LENGTH(?) + 1) AS INTEGER))
            FROM (
                SELECT code FROM {table_name} WHERE code LIKE ?
                UNION ALL
                SELECT code FROM archived_codes WHERE code LIKE ?
            )
            """,
            (base_prefix, pattern, pattern),
        )
        row = cur.fetchone()
        max_val = (row[0] if not isinstance(row, dict) else list(row.values())[0]) if row else 0
        seq = (int(max_val) if max_val is not None else 0) + 1
        while True:
            candidate = f"{base_prefix}{seq:0{digits}d}"
            cur.execute(f"SELECT 1 FROM {table_name} WHERE code = ?", (candidate,))
            if not cur.fetchone() and not is_code_archived(cur, candidate):
                archive_code(cur, candidate, doc_type)
                return candidate
            seq += 1

    # Default mode == 'seq': Tăng dần liên tiếp (VD: HD208231, GS-24565, PN000001)
    pattern = f"{prefix}%"
    max_len = len(prefix) + 8
    cur.execute(
        f"""
        SELECT MAX(CAST(SUBSTR(code, LENGTH(?) + 1) AS INTEGER))
        FROM (
            SELECT code FROM {table_name}
            WHERE code LIKE ? AND LENGTH(code) <= ?
              AND SUBSTR(code, LENGTH(?) + 1, 1) BETWEEN '0' AND '9'
              AND CAST(SUBSTR(code, LENGTH(?) + 1) AS INTEGER) < 100000000
            UNION ALL
            SELECT code FROM archived_codes
            WHERE code LIKE ? AND LENGTH(code) <= ?
              AND SUBSTR(code, LENGTH(?) + 1, 1) BETWEEN '0' AND '9'
              AND CAST(SUBSTR(code, LENGTH(?) + 1) AS INTEGER) < 100000000
        )
        """,
        (prefix, pattern, max_len, prefix, prefix, pattern, max_len, prefix, prefix),
    )
    row = cur.fetchone()
    max_val = (row[0] if not isinstance(row, dict) else list(row.values())[0]) if row else 0
    seq = (int(max_val) if max_val is not None else 0) + 1
    while True:
        candidate = f"{prefix}{seq:0{digits}d}"
        cur.execute(f"SELECT 1 FROM {table_name} WHERE code = ?", (candidate,))
        if not cur.fetchone() and not is_code_archived(cur, candidate):
            archive_code(cur, candidate, doc_type)
            return candidate
        seq += 1

def _migrate_marketplace_pancake(cur):
    """Bỏ CHECK platform IN ('shopee','tiktok') để nhận 'pancake'; thêm cột NV bán, SL hoàn, bảng NV Pancake."""
    check = "CHECK(platform IN ('shopee', 'tiktok'))"
    for tbl in ("marketplace_accounts", "marketplace_orders"):
        cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (tbl,))
        row = cur.fetchone()
        if not row or check not in row[0]:
            continue
        cur.connection.commit()  # PRAGMA foreign_keys không đổi được trong transaction
        cur.execute("PRAGMA foreign_keys = OFF")
        cur.execute(row[0].replace(check, "").replace(f"CREATE TABLE {tbl}", f"CREATE TABLE {tbl}_new", 1))
        cur.execute(f"INSERT INTO {tbl}_new SELECT * FROM {tbl}")
        cur.execute(f"DROP TABLE {tbl}")
        cur.execute(f"ALTER TABLE {tbl}_new RENAME TO {tbl}")
        cur.connection.commit()
        cur.execute("PRAGMA foreign_keys = ON")
    cur.execute("PRAGMA table_info(marketplace_orders)")
    if "seller_name" not in {c[1] for c in cur.fetchall()}:
        cur.execute("ALTER TABLE marketplace_orders ADD COLUMN seller_name TEXT")
    cur.execute("PRAGMA table_info(marketplace_order_items)")
    if "returned_qty" not in {c[1] for c in cur.fetchall()}:
        cur.execute("ALTER TABLE marketplace_order_items ADD COLUMN returned_qty REAL DEFAULT 0")
    # Tên NV bán bên POSCAKE -> nhân viên POS (người dùng tự gán)
    cur.execute("""CREATE TABLE IF NOT EXISTS pancake_sellers (
        seller_name TEXT PRIMARY KEY,
        staff_id INTEGER REFERENCES staff(id) ON DELETE SET NULL,
        rules_json TEXT)""")  # rules_json NULL = dùng công thức hoa hồng chung
    # Mốc bắt đầu trừ kho đơn sàn: đơn đặt trước ngày này coi như đã trừ kho tay, không trừ lại
    import datetime as _dt
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('mkt_stock_start_date', ?)",
                (_dt.date.today().isoformat(),))


def _migrate_staff_payroll_reconcile(cur):
    """
    1. Thêm cột is_payroll_staff (INTEGER DEFAULT 1) vào staff.
    2. Đánh dấu is_payroll_staff = 0 cho tài khoản quản trị hệ thống thuần túy (admin, thanhtuan, nvkho).
    3. Gộp các tài khoản cũ bị tách đôi vào hồ sơ nhân sự HRM:
       - quedon (ID 4) -> NV02 (ID 13, Trần Nguyễn Quế Đôn)
       - phiphung (ID 3) -> NV10 (ID 20, Hoàng Phi Phụng)
       - hahuyen (ID 5) -> NV06 (ID 17, Võ Nguyễn Hạ Huyên)
       - xtruong (ID 11) -> NV04 (ID 15, Trần Võ Xuân Trường)
       Chuyển giao toàn bộ khóa ngoại (orders, draft_orders, activity_log, staff_permissions, purchase_requests, pancake_sellers)
       rồi dọn dẹp các bản ghi cũ.
    """
    cur.execute("PRAGMA table_info(staff)")
    cols = {c[1] for c in cur.fetchall()}
    if "is_payroll_staff" not in cols:
        cur.execute("ALTER TABLE staff ADD COLUMN is_payroll_staff INTEGER DEFAULT 1")
    if "employee_code" not in cols:
        cur.execute("ALTER TABLE staff ADD COLUMN employee_code TEXT")

    # Đặt is_payroll_staff = 0 cho admin, thanhtuan, nvkho hoặc role owner không có mã NV
    cur.execute("""UPDATE staff SET is_payroll_staff = 0
                   WHERE username IN ('admin', 'thanhtuan', 'nvkho')
                      OR (role = 'owner' AND (employee_code IS NULL OR employee_code = ''))""")

    # Gộp tài khoản trùng lặp
    merge_map = [
        ('quedon', 'NV02'),
        ('phiphung', 'NV10'),
        ('hahuyen', 'NV06'),
        ('xtruong', 'NV04')
    ]
    for old_uname, target_code in merge_map:
        cur.execute("SELECT id, name, username, password_hash, role, must_change_password, token_version FROM staff WHERE LOWER(username) = ?", (old_uname.lower(),))
        old_staff = cur.fetchone()
        cur.execute("SELECT id, name, employee_code, username FROM staff WHERE employee_code = ?", (target_code,))
        target_staff = cur.fetchone()

        if old_staff and target_staff and old_staff[0] != target_staff[0]:
            old_id = old_staff[0]
            target_id = target_staff[0]

            # 1. Giải phóng username cũ để tránh dính unique constraint
            cur.execute("UPDATE staff SET username = NULL WHERE id = ?", (old_id,))

            # 2. Gán thông tin đăng nhập vào nhân sự đích
            cur.execute("""UPDATE staff SET
                               username = ?, password_hash = ?, role = ?,
                               must_change_password = COALESCE(?, 0),
                               token_version = COALESCE(?, 0),
                               is_payroll_staff = 1
                           WHERE id = ?""",
                        (old_staff[2], old_staff[3], old_staff[4], old_staff[5], old_staff[6], target_id))

            # 3. Chuyển giao toàn bộ khóa ngoại liên kết
            for tbl, col in [
                ("orders", "staff_id"),
                ("draft_orders", "staff_id"),
                ("order_returns", "staff_id"),
                ("activity_log", "staff_id"),
                ("purchase_requests", "staff_id"),
                ("contacts", "created_by"),
                ("shifts", "cashier_id"),
                ("shifts", "approved_by"),
                ("hrm_salary_adjustments", "staff_id"),
                ("pancake_sellers", "staff_id"),
                ("staff_reminders", "staff_id"),
                ("staff_reminders", "created_by"),
            ]:
                try:
                    cur.execute(f"UPDATE {tbl} SET {col} = ? WHERE {col} = ?", (target_id, old_id))
                except Exception:
                    pass

            # 4. Gộp permissions
            try:
                cur.execute("""INSERT OR IGNORE INTO staff_permissions (staff_id, perm_key, granted)
                               SELECT ?, perm_key, granted FROM staff_permissions WHERE staff_id = ?""",
                            (target_id, old_id))
                cur.execute("DELETE FROM staff_permissions WHERE staff_id = ?", (old_id,))
            except Exception:
                pass

            # 5. Xóa an toàn bản ghi cũ
            cur.execute("DELETE FROM staff WHERE id = ?", (old_id,))


def init_db():
    if os.environ.get("DATABASE_URL") or os.environ.get("CF_D1_WORKER_URL") or os.environ.get("CF_D1_DATABASE_ID"):
        # Running against Cloud DB (Supabase PostgreSQL or Cloudflare D1): schema is managed via migration script
        return

    conn = get_db()
    cur = conn.cursor()
    
    # 1. Nhan vien & Phan quyen
    cur.execute('''
    CREATE TABLE IF NOT EXISTS staff (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        phone TEXT,
        role TEXT DEFAULT 'staff', -- admin, cashier, staff
        commission_rate REAL DEFAULT 0, -- % hoa hong mac dinh
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')

    # 2. Khach hang & Nha cung cap
    cur.execute('''
    CREATE TABLE IF NOT EXISTS contacts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        type TEXT NOT NULL, -- customer, supplier
        name TEXT NOT NULL,
        phone TEXT,
        email TEXT,
        address TEXT,
        debt REAL DEFAULT 0, -- Cong no hien tai
        segment_id INTEGER,
        points INTEGER DEFAULT 0,
        spa_wallet_balance REAL DEFAULT 0,
        is_flagged INTEGER DEFAULT 0,
        warning_note TEXT DEFAULT '',
        created_by INTEGER REFERENCES staff(id),
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')

    cur.execute("PRAGMA table_info(contacts)")
    contact_cols = [c[1] for c in cur.fetchall()]
    if 'code' not in contact_cols:
        cur.execute("ALTER TABLE contacts ADD COLUMN code TEXT")
    if 'note' not in contact_cols:
        cur.execute("ALTER TABLE contacts ADD COLUMN note TEXT DEFAULT ''")
    if 'is_flagged' not in contact_cols:
        cur.execute("ALTER TABLE contacts ADD COLUMN is_flagged INTEGER DEFAULT 0")
    if 'warning_note' not in contact_cols:
        cur.execute("ALTER TABLE contacts ADD COLUMN warning_note TEXT DEFAULT ''")
    if 'initial_debt_company' not in contact_cols:
        cur.execute("ALTER TABLE contacts ADD COLUMN initial_debt_company REAL DEFAULT 0")
    if 'initial_debt_personal' not in contact_cols:
        cur.execute("ALTER TABLE contacts ADD COLUMN initial_debt_personal REAL DEFAULT 0")
    if 'created_by' not in contact_cols:
        cur.execute("ALTER TABLE contacts ADD COLUMN created_by INTEGER REFERENCES staff(id)")

    # 3. Danh muc san pham / dich vu / nguyen lieu
    cur.execute('''
    CREATE TABLE IF NOT EXISTS product_categories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        description TEXT,
        sort_order INTEGER DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS pet_service_categories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        description TEXT,
        sort_order INTEGER DEFAULT 0,
        allow_spa_wallet INTEGER DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')

    cur.execute("PRAGMA table_info(pet_service_categories)")
    _psc_cols = [c[1] for c in cur.fetchall()]
    if 'allow_spa_wallet' not in _psc_cols:
        cur.execute("ALTER TABLE pet_service_categories ADD COLUMN allow_spa_wallet INTEGER DEFAULT 0")

    cur.execute('''
    CREATE TABLE IF NOT EXISTS pet_service_pricing (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        service_name TEXT NOT NULL,
        category TEXT DEFAULT 'Gói Spa',
        min_weight REAL DEFAULT 0,
        max_weight REAL DEFAULT 999,
        price REAL NOT NULL DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS grooming_gallery (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        breed TEXT DEFAULT '',
        description TEXT DEFAULT '',
        image_data TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS products (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        name TEXT NOT NULL,
        type TEXT NOT NULL, -- product (hang hoa), service (dich vu), material (nguyen lieu)
        cost_price REAL DEFAULT 0, -- Gia von
        sell_price REAL DEFAULT 0, -- Gia ban
        stock REAL DEFAULT 0, -- Ton kho
        unit TEXT DEFAULT 'cái',
        category TEXT DEFAULT 'Khác',
        is_active INTEGER DEFAULT 1,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')

    cur.execute("PRAGMA table_info(products)")
    prod_cols = [c[1] for c in cur.fetchall()]
    if 'category' not in prod_cols:
        cur.execute("ALTER TABLE products ADD COLUMN category TEXT DEFAULT 'Khác'")
    if 'min_stock' not in prod_cols:
        cur.execute("ALTER TABLE products ADD COLUMN min_stock REAL DEFAULT 5.0")
    if 'image_url' not in prod_cols:
        cur.execute("ALTER TABLE products ADD COLUMN image_url TEXT DEFAULT ''")
    if 'requires_bom' not in prod_cols:
        cur.execute("ALTER TABLE products ADD COLUMN requires_bom INTEGER DEFAULT NULL")

    # Seed product_categories if empty & migrate existing categories
    cur.execute("SELECT COUNT(*) FROM product_categories")
    if cur.fetchone()[0] == 0:
        default_categories = ['Thức ăn', 'Phụ kiện', 'Vệ sinh', 'Thuốc & Thú y', 'Khác']
        for idx, cat_name in enumerate(default_categories, start=1):
            cur.execute("INSERT OR IGNORE INTO product_categories (name, sort_order) VALUES (?, ?)", (cat_name, idx))
    
    cur.execute("SELECT DISTINCT category FROM products WHERE category IS NOT NULL AND category != ''")
    existing_cats = [r[0] for r in cur.fetchall()]
    for cat_name in existing_cats:
        cur.execute("INSERT OR IGNORE INTO product_categories (name) VALUES (?)", (cat_name,))

    # Seed pet_service_categories if empty & migrate existing categories
    cur.execute("SELECT COUNT(*) FROM pet_service_categories")
    if cur.fetchone()[0] == 0:
        default_spa_cats = [
            ('Gói Combo Chó', 1, 1),
            ('Dịch Vụ Lẻ Chó', 2, 0),
            ('Spa Mèo', 3, 1),
            ('Nhuộm Lông', 4, 0),
            ('Trị Liệu & Phụ Thu', 5, 0),
        ]
        for cat_name, idx, allow_w in default_spa_cats:
            cur.execute("INSERT OR IGNORE INTO pet_service_categories (name, sort_order, allow_spa_wallet) VALUES (?, ?, ?)", (cat_name, idx, allow_w))

    # Đảm bảo nếu bảng pet_service_pricing đã có dữ liệu thì nạp vào pet_service_categories
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='pet_service_pricing'")
    if cur.fetchone():
        cur.execute("SELECT DISTINCT category FROM pet_service_pricing WHERE category IS NOT NULL AND category != ''")
        for r in cur.fetchall():
            _cname = r[0]
            _def_w = 1 if str(_cname or "").strip().lower() in ("gói combo chó", "spa mèo") or "combo" in str(_cname or "").strip().lower() else 0
            cur.execute("INSERT OR IGNORE INTO pet_service_categories (name, allow_spa_wallet) VALUES (?, ?)", (_cname, _def_w))

    cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")  # DB mới: settings tạo ở dưới, cần trước migration này
    cur.execute("SELECT value FROM settings WHERE key = 'migration_spa_cat_allow_wallet_v1'")
    if not cur.fetchone():
        cur.execute("""
            UPDATE pet_service_categories
            SET allow_spa_wallet = 1
            WHERE LOWER(TRIM(name)) IN ('gói combo chó', 'spa mèo')
               OR LOWER(TRIM(name)) LIKE '%combo%'
        """)
        cur.execute("""
            UPDATE pet_service_categories
            SET allow_spa_wallet = 0
            WHERE LOWER(TRIM(name)) IN ('dịch vụ lẻ chó', 'nhuộm lông', 'trị liệu & phụ thu')
        """)
        cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('migration_spa_cat_allow_wallet_v1', '1')")

    # 3.0. Danh mục hạng mục Thu / Chi Sổ Quỹ (cashbook_categories)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS cashbook_categories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        type TEXT DEFAULT 'both' CHECK(type IN ('in', 'out', 'both')),
        sort_order INTEGER DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')

    cur.execute("SELECT COUNT(*) FROM cashbook_categories")
    if cur.fetchone()[0] == 0:
        seed_cash_cats = [
            # Thu
            ('Thu tiền bán hàng', 'in', 1),
            ('Thu hồi công nợ khách hàng', 'in', 2),
            ('Thu tiền góp vốn / đầu tư', 'in', 3),
            ('Thu hoàn ứng / tạm ứng', 'in', 4),
            ('Thu khác', 'in', 5),
            # Chi
            ('Chi tiền nhập hàng', 'out', 6),
            ('Chi trả nợ nhà cung cấp', 'out', 7),
            ('Chi phí thuê mặt bằng', 'out', 8),
            ('Chi phí điện nước & internet', 'out', 9),
            ('Chi lương & hoa hồng nhân viên', 'out', 10),
            ('Chi mua sắm vật dụng / CCDC', 'out', 11),
            ('Chi tiếp khách / ăn uống', 'out', 12),
            ('Chi khác', 'out', 13),
        ]
        for name, c_type, order in seed_cash_cats:
            cur.execute("INSERT OR IGNORE INTO cashbook_categories (name, type, sort_order) VALUES (?, ?, ?)", (name, c_type, order))

    # 3.1. Module Cost: Nguyen lieu & Dich vu thanh phan (ingredients)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS ingredients (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        name TEXT NOT NULL,
        unit TEXT DEFAULT 'cái',
        type TEXT NOT NULL CHECK(type IN ('IS_PHYSICAL', 'SERVICE')),
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')

    # 3.2. Module Cost: Kho hang (warehouses)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS warehouses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        name TEXT NOT NULL,
        address TEXT,
        is_active INTEGER DEFAULT 1,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')

    # 3.3. Module Cost: Ton kho nguyen lieu theo kho (chi luu IS_PHYSICAL)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS inventory (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        warehouse_id INTEGER NOT NULL,
        ingredient_id INTEGER NOT NULL,
        quantity REAL DEFAULT 0,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (warehouse_id) REFERENCES warehouses(id) ON DELETE CASCADE,
        FOREIGN KEY (ingredient_id) REFERENCES ingredients(id) ON DELETE CASCADE,
        UNIQUE(warehouse_id, ingredient_id)
    )''')

    # 3.4. Module Cost: Lich su gia nhap theo NCC
    cur.execute('''
    CREATE TABLE IF NOT EXISTS price_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ingredient_id INTEGER NOT NULL,
        supplier_id INTEGER,
        purchase_price REAL NOT NULL,
        vat_rate REAL DEFAULT 0.0,
        effective_date DATETIME DEFAULT CURRENT_TIMESTAMP,
        note TEXT,
        FOREIGN KEY (ingredient_id) REFERENCES ingredients(id) ON DELETE CASCADE,
        FOREIGN KEY (supplier_id) REFERENCES contacts(id) ON DELETE SET NULL
    )''')

    # 3.4.1. Module Cost: Nhat ky bien dong kho (Xuat ban bill nao, nhap kho NCC nao, vi tri kho, chuyen kho, kiem ke)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS inventory_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_type TEXT DEFAULT 'ingredient', -- 'ingredient' hoac 'product'
        ingredient_id INTEGER,
        product_id INTEGER,
        warehouse_id INTEGER NOT NULL,
        change_type TEXT NOT NULL, -- 'SALE' (ban hang), 'PURCHASE' (nhap hang), 'ADJUST' (kiem kho/dieu chinh), 'TRANSFER_IN', 'TRANSFER_OUT'
        quantity REAL NOT NULL, -- delta (< 0 neu tru, > 0 neu cong)
        balance_after REAL DEFAULT 0, -- ton sau bien dong
        order_id INTEGER, -- bill nao neu co
        order_code TEXT, -- ma hoa don
        supplier_id INTEGER, -- NCC nao neu co
        note TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (ingredient_id) REFERENCES ingredients(id) ON DELETE CASCADE,
        FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
        FOREIGN KEY (warehouse_id) REFERENCES warehouses(id) ON DELETE CASCADE,
        FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE SET NULL,
        FOREIGN KEY (supplier_id) REFERENCES contacts(id) ON DELETE SET NULL
    )''')

    # Kiem tra neu bang inventory_logs cu thieu cot product_id thi tu dong migrate
    cur.execute("PRAGMA table_info(inventory_logs)")
    inv_cols = [c[1] for c in cur.fetchall()]
    if "product_id" not in inv_cols:
        cur.execute("PRAGMA foreign_keys = OFF")
        cur.execute('''
        CREATE TABLE inventory_logs_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_type TEXT DEFAULT 'ingredient',
            ingredient_id INTEGER,
            product_id INTEGER,
            warehouse_id INTEGER NOT NULL,
            change_type TEXT NOT NULL,
            quantity REAL NOT NULL,
            balance_after REAL DEFAULT 0,
            order_id INTEGER,
            order_code TEXT,
            supplier_id INTEGER,
            note TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (ingredient_id) REFERENCES ingredients(id) ON DELETE CASCADE,
            FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
            FOREIGN KEY (warehouse_id) REFERENCES warehouses(id) ON DELETE CASCADE,
            FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE SET NULL,
            FOREIGN KEY (supplier_id) REFERENCES contacts(id) ON DELETE SET NULL
        )''')
        cur.execute('''
        INSERT INTO inventory_logs_new (id, item_type, ingredient_id, warehouse_id, change_type, quantity, balance_after, order_id, order_code, supplier_id, note, created_at)
        SELECT id, 'ingredient', ingredient_id, warehouse_id, change_type, quantity, balance_after, order_id, order_code, supplier_id, note, created_at FROM inventory_logs
        ''')
        cur.execute("DROP TABLE inventory_logs")
        cur.execute("ALTER TABLE inventory_logs_new RENAME TO inventory_logs")
        cur.execute("PRAGMA foreign_keys = ON")

    cur.execute('CREATE INDEX IF NOT EXISTS idx_inv_logs_ing ON inventory_logs(ingredient_id, created_at DESC)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_inv_logs_prod ON inventory_logs(product_id, created_at DESC)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_inv_logs_order ON inventory_logs(order_code)')

    # 3.4.2. Ton kho hang hoa theo tung kho (product_inventory)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS product_inventory (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        warehouse_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        quantity REAL DEFAULT 0,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (warehouse_id) REFERENCES warehouses(id) ON DELETE CASCADE,
        FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
        UNIQUE(warehouse_id, product_id)
    )''')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_prod_inv ON product_inventory(warehouse_id, product_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_prod_inv_product_id ON product_inventory(product_id)')

    # Dong bo ton kho san pham vao kho 1 neu chua co
    cur.execute("SELECT COUNT(*) FROM product_inventory")
    if cur.fetchone()[0] == 0:
        cur.execute('''
        INSERT OR IGNORE INTO product_inventory (warehouse_id, product_id, quantity)
        SELECT 1, id, stock FROM products WHERE type != 'service'
        ''')

    # 3.4.3. Chuyen kho noi bo (warehouse_transfers & warehouse_transfer_items)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS warehouse_transfers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        from_warehouse_id INTEGER NOT NULL,
        to_warehouse_id INTEGER NOT NULL,
        note TEXT,
        created_by TEXT,
        updated_by TEXT,
        updated_at DATETIME,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (from_warehouse_id) REFERENCES warehouses(id),
        FOREIGN KEY (to_warehouse_id) REFERENCES warehouses(id)
    )''')

    cur.execute("PRAGMA table_info(warehouse_transfers)")
    wt_cols = [c[1] for c in cur.fetchall()]
    if 'created_by' not in wt_cols:
        cur.execute("ALTER TABLE warehouse_transfers ADD COLUMN created_by TEXT DEFAULT NULL")
    if 'updated_by' not in wt_cols:
        cur.execute("ALTER TABLE warehouse_transfers ADD COLUMN updated_by TEXT DEFAULT NULL")
    if 'updated_at' not in wt_cols:
        cur.execute("ALTER TABLE warehouse_transfers ADD COLUMN updated_at DATETIME DEFAULT NULL")

    cur.execute('''
    CREATE TABLE IF NOT EXISTS warehouse_transfer_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        transfer_id INTEGER NOT NULL,
        item_type TEXT NOT NULL, -- 'product' hoac 'ingredient'
        product_id INTEGER,
        ingredient_id INTEGER,
        item_name TEXT,
        unit TEXT,
        quantity REAL NOT NULL,
        FOREIGN KEY (transfer_id) REFERENCES warehouse_transfers(id) ON DELETE CASCADE
    )''')

    # 3.4.4. Kiem ke kho (stock_audits & stock_audit_items)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS stock_audits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        warehouse_id INTEGER NOT NULL,
        note TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (warehouse_id) REFERENCES warehouses(id)
    )''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS stock_audit_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        audit_id INTEGER NOT NULL,
        item_type TEXT NOT NULL, -- 'product' hoac 'ingredient'
        product_id INTEGER,
        ingredient_id INTEGER,
        item_name TEXT,
        unit TEXT,
        system_qty REAL NOT NULL,
        actual_qty REAL NOT NULL,
        diff_qty REAL NOT NULL,
        FOREIGN KEY (audit_id) REFERENCES stock_audits(id) ON DELETE CASCADE
    )''')

    # 3.5. Module Cost: Dinh luong BOM san pham theo ingredients
    cur.execute('''
    CREATE TABLE IF NOT EXISTS product_bom (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER NOT NULL,
        ingredient_id INTEGER NOT NULL,
        quantity REAL NOT NULL,
        FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
        FOREIGN KEY (ingredient_id) REFERENCES ingredients(id) ON DELETE RESTRICT,
        UNIQUE(product_id, ingredient_id)
    )''')

    cur.execute('CREATE INDEX IF NOT EXISTS idx_inventory_lookup ON inventory(warehouse_id, ingredient_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_inventory_ingredient_id ON inventory(ingredient_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_price_history_latest ON price_history(ingredient_id, effective_date DESC)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_bom_product ON product_bom(product_id)')

    # Kho mac dinh ban dau neu chua co
    cur.execute("INSERT OR IGNORE INTO warehouses (id, code, name, address) VALUES (1, 'KHO-TONG', 'Kho Tổng Mặc Định', 'Tại cửa hàng')")

    # 4. Dinh luong san xuat (BOM - Bill of Materials)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS bom (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER NOT NULL, -- Thanh pham
        material_id INTEGER NOT NULL, -- Nguyen lieu
        quantity REAL NOT NULL, -- So luong can de lam 1 thanh pham
        FOREIGN KEY(product_id) REFERENCES products(id),
        FOREIGN KEY(material_id) REFERENCES products(id)
    )''')

    # 5. Hoa don ban hang
    cur.execute('''
    CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE,
            customer_id INTEGER,
            staff_id INTEGER, -- Nguoi ban
            total_amount REAL NOT NULL,
            discount REAL DEFAULT 0,
            final_amount REAL NOT NULL,
            paid_amount REAL NOT NULL, -- Khach tra
            debt_amount REAL DEFAULT 0, -- Con no
            commission_amount REAL DEFAULT 0, -- Hoa hong tinh cho staff
            note TEXT,
            status TEXT DEFAULT 'completed',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(customer_id) REFERENCES contacts(id),
            FOREIGN KEY(staff_id) REFERENCES staff(id)
        )''')

    # Thanh toan tach nhieu hinh thuc cho 1 don hang (vd: mot phan tien mat + mot phan chuyen khoan)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS order_payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        method TEXT NOT NULL,
        amount REAL NOT NULL,
        account_id INTEGER,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(order_id) REFERENCES orders(id)
    )''')


    # Chi tiet don hang
    cur.execute('''
    CREATE TABLE IF NOT EXISTS order_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        quantity REAL NOT NULL,
        price REAL NOT NULL,
        subtotal REAL NOT NULL,
        FOREIGN KEY(order_id) REFERENCES orders(id),
        FOREIGN KEY(product_id) REFERENCES products(id)
    )''')

    cur.execute('CREATE INDEX IF NOT EXISTS idx_orders_customer_id ON orders(customer_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_orders_created_at ON orders(created_at DESC)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_orders_debt_amount ON orders(debt_amount)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_orders_code ON orders(code)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_order_payments_order_id ON order_payments(order_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_order_items_order_id ON order_items(order_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_order_items_product_id ON order_items(product_id)')

    # Composite indexes tối ưu hóa Báo Cáo Tổng Hợp (Reports Analytics)
    cur.execute('CREATE INDEX IF NOT EXISTS idx_orders_created_at_staff ON orders(created_at, staff_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_order_items_order_prod ON order_items(order_id, product_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_order_payments_order_method ON order_payments(order_id, method)')
    # Index idx_hotel_bookings_created_at duoc tao sau khi bang hotel_bookings duoc tao
    # Index idx_pet_service_tickets_created_status duoc tao sau khi pet_service_tickets da migration du cot payment_status

    # Doi tra hang
    cur.execute('''
    CREATE TABLE IF NOT EXISTS order_returns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE NOT NULL,
        original_order_id INTEGER NOT NULL,
        exchange_order_id INTEGER,
        customer_id INTEGER,
        staff_id INTEGER,
        shift_id INTEGER,
        return_total REAL NOT NULL DEFAULT 0,
        exchange_total REAL NOT NULL DEFAULT 0,
        diff_amount REAL NOT NULL DEFAULT 0,
        refund_method TEXT,
        note TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(original_order_id) REFERENCES orders(id),
        FOREIGN KEY(exchange_order_id) REFERENCES orders(id),
        FOREIGN KEY(customer_id) REFERENCES contacts(id),
        FOREIGN KEY(staff_id) REFERENCES staff(id),
        FOREIGN KEY(shift_id) REFERENCES shifts(id)
    )''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS order_return_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        return_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        original_item_id INTEGER,
        quantity REAL NOT NULL,
        return_price REAL NOT NULL,
        subtotal REAL NOT NULL,
        return_to_stock INTEGER DEFAULT 1,
        reason TEXT,
        FOREIGN KEY(return_id) REFERENCES order_returns(id) ON DELETE CASCADE,
        FOREIGN KEY(product_id) REFERENCES products(id),
        FOREIGN KEY(original_item_id) REFERENCES order_items(id)
    )''')

    # 6. Nhap hang
    cur.execute('''
    CREATE TABLE IF NOT EXISTS purchases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        supplier_id INTEGER,
        warehouse_id INTEGER DEFAULT 1,
        subtotal_amount REAL NOT NULL DEFAULT 0, -- Tien hang
        discount REAL DEFAULT 0, -- Chiet khau
        shipping_fee REAL DEFAULT 0, -- Phi van chuyen
        other_fee REAL DEFAULT 0, -- Chi phi khac
        vat_rate REAL DEFAULT 0, -- % VAT
        vat_amount REAL DEFAULT 0, -- Tien VAT
        total_amount REAL NOT NULL, -- Tong thanh toan
        paid_amount REAL NOT NULL, -- Da tra NCC
        debt_amount REAL DEFAULT 0, -- Con no NCC
        status TEXT DEFAULT 'pending', -- 'pending' (Cho nhan hang), 'received' (Da nhan & nhap kho), 'cancelled' (Da huy)
        expected_date DATE, -- Du kien ngay nhan hang
        received_date DATETIME, -- Ngay thuc te nhan hang
        note TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(supplier_id) REFERENCES contacts(id),
        FOREIGN KEY(warehouse_id) REFERENCES warehouses(id)
    )''')

    # Migration them status, expected_date, received_date neu chua co
    cur.execute("PRAGMA table_info(purchases)")
    purchases_cols = [c[1] for c in cur.fetchall()]
    if 'status' not in purchases_cols:
        cur.execute("ALTER TABLE purchases ADD COLUMN status TEXT DEFAULT 'pending'")
    if 'expected_date' not in purchases_cols:
        cur.execute("ALTER TABLE purchases ADD COLUMN expected_date DATE")
    if 'received_date' not in purchases_cols:
        cur.execute("ALTER TABLE purchases ADD COLUMN received_date DATETIME")

    cur.execute('''
    CREATE TABLE IF NOT EXISTS purchase_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        purchase_id INTEGER NOT NULL,
        item_type TEXT DEFAULT 'product', -- 'product' hoac 'ingredient'
        product_id INTEGER, -- id trong bang products neu la product
        ingredient_id INTEGER, -- id trong bang ingredients neu la ingredient
        item_name TEXT,
        unit TEXT,
        quantity REAL NOT NULL,
        cost_price REAL NOT NULL,
        subtotal REAL NOT NULL,
        FOREIGN KEY(purchase_id) REFERENCES purchases(id) ON DELETE CASCADE
    )''')

    # 7. Lenh san xuat
    cur.execute('''
    CREATE TABLE IF NOT EXISTS productions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        product_id INTEGER,
        quantity REAL DEFAULT 0,
        warehouse_id INTEGER DEFAULT 1,
        total_cost REAL DEFAULT 0,
        status TEXT DEFAULT 'completed', -- 'completed'
        note TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(warehouse_id) REFERENCES warehouses(id)
    )''')

    # Migration productions cols neu thieu
    for _pcol in [
        "ALTER TABLE productions ADD COLUMN product_id INTEGER",
        "ALTER TABLE productions ADD COLUMN quantity REAL DEFAULT 0"
    ]:
        try:
            cur.execute(_pcol)
        except Exception:
            pass

    cur.execute("PRAGMA table_info(products)")
    prod_table_cols = [c[1] for c in cur.fetchall()]
    if 'is_active' not in prod_table_cols:
        cur.execute("ALTER TABLE products ADD COLUMN is_active INTEGER DEFAULT 1")

    # Bang lien ket NCC <-> hang hoa/nguyen lieu (bi thieu CREATE TABLE, chi ton tai qua ALTER tren may da co san du lieu cu)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS supplier_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        supplier_id INTEGER NOT NULL,
        item_type TEXT NOT NULL,
        product_id INTEGER,
        ingredient_id INTEGER,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        default_cost REAL DEFAULT 0,
        FOREIGN KEY(supplier_id) REFERENCES contacts(id) ON DELETE CASCADE,
        UNIQUE(supplier_id, item_type, product_id, ingredient_id)
    )''')

    cur.execute("PRAGMA table_info(supplier_items)")
    si_cols = [c[1] for c in cur.fetchall()]
    if 'default_cost' not in si_cols:
        cur.execute("ALTER TABLE supplier_items ADD COLUMN default_cost REAL DEFAULT 0")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_supplier_items_prod ON supplier_items(item_type, product_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_supplier_items_ing ON supplier_items(item_type, ingredient_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_purchase_items_prod ON purchase_items(product_id)")

    # Bang ke hoach hen tra no NCC (ho tro tra mot phan khong theo don hoac tra theo don)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS purchase_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        staff_id INTEGER,
        department TEXT DEFAULT 'store',
        priority TEXT DEFAULT 'normal',
        status TEXT DEFAULT 'pending',
        converted_purchase_code TEXT,
        note TEXT,
        created_by TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')
    cur.execute("PRAGMA table_info(purchase_requests)")
    pr_cols = [r[1] for r in cur.fetchall()]
    if "staff_id" not in pr_cols:
        cur.execute("ALTER TABLE purchase_requests ADD COLUMN staff_id INTEGER")

    cur.execute('''
    CREATE TABLE IF NOT EXISTS purchase_request_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        request_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        quantity REAL NOT NULL,
        note TEXT,
        FOREIGN KEY(request_id) REFERENCES purchase_requests(id) ON DELETE CASCADE,
        FOREIGN KEY(product_id) REFERENCES products(id)
    )''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS supplier_debt_plans (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        supplier_id INTEGER NOT NULL,
        purchase_id INTEGER,
        plan_date TEXT NOT NULL,
        amount REAL NOT NULL,
        fund_source TEXT NOT NULL DEFAULT 'PERSONAL',
        note TEXT,
        status TEXT NOT NULL DEFAULT 'PENDING',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(supplier_id) REFERENCES contacts(id) ON DELETE CASCADE
    )''')

    cur.execute("PRAGMA table_info(productions)")
    prod_cols = [c[1] for c in cur.fetchall()]
    if 'warehouse_id' not in prod_cols:
        cur.execute("ALTER TABLE productions ADD COLUMN warehouse_id INTEGER DEFAULT 1")
    if 'total_cost' not in prod_cols:
        cur.execute("ALTER TABLE productions ADD COLUMN total_cost REAL DEFAULT 0")
    if 'status' not in prod_cols:
        cur.execute("ALTER TABLE productions ADD COLUMN status TEXT DEFAULT 'completed'")

    cur.execute('''
    CREATE TABLE IF NOT EXISTS production_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        production_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        product_name TEXT,
        unit TEXT,
        quantity REAL NOT NULL,
        unit_cost REAL DEFAULT 0,
        total_cost REAL DEFAULT 0,
        FOREIGN KEY(production_id) REFERENCES productions(id) ON DELETE CASCADE,
        FOREIGN KEY(product_id) REFERENCES products(id)
    )''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS production_materials_consumed (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        production_id INTEGER NOT NULL,
        item_type TEXT DEFAULT 'ingredient', -- 'ingredient' | 'material'
        item_id INTEGER NOT NULL,
        item_name TEXT,
        unit TEXT,
        quantity_needed REAL NOT NULL,
        cost_price REAL DEFAULT 0,
        total_cost REAL DEFAULT 0,
        FOREIGN KEY(production_id) REFERENCES productions(id) ON DELETE CASCADE
    )''')

    # 7.5. Tai khoan thanh toan / Nguon quy
    cur.execute('''
    CREATE TABLE IF NOT EXISTS payment_accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE NOT NULL,
        name TEXT NOT NULL,
        account_type TEXT NOT NULL, -- cash, bank, ewallet
        owner_type TEXT DEFAULT 'COMPANY', -- COMPANY, PERSONAL
        bank_name TEXT,
        account_number TEXT,
        account_holder TEXT,
        initial_balance REAL DEFAULT 0,
        is_default INTEGER DEFAULT 0,
        is_active INTEGER DEFAULT 1,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')

    # 8. So quy (Thu / Chi)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS cashbook (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        type TEXT NOT NULL, -- in (Thu), out (Chi)
        category TEXT NOT NULL, -- Thu tien ban hang, Chi nhap hang, Chi phi van hanh...
        amount REAL NOT NULL,
        contact_id INTEGER,
        ref_type TEXT, -- order, purchase, manual
        ref_id INTEGER,
        note TEXT,
        account_id INTEGER REFERENCES payment_accounts(id),
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')

    # Migration for cashbook.account_id if table already existed
    cur.execute("PRAGMA table_info(cashbook)")
    cb_columns = [col[1] for col in cur.fetchall()]
    if 'account_id' not in cb_columns:
        cur.execute("ALTER TABLE cashbook ADD COLUMN account_id INTEGER REFERENCES payment_accounts(id)")

    cur.execute("CREATE INDEX IF NOT EXISTS idx_cashbook_contact_id ON cashbook(contact_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cashbook_created_at ON cashbook(created_at DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cashbook_ref ON cashbook(ref_type, ref_id)")

    # 8a2. Breakdown phan bo khi 1 phieu chi tra no gop cho nhieu don (pay-supplier):
    # luu lai moi don (PURCHASE/OEM) hoac no dau ky (INITIAL_DEBT) da bi can tru bao nhieu,
    # de xoa phieu sau nay hoan dung ve tung don (xem brainstorming 2026-11-26 - bug T&D Diamond).
    cur.execute('''
    CREATE TABLE IF NOT EXISTS cashbook_allocations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cashbook_id INTEGER NOT NULL REFERENCES cashbook(id) ON DELETE CASCADE,
        order_type TEXT NOT NULL, -- PURCHASE | OEM | INITIAL_DEBT
        order_id INTEGER, -- NULL khi order_type = INITIAL_DEBT
        amount REAL NOT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cashbook_allocations_cb ON cashbook_allocations(cashbook_id)")

    # Tự động nạp các category đã từng dùng trong cashbook vào cashbook_categories nếu chưa có
    # (phải nằm SAU khi tạo bảng cashbook — DB trắng máy mới sẽ crash nếu đặt trước)
    cur.execute("SELECT DISTINCT category, type FROM cashbook WHERE category IS NOT NULL AND category != ''")
    for r in cur.fetchall():
        c_name = r[0].strip()
        c_t = 'in' if (r[1] or '').lower() in ('in', 'thu') else 'out'
        cur.execute("INSERT OR IGNORE INTO cashbook_categories (name, type) VALUES (?, ?)", (c_name, c_t))

    # 8b. Expense Requests - Quan ly khoan can chi & hoan ung nhan vien
    cur.execute('''
    CREATE TABLE IF NOT EXISTS expense_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE NOT NULL,
        type TEXT NOT NULL DEFAULT 'reimbursement', -- reimbursement (NV chi ho) | planned (Du chi)
        employee_name TEXT NOT NULL,
        amount REAL NOT NULL,
        category TEXT NOT NULL,
        note TEXT,
        bill_image TEXT,
        bank_account_info TEXT,
        status TEXT NOT NULL DEFAULT 'pending', -- pending | completed | cancelled
        cashbook_id INTEGER REFERENCES cashbook(id),
        due_date DATE,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        resolved_at DATETIME,
        created_by TEXT
    )''')

    # 9. Cau hinh & Mau in tuy chinh
    cur.execute('''
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )''')

    # 9a. Thiet bi nhan thong bao day (Web Push) - services/web_push.py
    from services.web_push import ensure_schema as _ensure_push_schema
    _ensure_push_schema(cur, force=True)

    # 9b. Phan quyen theo role (tick-box) - owner luon full quyen, khong luu trong bang nay
    cur.execute('''
    CREATE TABLE IF NOT EXISTS role_permissions (
        role TEXT NOT NULL,
        perm_key TEXT NOT NULL,
        allowed INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (role, perm_key)
    )''')
    # Seed mac dinh = giu nguyen hanh vi cu (require_role cung truoc day)
    PERM_KEYS = ["pos.sell", "pos.edit_delete_order", "cashbook.manage", "purchases.manage", "purchases.request",
                 "partners.manage", "price_lists.manage", "inventory.manage", "inventory.view_cost", "oem.manage",
                 "reports.view", "shifts.approve", "shifts.bypass", "settings.access", "spa.pick_date", "payroll.manage"]
    DEFAULT_ROLE_PERMS = {
        "cashier": {"pos.sell", "cashbook.manage", "partners.manage", "purchases.request"},
        "accountant": {"cashbook.manage", "partners.manage", "reports.view", "shifts.approve", "pos.edit_delete_order", "inventory.view_cost", "purchases.request"},
        "warehouse": {"purchases.manage", "purchases.request", "inventory.manage", "cashbook.manage", "partners.manage", "inventory.view_cost"},
    }
    for role, perms in DEFAULT_ROLE_PERMS.items():
        for key in PERM_KEYS:
            cur.execute("INSERT OR IGNORE INTO role_permissions (role, perm_key, allowed) VALUES (?, ?, ?)",
                        (role, key, 1 if key in perms else 0))

    # Migration 2026-10-24: Quyen tao & xem yeu cau dat hang (purchases.request)
    cur.execute("SELECT value FROM settings WHERE key = 'migration_rbac_purchases_request'")
    if not cur.fetchone():
        for role, allowed in [("warehouse", 1), ("cashier", 1), ("accountant", 1), ("staff", 0)]:
            cur.execute("""
                INSERT INTO role_permissions (role, perm_key, allowed) VALUES (?, 'purchases.request', ?)
                ON CONFLICT(role, perm_key) DO UPDATE SET allowed = excluded.allowed
            """, (role, allowed))
        cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('migration_rbac_purchases_request', '1')")

    # Migration 2026-09-30: Cấp quyền cashbook.manage & partners.manage cho cashier & warehouse trên DB hiện hữu
    cur.execute("SELECT value FROM settings WHERE key = 'migration_rbac_cashbook_partners'")
    if not cur.fetchone():
        for role, key in [
            ("cashier", "cashbook.manage"),
            ("cashier", "partners.manage"),
            ("warehouse", "cashbook.manage"),
            ("warehouse", "partners.manage"),
            ("accountant", "cashbook.manage"),
            ("accountant", "partners.manage"),
        ]:
            cur.execute("""
                INSERT INTO role_permissions (role, perm_key, allowed) VALUES (?, ?, 1)
                ON CONFLICT(role, perm_key) DO UPDATE SET allowed = 1
            """, (role, key))
        cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('migration_rbac_cashbook_partners', '1')")

    # Migration 2026-10-02: quyen xem gia von (inventory.view_cost) - accountant/warehouse duoc xem, cashier/staff khong
    cur.execute("SELECT value FROM settings WHERE key = 'migration_rbac_view_cost'")
    if not cur.fetchone():
        for role, allowed in [("accountant", 1), ("warehouse", 1), ("cashier", 0), ("staff", 0)]:
            cur.execute("""
                INSERT INTO role_permissions (role, perm_key, allowed) VALUES (?, 'inventory.view_cost', ?)
                ON CONFLICT(role, perm_key) DO UPDATE SET allowed = excluded.allowed
            """, (role, allowed))
        cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('migration_rbac_view_cost', '1')")

    # 9b2. Quy doi don vi tinh theo tung mat hang (1 Thung = 16 Chai, moi mat hang mot ti le rieng)
    # Don vi co ban KHONG luu o day: van la products.unit / ingredients.unit voi ratio = 1
    cur.execute('''
    CREATE TABLE IF NOT EXISTS item_units (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_type TEXT NOT NULL DEFAULT 'product',   -- 'product' hoac 'ingredient'
        item_id INTEGER NOT NULL,
        unit_name TEXT NOT NULL,                     -- 'Thung', 'Loc'...
        ratio REAL NOT NULL DEFAULT 1,               -- so don vi co ban trong 1 don vi nay
        sell_price REAL DEFAULT 0,                   -- 0 = tu tinh ratio * gia base
        is_default_sale INTEGER DEFAULT 0,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(item_type, item_id, unit_name)
    )''')
    cur.execute("CREATE INDEX IF NOT EXISTS idx_item_units_item ON item_units(item_type, item_id)")

    # Ghi vet he so quy doi tai thoi diem giao dich (sua ratio sau nay khong lam sai lech don cu)
    for tbl in ("purchase_items", "order_items"):
        cur.execute(f"PRAGMA table_info({tbl})")
        cols = [c[1] for c in cur.fetchall()]
        if cols and 'unit_ratio' not in cols:
            cur.execute(f"ALTER TABLE {tbl} ADD COLUMN unit_ratio REAL DEFAULT 1")
        if cols and 'unit' not in cols:
            cur.execute(f"ALTER TABLE {tbl} ADD COLUMN unit TEXT")

    # 9c. Bat/tat module theo he thong (an tab cho MOI role khi tat)
    DEFAULT_MODULES = {"module_oem": "1", "module_pet_services": "1", "module_price_lists": "1", "module_hotel": "1", "module_marketplace": "1"}
    for key, val in DEFAULT_MODULES.items():
        cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (key, val))

    # 9d. Chong brute-force dang nhap
    cur.execute('''
    CREATE TABLE IF NOT EXISTS login_attempts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL,
        ip TEXT,
        success INTEGER NOT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')
    cur.execute("CREATE INDEX IF NOT EXISTS idx_login_attempts_user_time ON login_attempts(username, created_at)")

    # 9d2. Quyen rieng theo TUNG nhan vien - override quyen mac dinh cua role (NULL = dung theo role)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS staff_permissions (
        staff_id INTEGER NOT NULL,
        perm_key TEXT NOT NULL,
        allowed INTEGER NOT NULL,
        PRIMARY KEY (staff_id, perm_key),
        FOREIGN KEY(staff_id) REFERENCES staff(id) ON DELETE CASCADE
    )''')

    # 9d3. Log hoat dong: ghi lai thao tac cua tung account, giu 30 ngay
    cur.execute('''
    CREATE TABLE IF NOT EXISTS activity_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        staff_id INTEGER,
        staff_name TEXT,
        role TEXT,
        action TEXT NOT NULL,
        method TEXT,
        path TEXT,
        ip TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')
    cur.execute("CREATE INDEX IF NOT EXISTS idx_activity_log_staff_time ON activity_log(staff_id, created_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_activity_log_time ON activity_log(created_at)")

    # 9e. Luu giao dien hoa don dang go do (chong mat khi tat may / mat dien)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS draft_orders (
        staff_id INTEGER PRIMARY KEY,
        data TEXT NOT NULL,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')

    # Template K80 mac dinh
    default_template = '''
<div style="font-family: monospace; width: 72mm; margin: 0 auto; padding: 5px; font-size: 12px; line-height: 1.4; color: #000;">
    <div style="text-align: center; margin-bottom: 10px;">
        <h2 style="margin: 0; font-size: 16px; font-weight: bold;">{{ten_cua_hang}}</h2>
        <p style="margin: 2px 0;">Đ/C: {{dia_chi}}</p>
        <p style="margin: 2px 0;">SĐT: {{so_dien_thoai}}</p>
        <h3 style="margin: 8px 0 3px 0; font-size: 14px; text-transform: uppercase;">HÓA ĐƠN BÁN HÀNG</h3>
        <p style="margin: 0; font-size: 11px;">Mã ĐH: {{ma_hoa_don}}</p>
        <p style="margin: 0; font-size: 11px;">Ngày: {{ngay_gio}}</p>
    </div>
    
    <div style="border-top: 1px dashed #000; border-bottom: 1px dashed #000; padding: 4px 0; margin-bottom: 6px; font-size: 11px;">
        <div>Thu ngân: {{thu_ngan}}</div>
        <div>Khách hàng: {{ten_khach}} ({{sdt_khach}})</div>
    </div>

    <table style="width: 100%; border-collapse: collapse; font-size: 11px; margin-bottom: 8px;">
        <thead>
            <tr style="border-bottom: 1px dashed #000;">
                <th style="text-align: left; padding: 2px 0;">Tên món</th>
                <th style="text-align: center; width: 25px;">SL</th>
                <th style="text-align: right; width: 55px;">Đ.Giá</th>
                <th style="text-align: right; width: 60px;">T.Tiền</th>
            </tr>
        </thead>
        <tbody>
            {{#danh_sach_hang}}
            <tr>
                <td style="padding: 3px 0;" colspan="4">
                    <strong>{{ten_hang}}</strong>
                </td>
            </tr>
            <tr style="border-bottom: 0.5px dotted #ccc;">
                <td></td>
                <td style="text-align: center;">{{so_luong}}</td>
                <td style="text-align: right;">{{don_gia}}</td>
                <td style="text-align: right;">{{thanh_tien}}</td>
            </tr>
            {{/danh_sach_hang}}
        </tbody>
    </table>

    <div style="border-top: 1px dashed #000; padding-top: 5px; font-size: 11px;">
        <div style="display: flex; justify-content: space-between;">
            <span>Tổng tiền hàng:</span>
            <span>{{tong_tien}}</span>
        </div>
        <div style="display: flex; justify-content: space-between;">
            <span>Chiết khấu:</span>
            <span>{{giam_gia}}</span>
        </div>
        <div style="display: flex; justify-content: space-between; font-weight: bold; font-size: 13px; margin: 3px 0;">
            <span>KHÁCH PHẢI TRẢ:</span>
            <span>{{phai_tra}}</span>
        </div>
        <div style="display: flex; justify-content: space-between;">
            <span>Tiền khách đưa:</span>
            <span>{{khach_tra}}</span>
        </div>
        <div style="display: flex; justify-content: space-between;">
            <span>Tiền thừa / Nợ:</span>
            <span>{{con_no}}</span>
        </div>
    </div>

    <div style="text-align: center; margin-top: 15px; border-top: 1px dashed #000; padding-top: 8px; font-size: 11px;">
        <p style="margin: 0; font-style: italic;">{{loi_cam_on}}</p>
        <p style="margin: 2px 0; font-size: 10px;">(Hóa đơn xuất từ POS Offline)</p>
    </div>
</div>
'''.strip()

    default_blocks_config = '''
{
  "width": "72mm",
  "border_style": "dashed",
  "header_blocks": [
    {"id": "logo", "name": "Logo cửa hàng", "enabled": true, "align": "center", "size": "max-h-12"},
    {"id": "shop_name", "name": "Tên cửa hàng", "enabled": true, "align": "center", "size": "16px", "bold": true},
    {"id": "shop_address", "name": "Địa chỉ", "enabled": true, "align": "center", "size": "11px", "bold": false},
    {"id": "shop_phone", "name": "Số điện thoại", "enabled": true, "align": "center", "size": "11px", "bold": false},
    {"id": "title", "name": "Tiêu đề (HÓA ĐƠN BÁN HÀNG)", "enabled": true, "align": "center", "size": "14px", "bold": true},
    {"id": "order_code", "name": "Mã hóa đơn", "enabled": true, "align": "center", "size": "11px", "bold": false},
    {"id": "datetime", "name": "Ngày lập đơn", "enabled": true, "align": "center", "size": "11px", "bold": false},
    {"id": "staff", "name": "Thu ngân bán hàng", "enabled": true, "align": "left", "size": "11px", "bold": false},
    {"id": "customer", "name": "Tên khách hàng", "enabled": true, "align": "left", "size": "11px", "bold": false},
    {"id": "customer_phone", "name": "SĐT khách hàng", "enabled": false, "align": "left", "size": "11px", "bold": false}
  ],
  "table_columns": {
    "product_name": true,
    "quantity": true,
    "price": true,
    "subtotal": true
  },
  "summary_blocks": [
    {"id": "total", "name": "Tổng tiền hàng", "enabled": true, "bold": false},
    {"id": "discount", "name": "Giảm giá", "enabled": true, "bold": false},
    {"id": "final", "name": "Khách phải trả", "enabled": true, "bold": true, "size": "13px"},
    {"id": "paid", "name": "Tiền khách đưa", "enabled": true, "bold": false},
    {"id": "debt", "name": "Tiền thừa / Nợ lại", "enabled": true, "bold": false}
  ],
  "footer_blocks": [
    {"id": "qr", "name": "Mã QR thanh toán", "enabled": true, "align": "center", "size": "140px"},
    {"id": "footer_msg", "name": "Lời cảm ơn chân trang", "enabled": true, "align": "center", "size": "11px", "italic": true}
  ]
}
'''.strip()

    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('print_blocks_config', ?)", (default_blocks_config,))
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('print_template', ?)", (default_template,))

    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('shop_name', 'CỬA HÀNG THỜI TRANG & DỊCH VỤ')")
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('shop_address', '123 Đường ABC, Quận 1, TP.HCM')")
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('shop_phone', '0909.123.456')")
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('shop_footer', 'Cảm ơn quý khách và hẹn gặp lại!')")
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('shop_bank_code', 'MB')")
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('shop_bank_account', '')")
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('shop_bank_owner', '')")
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('shop_qr_mode', 'vietqr')") # vietqr hoac static
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('shop_qr_image', '')") # base64
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('shop_logo', '')") # base64
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('print_width', '72mm')")
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('print_padding', '5px')")

    # 12. Combo sản phẩm (A + B = combo)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS combos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        name TEXT NOT NULL,
        sell_price REAL DEFAULT 0,
        discount_percent REAL DEFAULT 0,
        is_active INTEGER DEFAULT 1,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS combo_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        combo_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        quantity REAL NOT NULL,
        price_at_time REAL DEFAULT 0,
        FOREIGN KEY(combo_id) REFERENCES combos(id) ON DELETE CASCADE,
        FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE RESTRICT,
        UNIQUE(combo_id, product_id)
    )''')

    # 10. Bảng giá sản phẩm
    cur.execute('''
    CREATE TABLE IF NOT EXISTS price_lists (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        name TEXT NOT NULL,
        description TEXT DEFAULT '',
        is_active INTEGER DEFAULT 1,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS product_price_list (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER NOT NULL,
        price_list_id INTEGER NOT NULL,
        price REAL NOT NULL DEFAULT 0,
        min_qty REAL DEFAULT 1,
        discount_percent REAL DEFAULT 0,
        FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE,
        FOREIGN KEY(price_list_id) REFERENCES price_lists(id) ON DELETE CASCADE,
        UNIQUE(product_id, price_list_id)
    )''')

    # 11. Phân loại khách hàng
    cur.execute('''
    CREATE TABLE IF NOT EXISTS customer_segments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        name TEXT NOT NULL,
        discount_percent REAL DEFAULT 0,
        priority INTEGER DEFAULT 0,
        min_points INTEGER DEFAULT 0,
        allow_points INTEGER DEFAULT 1,
        price_list_id INTEGER DEFAULT NULL,
        is_active INTEGER DEFAULT 1,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')

    # Migration: thêm column segment_id, points, spa_wallet_balance vào contacts nếu chưa có
    cur.execute("PRAGMA table_info(contacts)")
    contact_cols = [c[1] for c in cur.fetchall()]
    if "segment_id" not in contact_cols:
        cur.execute("ALTER TABLE contacts ADD COLUMN segment_id INTEGER DEFAULT NULL")
    if "points" not in contact_cols:
        cur.execute("ALTER TABLE contacts ADD COLUMN points INTEGER DEFAULT 0")
    if "spa_wallet_balance" not in contact_cols:
        cur.execute("ALTER TABLE contacts ADD COLUMN spa_wallet_balance REAL DEFAULT 0")

    # Migration: thêm column spa_wallet_deduction vào orders nếu chưa có
    cur.execute("PRAGMA table_info(orders)")
    order_cols = [c[1] for c in cur.fetchall()]
    if "spa_wallet_deduction" not in order_cols:
        cur.execute("ALTER TABLE orders ADD COLUMN spa_wallet_deduction REAL DEFAULT 0")
    if "shipping_fee" not in order_cols:
        cur.execute("ALTER TABLE orders ADD COLUMN shipping_fee REAL DEFAULT 0")
    if "points_earned" not in order_cols:
        cur.execute("ALTER TABLE orders ADD COLUMN points_earned INTEGER DEFAULT 0")

    # Migration: thêm column is_oem và supplier_id vào warehouses nếu chưa có
    cur.execute("PRAGMA table_info(warehouses)")
    wh_cols = [c[1] for c in cur.fetchall()]
    if "is_oem" not in wh_cols:
        cur.execute("ALTER TABLE warehouses ADD COLUMN is_oem INTEGER DEFAULT 0")
    if "supplier_id" not in wh_cols:
        cur.execute("ALTER TABLE warehouses ADD COLUMN supplier_id INTEGER DEFAULT NULL")

    # Migration: thêm column fund_source vào cashbook nếu chưa có ('COMPANY' hoặc 'PERSONAL')
    cur.execute("PRAGMA table_info(cashbook)")
    cb_cols = [c[1] for c in cur.fetchall()]
    if "fund_source" not in cb_cols:
        cur.execute("ALTER TABLE cashbook ADD COLUMN fund_source TEXT DEFAULT 'COMPANY'")

    # Migration: thêm column min_points, allow_points, price_list_id vào customer_segments nếu chưa có
    cur.execute("PRAGMA table_info(customer_segments)")
    seg_cols = [c[1] for c in cur.fetchall()]
    if "min_points" not in seg_cols:
        cur.execute("ALTER TABLE customer_segments ADD COLUMN min_points INTEGER DEFAULT 0")
    if "allow_points" not in seg_cols:
        cur.execute("ALTER TABLE customer_segments ADD COLUMN allow_points INTEGER DEFAULT 1")
    if "price_list_id" not in seg_cols:
        cur.execute("ALTER TABLE customer_segments ADD COLUMN price_list_id INTEGER DEFAULT NULL")

    # Migration: thêm column fund_source vào purchases nếu chưa có
    cur.execute("PRAGMA table_info(purchases)")
    po_cols = [c[1] for c in cur.fetchall()]
    if "fund_source" not in po_cols:
        cur.execute("ALTER TABLE purchases ADD COLUMN fund_source TEXT DEFAULT 'PERSONAL'")

    # Migration: thêm column actual_quantity vào purchase_items nếu chưa có
    cur.execute("PRAGMA table_info(purchase_items)")
    poi_cols = [c[1] for c in cur.fetchall()]
    if "actual_quantity" not in poi_cols:
        cur.execute("ALTER TABLE purchase_items ADD COLUMN actual_quantity REAL DEFAULT NULL")

    # 12. Hồ sơ Thú Cưng (1 Khách Hàng - Nhiều Thú Cưng)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS pets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        customer_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        species TEXT DEFAULT 'Chó',
        breed TEXT DEFAULT '',
        color TEXT DEFAULT '',
        weight REAL DEFAULT 0,
        note TEXT DEFAULT '',
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(customer_id) REFERENCES contacts(id) ON DELETE CASCADE
    )''')

    # 12.1 Phiếu Dịch Vụ & Lịch Hẹn Thú Cưng
    cur.execute('''
    CREATE TABLE IF NOT EXISTS pet_service_tickets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        customer_id INTEGER NOT NULL,
        pet_id INTEGER,
        service_type TEXT NOT NULL,
        appointment_time TEXT,
        has_transport INTEGER DEFAULT 0,
        transport_address TEXT DEFAULT '',
        price REAL DEFAULT 0,
        status TEXT DEFAULT 'pending',
        note TEXT DEFAULT '',
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(customer_id) REFERENCES contacts(id) ON DELETE CASCADE,
        FOREIGN KEY(pet_id) REFERENCES pets(id) ON DELETE SET NULL
    )''')

    cur.execute("PRAGMA table_info(pet_service_tickets)")
    ticket_cols = [c[1] for c in cur.fetchall()]
    if 'batch_code' not in ticket_cols:
        cur.execute("ALTER TABLE pet_service_tickets ADD COLUMN batch_code TEXT DEFAULT ''")
    if 'deposit_amount' not in ticket_cols:
        cur.execute("ALTER TABLE pet_service_tickets ADD COLUMN deposit_amount REAL DEFAULT 0.0")
    if 'spa_wallet_deduction' not in ticket_cols:
        cur.execute("ALTER TABLE pet_service_tickets ADD COLUMN spa_wallet_deduction REAL DEFAULT 0.0")
    if 'account_id' not in ticket_cols:
        cur.execute("ALTER TABLE pet_service_tickets ADD COLUMN account_id INTEGER")
    if 'deposit_account_id' not in ticket_cols:
        cur.execute("ALTER TABLE pet_service_tickets ADD COLUMN deposit_account_id INTEGER")
    if 'remainder_method' not in ticket_cols:
        cur.execute("ALTER TABLE pet_service_tickets ADD COLUMN remainder_method TEXT")
    if 'original_service_type' not in ticket_cols:
        cur.execute("ALTER TABLE pet_service_tickets ADD COLUMN original_service_type TEXT DEFAULT ''")
    if 'original_price' not in ticket_cols:
        cur.execute("ALTER TABLE pet_service_tickets ADD COLUMN original_price REAL DEFAULT 0.0")
    if 'service_change_reason' not in ticket_cols:
        cur.execute("ALTER TABLE pet_service_tickets ADD COLUMN service_change_reason TEXT DEFAULT ''")
    if 'service_changed_at' not in ticket_cols:
        cur.execute("ALTER TABLE pet_service_tickets ADD COLUMN service_changed_at TEXT DEFAULT ''")
    if 'payment_status' not in ticket_cols:
        cur.execute("ALTER TABLE pet_service_tickets ADD COLUMN payment_status TEXT DEFAULT 'unpaid'")
    # Danh sach dich vu chi tiet (JSON) - routers/partners.py, services/commission.py, xuat Excel don/bao cao
    # deu doc cot nay nhung truoc day init_db khong tao -> database moi bi loi "no such column".
    if 'services_json' not in ticket_cols:
        cur.execute("ALTER TABLE pet_service_tickets ADD COLUMN services_json TEXT DEFAULT '[]'")
    # Cac cot mo rong bang Spa (routers/partners.py PetServiceCreate) - truoc day chi co tren DB cu cua tiem,
    # database moi (va ban Cloudflare) thieu -> loi "no such column" + mat du lieu khi chuyen DB.
    _spa_ext_cols = [
        ("ticket_number", "INTEGER"), ("ticket_date", "TEXT"), ("dye_package", "TEXT DEFAULT ''"),
        ("weight_at_service", "REAL"), ("shaving_feet", "TEXT DEFAULT 'Không cạo bàn'"),
        ("customer_request", "TEXT DEFAULT ''"), ("accessories", "TEXT DEFAULT ''"),
        ("payment_method", "TEXT DEFAULT ''"), ("call_status", "TEXT DEFAULT 'Chưa gọi'"),
        ("received_time", "TEXT DEFAULT ''"), ("arrival_method", "TEXT DEFAULT 'Khách chở tới'"),
        ("checkout_time", "TEXT DEFAULT ''"), ("return_method", "TEXT DEFAULT 'Khách đón'"),
        ("staff_receiver", "TEXT DEFAULT ''"), ("staff_worker_1", "TEXT DEFAULT ''"),
        ("staff_worker_2", "TEXT DEFAULT ''"), ("staff_cutter", "TEXT DEFAULT ''"), ("staff_dyer", "TEXT DEFAULT ''"),
        ("surcharge", "REAL DEFAULT 0.0"), ("art_cutting_fee", "REAL DEFAULT 0.0"),
        ("teeth_cleaning", "REAL DEFAULT 0.0"), ("shipping_fee", "REAL DEFAULT 0.0"),
        ("tip_amount", "REAL DEFAULT 0.0"), ("send_to_hotel", "INTEGER DEFAULT 0"),
    ]
    for _col, _typ in _spa_ext_cols:
        if _col not in ticket_cols:
            cur.execute(f"ALTER TABLE pet_service_tickets ADD COLUMN {_col} {_typ}")

    cur.execute("CREATE INDEX IF NOT EXISTS idx_pet_service_tickets_cust ON pet_service_tickets(customer_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_pet_service_tickets_created ON pet_service_tickets(created_at DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_pet_service_tickets_created_status ON pet_service_tickets(created_at, payment_status, status)")

    # 13. Phân hệ Gia Công OEM
    cur.execute('''
    CREATE TABLE IF NOT EXISTS oem_orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        partner_id INTEGER NOT NULL,
        target_type TEXT DEFAULT 'product', -- 'product' hoac 'ingredient'
        oem_warehouse_id INTEGER DEFAULT 1,
        dest_warehouse_id INTEGER DEFAULT 1,
        status TEXT DEFAULT 'DRAFT',
        expected_delivery_date TEXT,
        fund_source TEXT DEFAULT 'COMPANY',
        vat_percent REAL DEFAULT 8.0,
        discount_percent REAL DEFAULT 0.0,
        deposit_amount REAL DEFAULT 0.0,
        deposit_date TEXT,
        total_raw_amount REAL DEFAULT 0.0,
        total_final_amount REAL DEFAULT 0.0,
        remaining_payment REAL DEFAULT 0.0,
        payment_status TEXT DEFAULT 'UNPAID',
        note TEXT DEFAULT '',
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(partner_id) REFERENCES contacts(id)
    )''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS oem_order_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        item_type TEXT DEFAULT 'product', -- 'product' hoac 'ingredient'
        product_id INTEGER,
        ingredient_id INTEGER,
        ordered_qty REAL NOT NULL DEFAULT 0,
        received_qty REAL NOT NULL DEFAULT 0,
        unit_price REAL NOT NULL DEFAULT 0,
        final_unit_cost REAL NOT NULL DEFAULT 0,
        full_cost_per_unit REAL NOT NULL DEFAULT 0,
        FOREIGN KEY(order_id) REFERENCES oem_orders(id) ON DELETE CASCADE,
        FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE RESTRICT,
        FOREIGN KEY(ingredient_id) REFERENCES ingredients(id) ON DELETE RESTRICT
    )''')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_oem_order_items_prod ON oem_order_items(product_id)')

    # 13.1. Định lượng phôi cho nguyên liệu gia công (BOM nguyên liệu)
    cur.execute('''
    CREATE TABLE IF NOT EXISTS ingredient_bom (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        parent_ingredient_id INTEGER NOT NULL,
        child_ingredient_id INTEGER NOT NULL,
        quantity REAL NOT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(parent_ingredient_id) REFERENCES ingredients(id) ON DELETE CASCADE,
        FOREIGN KEY(child_ingredient_id) REFERENCES ingredients(id) ON DELETE RESTRICT,
        UNIQUE(parent_ingredient_id, child_ingredient_id)
    )''')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_ingredient_bom_parent ON ingredient_bom(parent_ingredient_id)')

    # 14. Gói Topup Ví Spa định sẵn
    cur.execute('''
    CREATE TABLE IF NOT EXISTS topup_packages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        pay_amount REAL NOT NULL,
        receive_amount REAL NOT NULL,
        is_active INTEGER DEFAULT 1,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')

    # 15. Lịch sử giao dịch ví Topup Spa
    cur.execute('''
    CREATE TABLE IF NOT EXISTS spa_wallet_transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        contact_id INTEGER NOT NULL,
        order_id INTEGER,
        package_id INTEGER,
        type TEXT NOT NULL CHECK(type IN ('topup', 'spend', 'refund', 'adjust')),
        amount REAL NOT NULL,
        balance_before REAL NOT NULL,
        balance_after REAL NOT NULL,
        points_earned INTEGER DEFAULT 0,
        note TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(contact_id) REFERENCES contacts(id) ON DELETE CASCADE,
        FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE SET NULL,
        FOREIGN KEY(package_id) REFERENCES topup_packages(id) ON DELETE SET NULL
    )''')

    # Migration: thêm column points_earned vào spa_wallet_transactions nếu chưa có
    cur.execute("PRAGMA table_info(spa_wallet_transactions)")
    tx_cols = [c[1] for c in cur.fetchall()]
    if "points_earned" not in tx_cols:
        cur.execute("ALTER TABLE spa_wallet_transactions ADD COLUMN points_earned INTEGER DEFAULT 0")

    # Migration: mở CHECK type cho 'adjust' (owner/admin chỉnh số dư ví) — SQLite phải dựng lại bảng
    old_check = "CHECK(type IN ('topup', 'spend', 'refund'))"
    cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='spa_wallet_transactions'")
    row = cur.fetchone()
    if row and old_check in row[0]:
        cur.connection.commit()  # PRAGMA foreign_keys không đổi được trong transaction
        cur.execute("PRAGMA foreign_keys = OFF")
        new_sql = row[0].replace(old_check, "CHECK(type IN ('topup', 'spend', 'refund', 'adjust'))")
        cur.execute(new_sql.replace("CREATE TABLE spa_wallet_transactions", "CREATE TABLE spa_wallet_transactions_new", 1))
        cur.execute("INSERT INTO spa_wallet_transactions_new SELECT * FROM spa_wallet_transactions")
        cur.execute("DROP TABLE spa_wallet_transactions")
        cur.execute("ALTER TABLE spa_wallet_transactions_new RENAME TO spa_wallet_transactions")
        cur.connection.commit()
        cur.execute("PRAGMA foreign_keys = ON")

    # 16. Khuyến mãi & Chi tiết giảm giá theo sản phẩm
    cur.execute('''
    CREATE TABLE IF NOT EXISTS promotions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE,
        name TEXT NOT NULL,
        type TEXT DEFAULT 'discount', -- 'discount' hoac 'buy_x_get_y'
        start_date DATE,
        end_date DATE,
        is_active INTEGER DEFAULT 1,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS promotion_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        promotion_id INTEGER NOT NULL,
        product_id INTEGER,
        target_type TEXT NOT NULL DEFAULT 'product',
        service_name TEXT,
        spa_category TEXT,
        discount_type TEXT NOT NULL CHECK(discount_type IN ('pct', 'fixed')),
        discount_val REAL NOT NULL,
        buy_qty REAL DEFAULT 1,
        gift_product_id INTEGER,
        gift_qty REAL DEFAULT 1,
        is_multiply INTEGER DEFAULT 1,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(promotion_id) REFERENCES promotions(id) ON DELETE CASCADE,
        FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE,
        FOREIGN KEY(gift_product_id) REFERENCES products(id) ON DELETE SET NULL
    )''')

    # Migration for promotions & promotion_items new columns
    for _col in [
        "ALTER TABLE promotions ADD COLUMN type TEXT DEFAULT 'discount'",
        "ALTER TABLE promotion_items ADD COLUMN target_type TEXT NOT NULL DEFAULT 'product'",
        "ALTER TABLE promotion_items ADD COLUMN service_name TEXT",
        "ALTER TABLE promotion_items ADD COLUMN spa_category TEXT",
        "ALTER TABLE promotion_items ADD COLUMN buy_qty REAL DEFAULT 1",
        "ALTER TABLE promotion_items ADD COLUMN gift_product_id INTEGER",
        "ALTER TABLE promotion_items ADD COLUMN gift_qty REAL DEFAULT 1",
        "ALTER TABLE promotion_items ADD COLUMN is_multiply INTEGER DEFAULT 1",
    ]:
        try:
            cur.execute(_col)
        except Exception:
            pass

    # Nếu promotion_items đã tạo trước đó có constraint NOT NULL cho product_id, recreate table an toàn
    cur.execute("PRAGMA table_info(promotion_items)")
    pi_cols = {dict(r)["name"]: dict(r) for r in cur.fetchall()}
    if pi_cols.get("product_id", {}).get("notnull") == 1:
        cur.execute('''
        CREATE TABLE promotion_items_dg_tmp (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            promotion_id INTEGER NOT NULL,
            product_id INTEGER,
            target_type TEXT NOT NULL DEFAULT 'product',
            service_name TEXT,
            spa_category TEXT,
            discount_type TEXT NOT NULL CHECK(discount_type IN ('pct', 'fixed')),
            discount_val REAL NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(promotion_id) REFERENCES promotions(id) ON DELETE CASCADE,
            FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE
        )''')
        cur.execute('''
        INSERT INTO promotion_items_dg_tmp (id, promotion_id, product_id, target_type, service_name, spa_category, discount_type, discount_val, created_at)
        SELECT id, promotion_id, product_id, COALESCE(target_type, 'product'), service_name, spa_category, discount_type, discount_val, created_at
        FROM promotion_items
        ''')
        cur.execute("DROP TABLE promotion_items")
        cur.execute("ALTER TABLE promotion_items_dg_tmp RENAME TO promotion_items")

    # Bảng chiết khấu Dịch Vụ Spa theo Bảng Giá
    cur.execute('''
    CREATE TABLE IF NOT EXISTS price_list_spa_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        price_list_id INTEGER NOT NULL,
        target_type TEXT NOT NULL, -- 'service' hoặc 'category'
        service_name TEXT,
        spa_category TEXT,
        discount_percent REAL DEFAULT 0,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(price_list_id) REFERENCES price_lists(id) ON DELETE CASCADE
    )''')

    # Default data
    cur.execute("INSERT OR IGNORE INTO price_lists (code, name, description) VALUES ('PL-BANLE', 'Giá Bán Lẻ', 'Bảng giá chung (Giá bán lẻ mặc định)')")
    cur.execute("SELECT id FROM price_lists WHERE code = 'PL-BANLE'")
    banle_row = cur.fetchone()
    banle_id = banle_row[0] if banle_row else None
    cur.execute("INSERT OR IGNORE INTO customer_segments (code, name, discount_percent, priority, price_list_id, min_points, allow_points) VALUES ('LE', 'Bán lẻ', 0, 1, ?, 0, 1)", (banle_id,))
    if banle_id:
        cur.execute("UPDATE customer_segments SET price_list_id = ? WHERE code = 'LE' AND price_list_id IS NULL", (banle_id,))

    # Gói Topup Ví Spa mặc định
    cur.execute("SELECT COUNT(*) FROM topup_packages")
    if cur.fetchone()[0] == 0:
        cur.execute("INSERT INTO topup_packages (name, pay_amount, receive_amount, is_active) VALUES ('Gói Spa 500k -> 700k', 500000, 700000, 1)")
        cur.execute("INSERT INTO topup_packages (name, pay_amount, receive_amount, is_active) VALUES ('Gói Spa 1tr -> 1.5tr', 1000000, 1500000, 1)")

    # Cấu hình tỷ lệ đổi điểm thưởng
    cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('points_exchange_rate', '1000')")

    # Seed payment_accounts if empty
    cur.execute("SELECT COUNT(*) FROM payment_accounts")
    if cur.fetchone()[0] == 0:
        cur.execute("""
        INSERT INTO payment_accounts (code, name, account_type, owner_type, initial_balance, is_default)
        VALUES ('TM-POS', 'Két tiền mặt tại quầy POS', 'cash', 'COMPANY', 0, 1)
        """)
        cur.execute("""
        INSERT INTO payment_accounts (code, name, account_type, owner_type, bank_name, account_number, account_holder, initial_balance, is_default)
        VALUES ('VCB-CTY', 'Vietcombank Công Ty', 'bank', 'COMPANY', 'Vietcombank', '9988776655', 'CTY TNHH BÁN LẺ POS', 0, 0)
        """)
        cur.execute("""
        INSERT INTO payment_accounts (code, name, account_type, owner_type, bank_name, account_number, account_holder, initial_balance, is_default)
        VALUES ('MB-CANHAN', 'MB Bank Cá Nhân (Chủ Shop)', 'bank', 'PERSONAL', 'MB Bank', '0929861468', 'Bùi Thiên Phú', 0, 0)
        """)

    # Migration: loại tài khoản 'pos_card' (Máy POS thẻ) - tiền quẹt thẻ về tài khoản riêng, tách khỏi chuyển khoản
    cur.execute("SELECT value FROM settings WHERE key = 'migration_pos_card_account'")
    if not cur.fetchone():
        cur.execute("SELECT COUNT(*) FROM payment_accounts WHERE account_type = 'pos_card'")
        if cur.fetchone()[0] == 0:
            cur.execute("""
            INSERT OR IGNORE INTO payment_accounts (code, name, account_type, owner_type, initial_balance, is_default)
            VALUES ('POS-THE', 'Máy POS thẻ', 'pos_card', 'COMPANY', 0, 0)
            """)
        cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('migration_pos_card_account', '1')")

    # ── Auth migration: thêm cột username/password_hash/is_active vào staff ──
    for _col in [
        "ALTER TABLE staff ADD COLUMN username TEXT",
        "ALTER TABLE staff ADD COLUMN password_hash TEXT",
        "ALTER TABLE staff ADD COLUMN is_active INTEGER DEFAULT 1",
        "ALTER TABLE staff ADD COLUMN must_change_password INTEGER DEFAULT 0",
        "ALTER TABLE staff ADD COLUMN token_version INTEGER DEFAULT 0",
        "ALTER TABLE staff ADD COLUMN ai_api_key TEXT",
        "ALTER TABLE staff ADD COLUMN ai_model TEXT DEFAULT 'gemini-2.5-flash'",
    ]:
        try:
            cur.execute(_col)
        except Exception:
            pass  # column already exists

    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_staff_username ON staff(username)")

    # ── Bảng ca làm việc ──
    cur.execute('''
    CREATE TABLE IF NOT EXISTS shifts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cashier_id INTEGER NOT NULL REFERENCES staff(id),
        open_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        close_at DATETIME,
        status TEXT DEFAULT 'open' CHECK(status IN ('open','closed','approved')),
        opening_cash REAL DEFAULT 0,
        closing_cash REAL,
        expected_cash REAL,
        difference REAL,
        note TEXT,
        approved_by INTEGER REFERENCES staff(id),
        approved_at DATETIME
    )''')

    # ── HOTEL: Khách Sạn Thú Cưng ──
    cur.execute('''
    CREATE TABLE IF NOT EXISTS hotel_rooms (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        zone TEXT NOT NULL DEFAULT 'cat',
        room_group TEXT NOT NULL DEFAULT 'Khu Tiêu Chuẩn',
        price_per_day REAL NOT NULL DEFAULT 150000,
        price_per_hour REAL NOT NULL DEFAULT 0,
        capacity INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL DEFAULT 'available',
        description TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS hotel_bookings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL UNIQUE,
        batch_code TEXT,
        room_id INTEGER NOT NULL REFERENCES hotel_rooms(id),
        contact_id INTEGER NOT NULL REFERENCES contacts(id),
        pet_id INTEGER NOT NULL REFERENCES pets(id),
        check_in_time TIMESTAMP NOT NULL,
        expected_checkout_time TIMESTAMP NOT NULL,
        actual_checkout_time TIMESTAMP,
        daily_rate REAL NOT NULL,
        total_days REAL DEFAULT 1,
        total_amount REAL NOT NULL DEFAULT 0,
        pet_weight_at_checkin REAL DEFAULT 0,
        health_condition TEXT,
        deposit_amount REAL DEFAULT 0,
        feeding_notes TEXT,
        items_brought TEXT,
        daily_care_log TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        order_id INTEGER REFERENCES orders(id),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_hotel_bookings_created_at ON hotel_bookings(created_at)')

    # Migration thêm cột mới cho hotel_rooms, hotel_bookings và pet_service_tickets nếu bảng đã tồn tại
    for _col in [
        "ALTER TABLE hotel_rooms ADD COLUMN room_group TEXT DEFAULT 'Khu Tiêu Chuẩn'",
        "ALTER TABLE hotel_rooms ADD COLUMN price_per_hour REAL DEFAULT 0",
        "ALTER TABLE hotel_rooms ADD COLUMN capacity INTEGER DEFAULT 1",
        "ALTER TABLE hotel_bookings ADD COLUMN batch_code TEXT",
        "ALTER TABLE hotel_bookings ADD COLUMN pet_weight_at_checkin REAL DEFAULT 0",
        "ALTER TABLE hotel_bookings ADD COLUMN health_condition TEXT",
        "ALTER TABLE hotel_bookings ADD COLUMN deposit_amount REAL DEFAULT 0",
        "ALTER TABLE pet_service_tickets ADD COLUMN hotel_booking_id INTEGER REFERENCES hotel_bookings(id)",
        "ALTER TABLE pet_service_tickets ADD COLUMN target_hotel_room_id INTEGER REFERENCES hotel_rooms(id)",
    ]:
        try:
            cur.execute(_col)
        except Exception:
            pass

    cur.execute("SELECT COUNT(*) FROM hotel_rooms")
    if cur.fetchone()[0] < 10:
        rooms = [
            ("C01", "Phòng Gỗ Mèo C01", "cat", 150000, "available", "Phòng gỗ thông thoáng, có trụ cào móng"),
            ("C02", "Phòng Gỗ Mèo C02", "cat", 150000, "available", "Phòng gỗ thông thoáng, có trụ cào móng"),
            ("C03", "Phòng Gỗ Mèo C03", "cat", 150000, "available", "Phòng gỗ thông thoáng, có võng nằm"),
            ("C04", "Phòng Gỗ Mèo C04", "cat", 150000, "available", "Phòng gỗ thông thoáng, có võng nằm"),
            ("C05", "Phòng Gỗ Mèo C05", "cat", 150000, "available", "Phòng đôi cho 2 bé mèo"),
            ("C06", "Phòng Gỗ Mèo C06", "cat", 150000, "available", "Phòng đôi cho 2 bé mèo"),
            ("C07", "Phòng Gỗ Mèo C07", "cat", 150000, "available", "Tầng 2 yên tĩnh cho bé nhát người"),
            ("C08", "Phòng Gỗ Mèo C08", "cat", 150000, "available", "Tầng 2 yên tĩnh cho bé nhát người"),
            ("D01", "Chuồng Inox Chó D01", "dog_small", 180000, "available", "Dành cho cún < 7kg (Poodle, Phốc, Corgi)"),
            ("D02", "Chuồng Inox Chó D02", "dog_small", 180000, "available", "Dành cho cún < 7kg (Poodle, Phốc, Corgi)"),
            ("D03", "Chuồng Inox Chó D03", "dog_small", 180000, "available", "Dành cho cún < 7kg"),
            ("D04", "Chuồng Inox Chó D04", "dog_small", 180000, "available", "Dành cho cún < 7kg"),
            ("D05", "Chuồng Inox Chó D05", "dog_small", 220000, "available", "Dành cho cún trung bình 7 - 15kg"),
            ("D06", "Chuồng Inox Chó D06", "dog_small", 220000, "available", "Dành cho cún trung bình 7 - 15kg"),
            ("V01", "Phòng VIP Tổng Thống 01", "vip", 300000, "available", "Điều hòa 24/24, camera riêng, đồ chơi"),
            ("V02", "Phòng VIP Tổng Thống 02", "vip", 300000, "available", "Điều hòa 24/24, camera riêng, đồ chơi")
        ]
        for code, name, zone, price, status, desc in rooms:
            cur.execute("""
                INSERT OR IGNORE INTO hotel_rooms (code, name, zone, price_per_day, status, description)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (code, name, zone, price, status, desc))

    # ── Gắn shift_id vào orders và cashbook & Audit Trail ──
    for _col in [
        "ALTER TABLE orders ADD COLUMN shift_id INTEGER REFERENCES shifts(id)",
        "ALTER TABLE orders ADD COLUMN warehouse_id INTEGER DEFAULT 1",
        "ALTER TABLE orders ADD COLUMN created_by TEXT",
        "ALTER TABLE orders ADD COLUMN updated_by TEXT",
        "ALTER TABLE orders ADD COLUMN updated_at DATETIME",
        "ALTER TABLE cashbook ADD COLUMN shift_id INTEGER REFERENCES shifts(id)",
        "ALTER TABLE cashbook ADD COLUMN created_by TEXT",
        "ALTER TABLE cashbook ADD COLUMN updated_by TEXT",
        "ALTER TABLE cashbook ADD COLUMN updated_at DATETIME",
        "ALTER TABLE cashbook ADD COLUMN status TEXT DEFAULT 'active'",
        "ALTER TABLE cashbook ADD COLUMN cancelled_at DATETIME",
        "ALTER TABLE cashbook ADD COLUMN cancel_reason TEXT",
        "ALTER TABLE purchases ADD COLUMN created_by TEXT",
        "ALTER TABLE purchases ADD COLUMN updated_by TEXT",
        "ALTER TABLE purchases ADD COLUMN updated_at DATETIME",
        "ALTER TABLE purchases ADD COLUMN cancelled_at DATETIME",
        "ALTER TABLE purchases ADD COLUMN cancelled_by TEXT",
        "ALTER TABLE purchases ADD COLUMN cancel_reason TEXT",
        "ALTER TABLE oem_orders ADD COLUMN cancelled_at DATETIME",
        "ALTER TABLE oem_orders ADD COLUMN cancelled_by TEXT",
        "ALTER TABLE oem_orders ADD COLUMN cancel_reason TEXT",
        "ALTER TABLE order_returns ADD COLUMN created_by TEXT",
        "ALTER TABLE order_returns ADD COLUMN updated_by TEXT",
        "ALTER TABLE order_returns ADD COLUMN updated_at DATETIME",
        "ALTER TABLE expense_requests ADD COLUMN expense_date DATE",
        "ALTER TABLE expense_requests ADD COLUMN created_by TEXT",
        "ALTER TABLE expense_requests ADD COLUMN updated_by TEXT",
        "ALTER TABLE expense_requests ADD COLUMN updated_at DATETIME",
        "ALTER TABLE pet_service_tickets ADD COLUMN created_by TEXT",
        "ALTER TABLE pet_service_tickets ADD COLUMN updated_by TEXT",
        "ALTER TABLE pet_service_tickets ADD COLUMN updated_at DATETIME",
        "ALTER TABLE hotel_bookings ADD COLUMN created_by TEXT",
        "ALTER TABLE hotel_bookings ADD COLUMN updated_by TEXT",
        "ALTER TABLE hotel_bookings ADD COLUMN updated_at DATETIME",
        "ALTER TABLE products ADD COLUMN created_by TEXT",
        "ALTER TABLE products ADD COLUMN updated_by TEXT",
        "ALTER TABLE products ADD COLUMN updated_at DATETIME",
        "ALTER TABLE oem_orders ADD COLUMN created_by TEXT",
        "ALTER TABLE oem_orders ADD COLUMN updated_by TEXT",
        "ALTER TABLE oem_orders ADD COLUMN updated_at DATETIME",
        "ALTER TABLE oem_orders ADD COLUMN target_type TEXT DEFAULT 'product'",
        "ALTER TABLE oem_order_items ADD COLUMN item_type TEXT DEFAULT 'product'",
        "ALTER TABLE oem_order_items ADD COLUMN ingredient_id INTEGER",
        "ALTER TABLE products ADD COLUMN vat_rate REAL DEFAULT 0.0",
        "ALTER TABLE ingredients ADD COLUMN vat_rate REAL DEFAULT 0.0",
        "ALTER TABLE order_items ADD COLUMN vat_rate REAL DEFAULT 0.0",
        "ALTER TABLE order_items ADD COLUMN vat_amount REAL DEFAULT 0.0",
        "ALTER TABLE orders ADD COLUMN vat_amount REAL DEFAULT 0.0",
        "ALTER TABLE purchase_items ADD COLUMN vat_rate REAL DEFAULT 0.0",
        "ALTER TABLE purchase_items ADD COLUMN vat_amount REAL DEFAULT 0.0",
        "ALTER TABLE oem_order_items ADD COLUMN vat_rate REAL DEFAULT 8.0",
        "ALTER TABLE oem_order_items ADD COLUMN vat_amount REAL DEFAULT 0.0",
        "ALTER TABLE oem_orders ADD COLUMN vat_amount REAL DEFAULT 0.0",
        "ALTER TABLE products ADD COLUMN requires_bom INTEGER DEFAULT NULL",
        "ALTER TABLE price_history ADD COLUMN vat_rate REAL DEFAULT 0.0",
    ]:
        try:
            cur.execute(_col)
        except Exception:
            pass

    try:
        cur.execute("""
            UPDATE products 
            SET requires_bom = 1 
            WHERE requires_bom IS NULL AND (
                id IN (SELECT DISTINCT product_id FROM product_bom)
                OR id IN (SELECT DISTINCT product_id FROM oem_order_items WHERE product_id IS NOT NULL)
            )
        """)
    except Exception:
        pass

    # Nới lỏng ràng buộc NOT NULL của product_id trong oem_order_items nếu cần
    cur.execute("PRAGMA table_info(oem_order_items)")
    for col in cur.fetchall():
        if col[1] == "product_id" and col[3] == 1: # notnull == 1
            # Cần recreate bảng để cho phép product_id NULL
            cur.execute("""
                CREATE TABLE oem_order_items_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id INTEGER NOT NULL,
                    item_type TEXT DEFAULT 'product',
                    product_id INTEGER,
                    ingredient_id INTEGER,
                    ordered_qty REAL NOT NULL DEFAULT 0,
                    received_qty REAL NOT NULL DEFAULT 0,
                    unit_price REAL NOT NULL DEFAULT 0,
                    final_unit_cost REAL NOT NULL DEFAULT 0,
                    full_cost_per_unit REAL NOT NULL DEFAULT 0,
                    FOREIGN KEY(order_id) REFERENCES oem_orders(id) ON DELETE CASCADE,
                    FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE RESTRICT,
                    FOREIGN KEY(ingredient_id) REFERENCES ingredients(id) ON DELETE RESTRICT
                )
            """)
            cur.execute("""
                INSERT INTO oem_order_items_new (id, order_id, item_type, product_id, ingredient_id, ordered_qty, received_qty, unit_price, final_unit_cost, full_cost_per_unit)
                SELECT id, order_id, COALESCE(item_type, 'product'), product_id, ingredient_id, ordered_qty, received_qty, unit_price, final_unit_cost, full_cost_per_unit
                FROM oem_order_items
            """)
            cur.execute("DROP TABLE oem_order_items")
            cur.execute("ALTER TABLE oem_order_items_new RENAME TO oem_order_items")
            break
    from passlib.context import CryptContext
    _pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")

    # Mat khau admin ban dau: may tiem giu "admin123" nhu cu. Tren Cloudflare (mo ra internet) KHONG dung
    # mat khau doan duoc: lay tu bien bi mat POS_ADMIN_INITIAL_PASSWORD, khong co thi sinh ngau nhien.
    _initial_pw = os.environ.get("POS_ADMIN_INITIAL_PASSWORD") or ""
    if not _initial_pw:
        if os.environ.get("POS_RUNTIME") == "cloudflare":
            import secrets as _secrets
            _initial_pw = _secrets.token_urlsafe(24)
        else:
            _initial_pw = "admin123"
    cur.execute("SELECT COUNT(*) FROM staff WHERE username='admin'")
    if cur.fetchone()[0] == 0:
        cur.execute("SELECT id FROM staff WHERE role='admin' OR role='owner' LIMIT 1")
        _existing = cur.fetchone()
        if _existing:
            cur.execute(
                "UPDATE staff SET username=?, password_hash=?, is_active=1 WHERE id=?",
                ("admin", _pwd_ctx.hash(_initial_pw), _existing[0])
            )
        else:
            cur.execute(
                "INSERT INTO staff (name, username, password_hash, role, is_active, commission_rate) VALUES (?,?,?,?,1,0.0)",
                ("Quản Lý", "admin", _pwd_ctx.hash(_initial_pw), "owner")
            )

    # Tao tai khoan mac dinh neu chua co
    cur.execute("SELECT COUNT(*) FROM staff WHERE username IS NOT NULL")
    if cur.fetchone()[0] == 0:
        cur.execute("INSERT INTO staff (name, phone, role, commission_rate) VALUES ('Quản Lý', '0900000000', 'admin', 5.0)")
        cur.execute("INSERT INTO contacts (type, name, phone) VALUES ('customer', 'Khách lẻ', '')")
        # San pham mau
        cur.execute("INSERT INTO products (code, name, type, cost_price, sell_price, stock, unit) VALUES ('SP01', 'Áo Thun Basic', 'product', 50000, 120000, 50, 'cái')")
        cur.execute("INSERT INTO products (code, name, type, cost_price, sell_price, stock, unit) VALUES ('DV01', 'In logo theo yêu cầu', 'service', 0, 30000, 999, 'lần')")
        cur.execute("INSERT INTO products (code, name, type, cost_price, sell_price, stock, unit) VALUES ('NL01', 'Vải cotton trắng', 'material', 25000, 0, 100, 'mét')")
        cur.execute("INSERT INTO products (code, name, type, cost_price, sell_price, stock, unit) VALUES ('TP01', 'Áo thun tự sản xuất', 'product', 0, 150000, 0, 'cái')")
        # BOM: 1 Áo thun tự sản xuất cần 1.5 mét vải
        cur.execute("INSERT INTO bom (product_id, material_id, quantity) VALUES (4, 3, 1.5)")

    # Không tự gộp đối tác trùng tên khi khởi động: KH/NCC được phép trùng tên, chỉ chặn trùng SĐT.
    # Gộp thủ công khi cần: scripts/deduplicate_contacts.py

    # Đã bỏ tính năng Bot Telegram (thay bằng Web Push) -> dọn sạch 2 bảng cũ, không còn code nào đọc tới
    try:
        cur.execute("DROP TABLE IF EXISTS telegram_admins")
        cur.execute("DROP TABLE IF EXISTS telegram_admin_requests")
    except Exception:
        pass

    # Dọn nợ tồn, số đã trả và phiếu chi cũ còn active trên các đơn đã hủy (dữ liệu trước bản vá) + đồng bộ contacts.debt
    try:
        cur.execute("UPDATE purchases SET debt_amount = 0, paid_amount = 0 WHERE LOWER(COALESCE(status, '')) = 'cancelled' AND (COALESCE(debt_amount, 0) != 0 OR COALESCE(paid_amount, 0) != 0)")
        cur.execute("UPDATE oem_orders SET remaining_payment = 0, deposit_amount = 0, payment_status = 'UNPAID' WHERE UPPER(COALESCE(status, '')) = 'CANCELLED' AND (COALESCE(remaining_payment, 0) != 0 OR COALESCE(deposit_amount, 0) != 0)")
        cur.execute("""
            UPDATE cashbook
            SET status = 'cancelled',
                cancelled_at = COALESCE(cancelled_at, CURRENT_TIMESTAMP),
                cancel_reason = COALESCE(cancel_reason, 'Đồng bộ hủy theo đơn đã hủy'),
                note = COALESCE(note, '') || ' (Đã hủy theo đơn)'
            WHERE COALESCE(status, 'active') != 'cancelled'
              AND (
                  (ref_type = 'purchase' AND ref_id IN (SELECT id FROM purchases WHERE LOWER(COALESCE(status, '')) = 'cancelled'))
                  OR (ref_type = 'oem_order' AND ref_id IN (SELECT id FROM oem_orders WHERE UPPER(COALESCE(status, '')) = 'CANCELLED'))
              )
        """)
        cur.execute("""
            UPDATE contacts 
            SET debt = ROUND(
                COALESCE(initial_debt_company, 0) + COALESCE(initial_debt_personal, 0) +
                COALESCE((SELECT SUM(debt_amount) FROM purchases WHERE supplier_id = contacts.id AND LOWER(COALESCE(status, '')) NOT IN ('cancelled', 'draft') AND COALESCE(debt_amount, 0) > 0), 0) +
                COALESCE((SELECT SUM(remaining_payment) FROM oem_orders WHERE partner_id = contacts.id AND UPPER(COALESCE(status, '')) NOT IN ('CANCELLED', 'DRAFT') AND COALESCE(remaining_payment, 0) > 0), 0),
                2
            )
            WHERE type = 'supplier'
        """)
    except Exception:
        pass

    # ── Phân Hệ Bán Hàng Sàn TMĐT (Shopee & TikTok Shop) ──
    cur.execute("""
    CREATE TABLE IF NOT EXISTS marketplace_accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT NOT NULL,
        shop_name TEXT NOT NULL,
        cookies TEXT,
        extra_config TEXT,
        is_active INTEGER DEFAULT 1,
        last_sync_at DATETIME,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS marketplace_orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT NOT NULL,
        account_id INTEGER,
        order_sn TEXT NOT NULL,
        order_status TEXT NOT NULL,
        order_date DATETIME NOT NULL,
        total_amount REAL DEFAULT 0,
        shipping_fee REAL DEFAULT 0,
        fee_fixed REAL DEFAULT 0,
        fee_service REAL DEFAULT 0,
        fee_payment REAL DEFAULT 0,
        shop_voucher REAL DEFAULT 0,
        net_payout REAL DEFAULT 0,
        buyer_username TEXT,
        tracking_number TEXT,
        raw_payload TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(account_id) REFERENCES marketplace_accounts(id),
        UNIQUE(platform, order_sn)
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS marketplace_order_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        platform_item_id TEXT,
        platform_product_name TEXT NOT NULL,
        platform_variation TEXT,
        platform_sku TEXT,
        quantity REAL NOT NULL DEFAULT 1,
        unit_price REAL DEFAULT 0,
        subtotal REAL DEFAULT 0,
        mapped_product_id INTEGER,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(order_id) REFERENCES marketplace_orders(id) ON DELETE CASCADE,
        FOREIGN KEY(mapped_product_id) REFERENCES products(id) ON DELETE SET NULL
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS marketplace_sku_mappings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT NOT NULL,
        platform_sku TEXT,
        platform_item_name TEXT NOT NULL,
        platform_variation TEXT,
        product_id INTEGER NOT NULL,
        is_auto INTEGER DEFAULT 0,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE
    )
    """)
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_mkt_sku_map ON marketplace_sku_mappings(platform, platform_sku, platform_item_name, platform_variation)")

    # Migration: thêm các trường phí sàn và doanh thu thực vào marketplace_orders nếu chưa có
    try:
        cur.execute("PRAGMA table_info(marketplace_orders)")
        _mkt_cols = [c[1] for c in cur.fetchall()]
        for _col, _type in [
            ("fee_fixed", "REAL DEFAULT 0"),
            ("fee_service", "REAL DEFAULT 0"),
            ("fee_payment", "REAL DEFAULT 0"),
            ("shop_voucher", "REAL DEFAULT 0"),
            ("net_payout", "REAL DEFAULT 0"),
        ]:
            if _col not in _mkt_cols:
                cur.execute(f"ALTER TABLE marketplace_orders ADD COLUMN {_col} {_type}")
    except Exception as _e:
        pass
    _migrate_marketplace_pancake(cur)
    _migrate_staff_payroll_reconcile(cur)

    # Bảng lưu vết mã chứng từ vĩnh viễn (chống trùng mã kể cả khi đơn đã bị xóa hoặc hủy)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS archived_codes (
        code TEXT PRIMARY KEY,
        doc_type TEXT NOT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_archived_codes_type ON archived_codes(doc_type)")

    # Bảng nhắc nhở và quản lý công việc nhân viên (Staff Reminders & Tasks)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS staff_reminders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        staff_id INTEGER REFERENCES staff(id) ON DELETE CASCADE,
        created_by INTEGER REFERENCES staff(id) ON DELETE SET NULL,
        title TEXT NOT NULL,
        description TEXT,
        remind_time TEXT,
        priority TEXT DEFAULT 'normal' CHECK(priority IN ('urgent', 'normal', 'low')),
        is_done INTEGER DEFAULT 0,
        done_at DATETIME,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_staff_reminders_staff ON staff_reminders(staff_id, is_done)")

    # HRM: chấm công, tăng ca, tạm ứng, bảng lương, hoa hồng spa (services/hrm_schema.py)
    from services.hrm_schema import ensure_hrm_schema
    ensure_hrm_schema(cur)

    # KOC / KOL & Affiliate Video Management & Commission
    from services.koc_service import ensure_koc_schema
    ensure_koc_schema(cur)

    # Nạp các mã chứng từ hiện hữu vào archived_codes nếu chưa có
    try:
        cur.execute("INSERT OR IGNORE INTO archived_codes (code, doc_type) SELECT code, 'order' FROM orders WHERE code IS NOT NULL")
        cur.execute("INSERT OR IGNORE INTO archived_codes (code, doc_type) SELECT code, 'purchase' FROM purchases WHERE code IS NOT NULL")
        cur.execute("INSERT OR IGNORE INTO archived_codes (code, doc_type) SELECT code, 'oem' FROM oem_orders WHERE code IS NOT NULL")
        cur.execute("INSERT OR IGNORE INTO archived_codes (code, doc_type) SELECT code, 'cashbook' FROM cashbook WHERE code IS NOT NULL")
        cur.execute("INSERT OR IGNORE INTO archived_codes (code, doc_type) SELECT code, 'return' FROM order_returns WHERE code IS NOT NULL")
        cur.execute("INSERT OR IGNORE INTO archived_codes (code, doc_type) SELECT code, 'transfer' FROM warehouse_transfers WHERE code IS NOT NULL")
    except Exception:
        pass

    # Tự động đồng bộ phần tử địa chỉ khách hàng vào các preset in A4/B2B nếu chưa có
    try:
        cur.execute("SELECT value FROM settings WHERE key = 'print_blocks_config'")
        _prow = cur.fetchone()
        if _prow and _prow[0]:
            import json
            _pcfg = json.loads(_prow[0])
            _presets = _pcfg.get("presets", {})
            _p_updated = False
            for _pkey, _pdata in _presets.items():
                _elems = _pdata.get("elements", [])
                _has_addr = any(_e.get("catalog_key") == "customer_address" or "dia_chi_khach" in (_e.get("text") or "") for _e in _elems)
                if not _has_addr:
                    _cidx = next((_i for _i, _e in enumerate(_elems) if _e.get("catalog_key") == "customer" or "ten_khach" in (_e.get("text") or "")), -1)
                    if _cidx >= 0:
                        _ce = _elems[_cidx]
                        _phone_e = next((_e for _e in _elems if _e.get("catalog_key") == "customer_phone"), None)
                        _base_y = _phone_e.get("y", 163) if _phone_e else _ce.get("y", 147)
                        _new_e = {
                            "id": f"elem_addr_{_pkey}",
                            "catalog_key": "customer_address",
                            "zone": "header",
                            "type": "text",
                            "text": "Địa chỉ: {{dia_chi_khach}}",
                            "label": "Địa Chỉ Khách",
                            "x": _ce.get("x", 40),
                            "y": _base_y + 16,
                            "w": _ce.get("w", 550),
                            "fsz": max(9, _ce.get("fsz", 10) - 0.5),
                            "bold": False,
                            "align": _ce.get("align", "left")
                        }
                        _elems.insert(_cidx + 1, _new_e)
                        _p_updated = True
                
                # Sửa xung đột đè toạ độ giữa customer_address và customer_phone nếu bị cách nhau < 14px
                _phone_el = next((_e for _e in _elems if _e.get("catalog_key") == "customer_phone"), None)
                _addr_el = next((_e for _e in _elems if _e.get("catalog_key") == "customer_address" or "dia_chi_khach" in (_e.get("text") or "")), None)
                if _phone_el and _addr_el:
                    _py = float(_phone_el.get("y", 0))
                    _ay = float(_addr_el.get("y", 0))
                    if abs(float(_phone_el.get("x", 0)) - float(_addr_el.get("x", 0))) < 100 and abs(_py - _ay) < 14:
                        _new_ay = _py + 16
                        _addr_el["y"] = _new_ay
                        # Đẩy bảng hàng nếu bị cấn
                        _tbl = next((_e for _e in _elems if _e.get("type") in ("table", "table_b2b")), None)
                        if _tbl and float(_tbl.get("y", 0)) <= _new_ay + 14:
                            _tbl["y"] = _new_ay + 18
                        _p_updated = True

            # Đảm bảo mẫu đại lý chuẩn a4_b2b và k80_standard không bị cờ ẩn nhầm
            if "a4_b2b" in _presets and _presets["a4_b2b"].get("is_active") is False:
                _presets["a4_b2b"]["is_active"] = True
                _p_updated = True
            if "k80_standard" in _presets and _presets["k80_standard"].get("is_active") is False:
                _presets["k80_standard"]["is_active"] = True
                _p_updated = True

            if _p_updated:
                cur.execute("UPDATE settings SET value = ? WHERE key = 'print_blocks_config'", (json.dumps(_pcfg, ensure_ascii=False),))
    except Exception:
        pass

    try:
        from scripts.migrate_cashbook_sync import cleanup_duplicate_sync_vouchers, sync_missing_cashbook_entries
        cleaned = cleanup_duplicate_sync_vouchers(conn)
        if cleaned > 0:
            logger.info(f"Đã dọn dẹp {cleaned} phiếu thu/chi đồng bộ tự động trùng lặp.")
        sync_missing_cashbook_entries(conn)
    except Exception as e:
        logger.warning(f"Cashbook sync check skipped or failed: {e}")

    # Composite Indexes tối ưu tốc độ truy vấn lớn (Filter Column trước -> Sort Column sau)
    for _idx_sql in [
        "CREATE INDEX IF NOT EXISTS idx_pets_customer_id ON pets(customer_id)",
        "CREATE INDEX IF NOT EXISTS idx_contacts_type_id ON contacts(type, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_contacts_phone ON contacts(phone)",
        "CREATE INDEX IF NOT EXISTS idx_contacts_code ON contacts(code)",
        "CREATE INDEX IF NOT EXISTS idx_purchases_supplier_debt ON purchases(supplier_id, status, debt_amount)",
        "CREATE INDEX IF NOT EXISTS idx_oem_orders_partner_rem ON oem_orders(partner_id, status, remaining_payment)",
        "CREATE INDEX IF NOT EXISTS idx_orders_customer_created ON orders(customer_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_order_returns_created_at ON order_returns(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_pet_tickets_pet_date ON pet_service_tickets(pet_id, ticket_date DESC, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_pet_tickets_cust_date ON pet_service_tickets(customer_id, ticket_date DESC, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_pet_tickets_date_id ON pet_service_tickets(ticket_date DESC, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_pet_tickets_status_date ON pet_service_tickets(status, ticket_date DESC, id DESC)",
    ]:
        try:
            cur.execute(_idx_sql)
        except Exception:
            pass

    # Migration: Đổi tên CB Tắm, CB Cạo, CB Cắt Tỉa thành Combo Vip 2, Combo Vip 3, Combo Super Vip
    try:
        cur.execute("UPDATE pet_service_pricing SET service_name = 'Combo Vip 2' WHERE service_name IN ('CB Tắm (1+2+3)', 'CB Tắm')")
        cur.execute("UPDATE pet_service_pricing SET service_name = 'Combo Vip 3' WHERE service_name IN ('CB Cạo (1+2+3+4)', 'CB Cạo')")
        cur.execute("UPDATE pet_service_pricing SET service_name = 'Combo Super Vip' WHERE service_name IN ('CB Cắt Tỉa (1+2+3+5)', 'CB Cắt Tỉa')")
        cur.execute("UPDATE pet_service_tickets SET service_type = REPLACE(service_type, 'CB Tắm (1+2+3)', 'Combo Vip 2') WHERE service_type LIKE '%CB Tắm (1+2+3)%'")
        cur.execute("UPDATE pet_service_tickets SET service_type = REPLACE(service_type, 'CB Cạo (1+2+3+4)', 'Combo Vip 3') WHERE service_type LIKE '%CB Cạo (1+2+3+4)%'")
        cur.execute("UPDATE pet_service_tickets SET service_type = REPLACE(service_type, 'CB Cắt Tỉa (1+2+3+5)', 'Combo Super Vip') WHERE service_type LIKE '%CB Cắt Tỉa (1+2+3+5)%'")
    except Exception:
        pass

    # Migration: Chuẩn hóa SĐT thứ 2 bị ghép liền 20 số hoặc ngăn cách bằng '_' / '/' trong bảng contacts
    try:
        import re as _re_ph
        cur.execute("SELECT id, phone FROM contacts WHERE phone IS NOT NULL AND (LENGTH(phone) >= 18 OR phone LIKE '%_%' OR phone LIKE '%/%' OR phone LIKE '%;%')")
        for _crow in cur.fetchall():
            _cid = _crow[0] if not isinstance(_crow, dict) else _crow["id"]
            _cph = str((_crow[1] if not isinstance(_crow, dict) else _crow["phone"]) or "").strip()
            if not _cph:
                continue
            _raw_parts = [p.strip() for p in _re_ph.split(r'[,;/|_]+', _cph) if p.strip()]
            _final_parts = []
            for _rp in _raw_parts:
                _digits = _re_ph.sub(r'\s+', '', _rp)
                _m20 = _re_ph.match(r'^(0\d{9})(0\d{9,10})$', _digits)
                if _m20:
                    _final_parts.extend([_m20.group(1), _m20.group(2)])
                else:
                    _final_parts.append(_rp)
            _dedup = []
            for _fp in _final_parts:
                if _fp and _fp not in _dedup:
                    _dedup.append(_fp)
            _new_ph = ", ".join(_dedup)
            if _new_ph and _new_ph != _cph:
                cur.execute("UPDATE contacts SET phone = ? WHERE id = ?", (_new_ph, _cid))
    except Exception:
        pass

    conn.commit()
    conn.close()

def merge_duplicate_contacts(conn=None) -> dict:
    """
    Quét và gộp các đối tác (contacts: supplier/customer) trùng tên chuẩn hóa UTF-8 (strip & lower).
    Dồn debt, phone, address, points, spa_wallet_balance về master_id.
    Cập nhật toàn bộ Foreign Keys và xóa các bản ghi trùng phụ.
    """
    close_conn = False
    if conn is None:
        conn = get_db()
        close_conn = True
    
    cur = conn.cursor()
    cur.execute("SELECT id, type, name, phone, address, debt, points, spa_wallet_balance FROM contacts ORDER BY id ASC")
    all_contacts = [dict(r) for r in cur.fetchall()]

    from collections import defaultdict
    groups = defaultdict(list)
    for c in all_contacts:
        norm_key = (c["type"], (c["name"] or "").strip().lower())
        groups[norm_key].append(c)
    
    merged_groups_count = 0
    deleted_records_count = 0

    for (ctype, norm_name), rows in groups.items():
        if len(rows) < 2:
            continue
        
        master = rows[0]
        for r in rows:
            if r["phone"] and not master["phone"]:
                master = r
                break
        
        master_id = master["id"]
        dup_ids = [r["id"] for r in rows if r["id"] != master_id]

        total_add_debt = 0.0
        total_add_points = 0
        total_add_wallet = 0.0
        new_phone = master["phone"] or ""
        new_address = master["address"] or ""

        for dup in rows:
            if dup["id"] == master_id:
                continue
            total_add_debt += float(dup["debt"] or 0.0)
            total_add_points += int(dup["points"] or 0)
            total_add_wallet += float(dup["spa_wallet_balance"] or 0.0)
            if not new_phone and dup["phone"]:
                new_phone = dup["phone"]
            if not new_address and dup["address"]:
                new_address = dup["address"]

        for dup_id in dup_ids:
            for tbl, col in [
                ("purchases", "supplier_id"),
                ("oem_orders", "partner_id"),
                ("inventory_logs", "supplier_id"),
                ("warehouses", "supplier_id"),
                ("cashbook", "contact_id"),
                ("orders", "customer_id"),
                ("pets", "customer_id"),
                ("pet_service_tickets", "customer_id"),
                ("hotel_bookings", "contact_id"),
                ("spa_wallet_transactions", "contact_id"),
            ]:
                try:
                    cur.execute(f"UPDATE {tbl} SET {col} = ? WHERE {col} = ?", (master_id, dup_id))
                except sqlite3.OperationalError:
                    pass
            
            # Xử lý supplier_items tránh va chạm UNIQUE(supplier_id, item_type, product_id, ingredient_id)
            try:
                cur.execute("SELECT id, item_type, product_id, ingredient_id FROM supplier_items WHERE supplier_id = ?", (dup_id,))
                sitems = [dict(si) for si in cur.fetchall()]
                for si in sitems:
                    cur.execute("""
                        SELECT id FROM supplier_items 
                        WHERE supplier_id = ? AND item_type = ? AND product_id IS ? AND ingredient_id IS ?
                    """, (master_id, si["item_type"], si["product_id"], si["ingredient_id"]))
                    if cur.fetchone():
                        cur.execute("DELETE FROM supplier_items WHERE id = ?", (si["id"],))
                    else:
                        cur.execute("UPDATE supplier_items SET supplier_id = ? WHERE id = ?", (master_id, si["id"]))
            except sqlite3.OperationalError:
                pass
            
            cur.execute("DELETE FROM contacts WHERE id = ?", (dup_id,))
            deleted_records_count += 1

        cur.execute("""
            UPDATE contacts
            SET phone = ?, address = ?, debt = debt + ?, points = points + ?, spa_wallet_balance = spa_wallet_balance + ?
            WHERE id = ?
        """, (new_phone, new_address, total_add_debt, total_add_points, total_add_wallet, master_id))

        merged_groups_count += 1

    conn.commit()
    if close_conn:
        conn.close()
    
    return {
        "merged_groups": merged_groups_count,
        "deleted_duplicates": deleted_records_count
    }

if __name__ == '__main__':
    init_db()
    print("DB initialized successfully at:", get_db_path())
