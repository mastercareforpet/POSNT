"""
Script CHI DOC (read-only) de chan doan cong no sai lech cua mot NCC sau khi
xoa phieu chi tra no gop (ref_type='supplier_debt', mat dau vet don).

Chay tren MAY CHU (noi co data/pos.db that), KHONG sua gi:
    .venv/Scripts/python.exe scripts/diag_td_diamond_debt.py "T&D Diamond"

In ra:
  - Thong tin contact (debt, initial_debt_company, initial_debt_personal)
  - Tat ca don OEM/PO cua NCC nay (ca con no va da tra het)
  - Lich su cashbook (ca con va DA XOA khong the thay - se ghi chu rieng)
"""
import sqlite3
import sys
import os

DB_PATH = os.environ.get("POS_DB_PATH", os.path.join(os.path.dirname(__file__), "..", "data", "pos.db"))

def main():
    supplier_name_like = sys.argv[1] if len(sys.argv) > 1 else "T&D Diamond"
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute("SELECT * FROM contacts WHERE name LIKE ? AND type='supplier'", (f"%{supplier_name_like}%",))
    supp = cur.fetchone()
    if not supp:
        print(f"Khong tim thay NCC '{supplier_name_like}'")
        return
    supp = dict(supp)
    print("=== CONTACT ===")
    for k in ("id", "name", "debt", "initial_debt_company", "initial_debt_personal"):
        print(f"  {k}: {supp.get(k)}")

    supplier_id = supp["id"]

    print("\n=== DON OEM (tat ca, ca da tra het) ===")
    cur.execute("""
        SELECT id, code, status, payment_status, fund_source, vat_percent,
               total_final_amount, deposit_amount, remaining_payment, created_at
        FROM oem_orders WHERE partner_id = ? ORDER BY id
    """, (supplier_id,))
    for r in cur.fetchall():
        print(f"  {dict(r)}")

    print("\n=== DON PO/PURCHASES (tat ca) ===")
    cur.execute("""
        SELECT id, code, status, fund_source, vat_rate, vat_amount,
               total_amount, paid_amount, debt_amount, created_at
        FROM purchases WHERE supplier_id = ? ORDER BY id
    """, (supplier_id,))
    for r in cur.fetchall():
        print(f"  {dict(r)}")

    print("\n=== CASHBOOK HIEN CON (contact_id khop NCC nay) ===")
    cur.execute("""
        SELECT id, code, type, category, amount, ref_type, ref_id, fund_source, note, created_at
        FROM cashbook WHERE contact_id = ? ORDER BY id
    """, (supplier_id,))
    for r in cur.fetchall():
        print(f"  {dict(r)}")

    print("\n(Luu y: phieu chi DA XOA se KHONG xuat hien o day - neu anh nho duoc")
    print(" ma phieu/so tien/ngay da xoa, ghi lai de doi chieu thu cong.)")

    conn.close()

if __name__ == "__main__":
    main()
