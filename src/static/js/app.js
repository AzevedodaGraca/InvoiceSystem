/**
 * ============================================================================
 * InvoiceSystem Main Application Logic
 * Stage 5.4 — Visual Validation, Final Adjustments & Full English UI
 * ============================================================================
 */

import * as api from './api.js';

// Global Application State
const state = {
  isAuthenticated: false,
  isLoggingIn: false,
  isCheckingAuth: false,
  currentView: 'view-dashboard',
  pollingIntervalId: null,
  activeJobId: null,
  currentFile: null,
  invoices: {
    limit: 10,
    offset: 0,
    company: '',
    number: '',
    startDate: '',
    endDate: '',
  },
};

// ----------------------------------------------------------------------------
// Utility / Formatting Helpers (English Locale)
// ----------------------------------------------------------------------------

function formatCurrency(amount, currency = 'EUR') {
  if (amount === null || amount === undefined || amount === '') {
    return '—';
  }
  const num = typeof amount === 'number' ? amount : parseFloat(amount);
  if (isNaN(num)) {
    return '—';
  }

  const rawCurr = (currency || 'EUR').toUpperCase();

  // If currency is UNKNOWN or unrecognized, display as decimal with indicator
  if (rawCurr === 'UNKNOWN') {
    return `${num.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} (Unknown Currency)`;
  }

  try {
    return new Intl.NumberFormat('en-US', {
      style: 'currency',
      currency: rawCurr,
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    }).format(num);
  } catch (_) {
    return `${num.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${rawCurr}`;
  }
}

function formatDate(dateStr) {
  if (!dateStr) return '—';
  try {
    const parts = dateStr.split('-');
    if (parts.length === 3) {
      // YYYY-MM-DD -> Format to MMM DD, YYYY
      const year = parseInt(parts[0], 10);
      const month = parseInt(parts[1], 10) - 1;
      const day = parseInt(parts[2], 10);
      const d = new Date(Date.UTC(year, month, day));
      return d.toLocaleDateString('en-US', { year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC' });
    }
    const d = new Date(dateStr);
    return isNaN(d.getTime()) ? dateStr : d.toLocaleDateString('en-US', { year: 'numeric', month: 'short', day: 'numeric' });
  } catch (_) {
    return dateStr;
  }
}

function formatDateTime(dateTimeStr) {
  if (!dateTimeStr) return '—';
  try {
    const d = new Date(dateTimeStr);
    return isNaN(d.getTime()) ? dateTimeStr : d.toLocaleString('en-US', {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  } catch (_) {
    return dateTimeStr;
  }
}

function formatFileSize(bytes) {
  if (!bytes || bytes === 0) return '0 B';
  const k = 1024;
  const sizes = ['B', 'KB', 'MB', 'GB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return parseFloat((bytes / Math.pow(k, i)).toFixed(1)) + ' ' + sizes[i];
}

// ----------------------------------------------------------------------------
// Navigation (SPA Router without Reload)
// ----------------------------------------------------------------------------

export function switchView(targetViewId) {
  const views = ['view-dashboard', 'view-invoices', 'view-upload'];
  if (!views.includes(targetViewId)) return;

  state.currentView = targetViewId;

  // Toggle Section Views
  views.forEach(vId => {
    const sec = document.getElementById(vId);
    if (sec) {
      if (vId === targetViewId) {
        sec.classList.add('active');
        sec.style.display = 'flex';
      } else {
        sec.classList.remove('active');
        sec.style.display = 'none';
      }
    }
  });

  // Toggle Sidebar Active State
  const navItems = {
    'view-dashboard': 'nav-dashboard',
    'view-invoices': 'nav-invoices',
    'view-upload': 'nav-upload',
  };

  Object.entries(navItems).forEach(([viewId, navId]) => {
    const el = document.getElementById(navId);
    if (el) {
      if (viewId === targetViewId) {
        el.classList.add('active');
      } else {
        el.classList.remove('active');
      }
    }
  });

  // Update Page Header Titles
  const titleEl = document.getElementById('page-title');
  const subEl = document.getElementById('page-subtitle');
  if (titleEl && subEl) {
    if (targetViewId === 'view-dashboard') {
      titleEl.textContent = 'Dashboard';
      subEl.textContent = 'Consolidated overview of invoices and processing metrics';
      loadDashboard();
    } else if (targetViewId === 'view-invoices') {
      titleEl.textContent = 'Invoices';
      subEl.textContent = 'Search, filter, and review all processed invoices';
      loadInvoices();
    } else if (targetViewId === 'view-upload') {
      titleEl.textContent = 'Upload Invoice';
      subEl.textContent = 'Submit PDF documents for asynchronous OCR and data extraction';
    }
  }

  // Close mobile sidebar if open
  const sidebar = document.getElementById('app-sidebar');
  if (sidebar && window.innerWidth <= 768) {
    sidebar.classList.remove('open');
  }
}

// ----------------------------------------------------------------------------
// 1. Dashboard View Logic
// ----------------------------------------------------------------------------

export async function loadDashboard() {
  const totalCountEl = document.getElementById('val-total-invoices');
  const totalEurEl = document.getElementById('val-total-eur');
  const currListEl = document.getElementById('val-other-currencies-list');
  const currCountEl = document.getElementById('val-currencies-count');
  const latestAmountEl = document.getElementById('val-latest-invoice-amount');
  const latestDetailsEl = document.getElementById('val-latest-invoice-details');
  const recentTbody = document.getElementById('dashboard-recent-tbody');

  try {
    const summary = await api.getDashboardSummary();

    // 1. Total Count
    if (totalCountEl) {
      totalCountEl.textContent = summary.total_invoices_count.toLocaleString('en-US');
    }

    // 2. Total EUR
    if (totalEurEl) {
      totalEurEl.textContent = formatCurrency(summary.total_amount_eur, 'EUR');
    }

    // 3. Totals by Currency (Never combined into a single sum)
    if (currListEl) {
      currListEl.innerHTML = '';
      const currencies = Object.entries(summary.totals_by_currency || {});

      if (currencies.length === 0 || (currencies.length === 1 && currencies[0][0].toUpperCase() === 'EUR')) {
        if (currCountEl) currCountEl.textContent = 'Euro (EUR)';
        const pill = document.createElement('span');
        pill.className = 'currency-pill';
        pill.textContent = 'EUR only';
        currListEl.appendChild(pill);
      } else {
        const knownCount = currencies.filter(([c]) => c.toUpperCase() !== 'UNKNOWN').length;
        if (currCountEl) {
          currCountEl.textContent = knownCount > 1 ? `${knownCount} Currencies` : 'Multi-Currency';
        }

        currencies.forEach(([curr, total]) => {
          const pill = document.createElement('span');
          pill.className = 'currency-pill';
          if (curr.toUpperCase() === 'UNKNOWN') {
            pill.style.borderColor = 'var(--color-warning-border)';
            pill.style.color = 'var(--color-warning)';
            pill.textContent = `Unknown Currency: ${parseFloat(total).toLocaleString('en-US', { minimumFractionDigits: 2 })}`;
          } else {
            pill.textContent = `${curr}: ${formatCurrency(total, curr)}`;
          }
          currListEl.appendChild(pill);
        });
      }
    }

    // 4. Latest Invoice Stat Card (Driven by recent_invoices[0])
    if (latestAmountEl && latestDetailsEl) {
      if (summary.recent_invoices && summary.recent_invoices.length > 0) {
        const newest = summary.recent_invoices[0];
        latestAmountEl.textContent = formatCurrency(newest.total_amount, newest.currency);
        const supplier = newest.company_name || 'Unknown Supplier';
        const dateStr = formatDate(newest.invoice_date);
        latestDetailsEl.textContent = `${supplier} • ${dateStr}`;
      } else {
        latestAmountEl.textContent = 'No Invoices';
        latestDetailsEl.textContent = 'No activity recorded yet';
      }
    }

    // 5. Recent Invoices (up to 5)
    if (recentTbody) {
      recentTbody.innerHTML = '';
      if (!summary.recent_invoices || summary.recent_invoices.length === 0) {
        const tr = document.createElement('tr');
        const td = document.createElement('td');
        td.colSpan = 7;
        td.className = 'table-empty-state';
        td.textContent = 'No invoices recorded in the system yet.';
        tr.appendChild(td);
        recentTbody.appendChild(tr);
      } else {
        summary.recent_invoices.forEach(inv => {
          const tr = document.createElement('tr');

          // Supplier
          const tdCompany = document.createElement('td');
          tdCompany.style.fontWeight = '600';
          tdCompany.textContent = inv.company_name || 'Unknown';
          tr.appendChild(tdCompany);

          // Invoice Number
          const tdNum = document.createElement('td');
          tdNum.textContent = inv.invoice_number || 'N/A';
          tr.appendChild(tdNum);

          // Invoice Date
          const tdDate = document.createElement('td');
          tdDate.textContent = formatDate(inv.invoice_date);
          tr.appendChild(tdDate);

          // Subtotal
          const tdSub = document.createElement('td');
          tdSub.className = 'col-numeric';
          tdSub.textContent = formatCurrency(inv.subtotal, inv.currency);
          tr.appendChild(tdSub);

          // VAT
          const tdVat = document.createElement('td');
          tdVat.className = 'col-numeric';
          tdVat.textContent = formatCurrency(inv.vat_amount, inv.currency);
          tr.appendChild(tdVat);

          // Total
          const tdTot = document.createElement('td');
          tdTot.className = 'col-numeric';
          tdTot.style.fontWeight = '700';
          tdTot.textContent = formatCurrency(inv.total_amount, inv.currency);
          tr.appendChild(tdTot);

          tr.setAttribute('data-invoice-id', inv.id);

          // Actions
          const tdAction = document.createElement('td');
          tdAction.className = 'col-actions';
          tdAction.style.display = 'flex';
          tdAction.style.gap = '6px';
          tdAction.style.justifyContent = 'flex-end';

          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'btn btn-outline btn-sm';
          btn.textContent = 'Details';
          btn.addEventListener('click', () => openInvoiceModal(inv.id));
          tdAction.appendChild(btn);

          const btnDelete = document.createElement('button');
          btnDelete.type = 'button';
          btnDelete.className = 'btn btn-danger btn-sm';
          btnDelete.textContent = 'Delete';
          btnDelete.setAttribute('data-invoice-id', inv.id);
          btnDelete.setAttribute('aria-label', `Delete invoice ${inv.invoice_number || inv.id}`);
          btnDelete.addEventListener('click', () => openDeleteModal(inv));
          tdAction.appendChild(btnDelete);

          tr.appendChild(tdAction);

          recentTbody.appendChild(tr);
        });
      }
    }
  } catch (err) {
    console.error('Error loading dashboard data:', err);
    if (recentTbody) {
      recentTbody.innerHTML = '';
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 7;
      td.className = 'table-empty-state';
      td.style.color = 'var(--color-danger)';
      td.textContent = `Failed to load dashboard data: ${err.message}`;
      tr.appendChild(td);
      recentTbody.appendChild(tr);
    }
  }
}

// ----------------------------------------------------------------------------
// 2. Invoices List & Filters Logic
// ----------------------------------------------------------------------------

export async function loadInvoices() {
  const tbody = document.getElementById('invoices-list-tbody');
  const countLabel = document.getElementById('invoices-count-label');
  const pageInfo = document.getElementById('pagination-info');
  const btnPrev = document.getElementById('btn-prev-page');
  const btnNext = document.getElementById('btn-next-page');

  if (!tbody) return;

  tbody.innerHTML = '';
  const loadingRow = document.createElement('tr');
  const loadingTd = document.createElement('td');
  loadingTd.colSpan = 8;
  loadingTd.className = 'table-empty-state';
  loadingTd.textContent = 'Searching invoices...';
  loadingRow.appendChild(loadingTd);
  tbody.appendChild(loadingRow);

  try {
    const params = {
      limit: state.invoices.limit,
      offset: state.invoices.offset,
    };
    if (state.invoices.company) params.company_name = state.invoices.company;
    if (state.invoices.number) params.invoice_number = state.invoices.number;
    if (state.invoices.startDate) params.start_date = state.invoices.startDate;
    if (state.invoices.endDate) params.end_date = state.invoices.endDate;

    const items = await api.getInvoices(params);

    tbody.innerHTML = '';

    if (!items || items.length === 0) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 8;
      td.className = 'table-empty-state';
      td.textContent = 'No invoices found matching your criteria.';
      tr.appendChild(td);
      tbody.appendChild(tr);

      if (countLabel) countLabel.textContent = '0 invoices found';
      if (pageInfo) pageInfo.textContent = `Page ${Math.floor(state.invoices.offset / state.invoices.limit) + 1}`;
      if (btnPrev) btnPrev.disabled = state.invoices.offset === 0;
      if (btnNext) btnNext.disabled = true;
      return;
    }

    items.forEach(inv => {
      const tr = document.createElement('tr');

      // Supplier
      const tdComp = document.createElement('td');
      tdComp.style.fontWeight = '600';
      tdComp.textContent = inv.company_name || 'Unknown';
      tr.appendChild(tdComp);

      // Invoice Number
      const tdNum = document.createElement('td');
      tdNum.textContent = inv.invoice_number || 'N/A';
      tr.appendChild(tdNum);

      // Invoice Date
      const tdDate = document.createElement('td');
      tdDate.textContent = formatDate(inv.invoice_date);
      tr.appendChild(tdDate);

      // Subtotal
      const tdSub = document.createElement('td');
      tdSub.className = 'col-numeric';
      tdSub.textContent = formatCurrency(inv.subtotal, inv.currency);
      tr.appendChild(tdSub);

      // VAT
      const tdVat = document.createElement('td');
      tdVat.className = 'col-numeric';
      tdVat.textContent = formatCurrency(inv.vat_amount, inv.currency);
      tr.appendChild(tdVat);

      // Total
      const tdTot = document.createElement('td');
      tdTot.className = 'col-numeric';
      tdTot.style.fontWeight = '700';
      tdTot.textContent = formatCurrency(inv.total_amount, inv.currency);
      tr.appendChild(tdTot);

      // Currency
      const tdCurr = document.createElement('td');
      const currPill = document.createElement('span');
      currPill.className = 'badge badge-neutral';
      currPill.textContent = (inv.currency || 'EUR').toUpperCase();
      tdCurr.appendChild(currPill);
      tr.appendChild(tdCurr);

      // Actions (Details + Download PDF)
      const tdActions = document.createElement('td');
      tdActions.className = 'col-actions';
      tdActions.style.display = 'flex';
      tdActions.style.gap = '6px';
      tdActions.style.justifyContent = 'flex-end';

      tr.setAttribute('data-invoice-id', inv.id);

      const btnDet = document.createElement('button');
      btnDet.type = 'button';
      btnDet.className = 'btn btn-outline btn-sm';
      btnDet.textContent = 'Details';
      btnDet.addEventListener('click', () => openInvoiceModal(inv.id));
      tdActions.appendChild(btnDet);

      const btnDelete = document.createElement('button');
      btnDelete.type = 'button';
      btnDelete.className = 'btn btn-danger btn-sm';
      btnDelete.textContent = 'Delete';
      btnDelete.setAttribute('data-invoice-id', inv.id);
      btnDelete.setAttribute('aria-label', `Delete invoice ${inv.invoice_number || inv.id}`);
      btnDelete.addEventListener('click', () => openDeleteModal(inv));
      tdActions.appendChild(btnDelete);

      const linkPdf = document.createElement('a');
      linkPdf.href = api.getInvoicePdfDownloadUrl(inv.id);
      linkPdf.className = 'btn btn-secondary btn-sm';
      linkPdf.target = '_blank';
      linkPdf.rel = 'noopener noreferrer';
      linkPdf.title = 'Download original PDF';
      linkPdf.textContent = 'PDF';
      tdActions.appendChild(linkPdf);

      tr.appendChild(tdActions);
      tbody.appendChild(tr);
    });

    const currentPage = Math.floor(state.invoices.offset / state.invoices.limit) + 1;
    const startIdx = state.invoices.offset + 1;
    const endIdx = state.invoices.offset + items.length;

    if (countLabel) {
      countLabel.textContent = `Showing ${startIdx} to ${endIdx} invoices`;
    }
    if (pageInfo) {
      pageInfo.textContent = `Page ${currentPage}`;
    }
    if (btnPrev) {
      btnPrev.disabled = state.invoices.offset === 0;
    }
    if (btnNext) {
      btnNext.disabled = items.length < state.invoices.limit;
    }
  } catch (err) {
    console.error('Error loading invoices list:', err);
    tbody.innerHTML = '';
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 8;
    td.className = 'table-empty-state';
    td.style.color = 'var(--color-danger)';
    td.textContent = `Error searching invoices: ${err.message}`;
    tr.appendChild(td);
    tbody.appendChild(tr);
  }
}

// ----------------------------------------------------------------------------
// 3. Upload & Drag & Drop Logic
// ----------------------------------------------------------------------------

function setupUploadHandlers() {
  const dropzone = document.getElementById('upload-dropzone');
  const fileInput = document.getElementById('pdf-file-input');
  const btnBrowse = document.getElementById('btn-browse-file');
  const selectedBox = document.getElementById('selected-file-box');
  const selectedName = document.getElementById('selected-file-name');
  const selectedSize = document.getElementById('selected-file-size');
  const btnRemove = document.getElementById('btn-remove-file');
  const btnSubmit = document.getElementById('btn-submit-upload');
  const chkAsync = document.getElementById('chk-async-process');

  if (!dropzone || !fileInput) return;

  function handleFileSelected(file) {
    if (!file) return;

    // 1. Validate PDF extension and MIME type
    const isPdfExt = file.name.toLowerCase().endsWith('.pdf');
    const isPdfMime = file.type === 'application/pdf' || file.type === '';
    if (!isPdfExt && !isPdfMime) {
      alert('Invalid file format. Please select a valid document with a .pdf extension.');
      return;
    }

    // 2. Validate max file size (10 MB)
    const MAX_SIZE = 10 * 1024 * 1024;
    if (file.size > MAX_SIZE) {
      alert(`The file exceeds the maximum allowed limit of 10 MB (selected: ${formatFileSize(file.size)}).`);
      return;
    }

    if (file.size === 0) {
      alert('The selected file is empty (0 bytes).');
      return;
    }

    state.currentFile = file;

    if (selectedBox) selectedBox.style.display = 'flex';
    if (selectedName) selectedName.textContent = file.name;
    if (selectedSize) selectedSize.textContent = formatFileSize(file.size);
    if (btnSubmit) btnSubmit.disabled = false;
  }

  // Browse Button & Dropzone Click
  if (btnBrowse) {
    btnBrowse.addEventListener('click', (e) => {
      e.stopPropagation();
      fileInput.click();
    });
  }

  dropzone.addEventListener('click', () => {
    fileInput.click();
  });

  fileInput.addEventListener('change', () => {
    if (fileInput.files && fileInput.files[0]) {
      handleFileSelected(fileInput.files[0]);
    }
  });

  // Drag and Drop Events
  ['dragenter', 'dragover'].forEach(eventName => {
    dropzone.addEventListener(eventName, (e) => {
      e.preventDefault();
      e.stopPropagation();
      dropzone.classList.add('dragover');
    });
  });

  ['dragleave', 'dragend', 'drop'].forEach(eventName => {
    dropzone.addEventListener(eventName, (e) => {
      e.preventDefault();
      e.stopPropagation();
      dropzone.classList.remove('dragover');
    });
  });

  dropzone.addEventListener('drop', (e) => {
    if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]) {
      handleFileSelected(e.dataTransfer.files[0]);
    }
  });

  // Remove file button
  if (btnRemove) {
    btnRemove.addEventListener('click', (e) => {
      e.stopPropagation();
      state.currentFile = null;
      fileInput.value = '';
      if (selectedBox) selectedBox.style.display = 'none';
      if (btnSubmit) btnSubmit.disabled = true;
    });
  }

  // Submit button (Portfolio Edition: synchronous OCR & extraction)
  if (btnSubmit) {
    btnSubmit.addEventListener('click', async () => {
      if (!state.currentFile) return;

      btnSubmit.disabled = true;
      const originalText = btnSubmit.querySelector('span')?.textContent;
      if (btnSubmit.querySelector('span')) {
        btnSubmit.querySelector('span').textContent = 'Running OCR & extracting data...';
      }

      // Show live synchronous processing feedback immediately
      const trackingCard = document.getElementById('tracking-card');
      const resultBox = document.getElementById('tracking-result-box');
      const statusSubtitle = document.getElementById('tracking-job-id');
      if (trackingCard) trackingCard.style.display = 'flex';
      if (statusSubtitle) {
        statusSubtitle.textContent = 'Running OCR and structured invoice extraction — please wait...';
      }
      updateTrackingUI('PROCESSING');
      if (resultBox) {
        resultBox.style.display = 'none';
        resultBox.innerHTML = '';
      }

      try {
        const uploadResult = await api.uploadInvoice(state.currentFile);

        if (btnSubmit.querySelector('span') && originalText) {
          btnSubmit.querySelector('span').textContent = originalText;
        }

        if (statusSubtitle) {
          statusSubtitle.textContent = 'Synchronous OCR & Extraction Pipeline';
        }
        updateTrackingUI('COMPLETED');
        showUploadSuccess(uploadResult.invoice || { original_filename: state.currentFile.name });
        btnSubmit.disabled = false;
        loadDashboard();
        if (typeof loadInvoices === 'function') {
          loadInvoices();
        }
      } catch (err) {
        if (btnSubmit.querySelector('span') && originalText) {
          btnSubmit.querySelector('span').textContent = originalText;
        }
        btnSubmit.disabled = false;
        if (statusSubtitle) {
          statusSubtitle.textContent = 'Synchronous OCR & Extraction Pipeline';
        }
        if (err.status === 409 && err.data && (err.data.existing_invoice || err.data.status === 'duplicate')) {
          if (trackingCard) trackingCard.style.display = 'flex';
          updateTrackingUI('COMPLETED', 'DUPLICATE: This invoice is already registered.');
          showDuplicateNotice(err.data.existing_invoice, err.data.message || 'Invoice already registered');
        } else {
          updateTrackingUI('FAILED', err.message || 'Failed to process file upload.');
          showUploadError(err.message || 'Failed to process file upload.');
        }
      }
    });
  }
}

// ----------------------------------------------------------------------------
// 4. Job Polling & Tracking State Machine
// ----------------------------------------------------------------------------

function updateTrackingUI(status, errorMessage = null) {
  const badge = document.getElementById('tracking-status-badge');
  const bar = document.getElementById('tracking-progress-bar');
  const stepUpload = document.getElementById('step-upload');
  const stepEnqueue = document.getElementById('step-enqueue');
  const stepProcess = document.getElementById('step-process');
  const stepPersist = document.getElementById('step-persist');

  if (badge) {
    if (status === 'COMPLETED' && errorMessage && errorMessage.includes('DUPLICATE')) {
      badge.textContent = 'DUPLICATE';
      badge.className = 'badge badge-warning';
    } else {
      badge.textContent = status;
      badge.className = 'badge';
      if (status === 'PENDING') badge.classList.add('badge-info');
      else if (status === 'PROCESSING') badge.classList.add('badge-warning');
      else if (status === 'COMPLETED') badge.classList.add('badge-success');
      else if (status === 'FAILED') badge.classList.add('badge-danger');
    }
  }

  // Steps indicator helper
  function setStep(el, state) {
    if (!el) return;
    el.className = 'tracking-step';
    const icon = el.querySelector('.step-icon');
    if (state === 'completed') {
      el.classList.add('completed');
      if (icon) icon.innerHTML = '&check;';
    } else if (state === 'current') {
      el.classList.add('current');
      if (icon) icon.innerHTML = '&bull;';
    } else if (state === 'failed') {
      el.classList.add('failed');
      el.style.color = 'var(--color-danger)';
      if (icon) icon.innerHTML = '&times;';
    } else {
      if (icon) icon.innerHTML = '&bull;';
    }
  }

  if (status === 'PENDING') {
    if (bar) bar.style.width = '25%';
    setStep(stepUpload, 'completed');
    setStep(stepEnqueue, 'current');
    setStep(stepProcess, 'pending');
    setStep(stepPersist, 'pending');
  } else if (status === 'PROCESSING') {
    if (bar) bar.style.width = '65%';
    setStep(stepUpload, 'completed');
    setStep(stepEnqueue, 'completed');
    setStep(stepProcess, 'current');
    setStep(stepPersist, 'pending');
  } else if (status === 'COMPLETED') {
    if (bar) bar.style.width = '100%';
    setStep(stepUpload, 'completed');
    setStep(stepEnqueue, 'completed');
    setStep(stepProcess, 'completed');
    setStep(stepPersist, 'completed');
  } else if (status === 'FAILED') {
    if (bar) {
      bar.style.width = '100%';
      bar.style.background = 'var(--color-danger)';
    }
    setStep(stepUpload, 'completed');
    setStep(stepEnqueue, 'completed');
    setStep(stepProcess, 'failed');
    setStep(stepPersist, 'failed');
  }
}

export function startJobPolling(jobId) {
  // Clear any existing polling timer
  if (state.pollingIntervalId) {
    clearInterval(state.pollingIntervalId);
    state.pollingIntervalId = null;
  }

  state.activeJobId = jobId;

  // Initial fetch immediately
  pollOnce(jobId);

  // Periodic polling every 1.5 seconds
  state.pollingIntervalId = setInterval(() => {
    pollOnce(jobId);
  }, 1500);
}

async function pollOnce(jobId) {
  if (state.activeJobId !== jobId) return;

  try {
    const job = await api.getJobStatus(jobId);
    const status = (job.status || 'PENDING').toUpperCase();

    updateTrackingUI(status, job.error_message);

    const isDuplicate = job.is_duplicate || (job.error_message && job.error_message.includes('DUPLICATE'));

    if (status === 'COMPLETED') {
      stopJobPolling();
      const btnSubmit = document.getElementById('btn-submit-upload');
      if (btnSubmit) btnSubmit.disabled = false;
      if (isDuplicate) {
        const existingInv = job.existing_invoice || job.invoice;
        showDuplicateNotice(existingInv, 'Invoice already registered');
      } else {
        showUploadSuccess(job.invoice);
      }
      loadDashboard();
      loadInvoices();
    } else if (status === 'FAILED') {
      stopJobPolling();
      const btnSubmit = document.getElementById('btn-submit-upload');
      if (btnSubmit) btnSubmit.disabled = false;
      showUploadError(job.error_message || 'Processing failed during invoice extraction.', jobId);
    }
  } catch (err) {
    console.warn(`Polling error for Job ${jobId}:`, err);
  }
}

export function stopJobPolling() {
  if (state.pollingIntervalId) {
    clearInterval(state.pollingIntervalId);
    state.pollingIntervalId = null;
  }
}

function showDuplicateNotice(existingInvoice, message = 'Invoice already registered') {
  const resultBox = document.getElementById('tracking-result-box');
  if (!resultBox) return;

  resultBox.innerHTML = '';
  resultBox.style.display = 'block';

  const card = document.createElement('div');
  card.className = 'card';
  card.style.border = '1px solid var(--color-warning-border)';
  card.style.backgroundColor = 'var(--color-warning-bg)';
  card.style.padding = '18px';
  card.style.display = 'flex';
  card.style.flexDirection = 'column';
  card.style.gap = '10px';

  const title = document.createElement('h4');
  title.style.color = 'var(--color-warning)';
  title.style.fontSize = '1.05rem';
  title.style.fontWeight = '600';
  title.textContent = message || 'Invoice already registered';
  card.appendChild(title);

  if (existingInvoice) {
    const desc = document.createElement('p');
    desc.style.fontSize = '0.9rem';
    desc.style.color = 'var(--color-text-main)';
    const company = existingInvoice.company_name || 'Unknown';
    const invNum = existingInvoice.invoice_number || 'N/A';
    const total = formatCurrency(existingInvoice.total_amount, existingInvoice.currency);
    desc.textContent = `Supplier: ${company} | Invoice Number: ${invNum} | Total: ${total}`;
    card.appendChild(desc);

    const btnRow = document.createElement('div');
    btnRow.style.display = 'flex';
    btnRow.style.gap = '10px';
    btnRow.style.marginTop = '6px';

    if (existingInvoice.id) {
      const btnView = document.createElement('button');
      btnView.type = 'button';
      btnView.className = 'btn btn-primary btn-sm';
      btnView.textContent = 'View Existing Invoice Details';
      btnView.addEventListener('click', () => openInvoiceModal(existingInvoice.id));
      btnRow.appendChild(btnView);

      const linkPdf = document.createElement('a');
      linkPdf.href = api.getInvoicePdfDownloadUrl(existingInvoice.id);
      linkPdf.className = 'btn btn-outline btn-sm';
      linkPdf.target = '_blank';
      linkPdf.rel = 'noopener noreferrer';
      linkPdf.textContent = 'Download PDF';
      btnRow.appendChild(linkPdf);
    }

    card.appendChild(btnRow);
  }

  resultBox.appendChild(card);
}

function showUploadSuccess(invoice) {
  const resultBox = document.getElementById('tracking-result-box');
  if (!resultBox) return;

  resultBox.innerHTML = '';
  resultBox.style.display = 'block';

  const card = document.createElement('div');
  card.className = 'card';
  card.style.border = '1px solid var(--color-success-border)';
  card.style.backgroundColor = 'var(--color-success-bg)';
  card.style.padding = '18px';
  card.style.display = 'flex';
  card.style.flexDirection = 'column';
  card.style.gap = '10px';

  const title = document.createElement('h4');
  title.style.color = 'var(--color-success)';
  title.style.fontSize = '1.05rem';
  title.textContent = 'Invoice Processed Successfully!';
  card.appendChild(title);

  if (invoice) {
    const desc = document.createElement('p');
    desc.style.fontSize = '0.9rem';
    desc.style.color = 'var(--color-text-main)';
    desc.textContent = `Supplier: ${invoice.company_name || 'Unknown'} | Invoice Number: ${invoice.invoice_number || 'N/A'} | Total: ${formatCurrency(invoice.total_amount, invoice.currency)}`;
    card.appendChild(desc);

    const btnRow = document.createElement('div');
    btnRow.style.display = 'flex';
    btnRow.style.gap = '10px';
    btnRow.style.marginTop = '6px';

    if (invoice.id) {
      const btnView = document.createElement('button');
      btnView.type = 'button';
      btnView.className = 'btn btn-primary btn-sm';
      btnView.textContent = 'View Invoice Details';
      btnView.addEventListener('click', () => openInvoiceModal(invoice.id));
      btnRow.appendChild(btnView);

      const linkPdf = document.createElement('a');
      linkPdf.href = api.getInvoicePdfDownloadUrl(invoice.id);
      linkPdf.className = 'btn btn-outline btn-sm';
      linkPdf.target = '_blank';
      linkPdf.rel = 'noopener noreferrer';
      linkPdf.textContent = 'Download PDF';
      btnRow.appendChild(linkPdf);
    }

    card.appendChild(btnRow);
  }

  resultBox.appendChild(card);
}

function showUploadError(errorMessage, jobId = null) {
  const resultBox = document.getElementById('tracking-result-box');
  if (!resultBox) return;

  resultBox.innerHTML = '';
  resultBox.style.display = 'block';

  const card = document.createElement('div');
  card.className = 'card';
  card.style.border = '1px solid var(--color-danger-border)';
  card.style.backgroundColor = 'var(--color-danger-bg)';
  card.style.padding = '18px';
  card.style.display = 'flex';
  card.style.flexDirection = 'column';
  card.style.gap = '10px';

  const title = document.createElement('h4');
  title.style.color = 'var(--color-danger)';
  title.style.fontSize = '1.05rem';
  title.textContent = 'Invoice Processing Failed';
  card.appendChild(title);

  const desc = document.createElement('p');
  desc.style.fontSize = '0.875rem';
  desc.style.color = 'var(--color-text-main)';
  desc.textContent = errorMessage;
  card.appendChild(desc);

  if (jobId) {
    const btnRetry = document.createElement('button');
    btnRetry.type = 'button';
    btnRetry.className = 'btn btn-danger btn-sm';
    btnRetry.id = 'btn-retry-job';
    btnRetry.style.alignSelf = 'flex-start';
    btnRetry.textContent = 'Retry Processing';
    btnRetry.addEventListener('click', async () => {
      btnRetry.disabled = true;
      btnRetry.textContent = 'Requesting retry...';
      try {
        await api.retryJob(jobId);
        resultBox.style.display = 'none';
        updateTrackingUI('PENDING');
        startJobPolling(jobId);
      } catch (err) {
        btnRetry.disabled = false;
        btnRetry.textContent = 'Retry Processing';
        alert(`Failed to retry Job: ${err.message}`);
      }
    });
    card.appendChild(btnRetry);
  }

  resultBox.appendChild(card);
}

// ----------------------------------------------------------------------------
// 5. Invoice Detail Modal (<dialog>)
// ----------------------------------------------------------------------------

export async function openInvoiceModal(invoiceId) {
  const dialog = document.getElementById('invoice-detail-dialog');
  if (!dialog) return;

  try {
    const resp = await api.getInvoiceDetails(invoiceId);
    const inv = resp.invoice || resp;

    // Header
    const titleEl = document.getElementById('dialog-title');
    const numEl = document.getElementById('dialog-invoice-number');
    if (titleEl) titleEl.textContent = inv.invoice_number ? `Invoice #${inv.invoice_number}` : 'Invoice Details';
    if (numEl) numEl.textContent = inv.id ? `ID: ${inv.id}` : '';

    // Document Data
    const setField = (id, val) => {
      const el = document.getElementById(id);
      if (el) el.textContent = val !== null && val !== undefined && val !== '' ? val : '—';
    };

    setField('dlg-company-name', inv.company_name);
    setField('dlg-vat-number', inv.vat_number);
    setField('dlg-invoice-date', formatDate(inv.invoice_date));
    setField('dlg-due-date', formatDate(inv.due_date));
    setField('dlg-po', inv.purchase_order);
    setField('dlg-delivery-type', inv.delivery_type);

    // Addresses
    setField('dlg-billing-address', inv.billing_address);
    setField('dlg-delivery-address', inv.delivery_address);

    // Financial Values
    setField('dlg-subtotal', formatCurrency(inv.subtotal, inv.currency));
    setField('dlg-vat-amount', formatCurrency(inv.vat_amount, inv.currency));
    setField('dlg-currency', (inv.currency || 'EUR').toUpperCase());
    setField('dlg-total-amount', formatCurrency(inv.total_amount, inv.currency));

    // File & Audit
    setField('dlg-original-filename', inv.original_filename);
    setField('dlg-file-hash', inv.file_hash);
    setField('dlg-created-at', formatDateTime(inv.created_at));

    // Raw text
    const rawTextEl = document.getElementById('dlg-raw-text');
    if (rawTextEl) {
      rawTextEl.textContent = inv.raw_text || 'No extracted text available.';
    }

    // Download PDF Button
    const dlBtn = document.getElementById('dlg-download-pdf-btn');
    if (dlBtn && inv.id) {
      dlBtn.href = api.getInvoicePdfDownloadUrl(inv.id);
    }

    // Show native dialog modal
    if (typeof dialog.showModal === 'function') {
      dialog.showModal();
    } else {
      dialog.setAttribute('open', '');
    }
  } catch (err) {
    showNotification(`Failed to load invoice details: ${err.message}`, 'error');
  }
}

// ----------------------------------------------------------------------------
// 6. Delete Invoice Confirmation Modal (<dialog>) & Notifications
// ----------------------------------------------------------------------------

let pendingDeleteInvoice = null;
let isDeleting = false;

export function openDeleteModal(invoice) {
  if (!invoice || !invoice.id) return;
  pendingDeleteInvoice = invoice;
  isDeleting = false;

  const dialog = document.getElementById('invoice-delete-dialog');
  if (!dialog) return;

  const compEl = document.getElementById('del-modal-company');
  const numEl = document.getElementById('del-modal-number');
  const totEl = document.getElementById('del-modal-total');
  const errEl = document.getElementById('del-modal-error');
  const confirmBtn = document.getElementById('btn-confirm-delete');
  const cancelBtn = document.getElementById('btn-cancel-delete');

  if (compEl) compEl.textContent = invoice.company_name || 'Unknown Supplier';
  if (numEl) numEl.textContent = invoice.invoice_number || 'N/A';
  if (totEl) totEl.textContent = formatCurrency(invoice.total_amount, invoice.currency);

  if (errEl) {
    errEl.textContent = '';
    errEl.style.display = 'none';
  }
  if (confirmBtn) {
    confirmBtn.disabled = false;
    confirmBtn.innerHTML = '<span>Delete Invoice</span>';
  }
  if (cancelBtn) {
    cancelBtn.disabled = false;
  }

  if (typeof dialog.showModal === 'function') {
    dialog.showModal();
  } else {
    dialog.setAttribute('open', '');
  }
}

export function closeDeleteModal() {
  const dialog = document.getElementById('invoice-delete-dialog');
  if (!dialog) return;

  pendingDeleteInvoice = null;
  isDeleting = false;

  if (typeof dialog.close === 'function') {
    dialog.close();
  } else {
    dialog.removeAttribute('open');
  }
}

export async function handleConfirmDelete() {
  if (!pendingDeleteInvoice || !pendingDeleteInvoice.id || isDeleting) return;

  const invoiceId = pendingDeleteInvoice.id;
  const invoiceNum = pendingDeleteInvoice.invoice_number ? `"${pendingDeleteInvoice.invoice_number}"` : `ID ${invoiceId.slice(0, 8)}...`;
  const confirmBtn = document.getElementById('btn-confirm-delete');
  const cancelBtn = document.getElementById('btn-cancel-delete');
  const errEl = document.getElementById('del-modal-error');

  isDeleting = true;
  if (confirmBtn) {
    confirmBtn.disabled = true;
    confirmBtn.innerHTML = '<span>Deleting...</span>';
  }
  if (cancelBtn) {
    cancelBtn.disabled = true;
  }
  if (errEl) {
    errEl.style.display = 'none';
    errEl.textContent = '';
  }

  try {
    await api.deleteInvoice(invoiceId);

    // 1. Close confirmation modal
    closeDeleteModal();

    // 2. Remove deleted invoice row(s) from table(s) immediately
    const rows = document.querySelectorAll(`tr[data-invoice-id="${invoiceId}"]`);
    rows.forEach(r => r.remove());

    // 3. Refresh dashboard summary metrics (counts and totals)
    await loadDashboard();

    // 4. If current page in Invoices view became empty, adjust pagination
    const remainingInvoicesRows = document.querySelectorAll('#invoices-list-tbody tr[data-invoice-id]');
    if (remainingInvoicesRows.length === 0 && state.invoices.offset >= state.invoices.limit) {
      state.invoices.offset = Math.max(0, state.invoices.offset - state.invoices.limit);
    }
    await loadInvoices();

    // 5. Display clear success message
    showNotification(`Invoice ${invoiceNum} successfully deleted.`, 'success');
  } catch (err) {
    console.error('Failed to delete invoice:', err);
    isDeleting = false;
    if (confirmBtn) {
      confirmBtn.disabled = false;
      confirmBtn.innerHTML = '<span>Delete Invoice</span>';
    }
    if (cancelBtn) {
      cancelBtn.disabled = false;
    }
    const displayMsg = err.message || 'Failed to delete invoice. Please try again.';
    if (errEl) {
      errEl.style.display = 'block';
      errEl.textContent = displayMsg;
    }
    showNotification(`Error: ${displayMsg}`, 'error');
  }
}

export function showNotification(message, type = 'success') {
  let container = document.getElementById('toast-container');
  if (!container) {
    container = document.createElement('div');
    container.id = 'toast-container';
    container.style.position = 'fixed';
    container.style.bottom = '24px';
    container.style.right = '24px';
    container.style.zIndex = '99999';
    container.style.display = 'flex';
    container.style.flexDirection = 'column';
    container.style.gap = '10px';
    container.style.maxWidth = '420px';
    document.body.appendChild(container);
  }

  const toast = document.createElement('div');
  toast.setAttribute('role', 'alert');
  toast.style.padding = '12px 18px';
  toast.style.borderRadius = 'var(--border-radius-md, 8px)';
  toast.style.boxShadow = 'var(--shadow-lg, 0 10px 15px -3px rgba(0,0,0,0.1))';
  toast.style.fontSize = '0.9rem';
  toast.style.fontWeight = '500';
  toast.style.display = 'flex';
  toast.style.alignItems = 'center';
  toast.style.gap = '10px';
  toast.style.transition = 'opacity 0.3s ease, transform 0.3s ease';

  const iconWrapper = document.createElement('span');
  iconWrapper.setAttribute('aria-hidden', 'true');
  iconWrapper.style.display = 'inline-flex';
  iconWrapper.style.flexShrink = '0';

  if (type === 'success') {
    toast.style.backgroundColor = '#ecfdf5';
    toast.style.color = '#065f46';
    toast.style.border = '1px solid #a7f3d0';
    iconWrapper.innerHTML = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#059669" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>';
  } else {
    toast.style.backgroundColor = '#fef2f2';
    toast.style.color = '#991b1b';
    toast.style.border = '1px solid #fecaca';
    iconWrapper.innerHTML = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#dc2626" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="8" x2="12" y2="12"></line><line x1="12" y1="16" x2="12.01" y2="16"></line></svg>';
  }

  const messageSpan = document.createElement('span');
  messageSpan.textContent = String(message ?? '');

  toast.appendChild(iconWrapper);
  toast.appendChild(messageSpan);

  container.appendChild(toast);
  setTimeout(() => {
    toast.style.opacity = '0';
    toast.style.transform = 'translateY(10px)';
    setTimeout(() => toast.remove(), 300);
  }, 4000);
}

// ----------------------------------------------------------------------------
// 6.5 Authentication & Session Lifecycle (Stage 6.1)
// ----------------------------------------------------------------------------

function showLoginError(msg) {
  const errEl = document.getElementById('login-error');
  if (!errEl) return;
  if (msg) {
    errEl.textContent = msg;
    errEl.hidden = false;
  } else {
    errEl.textContent = '';
    errEl.hidden = true;
  }
}

function showLoginScreen(errorMsg = '') {
  state.isAuthenticated = false;
  stopJobPolling();

  const appContainer = document.getElementById('app-container');
  const loginScreen = document.getElementById('login-screen');
  const passwordInput = document.getElementById('login-password');
  const usernameInput = document.getElementById('login-username');

  if (appContainer) appContainer.hidden = true;
  if (loginScreen) loginScreen.hidden = false;
  if (passwordInput) passwordInput.value = '';
  showLoginError(errorMsg);

  if (usernameInput && !usernameInput.value) {
    usernameInput.focus();
  }
}

function showAuthenticatedApp() {
  state.isAuthenticated = true;
  showLoginError('');

  const loginScreen = document.getElementById('login-screen');
  const appContainer = document.getElementById('app-container');
  const passwordInput = document.getElementById('login-password');

  if (passwordInput) passwordInput.value = '';
  if (loginScreen) loginScreen.hidden = true;
  if (appContainer) appContainer.hidden = false;

  loadDashboard();
}

function handleUnauthorized() {
  if (!state.isAuthenticated) {
    return;
  }
  showLoginScreen('Your session has expired. Please sign in again.');
}

async function initAuth() {
  if (state.isCheckingAuth) return;
  state.isCheckingAuth = true;
  try {
    await api.checkAuth();
    showAuthenticatedApp();
  } catch (_) {
    showLoginScreen();
  } finally {
    state.isCheckingAuth = false;
  }
}

async function handleLoginSubmit(event) {
  event.preventDefault();
  if (state.isLoggingIn) return;

  const usernameInput = document.getElementById('login-username');
  const passwordInput = document.getElementById('login-password');
  const submitBtn = document.getElementById('btn-login-submit');

  const username = usernameInput ? usernameInput.value.trim() : '';
  const password = passwordInput ? passwordInput.value : '';

  if (!username || !password) {
    showLoginError('Please enter both username and password.');
    return;
  }

  state.isLoggingIn = true;
  showLoginError('');
  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = 'Signing in...';
  }

  try {
    await api.login(username, password);
    showAuthenticatedApp();
  } catch (err) {
    if (err.status === 429) {
      showLoginError('Too many failed login attempts. Please wait and try again.');
    } else if (err.status === 401) {
      showLoginError('Invalid username or password.');
    } else {
      showLoginError('Unable to sign in right now. Please try again.');
    }
    if (passwordInput) passwordInput.value = '';
  } finally {
    state.isLoggingIn = false;
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = 'Sign In';
    }
  }
}

async function handleLogout() {
  try {
    await api.logout();
  } catch (_) {
    // Always clear client UI state even if network request fails
  }
  showLoginScreen();
  showToast('Signed out successfully.', 'success');
}

// ----------------------------------------------------------------------------
// 7. Application Initialization & Event Binding
// ----------------------------------------------------------------------------

document.addEventListener('DOMContentLoaded', () => {
  // Register global 401 handler before any API calls
  api.setUnauthorizedHandler(handleUnauthorized);

  // Login Form & Logout Control
  const loginForm = document.getElementById('login-form');
  if (loginForm) {
    loginForm.addEventListener('submit', handleLoginSubmit);
  }

  const btnLogout = document.getElementById('btn-logout');
  if (btnLogout) {
    btnLogout.addEventListener('click', handleLogout);
  }

  // Navigation Clicks
  const navDashboard = document.getElementById('nav-dashboard');
  const navInvoices = document.getElementById('nav-invoices');
  const navUpload = document.getElementById('nav-upload');

  if (navDashboard) navDashboard.addEventListener('click', () => switchView('view-dashboard'));
  if (navInvoices) navInvoices.addEventListener('click', () => switchView('view-invoices'));
  if (navUpload) navUpload.addEventListener('click', () => switchView('view-upload'));

  // Header quick buttons
  const btnTopUpload = document.getElementById('btn-top-upload');
  if (btnTopUpload) btnTopUpload.addEventListener('click', () => switchView('view-upload'));

  const btnDashViewAll = document.getElementById('btn-dashboard-view-all');
  if (btnDashViewAll) btnDashViewAll.addEventListener('click', () => switchView('view-invoices'));

  const btnRefresh = document.getElementById('btn-refresh');
  if (btnRefresh) {
    btnRefresh.addEventListener('click', () => {
      if (state.currentView === 'view-dashboard') loadDashboard();
      else if (state.currentView === 'view-invoices') loadInvoices();
    });
  }

  // Mobile menu toggle
  const menuBtn = document.getElementById('menu-toggle-btn');
  const sidebar = document.getElementById('app-sidebar');
  if (menuBtn && sidebar) {
    menuBtn.addEventListener('click', () => {
      sidebar.classList.toggle('open');
    });
  }

  // Invoices Filter Form
  const btnFilter = document.getElementById('btn-apply-filters');
  const btnClear = document.getElementById('btn-clear-filters');
  const inCompany = document.getElementById('filter-company');
  const inNumber = document.getElementById('filter-number');
  const inStart = document.getElementById('filter-start-date');
  const inEnd = document.getElementById('filter-end-date');

  if (btnFilter) {
    btnFilter.addEventListener('click', () => {
      state.invoices.offset = 0;
      state.invoices.company = inCompany ? inCompany.value.trim() : '';
      state.invoices.number = inNumber ? inNumber.value.trim() : '';
      state.invoices.startDate = inStart ? inStart.value : '';
      state.invoices.endDate = inEnd ? inEnd.value : '';
      loadInvoices();
    });
  }

  if (btnClear) {
    btnClear.addEventListener('click', () => {
      state.invoices.offset = 0;
      state.invoices.company = '';
      state.invoices.number = '';
      state.invoices.startDate = '';
      state.invoices.endDate = '';
      if (inCompany) inCompany.value = '';
      if (inNumber) inNumber.value = '';
      if (inStart) inStart.value = '';
      if (inEnd) inEnd.value = '';
      loadInvoices();
    });
  }

  // Pagination buttons
  const btnPrev = document.getElementById('btn-prev-page');
  const btnNext = document.getElementById('btn-next-page');

  if (btnPrev) {
    btnPrev.addEventListener('click', () => {
      if (state.invoices.offset > 0) {
        state.invoices.offset = Math.max(0, state.invoices.offset - state.invoices.limit);
        loadInvoices();
      }
    });
  }

  if (btnNext) {
    btnNext.addEventListener('click', () => {
      state.invoices.offset += state.invoices.limit;
      loadInvoices();
    });
  }

  // Delete Dialog Controls
  const btnCancelDelete = document.getElementById('btn-cancel-delete');
  const btnCloseDeleteDlg = document.getElementById('btn-delete-dialog-close');
  const btnConfirmDelete = document.getElementById('btn-confirm-delete');

  if (btnCancelDelete) {
    btnCancelDelete.addEventListener('click', closeDeleteModal);
  }
  if (btnCloseDeleteDlg) {
    btnCloseDeleteDlg.addEventListener('click', closeDeleteModal);
  }
  if (btnConfirmDelete) {
    btnConfirmDelete.addEventListener('click', handleConfirmDelete);
  }

  // Setup Upload & Dropzone
  setupUploadHandlers();

  // Check authentication status before loading any dashboard data
  initAuth();
});

// Clear polling on window unload / close
window.addEventListener('beforeunload', () => {
  stopJobPolling();
});
