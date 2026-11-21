import re
from pathlib import Path

TARGET_MODALS = [
    # Nhập hàng
    # NOTE: modal-purchase-order (tạo đơn nhập hàng) KHÔNG có backdrop click — cố ý,
    # vì người dùng hay lỡ tay click ra ngoài làm mất dữ liệu đang nhập (chỉ đóng bằng
    # nút ✕ hoặc ESC). Xem test_modal_no_backdrop_close() bên dưới.
    ("modal-receive-purchase", "closeReceiveModal()"),
    ("modal-pay-purchase", "closePayPurchaseModal()"),
    ("modal-quick-assign-supplier", "closeQuickAssignSupplierModal()"),
    ("modal-production-detail", "closeProdDetailModal()"),
    # OEM
    # NOTE: modal-create-oem (tạo đơn OEM) cũng cố ý KHÔNG có backdrop click, cùng lý do trên.
    ("modal-receive-oem", "closeModalReceiveOEM()"),
    ("modal-detail-oem", "closeModalDetailOEM()"),
    ("modal-manage-oem-factories", "closeModalManageOEMFactories()"),
    # Khách hàng
    ("modal-contact", "closeContactModal()"),
    ("modal-contact-detail", "closeContactDetailModal()"),
    ("modal-contacts-import", "closeImportContactsModal()"),
    ("modal-pay-debt", "closePayDebtModal()"),
    # Dòng tiền & Nợ NCC
    # NOTE: modal-create-cashbook (lập phiếu thu/chi) và modal-create-expense-request
    # (lập phiếu chi/hoàn ứng) cũng cố ý KHÔNG có backdrop click, cùng lý do trên.
    ("modal-cashbook-acc-picker", "closeCashbookAccPickerModal()"),
    ("modal-cfd-supplier-orders", "closeModalCFDSupplierOrders()"),
    ("modal-cfd-pay-order", "closeModalCFDPayOrder()"),
    ("modal-cfd-pay-supplier", "closeModalPaySupplierDebt()"),
    ("modal-cfd-supp-picker", "closeCFDPaySuppPickerModal()"),
    ("modal-cfd-debt-plan", "closeModalCreateDebtPlan()"),
    ("modal-plan-order-picker", "closePlanOrderPickerModal()"),
    ("modal-quick-edit-debt", "closeQuickEditDebtModal()"),
]

# Modal nhập liệu quan trọng: cố ý KHÔNG đóng khi click ra ngoài (chỉ nút ✕ / ESC),
# để tránh mất dữ liệu đang gõ khi người dùng lỡ tay click ra backdrop.
NO_BACKDROP_CLOSE_MODALS = [
    "modal-purchase-order",
    "modal-create-oem",
    "modal-create-cashbook",
    "modal-create-expense-request",
]

def test_modals_have_backdrop_click():
    """Kiểm tra tất cả các modal mục tiêu đều có onclick='if(event.target === this) ...'"""
    html = Path("templates/index.html").read_text(encoding="utf-8")
    for mid, close_fn in TARGET_MODALS:
        pattern = rf'<div\s+id="{mid}"[^>]*>'
        m = re.search(pattern, html)
        assert m is not None, f"Không tìm thấy thẻ div với id='{mid}' trong index.html"
        tag = m.group(0)
        expected_onclick = f'onclick="if(event.target === this) {close_fn}"'
        assert expected_onclick in tag, f"Modal #{mid} thiếu backdrop click '{expected_onclick}'. Tag hiện tại: {tag}"

def test_app_js_active_modals_contains_all_targets():
    """Kiểm tra app.js ESC handler có đầy đủ tất cả các modal ID mục tiêu"""
    app_js = Path("static/js/app.js").read_text(encoding="utf-8")
    for mid, _ in TARGET_MODALS:
        assert f"'{mid}'" in app_js or f'"{mid}"' in app_js, f"app.js thiếu modal '{mid}' trong activeModals"
    # Các modal nhập liệu quan trọng vẫn phải đóng được bằng ESC dù không có backdrop click
    for mid in NO_BACKDROP_CLOSE_MODALS:
        assert f"'{mid}'" in app_js or f'"{mid}"' in app_js, f"app.js thiếu modal '{mid}' trong activeModals (ESC handler)"

def test_important_input_modals_have_no_backdrop_close():
    """Modal tạo đơn nhập hàng/OEM/phiếu thu-chi/hoàn ứng cố ý KHÔNG đóng khi click
    ra ngoài — chỉ đóng bằng nút ✕ hoặc ESC, tránh mất dữ liệu đang nhập khi lỡ tay
    click ra backdrop."""
    html = Path("templates/index.html").read_text(encoding="utf-8")
    for mid in NO_BACKDROP_CLOSE_MODALS:
        pattern = rf'<div\s+id="{mid}"[^>]*>'
        m = re.search(pattern, html)
        assert m is not None, f"Không tìm thấy thẻ div với id='{mid}' trong index.html"
        tag = m.group(0)
        assert "if(event.target === this)" not in tag, (
            f"Modal #{mid} vẫn còn backdrop click — phải bỏ để tránh mất dữ liệu khi lỡ tay click ra ngoài. Tag hiện tại: {tag}"
        )
