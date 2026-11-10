"""Adapter database cho Cloudflare Durable Object (SQLite dong bo).

Muc tieu: giu nguyen ~3.400 cho goi `cur.execute(...)` kieu sqlite3 trong routers/
services, chi doi noi luu du lieu sang `ctx.storage.sql` cua Durable Object.

- `bind_storage(storage)`: goi o dau moi request trong Durable Object.
- `run_in_transaction(fn)`: chay 1 endpoint dong bo trong `transactionSync` ->
  loi giua chung (exception) hoac `conn.rollback()` = hoan tac toan bo request.
- `connect()`: tra ve connection tuong thich sqlite3 (cursor/execute/fetch...).

Tren may local (pytest) dung `FakeDOStorage` (sqlite3 + SAVEPOINT) de mo phong
dung cac han che cua Durable Object: cam BEGIN/COMMIT, cam PRAGMA cau hinh file.
"""
from __future__ import annotations

import contextvars
import re
import sqlite3

# Storage theo tung request (ContextVar) de 2 Durable Object chung isolate khong lan du lieu.
_STORAGE_VAR: contextvars.ContextVar = contextvars.ContextVar("pos_do_storage", default=None)
_STORAGE = None  # fallback toan cuc (pytest / mo phong)
_REQ = {"rollback": False}

# PRAGMA chi doc schema thi chay that; PRAGMA cau hinh file (journal_mode, busy_timeout...)
# bi Durable Object chan (SQLITE_AUTH) -> bo qua.
_PRAGMA_ALLOWED = ("TABLE_INFO", "FOREIGN_KEY_LIST", "INDEX_LIST", "INDEX_INFO", "TABLE_LIST", "DEFER_FOREIGN_KEYS")
_TX_STMT = re.compile(r"^\s*(BEGIN|COMMIT|END|ROLLBACK|SAVEPOINT|RELEASE)\b", re.I)
_INSERT_STMT = re.compile(r"^\s*(INSERT|REPLACE)\b", re.I)
_WRITE_STMT = re.compile(r"^\s*(INSERT|REPLACE|UPDATE|DELETE)\b", re.I)


class RollbackRequested(Exception):
    """Dung noi bo: ep transactionSync hoan tac khi code goi conn.rollback() roi return binh thuong."""

    def __init__(self, result):
        super().__init__("rollback requested")
        self.result = result


class NeedsNetwork(BaseException):
    """Nem ra khi code goi mang dong bo BEN TRONG transaction (Workers khong cho phep).

    La BaseException (khong phai Exception) de `except Exception` trong code nghiep vu
    khong nuot mat -> run_in_transaction hoan tac roi chay lai ham NGOAI transaction.
    """


_IN_TX: contextvars.ContextVar = contextvars.ContextVar("pos_do_in_tx", default=False)


def in_transaction() -> bool:
    return bool(_IN_TX.get())


def guard_network():
    """Goi truoc moi lan goi mang dong bo (httpx sync) - xem cloudflare/entry.py."""
    if _IN_TX.get():
        raise NeedsNetwork("network call inside Durable Object transaction")


def bind_storage(storage) -> None:
    global _STORAGE
    _STORAGE = storage
    _STORAGE_VAR.set(storage)


def current_storage():
    return _STORAGE_VAR.get() or _STORAGE


def is_bound() -> bool:
    return current_storage() is not None


def run_in_transaction(fn, *args, **kwargs):
    """Chay fn trong 1 transaction cua Durable Object. Exception -> rollback + nem lai."""
    storage = current_storage()
    if storage is None:
        return fn(*args, **kwargs)
    _REQ["rollback"] = False

    def body():
        token = _IN_TX.set(True)
        try:
            result = fn(*args, **kwargs)
            if _REQ["rollback"]:
                raise RollbackRequested(result)
            return result
        except BaseException as exc:
            # Exception di qua JS (transactionSync) co the bi boc lai -> nho exception goc
            _LAST_PY_ERROR["exc"] = exc
            raise
        finally:
            _IN_TX.reset(token)

    _LAST_PY_ERROR["exc"] = None
    try:
        return storage.transactionSync(_make_callable(body))
    except RollbackRequested as rr:
        return rr.result
    except NeedsNetwork:
        _REQ["rollback"] = False
        return fn(*args, **kwargs)  # da hoan tac -> chay lai ngoai transaction (moi lenh tu commit)
    except BaseException as e:  # loi JS boc Python exception -> lay lai exception goc
        orig = _unwrap_js_error(e)
        if isinstance(orig, RollbackRequested):
            return orig.result
        if isinstance(orig, NeedsNetwork):
            _REQ["rollback"] = False
            return fn(*args, **kwargs)
        if orig is not e:
            raise orig from None
        raise
    finally:
        _REQ["rollback"] = False


def install_fastapi_transaction_patch():
    """Endpoint/dependency `def` cua FastAPI chay thang (khong thread) va boc trong transaction.

    Dung o ca Cloudflare (cloudflare/entry.py) lan mo phong pytest (POS_DB_BACKEND=do_fake)
    de test phan anh dung hanh vi that: loi giua chung -> hoan tac toan bo.
    """
    import anyio.to_thread

    if getattr(anyio.to_thread.run_sync, "_pos_do_patched", False):
        return

    async def run_sync(func, *args, abandon_on_cancel=False, cancellable=None, limiter=None):
        return run_in_transaction(func, *args)

    run_sync._pos_do_patched = True
    anyio.to_thread.run_sync = run_sync


def connect():
    storage = current_storage()
    if storage is None:
        raise RuntimeError("Durable Object storage chua duoc bind_storage()")
    return DOConnection(storage)


# ---------------------------------------------------------------- JS <-> Python

def _make_callable(fn):
    try:
        from pyodide.ffi import create_once_callable
        return create_once_callable(fn)
    except ImportError:
        return fn


_LAST_PY_ERROR = {"exc": None}


def _unwrap_js_error(e):
    exc = _LAST_PY_ERROR.get("exc")
    _LAST_PY_ERROR["exc"] = None
    return exc if exc is not None else e


def _to_py(v):
    if v is None:
        return None
    try:
        from pyodide.ffi import JsNull, JsProxy  # type: ignore
        if isinstance(v, JsNull):
            return None
        if isinstance(v, JsProxy):
            if getattr(v, "typeof", "") == "undefined":
                return None
            if hasattr(v, "to_bytes"):
                return v.to_bytes()
            return v.to_py()
    except ImportError:
        pass
    if isinstance(v, (memoryview, bytearray)):
        return bytes(v)
    return v


def _to_js_param(v):
    if isinstance(v, bool):
        return 1 if v else 0
    if v is None:
        try:
            from pyodide.ffi import jsnull  # type: ignore
            return jsnull
        except ImportError:
            return None
    if isinstance(v, (bytes, bytearray, memoryview)):
        try:
            from pyodide.ffi import to_js  # type: ignore
            return to_js(bytes(v))
        except ImportError:
            return bytes(v)
    return v


def _exec(storage, sql, params):
    """Chay 1 cau SQL, tra ve (columns, rows[list], rows_written)."""
    cur = storage.sql.exec(sql, *[_to_js_param(p) for p in params])
    cols = [str(c) for c in _to_py(cur.columnNames) or []]
    rows = []
    for raw in cur.raw():
        vals = _to_py(raw)
        rows.append([_to_py(x) for x in (vals or [])])
    written = int(_to_py(cur.rowsWritten) or 0)
    return cols, rows, written


MAX_BOUND_PARAMS = 100  # gioi han tham so ? moi cau SQL cua Durable Object / D1


def _sql_literal(v):
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return "NULL"
        return repr(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        return "X'" + bytes(v).hex() + "'"
    return "'" + str(v).replace("'", "''") + "'"


def inline_params(sql: str, params) -> str:
    """Thay tung dau ? (ngoai chuoi '...'/"..." va comment) bang gia tri literal da thoat an toan.

    Dung khi cau SQL co > MAX_BOUND_PARAMS tham so (vd `WHERE id IN (?,?,...)` voi 1.000 ma don).
    """
    out, i, n, pi = [], 0, len(sql), 0
    params = list(params)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"', "`"):
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            out.append(sql[i:j + 1])
            i = j + 1
        elif ch == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            out.append(sql[i:j])
            i = j
        elif ch == "/" and sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(sql[i:j])
            i = j
        elif ch == "?":
            if pi >= len(params):
                raise sqlite3.ProgrammingError("Incorrect number of bindings supplied")
            out.append(_sql_literal(params[pi]))
            pi += 1
            i += 1
        else:
            out.append(ch)
            i += 1
    if pi != len(params):
        raise sqlite3.ProgrammingError("Incorrect number of bindings supplied")
    return "".join(out)


def _translate_error(e):
    msg = str(e)
    low = msg.lower()
    if "unique constraint" in low or "constraint failed" in low or "foreign key" in low:
        return sqlite3.IntegrityError(msg)
    return sqlite3.OperationalError(msg)


# ---------------------------------------------------------------- sqlite3-like API

class DOCursor:
    arraysize = 1

    def __init__(self, conn: "DOConnection"):
        self._conn = conn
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
        return tuple((c, None, None, None, None, None, None) for c in self._cols)

    def _set_result(self, cols, rows):
        from database import RowWrapper
        self._cols = cols or None
        self._rows = [RowWrapper(cols, r) for r in rows] if cols else []
        self._idx = 0

    def execute(self, sql, params=None):
        s = sql.strip().rstrip(";").strip() if isinstance(sql, str) else sql
        params = list(params) if params else []
        if isinstance(params, dict):  # pragma: no cover - codebase khong dung named params
            raise NotImplementedError("named params")
        u = s.upper()
        if _TX_STMT.match(s):
            # Durable Object tu quan ly transaction theo request -> bo qua BEGIN/COMMIT tay
            self._set_result(None, [])
            self.rowcount = -1
            return self
        if u.startswith("PRAGMA"):
            if not any(k in u for k in _PRAGMA_ALLOWED):
                self._set_result(None, [])
                self.rowcount = -1
                return self
        if len(params) > MAX_BOUND_PARAMS:
            s, params = inline_params(s, params), []
        trace = self._conn._trace
        if trace is not None:
            trace(s)
        try:
            cols, rows, written = _exec(self._conn._storage, s, params)
        except Exception as e:  # noqa: BLE001
            raise _translate_error(e) from None
        self._set_result(cols, rows)
        if _WRITE_STMT.match(s):
            self.rowcount = written
            if _INSERT_STMT.match(s):
                _, r, _ = _exec(self._conn._storage, "SELECT last_insert_rowid()", [])
                self.lastrowid = r[0][0] if r else None
        else:
            self.rowcount = -1
        return self

    def executemany(self, sql, seq_of_params):
        total = 0
        for p in seq_of_params:
            self.execute(sql, p)
            total += max(self.rowcount, 0)
        self.rowcount = total
        return self

    def executescript(self, script):
        for stmt in _split_sql(script):
            self.execute(stmt)
        return self

    def fetchone(self):
        if self._idx >= len(self._rows):
            return None
        r = self._rows[self._idx]
        self._idx += 1
        return r

    def fetchall(self):
        rem = self._rows[self._idx:]
        self._idx = len(self._rows)
        return rem

    def fetchmany(self, size=None):
        size = size or self.arraysize
        rem = self._rows[self._idx:self._idx + size]
        self._idx += len(rem)
        return rem

    def __iter__(self):
        while self._idx < len(self._rows):
            yield self.fetchone()

    def close(self):
        self._rows = []


class DOConnection:
    def __init__(self, storage):
        self._storage = storage
        self.row_factory = None
        self.isolation_level = ""
        self._trace = None

    def set_trace_callback(self, callback):
        """Giong sqlite3.Connection.set_trace_callback: goi callback(sql) truoc moi cau lenh."""
        self._trace = callback

    def cursor(self):
        return DOCursor(self)

    def execute(self, sql, params=None):
        return self.cursor().execute(sql, params)

    def executemany(self, sql, seq):
        return self.cursor().executemany(sql, seq)

    def executescript(self, script):
        return self.cursor().executescript(script)

    def commit(self):
        # Durable Object commit khi request ket thuc (transactionSync)
        pass

    def rollback(self):
        _REQ["rollback"] = True

    def close(self):
        pass

    @property
    def in_transaction(self):
        return True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.rollback()
        return False


def _split_sql(script: str):
    out, buf, q = [], [], None
    for ch in script:
        buf.append(ch)
        if q:
            if ch == q:
                q = None
        elif ch in ("'", '"'):
            q = ch
        elif ch == ";":
            stmt = "".join(buf).strip().rstrip(";").strip()
            if stmt:
                out.append(stmt)
            buf = []
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


# ---------------------------------------------------------------- Mo phong local (pytest)

class _FakeCursor:
    def __init__(self, cols, rows, written):
        self.columnNames = cols
        self._rows = rows
        self.rowsWritten = written

    def raw(self):
        return iter(self._rows)


class _FakeSql:
    _FORBIDDEN_PRAGMA = ("JOURNAL_MODE", "BUSY_TIMEOUT", "SYNCHRONOUS", "WAL_CHECKPOINT")

    def __init__(self, conn):
        self._conn = conn

    def exec(self, query, *bindings):
        u = query.strip().upper()
        if len(bindings) > MAX_BOUND_PARAMS:
            raise RuntimeError("Error: too many SQL variables: SQLITE_ERROR")
        if _TX_STMT.match(query):
            raise RuntimeError("Error: To execute a transaction, please use the state.storage.transaction() API")
        if u.startswith("PRAGMA") and any(k in u for k in self._FORBIDDEN_PRAGMA):
            raise RuntimeError("Error: not authorized: SQLITE_AUTH")
        before = self._conn.total_changes
        cur = self._conn.execute(query, bindings)
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = [list(r) for r in cur.fetchall()] if cur.description else []
        return _FakeCursor(cols, rows, self._conn.total_changes - before)


class FakeDOStorage:
    """Mo phong ctx.storage cua Durable Object bang sqlite3 (de chay pytest tren may)."""

    def __init__(self, path=":memory:"):
        self.path = path
        self._conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._conn.execute("PRAGMA foreign_keys = ON")
        self.sql = _FakeSql(self._conn)
        self._depth = 0

    def transactionSync(self, fn):
        name = f"sp{self._depth}"
        self._conn.execute(f"SAVEPOINT {name}")
        self._depth += 1
        try:
            result = fn()
        except BaseException:
            self._depth -= 1
            self._conn.execute(f"ROLLBACK TO {name}")
            self._conn.execute(f"RELEASE {name}")
            raise
        self._depth -= 1
        self._conn.execute(f"RELEASE {name}")
        return result
