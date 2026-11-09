"""Kiem tra adapter Durable Object (do_db.py) bang FakeDOStorage mo phong."""
import sqlite3

import pytest

import do_db


@pytest.fixture()
def db():
    storage = do_db.FakeDOStorage(":memory:")
    do_db.bind_storage(storage)
    conn = do_db.connect()
    conn.executescript("""
        CREATE TABLE products (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE, name TEXT, stock REAL);
        CREATE TABLE logs (id INTEGER PRIMARY KEY AUTOINCREMENT, note TEXT, data BLOB);
    """)
    yield conn
    do_db.bind_storage(None)


def test_insert_lastrowid_rowcount_and_row_access(db):
    cur = db.cursor()
    cur.execute("INSERT INTO products (code, name, stock) VALUES (?, ?, ?)", ("SP01", "Pate meo", 10))
    assert cur.lastrowid == 1
    assert cur.rowcount == 1
    cur.execute("INSERT INTO products (code, name, stock) VALUES (?, ?, ?)", ("SP02", None, 5))
    assert cur.lastrowid == 2
    cur.execute("UPDATE products SET stock = stock - 1")
    assert cur.rowcount == 2
    cur.execute("SELECT id, code, name, stock FROM products ORDER BY id")
    rows = cur.fetchall()
    assert rows[0]["code"] == "SP01" and rows[0][1] == "SP01" and rows[0]["STOCK"] == 9
    assert rows[1]["name"] is None
    assert dict(zip(rows[0].keys(), rows[0])) == {"id": 1, "code": "SP01", "name": "Pate meo", "stock": 9}
    assert [d[0] for d in cur.description] == ["id", "code", "name", "stock"]
    assert db.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 2


def test_pragma_config_ignored_but_table_info_works(db):
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA busy_timeout = 30000")
    cols = [r["name"] for r in db.execute("PRAGMA table_info(products)").fetchall()]
    assert cols == ["id", "code", "name", "stock"]


def test_begin_commit_statements_are_ignored(db):
    db.execute("BEGIN")
    db.execute("INSERT INTO logs (note) VALUES ('x')")
    db.execute("COMMIT")
    db.commit()
    assert db.execute("SELECT COUNT(*) FROM logs").fetchone()[0] == 1


def test_integrity_error_is_sqlite3_integrity_error(db):
    db.execute("INSERT INTO products (code) VALUES ('SP01')")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO products (code) VALUES ('SP01')")


def test_exception_rolls_back_whole_request(db):
    db.execute("INSERT INTO products (code, stock) VALUES ('SP01', 10)")

    def sell():
        c = do_db.connect().cursor()
        c.execute("UPDATE products SET stock = stock - 2 WHERE code = 'SP01'")
        c.execute("INSERT INTO logs (note) VALUES ('ban 2')")
        raise ValueError("loi giua chung")

    with pytest.raises(ValueError):
        do_db.run_in_transaction(sell)
    assert db.execute("SELECT stock FROM products").fetchone()[0] == 10
    assert db.execute("SELECT COUNT(*) FROM logs").fetchone()[0] == 0


def test_explicit_rollback_then_return_discards_writes(db):
    db.execute("INSERT INTO products (code, stock) VALUES ('SP01', 10)")

    def handler():
        conn = do_db.connect()
        conn.execute("UPDATE products SET stock = 0")
        conn.rollback()
        return {"ok": False}

    assert do_db.run_in_transaction(handler) == {"ok": False}
    assert db.execute("SELECT stock FROM products").fetchone()[0] == 10


def test_success_commits(db):
    def handler():
        do_db.connect().execute("INSERT INTO logs (note, data) VALUES (?, ?)", ("ok", b"\x00\x01"))
        return "done"

    assert do_db.run_in_transaction(handler) == "done"
    row = db.execute("SELECT note, data FROM logs").fetchone()
    assert row["note"] == "ok" and row["data"] == b"\x00\x01"


def test_network_inside_transaction_reruns_outside(db):
    calls = []

    def handler():
        conn = do_db.connect()
        conn.execute("INSERT INTO logs (note) VALUES ('truoc mang')")
        calls.append(do_db.in_transaction())
        try:
            do_db.guard_network()  # nhu httpx.Client.send da duoc va tren Cloudflare
        except Exception:  # code nghiep vu hay bat Exception -> NeedsNetwork khong bi nuot
            pytest.fail("NeedsNetwork khong duoc bi except Exception bat")
        conn.execute("INSERT INTO logs (note) VALUES ('sau mang')")
        return "ok"

    assert do_db.run_in_transaction(handler) == "ok"
    assert calls == [True, False]  # lan 1 trong transaction (bi hoan tac), lan 2 ngoai transaction
    assert [r[0] for r in db.execute("SELECT note FROM logs ORDER BY id")] == ["truoc mang", "sau mang"]


def test_more_than_100_params_are_inlined_safely(db):
    db.executemany("INSERT INTO products (code, name) VALUES (?, ?)", [(f"P{i}", f"Ten {i}") for i in range(250)])
    db.execute("INSERT INTO products (code, name) VALUES (?, ?)", ("O'Brien ?", "x'); DROP TABLE products; --"))
    ids = [r[0] for r in db.execute("SELECT id FROM products").fetchall()]
    q = f"SELECT COUNT(*) FROM products WHERE name != '?' AND id IN ({','.join('?' * len(ids))})"
    assert db.execute(q, ids).fetchone()[0] == 251
    codes = [f"P{i}" for i in range(150)] + ["O'Brien ?"]
    q = f"SELECT name FROM products WHERE code IN ({','.join('?' * len(codes))}) ORDER BY id DESC LIMIT 1"
    assert db.execute(q, codes).fetchone()[0] == "x'); DROP TABLE products; --"
    assert db.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 251


def test_inline_params_literals():
    assert do_db.inline_params("SELECT ?, ?, ?, ?, '?'", [None, 1.5, b"\x01", "a'b"]) == "SELECT NULL, 1.5, X'01', 'a''b', '?'"
    with pytest.raises(sqlite3.ProgrammingError):
        do_db.inline_params("SELECT ?", [])


def test_executemany_and_fetchmany(db):
    db.executemany("INSERT INTO products (code, stock) VALUES (?, ?)", [("A", 1), ("B", 2), ("C", 3)])
    cur = db.execute("SELECT code FROM products ORDER BY code")
    assert [r[0] for r in cur.fetchmany(2)] == ["A", "B"]
    assert [r[0] for r in cur] == ["C"]
