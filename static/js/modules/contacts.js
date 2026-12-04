        let currentContactTab = 'customer';
        let contactSearchDebounceTimer = null;
        let customerPage = 1;
        let supplierPage = 1;
        let contactsServerState = {
            items: [],
            total: 0,
            customer_count: 0,
            customer_debt: 0,
            suppliers: [],
            reqSeq: 0,
        };

        async function loadCustomerPageServer() {
            const seq = ++contactsServerState.reqSeq;
            const q = (document.getElementById('search-contacts-input')?.value || '').trim();
            const offset = Math.max(0, (customerPage - 1) * 20);
            const url = `/api/contacts?type=customer&paginated=1&limit=20&offset=${offset}${q ? '&search=' + encodeURIComponent(q) : ''}`;
            const res = await fetch(url);
            if (!res.ok || seq !== contactsServerState.reqSeq) return false;
            const data = await res.json();
            contactsServerState.items = Array.isArray(data.items) ? data.items : [];
            contactsServerState.total = Number(data.total || 0);
            contactsServerState.customer_count = Number(data.customer_count || 0);
            contactsServerState.customer_debt = Number(data.customer_debt || 0);

            const byId = new Map();
            for (const c of (window.allContacts || [])) {
                if (c && c.id) byId.set(c.id, c);
            }
            for (const c of contactsServerState.items) byId.set(c.id, c);
            for (const s of contactsServerState.suppliers) byId.set(s.id, s);
            allContacts = Array.from(byId.values());
            window.allContacts = allContacts;
            return true;
        }

        async function changeCustomerPage(p) {
            customerPage = p;
            await loadCustomerPageServer();
            renderContactsTables();
        }
        window.changeCustomerPage = changeCustomerPage;

        function changeSupplierPage(p) {
            supplierPage = p;
            renderContactsTables();
        }
        window.changeSupplierPage = changeSupplierPage;

        function switchContactTab(tabType) {
            currentContactTab = tabType;
            const btnCust = document.getElementById('btn-contact-tab-customer');
            const btnSupp = document.getElementById('btn-contact-tab-supplier');
            const viewCust = document.getElementById('view-contacts-customer');
            const viewSupp = document.getElementById('view-contacts-supplier');

            if (tabType === 'customer') {
                if (btnCust) btnCust.className = 'px-4 py-2 font-bold rounded-l-md bg-sky-700 text-white flex items-center gap-1.5';
                if (btnSupp) btnSupp.className = 'px-4 py-2 font-bold rounded-r-md bg-white text-slate-700 border hover:bg-gray-50 flex items-center gap-1.5';
                if (viewCust) viewCust.classList.remove('hidden');
                if (viewSupp) viewSupp.classList.add('hidden');
            } else {
                if (btnCust) btnCust.className = 'px-4 py-2 font-bold rounded-l-md bg-white text-slate-700 border hover:bg-gray-50 flex items-center gap-1.5';
                if (btnSupp) btnSupp.className = 'px-4 py-2 font-bold rounded-r-md bg-sky-700 text-white flex items-center gap-1.5';
                if (viewCust) viewCust.classList.add('hidden');
                if (viewSupp) viewSupp.classList.remove('hidden');
            }
            renderContactsTables();
        }

        function filterContactsType(type) {
            if (type === 'supplier') switchContactTab('supplier');
            else switchContactTab('customer');
        }

        function debounceFilterContacts() {
            clearTimeout(contactSearchDebounceTimer);
            contactSearchDebounceTimer = setTimeout(async () => {
                customerPage = 1;
                supplierPage = 1;
                await loadCustomerPageServer();
                renderContactsTables();
            }, 220);
        }

        function renderContactsTables() {
            const q = (document.getElementById('search-contacts-input')?.value || '').trim().toLowerCase();
            const tbodyCust = document.getElementById('table-customers');
            const tbodySupp = document.getElementById('table-suppliers');

            const allSupp = contactsServerState.suppliers.length > 0
                ? contactsServerState.suppliers
                : (allContacts || []).filter(c => c.type === 'supplier');

            // Update badges & KPI từ tổng thực tế toàn bảng trên Server
            const badgeCust = document.getElementById('badge-count-customers');
            const badgeSupp = document.getElementById('badge-count-suppliers');
            if (badgeCust) badgeCust.textContent = contactsServerState.customer_count;
            if (badgeSupp) badgeSupp.textContent = allSupp.length;

            const custDebt = contactsServerState.customer_debt;
            const suppDebt = allSupp.reduce((sum, c) => sum + (c.total_debt !== undefined ? c.total_debt : (c.debt || 0)), 0);
            const elCustCount = document.getElementById('kpi-contacts-customers');
            const elSuppCount = document.getElementById('kpi-contacts-suppliers');
            const elCustDebt = document.getElementById('kpi-contacts-cust-debt');
            const elSuppDebt = document.getElementById('kpi-contacts-supp-debt');
            if (elCustCount) elCustCount.textContent = contactsServerState.customer_count;
            if (elSuppCount) elSuppCount.textContent = allSupp.length;
            if (elCustDebt) elCustDebt.textContent = formatMoney(custDebt);
            if (elSuppDebt) elSuppDebt.textContent = formatMoney(suppDebt);

            // Filter NCC tại client (chỉ có vài chục NCC)
            const qDigits = q.replace(/\D+/g, '');
            const matchContactByQuery = (c) => {
                if (!q) return true;
                const phoneTokens = typeof window.buildContactPhoneSearchTokens === 'function'
                    ? window.buildContactPhoneSearchTokens(c.phone)
                    : String(c.phone || '');
                const hay = `${c.name || ''} ${c.phone || ''} ${phoneTokens} ${c.address || ''} ${c.code || ''}`.toLowerCase();
                if (hay.includes(q)) return true;
                if (qDigits.length >= 3 && phoneTokens.includes(qDigits)) return true;
                if (typeof removeVietnameseTones === 'function' && removeVietnameseTones(hay).includes(removeVietnameseTones(q))) return true;
                return false;
            };
            const filteredSupp = allSupp.filter(matchContactByQuery);
            const pagedCust = contactsServerState.items || [];
            const totalCust = contactsServerState.total || 0;

            // 1. Render Customers Table (phân trang trực tiếp từ SQLite Server — mỗi trang ~5 KB)
            if (tbodyCust) {
                if (pagedCust.length === 0) {
                    tbodyCust.innerHTML = '<tr><td colspan="10" class="p-6 text-center text-gray-400">Không tìm thấy khách hàng nào</td></tr>';
                    if (typeof renderPaginationBar === 'function') renderPaginationBar('pagination-contacts-customer', 1, 1, 0, 'changeCustomerPage');
                } else {
                    const totalCustPages = Math.ceil(totalCust / 20) || 1;
                    if (customerPage > totalCustPages) customerPage = totalCustPages;
                    if (customerPage < 1) customerPage = 1;
                    tbodyCust.innerHTML = pagedCust.map((c, idx) => {
                        const code = c.code || ('KH' + String(c.id).padStart(4, '0'));
                        const safeName = escapeJs(c.name || '');
                        const petCount = c.pets_count || c.pet_count || 0;
                        const groupBadge = c.group_name || (c.segment_name)
                            ? `<span class="bg-sky-50 text-sky-700 font-bold px-2 py-0.5 rounded border border-sky-200 text-xs">${c.group_name || c.segment_name}</span>`
                            : `<span class="text-gray-400  text-xs">Mặc định</span>`;
                        const debtStyle = c.debt > 0 ? 'text-rose-600 font-bold' : 'text-gray-400';
                        const spaBal = Number(c.spa_wallet_balance || 0);
                        const spaBalHtml = spaBal > 0
                            ? `<span class="font-bold text-emerald-600 bg-emerald-50 px-2 py-0.5 rounded border border-emerald-200">${formatMoney(spaBal)}</span>`
                            : `<span class="text-gray-400 font-mono">0 đ</span>`;

                        return `
                        <tr class="card-row card-row-anim text-xs select-none" style="--row-idx: ${idx};">
                            <td class="p-2.5 font-mono font-bold text-sky-700">${code}</td>
                            <td class="p-2.5 font-bold text-slate-800">${c.name}</td>
                            <td class="p-2.5 font-mono text-gray-600">${c.phone || '<span class="text-gray-300">---</span>'}</td>
                            <td class="p-2.5 text-gray-500">${c.address || '<span class="text-gray-300">---</span>'}</td>
                            <td class="p-2.5 text-center">
                                <button onclick="openCustomerPetsModal(${c.id}, '${safeName}')" class="px-2 py-0.5 rounded font-bold text-xs bg-sky-50 hover:bg-sky-100 text-sky-700 border border-sky-200 shadow-sm transition">
                                    🐾 ${petCount} bé
                                </button>
                            </td>
                            <td class="p-2.5 text-center">${groupBadge}</td>
                            <td class="p-2.5 text-right font-mono">${spaBalHtml}</td>
                            <td class="p-2.5 text-right font-mono ${debtStyle}">${formatMoney(c.debt || 0)}</td>
                            <td class="p-2.5 text-center">
                                <div class="font-semibold text-slate-700">${c.creator_name || '<span class="text-slate-400 font-normal">Hệ thống</span>'}</div>
                                <div class="text-[10px] text-slate-400 font-mono" title="${c.created_at || ''}">${(c.created_at || '').slice(0, 10) || '---'}</div>
                            </td>
                            <td class="p-2.5 text-center space-x-1 whitespace-nowrap">
                                ${c.debt > 0 ? `<button onclick="openPayDebtModal(${c.id})" class="bg-emerald-600 hover:bg-emerald-700 text-white px-2 py-1 rounded text-xs font-bold shadow">💵 Thu nợ</button>` : ''}
                                <button onclick="viewContactDetail(${c.id})" class="bg-slate-100 hover:bg-slate-200 text-slate-700 px-2 py-1 rounded border text-xs font-bold">👁️</button>
                                <button onclick="editContact(${c.id})" class="text-sky-600 hover:text-sky-800 px-1.5 py-1 border border-sky-200 rounded text-xs font-bold">✏️</button>
                                ${c.id !== 1 && (!c.debt || c.debt === 0) ? `<button onclick="deleteContact(${c.id})" class="text-rose-600 hover:text-rose-800 px-1.5 py-1 border border-rose-200 rounded text-xs font-bold">🗑️</button>` : ''}
                            </td>
                        </tr>
                        `;
                    }).join('');
                    if (typeof renderPaginationBar === 'function') {
                        renderPaginationBar('pagination-contacts-customer', customerPage, totalCustPages, totalCust, 'changeCustomerPage');
                    }
                }
            }

            // 2. Render Suppliers Table
            if (tbodySupp) {
                if (filteredSupp.length === 0) {
                    tbodySupp.innerHTML = '<tr><td colspan="8" class="p-6 text-center text-gray-400">Không tìm thấy nhà cung cấp nào</td></tr>';
                    if (typeof renderPaginationBar === 'function') renderPaginationBar('pagination-contacts-supplier', 1, 1, 0, 'changeSupplierPage');
                } else {
                    const totalSupp = filteredSupp.length;
                    const totalSuppPages = Math.ceil(totalSupp / 20) || 1;
                    if (supplierPage > totalSuppPages) supplierPage = totalSuppPages;
                    if (supplierPage < 1) supplierPage = 1;
                    const pagedSupp = filteredSupp.slice((supplierPage - 1) * 20, supplierPage * 20);
                    tbodySupp.innerHTML = pagedSupp.map((c, idx) => {
                        const code = c.code || ('NCC' + String(c.id).padStart(4, '0'));
                        const debtCompany = Number(c.debt_company ?? c.initial_debt_company ?? 0);
                        const debtPersonal = Number(c.debt_personal ?? c.initial_debt_personal ?? 0);
                        const totalDebt = c.total_debt !== undefined ? Number(c.total_debt) : (c.debt !== undefined ? Number(c.debt) : (debtCompany + debtPersonal));
                        const debtStyle = totalDebt > 0 ? 'text-amber-700 font-bold' : 'text-gray-400';

                        return `
                        <tr class="card-row card-row-anim text-xs select-none" style="--row-idx: ${idx};">
                            <td class="p-2.5 font-mono font-bold text-amber-700">${code}</td>
                            <td class="p-2.5 font-bold text-slate-800">${c.name}</td>
                            <td class="p-2.5 font-mono text-gray-600">${c.phone || '<span class="text-gray-300">---</span>'}</td>
                            <td class="p-2.5 text-gray-500">${c.address || '<span class="text-gray-300">---</span>'}</td>
                            <td class="p-2.5 text-right font-mono ${debtCompany > 0 ? 'text-sky-700 font-bold' : 'text-gray-400'}">${formatMoney(debtCompany)}</td>
                            <td class="p-2.5 text-right font-mono ${debtPersonal > 0 ? 'text-amber-600 font-bold' : 'text-gray-400'}">${formatMoney(debtPersonal)}</td>
                            <td class="p-2.5 text-right font-mono ${debtStyle}">${formatMoney(totalDebt)}</td>
                            <td class="p-2.5 text-center space-x-1 whitespace-nowrap">
                                ${totalDebt > 0 ? `<button onclick="openPayDebtModal(${c.id})" class="bg-amber-600 hover:bg-amber-700 text-white px-2 py-1 rounded text-xs font-bold shadow">💳 Trả nợ</button>` : ''}
                                <button onclick="viewContactDetail(${c.id})" class="bg-slate-100 hover:bg-slate-200 text-slate-700 px-2 py-1 rounded border text-xs font-bold">👁️</button>
                                <button onclick="editContact(${c.id})" class="text-sky-600 hover:text-sky-800 px-1.5 py-1 border border-sky-200 rounded text-xs font-bold">✏️</button>
                                ${c.id !== 1 && (!totalDebt || totalDebt === 0) ? `<button onclick="deleteContact(${c.id})" class="text-rose-600 hover:text-rose-800 px-1.5 py-1 border border-rose-200 rounded text-xs font-bold">🗑️</button>` : ''}
                            </td>
                        </tr>
                        `;
                    }).join('');
                    if (typeof renderPaginationBar === 'function') {
                        renderPaginationBar('pagination-contacts-supplier', supplierPage, totalSuppPages, totalSupp, 'changeSupplierPage');
                    }
                }
            }
        }

        async function loadContacts() {
            try {
                const [, suppRes] = await Promise.all([
                    loadCustomerPageServer(),
                    fetch('/api/contacts?type=supplier')
                ]);
                if (suppRes && suppRes.ok) {
                    const suppData = await suppRes.json();
                    contactsServerState.suppliers = Array.isArray(suppData) ? suppData : [];
                }
                const byId = new Map();
                for (const c of (window.allContacts || [])) {
                    if (c && c.id && c.type !== 'supplier') byId.set(c.id, c);
                }
                for (const c of contactsServerState.items) byId.set(c.id, c);
                for (const s of contactsServerState.suppliers) byId.set(s.id, s);
                allContacts = Array.from(byId.values());
                window.allContacts = allContacts;

                const custSelect = document.getElementById('pos-customer');
                const suppSelect = document.getElementById('purchase-supplier');

                if (custSelect) {
                    custSelect.innerHTML = contactsServerState.items.map(c => `<option value="${c.id}">${c.name}</option>`).join('');
                }
                if (suppSelect) {
                    suppSelect.innerHTML = '<option value="">-- Chọn Nhà Cung Cấp --</option>' +
                        contactsServerState.suppliers.map(c => `<option value="${c.id}">${c.name} (${c.phone || 'Không SĐT'})</option>`).join('');
                }

                renderContactsTables();
            } catch (e) {
                console.error("loadContacts error:", e);
            }
        }

        function addPhoneField(value = '') {
            const wrap = document.getElementById('contact-form-phones-wrap');
            const row = document.createElement('div');
            row.className = 'flex items-center gap-1.5';
            row.innerHTML = `
                <input type="text" class="contact-phone-input border p-2 rounded w-full" placeholder="VD: 0908123456" value="${(value || '').replace(/"/g, '&quot;')}">
                <button type="button" onclick="this.parentElement.remove()" class="text-rose-500 hover:text-rose-700 font-bold px-1.5">✕</button>
            `;
            wrap.appendChild(row);
        }
        function getContactFormPhones() {
            return Array.from(document.querySelectorAll('#contact-form-phones-wrap .contact-phone-input'))
                .map(i => i.value.trim()).filter(v => v);
        }
        function setContactFormPhones(phoneStr) {
            const wrap = document.getElementById('contact-form-phones-wrap');
            wrap.innerHTML = '';
            const rawParts = (phoneStr || '').split(/[,;/|_]+/).map(p => p.trim()).filter(p => p);
            const phones = [];
            rawParts.forEach(rp => {
                const digits = rp.replace(/\s+/g, '');
                const m20 = digits.match(/^(0\d{9})(0\d{9,10})$/);
                if (m20) {
                    phones.push(m20[1], m20[2]);
                } else {
                    phones.push(rp);
                }
            });
            if (phones.length === 0) phones.push('');
            phones.forEach(p => addPhoneField(p));
        }

        function openContactModal(defaultType = 'customer') {
            document.getElementById('contact-form-id').value = '';
            document.getElementById('modal-contact-title').textContent = defaultType === 'customer' ? 'Thêm Khách Hàng Mới' : 'Thêm Nhà Cung Cấp Mới';
            const typeSelect = document.getElementById('contact-form-type');
            if (typeSelect) typeSelect.value = defaultType;
            document.getElementById('contact-form-name').value = '';
            setContactFormPhones('');
            const emailEl = document.getElementById('contact-form-email');
            if (emailEl) emailEl.value = '';
            document.getElementById('contact-form-address').value = '';
            const debtEl = document.getElementById('contact-form-debt');
            if (debtEl) debtEl.value = '0';
            const debtCompEl = document.getElementById('contact-form-debt-company');
            if (debtCompEl) debtCompEl.value = '0';
            const debtPersEl = document.getElementById('contact-form-debt-personal');
            if (debtPersEl) debtPersEl.value = '0';

            toggleContactFormDebtFields(defaultType);
            
            // Populate segments
            const segSelect = document.getElementById('contact-form-segment');
            if (segSelect) {
                if (defaultType === 'customer') {
                    segSelect.parentElement.classList.remove('hidden');
                    fetch('/api/customer-segments').then(r => r.json()).then(segments => {
                        segSelect.innerHTML = '<option value="">-- Không phân nhóm (Mặc định) --</option>' +
                            segments.map(s => `<option value="${s.id}">${s.name} (${s.discount_percent}% off)</option>`).join('');
                    }).catch(() => {});
                } else {
                    segSelect.parentElement.classList.add('hidden');
                }
            }
            document.getElementById('modal-contact').classList.remove('hidden');
        }

        function onContactTypeChange() {
            const type = document.getElementById('contact-form-type')?.value || 'customer';
            toggleContactFormDebtFields(type);
            const segSelect = document.getElementById('contact-form-segment');
            if (segSelect) {
                if (type === 'customer') {
                    segSelect.parentElement.classList.remove('hidden');
                } else {
                    segSelect.parentElement.classList.add('hidden');
                }
            }
        }

        function toggleContactFormDebtFields(type) {
            const suppDebtBox = document.getElementById('contact-supplier-split-debt');
            const custDebtBox = document.getElementById('contact-customer-single-debt');
            const debtLabel = document.getElementById('contact-debt-label');
            const isSupp = (type === 'supplier');

            if (debtLabel) {
                debtLabel.textContent = isSupp ? 'Công Nợ Đầu Kỳ / Nhập Tay Phân Theo Quỹ (đ):' : 'Công Nợ Đầu Kỳ (đ):';
            }
            if (suppDebtBox) {
                if (isSupp) suppDebtBox.classList.remove('hidden');
                else suppDebtBox.classList.add('hidden');
            }
            if (custDebtBox) {
                if (isSupp) custDebtBox.classList.add('hidden');
                else custDebtBox.classList.remove('hidden');
            }
        }

        function editContact(id) {
            const c = (allContacts || []).find(item => item.id === id) || (typeof posContacts !== 'undefined' ? (posContacts || []).find(item => item.id === id) : null);
            if (!c) return;
            document.getElementById('contact-form-id').value = c.id;
            document.getElementById('modal-contact-title').textContent = c.type === 'customer' ? 'Sửa Thông Tin Khách Hàng' : 'Sửa Thông Tin Nhà Cung Cấp';
            const typeSelect = document.getElementById('contact-form-type');
            if (typeSelect) typeSelect.value = c.type;
            document.getElementById('contact-form-name').value = c.name;
            setContactFormPhones(c.phone || '');
            const emailEl = document.getElementById('contact-form-email');
            if (emailEl) emailEl.value = c.email || '';
            document.getElementById('contact-form-address').value = c.address || '';
            const debtEl = document.getElementById('contact-form-debt');
            if (debtEl) debtEl.value = c.debt || 0;
            const debtCompEl = document.getElementById('contact-form-debt-company');
            if (debtCompEl) debtCompEl.value = c.initial_debt_company || 0;
            const debtPersEl = document.getElementById('contact-form-debt-personal');
            if (debtPersEl) debtPersEl.value = c.initial_debt_personal || 0;

            toggleContactFormDebtFields(c.type);
            
            const segSelect = document.getElementById('contact-form-segment');
            if (segSelect) {
                if (c.type === 'customer') {
                    segSelect.parentElement.classList.remove('hidden');
                    fetch('/api/customer-segments').then(r => r.json()).then(segments => {
                        segSelect.innerHTML = '<option value="">-- Không phân nhóm (Mặc định) --</option>' +
                            segments.map(s => `<option value="${s.id}" ${s.id === c.segment_id ? 'selected' : ''}>${s.name} (${s.discount_percent}% off)</option>`).join('');
                    }).catch(() => {});
                } else {
                    segSelect.parentElement.classList.add('hidden');
                }
            }
            document.getElementById('modal-contact').classList.remove('hidden');
        }

        function closeContactModal() {
            document.getElementById('modal-contact').classList.add('hidden');
        }
        window.closeContactModal = closeContactModal;

        async function submitContactForm() {
            const id = document.getElementById('contact-form-id').value;
            const type = document.getElementById('contact-form-type').value;
            const name = document.getElementById('contact-form-name').value.trim();
            const phone = getContactFormPhones().join(', ');
            const email = (document.getElementById('contact-form-email')?.value || '').trim();
            const address = document.getElementById('contact-form-address').value.trim();
            const segVal = document.getElementById('contact-form-segment')?.value;
            const segment_id = segVal ? parseInt(segVal) : null;
            const debtVal = document.getElementById('contact-form-debt')?.value;
            const debt = debtVal !== undefined && debtVal !== '' ? parseFloat(debtVal) : 0.0;
            const debtCompVal = document.getElementById('contact-form-debt-company')?.value;
            const initial_debt_company = debtCompVal !== undefined && debtCompVal !== '' ? parseFloat(debtCompVal) : 0.0;
            const debtPersVal = document.getElementById('contact-form-debt-personal')?.value;
            const initial_debt_personal = debtPersVal !== undefined && debtPersVal !== '' ? parseFloat(debtPersVal) : 0.0;

            if (!name) {
                alert('Vui lòng nhập họ tên hoặc tên đơn vị đối tác!');
                return;
            }

            try {
                if (id) {
                    const res = await fetch(`/api/contacts/${id}`, {
                        method: 'PUT',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ 
                            name, phone, email, address, segment_id, debt,
                            initial_debt_company, initial_debt_personal 
                        })
                    });
                    if (!res.ok) {
                        const err = await res.json();
                        alert('Lỗi cập nhật: ' + (err.detail || 'Không thể cập nhật'));
                        return;
                    }
                } else {
                    let res = await fetch('/api/contacts', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ 
                            type, name, phone, email, address, segment_id, debt,
                            initial_debt_company, initial_debt_personal 
                        })
                    });
                    if (!res.ok) {
                        const err = await res.json();
                        alert('Lỗi tạo mới: ' + (err.detail || 'Không thể tạo mới'));
                        return;
                    }
                }
                closeContactModal();
                await loadContacts();
                if (typeof initPOS === 'function') initPOS();
                // Nếu vừa sửa đúng khách hàng đang chọn trong POS, cập nhật lại info hiển thị
                if (id && typeof getActiveTab === 'function') {
                    const tab = getActiveTab();
                    if (tab && tab.customer && String(tab.customer.id) === String(id)) {
                        try {
                            const r = await fetch(`/api/contacts/${id}`);
                            const fresh = await r.json();
                            tab.customer = { ...tab.customer, ...fresh };
                            if (typeof updateCustomerUI === 'function') updateCustomerUI(tab.customer);
                        } catch (e) {}
                    }
                }
            } catch (e) {
                console.error("submitContactForm err:", e);
                alert("Lỗi kết nối máy chủ");
            }
        }

        async function deleteContact(id) {
            const c = (allContacts || []).find(item => item.id === id);
            const name = c ? c.name : 'đối tác này';
            const role = c ? (c.type === 'customer' ? 'khách hàng' : 'nhà cung cấp') : 'đối tác';

            let confirmed = false;
            if (typeof window.showConfirmModal === 'function') {
                confirmed = await window.showConfirmModal({
                    title: `Xác Nhận Xóa ${c ? (c.type === 'customer' ? 'Khách Hàng' : 'Nhà Cung Cấp') : 'Đối Tác'}`,
                    message: `Bạn có chắc chắn muốn xóa ${role} "${name}" không?`,
                    subMessage: 'Dữ liệu đối tác sẽ bị xóa vĩnh viễn khỏi danh bạ nếu không còn công nợ hoặc giao dịch liên quan.',
                    confirmText: 'Xác Nhận Xóa',
                    cancelText: 'Hủy bỏ',
                    type: 'danger',
                    icon: '🗑️'
                });
            } else if (typeof window.customConfirm === 'function') {
                confirmed = await window.customConfirm(`Bạn có chắc chắn muốn xóa ${role} "${name}"?`, `Xóa ${role}`, { type: 'danger', okText: 'Xóa' });
            } else {
                confirmed = confirm(`Bạn có chắc chắn muốn xóa đối tác "${name}"?`);
            }

            if (!confirmed) return;
            try {
                const res = await fetch(`/api/contacts/${id}`, { method: 'DELETE' });
                if (!res.ok) {
                    const err = await res.json();
                    alert(err.detail || 'Không thể xóa');
                    return;
                }
                if (typeof showToast === 'function') showToast(`Đã xóa ${name} thành công`, 'success');
                await loadContacts();
            } catch (e) {
                alert("Lỗi kết nối máy chủ");
            }
        }

        async function openPayDebtModal(id, orderId = null) {
            let c = (allContacts || []).find(item => item.id === id) || (typeof posContacts !== 'undefined' ? (posContacts || []).find(item => item.id === id) : null);
            if (!c) {
                try {
                    const res = await fetch(`/api/contacts/${id}`);
                    if (res.ok) c = await res.json();
                } catch (e) {
                    console.error('Lỗi tải contact:', e);
                }
            }
            if (!c) return;
            document.getElementById('pay-debt-contact-id').value = c.id;
            const orderIdEl = document.getElementById('pay-debt-order-id');
            if (orderIdEl) orderIdEl.value = orderId || '';
            const titleEl = document.getElementById('modal-pay-debt-title');
            if (titleEl) {
                titleEl.textContent = orderId ? 'Thu Nợ Hóa Đơn' : 'Thanh Toán Công Nợ';
            }
            document.getElementById('pay-debt-contact-name').textContent = `${c.name} (${c.type === 'customer' ? 'Khách hàng' : 'Nhà cung cấp'})`;
            const isSupp = c.type === 'supplier';
            const debtCompany = Number(c.debt_company ?? c.initial_debt_company ?? 0);
            const debtPersonal = Number(c.debt_personal ?? c.initial_debt_personal ?? 0);
            const totalSuppDebt = isSupp ? (c.total_debt !== undefined ? Number(c.total_debt) : (c.debt !== undefined ? Number(c.debt) : (debtCompany + debtPersonal))) : Number(c.debt || 0);
            document.getElementById('pay-debt-current').textContent = isSupp
                ? `${formatMoney(totalSuppDebt)} (Cty: ${formatMoney(debtCompany)} | Cá nhân: ${formatMoney(debtPersonal)})`
                : formatMoney(c.debt);

            const defaultFund = isSupp
                ? ((debtPersonal > 0 && debtCompany <= 0) ? 'PERSONAL' : 'COMPANY')
                : 'COMPANY';
            const fundRadios = document.querySelectorAll('input[name="pay-debt-fund"]');
            fundRadios.forEach(r => {
                r.checked = (r.value === defaultFund);
                r.onchange = () => {
                    if (!isSupp) return;
                    const chosen = r.value === 'PERSONAL' ? debtPersonal : debtCompany;
                    document.getElementById('pay-debt-amount').value = chosen > 0 ? chosen : 0;
                    const sel = document.getElementById('pay-debt-account');
                    if (sel && Array.isArray(window._payDebtActiveAccounts)) {
                        const match = window._payDebtActiveAccounts.find(a => (a.owner_type || 'COMPANY') === r.value && a.is_default)
                            || window._payDebtActiveAccounts.find(a => (a.owner_type || 'COMPANY') === r.value);
                        if (match) sel.value = String(match.id);
                    }
                };
            });

            const initialAmt = isSupp ? (defaultFund === 'PERSONAL' ? debtPersonal : debtCompany) : c.debt;
            document.getElementById('pay-debt-amount').value = initialAmt > 0 ? initialAmt : (totalSuppDebt || 0);
            document.getElementById('pay-debt-note').value = '';
            const dateEl = document.getElementById('pay-debt-date');
            if (dateEl) {
                dateEl.value = (typeof getLocalTodayDateStr === 'function') ? getLocalTodayDateStr() : new Intl.DateTimeFormat('en-CA').format(new Date());
            }

            const fundWrap = document.getElementById('pay-debt-fund-wrap');
            if (fundWrap) {
                fundWrap.style.display = isSupp ? 'block' : 'none';
            }

            // Nạp danh sách tài khoản thanh toán
            const accSelect = document.getElementById('pay-debt-account');
            if (accSelect) {
                try {
                    const res = await fetch('/api/payment-accounts');
                    if (res.ok) {
                        const accounts = await res.json();
                        const activeAccs = (accounts || []).filter(a => a.is_active);
                        window._payDebtActiveAccounts = activeAccs;
                        const preferred = isSupp
                            ? (activeAccs.find(a => (a.owner_type || 'COMPANY') === defaultFund && a.is_default) || activeAccs.find(a => (a.owner_type || 'COMPANY') === defaultFund))
                            : activeAccs.find(a => a.is_default);
                        const selId = preferred ? preferred.id : (activeAccs[0]?.id ?? null);
                        accSelect.innerHTML = activeAccs
                            .map(a => `<option value="${a.id}" ${a.id === selId ? 'selected' : ''}>${a.name} (${a.code})${a.account_type === 'bank' ? ' - NH' : ' - Tiền mặt'}</option>`)
                            .join('');
                    }
                } catch (e) {
                    console.error('Lỗi nạp payment accounts:', e);
                }
            }

            document.getElementById('modal-pay-debt').classList.remove('hidden');
        }

        function closePayDebtModal() {
            document.getElementById('modal-pay-debt').classList.add('hidden');
        }
        window.closePayDebtModal = closePayDebtModal;

        async function submitPayDebt() {
            const id = document.getElementById('pay-debt-contact-id').value;
            const amount = parseFloat(document.getElementById('pay-debt-amount').value) || 0;
            const note = document.getElementById('pay-debt-note').value.trim();
            const accEl = document.getElementById('pay-debt-account');
            const account_id = accEl ? (parseInt(accEl.value) || null) : null;
            const fundEl = document.querySelector('input[name="pay-debt-fund"]:checked');
            const fund_source = fundEl ? fundEl.value : 'COMPANY';
            const payment_date = document.getElementById('pay-debt-date')?.value || null;
            const orderIdVal = document.getElementById('pay-debt-order-id')?.value;
            const order_id = orderIdVal ? (parseInt(orderIdVal) || null) : null;

            if (amount <= 0) {
                alert('Số tiền thanh toán phải lớn hơn 0!');
                return;
            }

            try {
                const res = await fetch(`/api/contacts/${id}/pay-debt`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ amount, note, account_id, fund_source, payment_date, order_id })
                });
                if (!res.ok) {
                    const err = await res.json();
                    alert(err.detail || 'Lỗi khi thanh toán công nợ');
                    return;
                }
                closePayDebtModal();
                await loadContacts();
                if (typeof loadCashflowDebtsData === 'function') loadCashflowDebtsData();
                if (typeof loadCashbook === 'function') loadCashbook();
                if (typeof applyOrdersFilters === 'function') applyOrdersFilters();
                if (typeof window.applyOrdersFilters === 'function' && window.applyOrdersFilters !== applyOrdersFilters) window.applyOrdersFilters();
                if (typeof loadOrdersList === 'function') loadOrdersList();
                if (typeof window.loadOrdersList === 'function' && window.loadOrdersList !== loadOrdersList) window.loadOrdersList();
                if (typeof currentViewedOrderCode !== 'undefined' && currentViewedOrderCode) {
                    if (typeof viewOrderDetailModal === 'function') {
                        const viewModal = document.getElementById('modal-order-view');
                        if (viewModal && !viewModal.classList.contains('hidden')) {
                            viewOrderDetailModal(currentViewedOrderCode);
                        }
                    }
                }
                alert('Đã thanh toán công nợ và cập nhật sổ quỹ thành công!');
            } catch (e) {
                alert('Lỗi kết nối máy chủ');
            }
        }

        async function adjustSpaWallet() {
            const c = window._detailWalletContact;
            if (!c) return;
            const raw = prompt(`Số dư ví Spa hiện tại: ${formatMoney(c.balance)}\nNhập SỐ DƯ MỚI:`, String(c.balance));
            if (raw === null) return;
            const newBal = parseMoneyInput(raw);
            const reason = (prompt('Lý do điều chỉnh (bắt buộc):', '') || '').trim();
            if (!reason) { alert('Phải nhập lý do điều chỉnh.'); return; }
            const res = await fetch(`/api/topup/adjust/${c.id}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ new_balance: newBal, reason })
            });
            const out = await res.json().catch(() => ({}));
            if (!res.ok) { alert('Lỗi: ' + (out.detail || 'Không chỉnh được ví')); return; }
            await viewContactDetail(c.id);
        }
        window.adjustSpaWallet = adjustSpaWallet;

        async function viewContactDetail(id) {
            try {
                const res = await fetch(`/api/contacts/${id}`);
                if (!res.ok) {
                    alert('Không tìm thấy thông tin đối tác');
                    return;
                }
                const data = await res.json();
                document.getElementById('modal-contact-detail-name').textContent = `Chi Tiết: ${data.name}`;
                document.getElementById('detail-contact-type').textContent = data.type === 'customer' ? 'Khách Hàng' : 'Nhà Cung Cấp';
                document.getElementById('detail-contact-phone').textContent = data.phone || 'Chưa có';
                document.getElementById('detail-contact-address').textContent = data.address || 'Chưa có';
                document.getElementById('detail-contact-debt').textContent = formatMoney(data.debt);
                const elCreator = document.getElementById('detail-contact-creator');
                const elCreatedAt = document.getElementById('detail-contact-created-at');
                if (elCreator) elCreator.textContent = data.creator_name || 'Hệ thống';
                if (elCreatedAt) elCreatedAt.textContent = (data.created_at || '').slice(0, 16) || '---';

                // Điểm & Ví Spa
                const elPointsWrap = document.getElementById('detail-contact-points-wrap');
                const elWalletWrap = document.getElementById('detail-contact-spa-wallet-wrap');
                const elPoints = document.getElementById('detail-contact-points');
                const elWallet = document.getElementById('detail-contact-spa-wallet');
                const secWalletHist = document.getElementById('detail-contact-spa-wallet-section');
                const tbWalletHist = document.getElementById('detail-contact-spa-wallet-history');

                if (data.type === 'customer') {
                    if (elPointsWrap) elPointsWrap.classList.remove('hidden');
                    if (elWalletWrap) elWalletWrap.classList.remove('hidden');
                    if (secWalletHist) secWalletHist.classList.remove('hidden');
                    if (elPoints) elPoints.textContent = data.points || 0;
                    if (elWallet) elWallet.textContent = formatMoney(data.spa_wallet_balance || 0);
                    window._detailWalletContact = { id: data.id, balance: Number(data.spa_wallet_balance || 0) };
                    const btnAdj = document.getElementById('btn-adjust-spa-wallet');
                    if (btnAdj) btnAdj.classList.toggle('hidden', !(typeof Auth !== 'undefined' && Auth.hasRole('owner', 'admin')));

                    if (tbWalletHist) {
                        if (data.spa_wallet_history && data.spa_wallet_history.length > 0) {
                            tbWalletHist.innerHTML = data.spa_wallet_history.map(r => {
                                const isTopup = r.type === 'topup';
                                const isSpend = r.type === 'spend';
                                if (r.type === 'adjust') {
                                    const up = Number(r.amount) >= 0;
                                    return `
                                    <tr class="border-b hover:bg-amber-50/50">
                                        <td class="p-2 text-slate-500 font-mono">${formatDateTime(r.created_at) || '-'}</td>
                                        <td class="p-2"><span class="px-2 py-0.5 rounded text-xs font-bold bg-amber-100 text-amber-800">Điều chỉnh</span></td>
                                        <td class="p-2 text-right font-mono font-bold ${up ? 'text-emerald-600' : 'text-rose-600'}">${up ? '+' : '-'}${formatMoney(Math.abs(r.amount))}</td>
                                        <td class="p-2 text-right font-mono font-bold text-slate-700">${formatMoney(r.balance_after)}</td>
                                        <td class="p-2 text-slate-600">${typeof escapeHtml === 'function' ? escapeHtml(r.note || '') : (r.note || '')}</td>
                                    </tr>`;
                                }
                                const typeBadge = isTopup
                                    ? '<span class="px-2 py-0.5 rounded text-xs font-bold bg-emerald-100 text-emerald-800">⚡ Nạp gói</span>'
                                    : (isSpend ? '<span class="px-2 py-0.5 rounded text-xs font-bold bg-rose-100 text-rose-800">🛒 Chi tiêu</span>' : '<span class="px-2 py-0.5 rounded text-xs font-bold bg-sky-100 text-sky-800">Hoàn tiền</span>');
                                const sign = isTopup ? '+' : (isSpend ? '-' : '');
                                const amtColor = isTopup ? 'text-emerald-600 font-bold' : (isSpend ? 'text-rose-600 font-bold' : 'text-sky-600 font-bold');
                                const noteStr = r.note || (isTopup && r.package_name ? `Gói ${r.package_name}` : (r.order_code ? `Đơn ${r.order_code}` : '-'));

                                return `
                                    <tr class="border-b hover:bg-emerald-50/50">
                                        <td class="p-2 text-slate-500 font-mono">${formatDateTime(r.created_at) || '-'}</td>
                                        <td class="p-2">${typeBadge}</td>
                                        <td class="p-2 text-right font-mono ${amtColor}">${sign}${formatMoney(r.amount)}</td>
                                        <td class="p-2 text-right font-mono font-bold text-slate-700">${formatMoney(r.balance_after)}</td>
                                        <td class="p-2 text-slate-600">${noteStr}</td>
                                    </tr>
                                `;
                            }).join('');
                        } else {
                            tbWalletHist.innerHTML = '<tr><td colspan="5" class="p-3 text-center text-slate-400">Chưa có biến động ví Spa</td></tr>';
                        }
                    }
                } else {
                    if (elPointsWrap) elPointsWrap.classList.add('hidden');
                    if (elWalletWrap) elWalletWrap.classList.add('hidden');
                    if (secWalletHist) secWalletHist.classList.add('hidden');
                }

                const formatHistoryStatusBadge = (rawStatus) => {
                    const st = String(rawStatus || '').trim().toUpperCase();
                    if (!st) return '<span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-500 text-[11px] font-semibold">—</span>';
                    if (st === 'CANCELLED') return '<span class="px-1.5 py-0.5 rounded bg-rose-100 text-rose-700 text-[11px] font-bold">❌ Đã hủy</span>';
                    if (st === 'DRAFT') return '<span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-600 text-[11px] font-bold">📝 Nháp</span>';
                    if (st === 'RECEIVED' || st === 'COMPLETED') {
                        const lbl = data.type === 'customer' ? '✅ Hoàn thành' : '✅ Đã nhập';
                        return `<span class="px-1.5 py-0.5 rounded bg-emerald-100 text-emerald-700 text-[11px] font-bold">${lbl}</span>`;
                    }
                    if (st === 'PENDING') return '<span class="px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 text-[11px] font-bold">⏳ Chờ nhận</span>';
                    if (st === 'DEPOSITED') return '<span class="px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 text-[11px] font-bold">💰 Đã cọc</span>';
                    if (st === 'PRODUCING' || st === 'SENT') return `<span class="px-1.5 py-0.5 rounded bg-sky-100 text-sky-700 text-[11px] font-bold">${typeof escapeHtml === 'function' ? escapeHtml(rawStatus) : rawStatus}</span>`;
                    return `<span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-700 text-[11px] font-semibold">${typeof escapeHtml === 'function' ? escapeHtml(rawStatus) : rawStatus}</span>`;
                };

                const tbHist = document.getElementById('detail-contact-history');
                if (data.history && data.history.length > 0) {
                    tbHist.innerHTML = data.history.map(h => {
                        const stUpper = String(h.status || '').trim().toUpperCase();
                        const isCancelled = stUpper === 'CANCELLED';
                        const isDraft = stUpper === 'DRAFT';
                        const rowCls = (isCancelled || isDraft) ? 'border-b bg-slate-50/60 text-slate-400' : 'border-b hover:bg-gray-50';
                        const debtCls = (isCancelled || isDraft) ? 'text-slate-400 line-through' : 'text-rose-600 font-bold';
                        return `
                        <tr class="${rowCls}">
                            <td class="p-2 font-mono font-bold ${isCancelled ? 'text-slate-400 line-through' : 'text-sky-700'}">${h.code}</td>
                            <td class="p-2 text-gray-500">${formatDateTime(h.created_at) || '-'}</td>
                            <td class="p-2 text-center whitespace-nowrap">${formatHistoryStatusBadge(h.status)}</td>
                            <td class="p-2 text-right font-mono font-bold">${formatMoney(h.total_amount)}</td>
                            <td class="p-2 text-right font-mono ${isCancelled ? 'text-slate-400' : 'text-emerald-600'}">${formatMoney(h.paid_amount)}</td>
                            <td class="p-2 text-right font-mono ${debtCls}">${formatMoney(h.debt)}</td>
                        </tr>`;
                    }).join('');
                } else {
                    tbHist.innerHTML = '<tr><td colspan="6" class="p-3 text-center text-gray-400">Chưa có lịch sử giao dịch</td></tr>';
                }

                const tbCash = document.getElementById('detail-contact-cashbook');
                if (data.cashbook_history && data.cashbook_history.length > 0) {
                    tbCash.innerHTML = data.cashbook_history.map(c => `
                        <tr class="border-b hover:bg-gray-50">
                            <td class="p-2 font-mono font-bold">${c.code}</td>
                            <td class="p-2 text-gray-500">${formatDateTime(c.created_at) || '-'}</td>
                            <td class="p-2">${c.category}</td>
                            <td class="p-2 text-right font-mono font-bold ${c.type === 'in' ? 'text-emerald-600' : 'text-rose-600'}">
                                ${c.type === 'in' ? '+' : '-'}${formatMoney(c.amount)}
                            </td>
                            <td class="p-2 text-gray-500">${c.note || '-'}</td>
                        </tr>
                    `).join('');
                } else {
                    tbCash.innerHTML = '<tr><td colspan="5" class="p-3 text-center text-gray-400">Chưa có giao dịch sổ quỹ</td></tr>';
                }

                document.getElementById('modal-contact-detail').classList.remove('hidden');
            } catch (e) {
                alert('Lỗi khi tải thông tin chi tiết');
            }
        }

        // ==========================================
        // IMPORT / EXPORT EXCEL ĐỐI TÁC
        // ==========================================
        function openImportContactsModal() {
            const modal = document.getElementById('modal-contacts-import');
            if (modal) {
                const selectType = document.getElementById('import-contact-type') || document.getElementById('import-contacts-type');
                if (selectType) {
                    selectType.value = currentContactTab || 'customer';
                }
                modal.classList.remove('hidden');
            }
        }

        function closeImportContactsModal() {
            const modal = document.getElementById('modal-contacts-import');
            if (modal) modal.classList.add('hidden');
        }
        window.closeImportContactsModal = closeImportContactsModal;

        function downloadContactTemplate() {
            const type = (document.getElementById('import-contact-type') || document.getElementById('import-contacts-type'))?.value || 'customer';
            downloadWithAuth(`/api/contacts/template-excel?type=${encodeURIComponent(type)}&_t=${Date.now()}`, type === 'customer' ? 'Mau_Khach_Hang.xlsx' : 'Mau_Nha_Cung_Cap.xlsx');
        }

        async function submitImportContacts() {
            const type = (document.getElementById('import-contact-type') || document.getElementById('import-contacts-type'))?.value || 'customer';
            const fileInput = document.getElementById('import-contact-file') || document.getElementById('import-contacts-file');
            if (!fileInput || !fileInput.files || fileInput.files.length === 0) {
                alert('Vui lòng chọn file Excel để nhập!');
                return;
            }

            const formData = new FormData();
            formData.append('file', fileInput.files[0]);

            const btn = document.getElementById('btn-do-import-contacts') || document.getElementById('btn-submit-import-contacts');
            try {
                if (btn) { btn.disabled = true; btn.textContent = 'Đang xử lý...'; }

                const res = await fetch(`/api/contacts/import-excel?type=${type}`, {
                    method: 'POST',
                    body: formData
                });
                let result;
                try {
                    result = await res.json();
                } catch (_) {
                    const text = await res.text();
                    result = { detail: text || `HTTP ${res.status}` };
                }
                if (!res.ok) {
                    alert('Lỗi import: ' + (result.detail || 'Không thể nhập file'));
                    return;
                }
                alert(result.message || `Đã nhập thành công đối tác!`);
                closeImportContactsModal();
                fileInput.value = '';
                await loadContacts();
            } catch (e) {
                console.error("submitImportContacts err:", e);
                alert("Lỗi kết nối máy chủ: " + (e.message || e));
            } finally {
                if (btn) { btn.disabled = false; btn.textContent = '🚀 Bắt Đầu Import'; }
            }
        }

        function exportContactsExcel() {
            const type = currentContactTab || 'customer';
            downloadWithAuth(`/api/contacts/export-excel?type=${type}`, `Danh_Ba_${type}.xlsx`);
        }

        function closeContactDetailModal() {
            document.getElementById('modal-contact-detail').classList.add('hidden');
        }
        window.closeContactDetailModal = closeContactDetailModal;
