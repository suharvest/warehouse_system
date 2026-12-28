// ============ 导入导出模块 ============
import { t } from '../../../i18n.js';
import { API_BASE_URL, getCurrentWarehouseId } from '../api.js';
import { getCurrentProductName, getCurrentTab, getCurrentWarehouse } from '../state.js';
import { getBrowserTimeZone } from '../time.js';
import { showToast } from '../ui-components.js';

// 回调函数引用
let loadAllProductsFn = null;
let loadCategoriesFn = null;
let loadInventoryFn = null;
let loadDashboardDataFn = null;

// 设置回调
export function setImportExportCallbacks(callbacks) {
    loadAllProductsFn = callbacks.loadAllProducts;
    loadCategoriesFn = callbacks.loadCategories;
    loadInventoryFn = callbacks.loadInventory;
    loadDashboardDataFn = callbacks.loadDashboardData;
}

// 导入状态
let importPreviewData = null;
let pendingNewSkus = [];
let _importReasonCategories = null;

// In-flight guard：防止用户双击"确认导入"按钮重复执行导入
let isImporting = false;

// 根据操作类型获取默认原因分类
function _defaultReasonForOp(operation) {
    if (operation === 'in' || operation === 'new') return 'purchase';
    if (operation === 'out') return 'sell';
    return '';
}

// 从预览表行内下拉收集 reason_category 写回 preview data
function _collectRowReasonCategories() {
    if (!importPreviewData || !importPreviewData.preview) return;
    document.querySelectorAll('.import-row-reason').forEach(select => {
        const idx = parseInt(select.dataset.row);
        if (importPreviewData.preview[idx]) {
            importPreviewData.preview[idx].reason_category = select.value || null;
        }
    });
}

function _formatApiError(data, fallback) {
    if (!data) return fallback;
    // error 放在最前：后端的 HTTPException 处理器统一输出 {"error": ...}，只认 detail 会丢原因。
    if (typeof data.error === 'string') return data.error;
    if (typeof data.detail === 'string') return data.detail;
    if (Array.isArray(data.detail)) {
        return data.detail.map(item => item.msg || JSON.stringify(item)).join('\n');
    }
    return data.message || fallback;
}

// 生成行内原因下拉 HTML
function _reasonSelectHtml(index, operation) {
    if (operation === 'none') return '<td>-</td>';
    const cats = _importReasonCategories || { in: [], out: [] };
    const type = (operation === 'out') ? 'out' : 'in';
    const options = cats[type] || [];
    const defaultVal = _defaultReasonForOp(operation);
    const optionsHtml = options.map(c =>
        `<option value="${c.key}"${c.key === defaultVal ? ' selected' : ''}>${c.label}</option>`
    ).join('');
    return `<td><select class="import-row-reason" data-row="${index}" style="width:100%;min-width:80px;padding:2px 4px;font-size:12px;">${optionsHtml}</select></td>`;
}

// ============ 导出功能 ============
export function exportInventory() {
    const name = document.getElementById('filter-inventory-name').value.trim();
    const category = document.getElementById('filter-inventory-category').value;

    const statusContainer = document.getElementById('filter-inventory-status-dropdown');
    const selectedStatuses = [];
    if (statusContainer) {
        statusContainer.querySelectorAll('.dropdown-item.selected').forEach(item => {
            const value = item.getAttribute('data-value');
            if (value) selectedStatuses.push(value);
        });
    }

    const params = new URLSearchParams();
    if (name) params.set('name', name);
    if (category) params.set('category', category);
    if (selectedStatuses.length > 0) params.set('status', selectedStatuses.join(','));
    params.set('tz', getBrowserTimeZone());

    window.location.href = `${API_BASE_URL}/materials/export-excel?${params}`;
}

export function exportRecords() {
    const startDate = document.getElementById('filter-start-date').value;
    const endDate = document.getElementById('filter-end-date').value;
    const productName = document.getElementById('filter-records-product').value.trim();
    const type = document.getElementById('filter-record-type').value;

    const params = new URLSearchParams();
    if (startDate) params.set('start_date', startDate);
    if (endDate) params.set('end_date', endDate);
    if (productName) params.set('product_name', productName);
    if (type) params.set('record_type', type);
    const warehouseId = getCurrentWarehouseId();
    if (warehouseId) params.set('warehouse_id', warehouseId);
    params.set('tz', getBrowserTimeZone());

    window.location.href = `${API_BASE_URL}/inventory/export-excel?${params}`;
}

export function exportProductRecords() {
    if (!getCurrentProductName()) return;
    const params = new URLSearchParams();
    params.set('product_name', getCurrentProductName());
    const warehouseId = getCurrentWarehouseId();
    if (warehouseId) params.set('warehouse_id', warehouseId);
    params.set('tz', getBrowserTimeZone());
    window.location.href = `${API_BASE_URL}/inventory/export-excel?${params}`;
}

// 下载示例文件
export function downloadSampleExcel() {
    window.location.href = `${API_BASE_URL}/materials/import-excel/sample`;
}

// ============ 导入功能 ============
export async function showImportModal() {
    if (!getCurrentWarehouse()) {
        showToast(t('importRequiresWarehouse') || '请先选择一个仓库，再导入库存', 'info', 3500);
        return;
    }
    document.getElementById('import-modal').classList.add('show');
    document.getElementById('preview-area').style.display = 'none';
    document.getElementById('excel-file').value = '';
    document.getElementById('confirm-import-btn').disabled = true;
    importPreviewData = null;
    pendingNewSkus = [];
    const disableCheckbox = document.getElementById('confirm-disable-missing');
    if (disableCheckbox) disableCheckbox.checked = false;
    // 隐藏缺失SKU区域
    const missingArea = document.getElementById('missing-skus-area');
    if (missingArea) missingArea.style.display = 'none';
    // 预加载原因分类（供预览表行内下拉使用）
    if (!_importReasonCategories) {
        try {
            const resp = await fetch(`${API_BASE_URL}/reason-categories`);
            _importReasonCategories = await resp.json();
        } catch (e) {
            console.error('加载原因分类失败:', e);
        }
    }
}

export function closeImportModal() {
    document.getElementById('import-modal').classList.remove('show');
    importPreviewData = null;
    pendingNewSkus = [];
}

export async function handleFileSelect(event) {
    const file = event.target.files[0];
    if (!file) return;

    const formData = new FormData();
    formData.append('file', file);
    const params = new URLSearchParams();
    const warehouseId = getCurrentWarehouseId();
    if (warehouseId) params.set('warehouse_id', warehouseId);
    const query = params.toString();

    try {
        const response = await fetch(`${API_BASE_URL}/materials/import-excel/preview${query ? `?${query}` : ''}`, {
            method: 'POST',
            body: formData,
            credentials: 'include'
        });

        if (response.status === 401 || response.status === 403) {
            alert(t('noPermission') || '权限不足，请先登录或联系管理员');
            return;
        }

        const data = await response.json();

        if (data.success) {
            importPreviewData = data;
            pendingNewSkus = data.new_skus || [];
            renderImportPreview(data);
        } else {
            alert(data.message || t('parseFileFailed'));
        }
    } catch (error) {
        console.error('预览失败:', error);
        alert(t('previewFailed'));
    }
}

function renderMissingSkus(missingSkus, totalMissing) {
    let container = document.getElementById('missing-skus-area');

    // 如果容器不存在，创建它
    if (!container) {
        container = document.createElement('div');
        container.id = 'missing-skus-area';
        container.className = 'missing-skus-area';
        // 插入到预览区域之前
        const previewArea = document.getElementById('preview-area');
        previewArea.parentNode.insertBefore(container, previewArea);
    }

    if (totalMissing === 0) {
        container.style.display = 'none';
        return;
    }

    container.style.display = 'block';
    container.innerHTML = `
        <div class="missing-skus-header" onclick="this.parentNode.classList.toggle('expanded')">
            <span class="missing-skus-title">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <path d="M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z"/>
                    <line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>
                </svg>
                ${t('missingSku') || '缺失的SKU'}: <strong>${totalMissing}</strong> ${t('items') || '项'}
            </span>
            <span class="missing-skus-toggle">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <polyline points="6 9 12 15 18 9"/>
                </svg>
            </span>
        </div>
        <div class="missing-skus-list">
            <table class="preview-table">
                <thead>
                    <tr>
                        <th>SKU</th>
                        <th>${t('materialName') || '物料名称'}</th>
                        <th>${t('productCategory') || '分类'}</th>
                        <th>${t('currentStockCol') || '当前库存'}</th>
                    </tr>
                </thead>
                <tbody>
                    ${missingSkus.map(item => `
                        <tr>
                            <td>${item.sku}</td>
                            <td>${item.name}</td>
                            <td>${item.category}</td>
                            <td>${item.current_quantity}</td>
                        </tr>
                    `).join('')}
                </tbody>
            </table>
        </div>
    `;
}

function renderNewContactsBanner(newContacts) {
    let banner = document.getElementById('new-contacts-banner');
    if (!banner) {
        banner = document.createElement('div');
        banner.id = 'new-contacts-banner';
        banner.className = 'info-banner';
        const previewArea = document.getElementById('preview-area');
        previewArea.insertBefore(banner, previewArea.firstChild);
    }

    if (!newContacts || newContacts.length === 0) {
        banner.style.display = 'none';
        return;
    }

    banner.style.display = 'block';
    const names = newContacts.map(c => typeof c === 'string' ? c : c.name).join(', ');
    banner.innerHTML = `\u2139\uFE0F ${t('newContacts')}: ${newContacts.length} - ${names}`;
}

function renderWarningBanner(bannerId, titleKey, warnings) {
    let banner = document.getElementById(bannerId);
    if (!banner) {
        banner = document.createElement('div');
        banner.id = bannerId;
        banner.className = 'warning-banner';
        const previewArea = document.getElementById('preview-area');
        previewArea.insertBefore(banner, previewArea.firstChild);
    }

    if (!warnings || warnings.length === 0) {
        banner.style.display = 'none';
        banner.innerHTML = '';
        return;
    }

    // 后端已经把行号和处理方式写进文案了，这里只负责显示。
    // 用 textContent 逐条写入，不拼 innerHTML——文案里带客户的列名/物料编码，
    // 都来自 Excel，属于外部输入。
    banner.style.display = 'block';
    banner.innerHTML = '';
    const title = document.createElement('div');
    title.style.fontWeight = '600';
    title.textContent = '⚠️ ' + t(titleKey);
    banner.appendChild(title);
    warnings.forEach(w => {
        const line = document.createElement('div');
        line.textContent = w;
        banner.appendChild(line);
    });
}

function renderFormulaWarnings(warnings) {
    renderWarningBanner('formula-warning-banner', 'formulaWarningTitle', warnings);
}

// 简化模式下同 SKU 多行会凭空产生出入库流水，而库存最终数字往往仍是对的，
// 用户几乎不可能自己发现。这条必须在点确认之前就摆在眼前。
function renderDuplicateSkuWarnings(warnings) {
    renderWarningBanner('duplicate-sku-warning-banner',
                        'duplicateSkuWarningTitle', warnings);
}

function renderImportPreview(data) {
    document.getElementById('preview-area').style.display = 'block';
    document.getElementById('preview-in').textContent = data.total_in;
    document.getElementById('preview-out').textContent = data.total_out;
    document.getElementById('preview-new').textContent = data.total_new;

    const totalIn = parseInt(data.total_in) || 0;
    const totalOut = parseInt(data.total_out) || 0;
    const totalNew = parseInt(data.total_new) || 0;
    const totalMissing = parseInt(data.total_missing) || 0;
    const hasChanges = totalIn > 0 || totalOut > 0 || totalNew > 0;
    const hasMissing = totalMissing > 0;

    data._hasChanges = hasChanges;
    data._hasMissing = hasMissing;

    const reasonRow = document.getElementById('import-reason-note').closest('.form-row');
    const disableRow = document.getElementById('confirm-disable-missing').closest('.form-row');

    // 显示备注输入框（有变更时）
    if (hasChanges) {
        reasonRow.style.display = '';
    } else {
        reasonRow.style.display = 'none';
    }

    // 显示禁用选项（有缺失SKU时）
    if (hasMissing) {
        disableRow.style.display = '';
    } else {
        disableRow.style.display = 'none';
    }

    // 渲染缺失SKU列表
    renderMissingSkus(data.missing_skus || [], totalMissing);

    // 渲染新联系方提示
    renderNewContactsBanner(data.new_contacts || []);
    renderFormulaWarnings(data.formula_warnings || []);
    renderDuplicateSkuWarnings(data.duplicate_sku_warnings || []);

    const tbody = document.getElementById('preview-tbody');
    const thead = document.getElementById('preview-thead');
    tbody.innerHTML = '';

    const isBatchMode = data.is_batch_mode || false;
    const table = document.getElementById('preview-table');
    if (table) {
        table.classList.toggle('batch-mode', isBatchMode);
    }

    // 更新表头
    if (thead) {
        if (isBatchMode) {
            thead.innerHTML = `
                <tr>
                    <th>${t('materialCode')}</th>
                    <th>${t('materialName')}</th>
                    <th>${t('batchNo')}</th>
                    <th>${t('variant')}</th>
                    <th>${t('currentStockCol')}</th>
                    <th>${t('importQty')}</th>
                    <th>${t('difference')}</th>
                    <th>${t('location')}</th>
                    <th>${t('contact')}</th>
                    <th>${t('operation')}</th>
                    <th>${t('reasonCategory')}</th>
                </tr>
            `;
        } else {
            thead.innerHTML = `
                <tr>
                    <th>${t('materialCode')}</th>
                    <th>${t('materialName')}</th>
                    <th>${t('currentStockCol')}</th>
                    <th>${t('importQty')}</th>
                    <th>${t('difference')}</th>
                    <th>${t('operation')}</th>
                    <th>${t('reasonCategory')}</th>
                </tr>
            `;
        }
    }

    data.preview.forEach((item, rowIndex) => {
        const tr = document.createElement('tr');

        let opText = '', opClass = '';
        if (item.operation === 'in') {
            opText = t('inbound');
            opClass = 'type-in';
        } else if (item.operation === 'out') {
            opText = t('outbound');
            opClass = 'type-out';
        } else if (item.operation === 'new') {
            opText = t('newMaterial');
            opClass = 'type-new';
        } else {
            opText = t('noChange');
            opClass = 'type-none';
        }

        const currentQty = item.current_quantity !== null ? item.current_quantity : '-';
        const diffDisplay = item.difference > 0 ? `+${item.difference}` : item.difference;

        if (isBatchMode) {
            tr.innerHTML = `
                <td>${item.sku}</td>
                <td>${item.name}</td>
                <td>${item.batch_no || '-'}</td>
                <td>${item.variant || '-'}</td>
                <td>${currentQty}</td>
                <td>${item.import_quantity}</td>
                <td class="${item.difference > 0 ? 'diff-positive' : item.difference < 0 ? 'diff-negative' : ''}">${diffDisplay}</td>
                <td>${item.location || '-'}</td>
                <td>${item.contact_name || '-'}</td>
                <td><span class="type-badge ${opClass}">${opText}</span></td>
                ${_reasonSelectHtml(rowIndex, item.operation)}
            `;
        } else {
            const nameDisplay = item.variant ? `${item.name} <span style="color:#888">[${item.variant}]</span>` : item.name;
            tr.innerHTML = `
                <td>${item.sku}</td>
                <td>${nameDisplay}</td>
                <td>${currentQty}</td>
                <td>${item.import_quantity}</td>
                <td class="${item.difference > 0 ? 'diff-positive' : item.difference < 0 ? 'diff-negative' : ''}">${diffDisplay}</td>
                <td><span class="type-badge ${opClass}">${opText}</span></td>
                ${_reasonSelectHtml(rowIndex, item.operation)}
            `;
        }
        tbody.appendChild(tr);
    });

    document.getElementById('confirm-import-btn').disabled = false;
}

export async function confirmImport() {
    if (!importPreviewData) return;

    const hasChanges = importPreviewData._hasChanges;
    const hasMissing = importPreviewData._hasMissing;
    const wantDisableMissing = document.getElementById('confirm-disable-missing')?.checked || false;

    // 如果没有变更，也没有选择禁用缺失SKU，则无需导入
    if (!hasChanges && !wantDisableMissing) {
        alert(t('noChangesToImport') || '数据无变化，无需导入');
        closeImportModal();
        return;
    }

    // 读取每行的原因分类到 preview data
    if (hasChanges) {
        _collectRowReasonCategories();
    }

    if (pendingNewSkus.length > 0) {
        showNewSkuModal();
        return;
    }

    await executeImport(false);
}

function showNewSkuModal() {
    const list = document.getElementById('new-sku-list');
    list.innerHTML = '';

    pendingNewSkus.forEach(item => {
        const div = document.createElement('div');
        div.className = 'new-sku-item';
        div.innerHTML = `
            <span class="sku">${item.sku}</span>
            <span class="name">${item.name}</span>
            <span class="qty">${t('quantity')}: ${item.import_quantity}</span>
        `;
        list.appendChild(div);
    });

    document.getElementById('new-sku-modal').classList.add('show');
}

export function closeNewSkuModal() {
    document.getElementById('new-sku-modal').classList.remove('show');
}

export async function skipNewSkus() {
    closeNewSkuModal();
    await executeImport(false);
}

export async function confirmNewSkus() {
    closeNewSkuModal();
    await executeImport(true);
}

async function executeImport(confirmNewSkusFlag) {
    // 双击/重复提交保护
    if (isImporting) return;
    const confirmBtn = document.getElementById('confirm-import-btn');
    isImporting = true;
    if (confirmBtn) confirmBtn.disabled = true;

    const reasonNote = document.getElementById('import-reason-note').value.trim() || null;
    const confirmDisableMissing = document.getElementById('confirm-disable-missing')?.checked || false;

    // 确保每行都有 reason_category
    _collectRowReasonCategories();

    try {
        const response = await fetch(`${API_BASE_URL}/materials/import-excel/confirm`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Timezone': getBrowserTimeZone()
            },
            credentials: 'include',
            body: JSON.stringify({
                changes: importPreviewData.preview,
                reason_note: reasonNote,
                confirm_new_skus: confirmNewSkusFlag,
                confirm_disable_missing_skus: confirmDisableMissing,
                is_batch_mode: importPreviewData.is_batch_mode || false,
                warehouse_id: getCurrentWarehouseId()
            })
        });

        if (response.status === 401 || response.status === 403) {
            alert(t('noPermission') || '权限不足，请先登录或联系管理员');
            return;
        }

        const data = await response.json().catch(() => null);

        if (data && data.success) {
            alert(data.message);
            closeImportModal();
            if (loadAllProductsFn) loadAllProductsFn();
            if (loadCategoriesFn) loadCategoriesFn();
            if (getCurrentTab() === 'inventory' && loadInventoryFn) loadInventoryFn();
            if (getCurrentTab() === 'dashboard' && loadDashboardDataFn) loadDashboardDataFn();
        } else {
            // 500 之类的响应体不是 JSON（data === null），只弹「导入失败」会让现场
            // 无从排查，补上 HTTP 状态码。
            const fallback = response.ok
                ? t('importFailed')
                : `${t('importFailed')} (HTTP ${response.status})`;
            alert(_formatApiError(data, fallback));
        }
    } catch (error) {
        console.error('导入失败:', error);
        alert(t('importFailed'));
    } finally {
        isImporting = false;
        if (confirmBtn) confirmBtn.disabled = false;
    }
}
