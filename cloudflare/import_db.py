"""Nap du lieu that tu file pos.db (SQLite o tiem) len POS tren Cloudflare.

Cach dung (chay tren may co file pos.db, nen lam luc tiem dong cua):
  .venv\\Scripts\\python.exe cloudflare\\import_db.py --db data\\pos.db --url https://pos-mcare.<ten>.workers.dev
  -> hoi KHOA NHAP DU LIEU (bien bi mat POS_IMPORT_KEY da dat bang `wrangler secret put`),
     xoa du lieu cu theo thu tu bang con -> bang cha, nap lai theo thu tu bang cha -> bang con,
     cuoi cung in bang doi chieu so dong (may <-> Cloudflare).

Chay lai nhieu lan van an toan (moi lan deu xoa sach roi nap lai).
"""
import argparse
import getpass
import os
import sqlite3
import sys

import httpx

SKIP_TABLES = {"sqlite_sequence", "login_attempts"}


def fk_order(src, tables):
    """Sap xep bang: bang cha truoc bang con (theo PRAGMA foreign_key_list). Vong lap -> giu thu tu con lai."""
    deps = {}
    for t in tables:
        parents = {r[2] for r in src.execute(f'PRAGMA foreign_key_list("{t}")')}
        deps[t] = {p for p in parents if p in tables and p != t}
    ordered, done = [], set()
    while len(ordered) < len(tables):
        ready = [t for t in tables if t not in done and deps[t] <= done]
        if not ready:  # vong phu thuoc: lay bang it phu thuoc nhat
            ready = [min((t for t in tables if t not in done), key=lambda x: len(deps[x] - done))]
        for t in sorted(ready):
            ordered.append(t)
            done.add(t)
    return ordered


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--url", required=True)
    ap.add_argument("--batch", type=int, default=400)
    args = ap.parse_args()

    key = os.environ.get("POS_IMPORT_KEY") or getpass.getpass("Khoa nhap du lieu (POS_IMPORT_KEY): ")
    c = httpx.Client(base_url=args.url.rstrip("/"), timeout=300, headers={"X-Import-Key": key})

    def post(payload):
        resp = c.post("/api/cf-admin/import", json=payload)
        if resp.status_code != 200:
            sys.exit(f"Loi bang {payload['table']}: {resp.status_code} {resp.text[:300]}")
        return resp.json()

    src = sqlite3.connect(args.db)
    tables = [t for (t,) in src.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
        if t not in SKIP_TABLES]
    order = fk_order(src, tables)

    print("1) Tao bang/cot con thieu + xoa du lieu cu tren Cloudflare...")
    for t in order:  # tao bang cha truoc (khoa ngoai)
        info = list(src.execute(f'PRAGMA table_info("{t}")'))
        create_sql = src.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()[0]
        post({"table": t, "columns": [r[1] for r in info], "rows": [], "truncate": False,
              "create_sql": create_sql, "col_types": {r[1]: (r[2] or "") for r in info}})
    for t in reversed(order):  # xoa bang con truoc
        cols = [r[1] for r in src.execute(f'PRAGMA table_info("{t}")')]
        post({"table": t, "columns": cols, "rows": [], "truncate": True})

    print("2) Nap du lieu (bang cha truoc)...")
    local_counts = {}
    for t in order:
        cur = src.execute(f'SELECT * FROM "{t}"')
        cols = [d[0] for d in cur.description]
        total = 0
        while True:
            rows = cur.fetchmany(args.batch)
            if not rows:
                break
            info = post({"table": t, "columns": cols, "truncate": False,
                         "rows": [[(v.hex() if isinstance(v, bytes) else v) for v in row] for row in rows]})
            if info.get("skipped"):
                print(f"  - {t}: bo qua ({info['skipped']})")
                break
            if info.get("dropped_columns"):
                print(f"  ! {t}: Cloudflare khong co cot {info['dropped_columns']} -> bo qua cac cot nay")
            total += len(rows)
        local_counts[t] = total
        if total:
            print(f"  + {t}: {total} dong")

    remote = c.get("/api/cf-admin/stats").json()
    print("\nDOI CHIEU (may -> Cloudflare):")
    bad = 0
    for t, n in local_counts.items():
        m = remote.get(t)
        if m is None:
            continue
        ok = m == n
        bad += not ok
        if not ok or n:
            print(f"  {'OK  ' if ok else 'LECH'} {t:40} {n:>7} -> {m}")
    print("\nXONG, khop 100%." if not bad else f"\nCo {bad} bang lech, kiem tra lai truoc khi dung that!")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
