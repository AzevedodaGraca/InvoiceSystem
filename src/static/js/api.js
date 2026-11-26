/**
 * ============================================================================
 * InvoiceSystem API Client Module
 * Stage 6.1 — Security Hardening & Single-User Authentication
 * ============================================================================
 */

const API_BASE = '/api/v1';

let unauthorizedHandler = null;

/**
 * Register a callback invoked whenever a protected API call returns HTTP 401.
 * @param {Function} handler
 */
export function setUnauthorizedHandler(handler) {
  unauthorizedHandler = typeof handler === 'function' ? handler : null;
}

/**
 * Helper to process fetch responses and extract clean error messages.
 * Prevents leaking raw internal tracebacks to the UI.
 */
async function handleResponse(response, { triggerUnauthorized = true } = {}) {
  if (!response.ok) {
    let errorDetail = `HTTP Error ${response.status}: ${response.statusText}`;
    let responseData = null;
    try {
      responseData = await response.json();
      if (responseData && responseData.detail) {
        if (typeof responseData.detail === 'string') {
          errorDetail = responseData.detail;
        } else if (Array.isArray(responseData.detail)) {
          // Pydantic validation errors array
          errorDetail = responseData.detail.map(e => e.msg || JSON.stringify(e)).join(', ');
        }
      } else if (responseData && responseData.message) {
        errorDetail = responseData.message;
      }
    } catch (_) {
      // Body not JSON
    }

    if (response.status === 401 && triggerUnauthorized && unauthorizedHandler) {
      unauthorizedHandler();
    }

    const err = new Error(errorDetail);
    err.status = response.status;
    err.data = responseData;
    throw err;
  }
  return await response.json();
}

/**
 * 0. Authentication Endpoints
 */
export async function checkAuth() {
  const response = await fetch(`${API_BASE}/auth/me`, {
    method: 'GET',
    credentials: 'same-origin',
    headers: {
      'Accept': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    },
  });
  return await handleResponse(response, { triggerUnauthorized: false });
}

export async function login(username, password) {
  const response = await fetch(`${API_BASE}/auth/login`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: {
      'Accept': 'application/json',
      'Content-Type': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    },
    body: JSON.stringify({ username, password }),
  });
  return await handleResponse(response, { triggerUnauthorized: false });
}

export async function logout() {
  const response = await fetch(`${API_BASE}/auth/logout`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: {
      'Accept': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    },
  });
  return await handleResponse(response, { triggerUnauthorized: false });
}

/**
 * 1. Dashboard Summary
 * Calls GET /api/v1/dashboard/summary
 */
export async function getDashboardSummary() {
  const response = await fetch(`${API_BASE}/dashboard/summary`, {
    credentials: 'same-origin',
    headers: {
      'Accept': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    },
  });
  return await handleResponse(response);
}

/**
 * 2. Invoices List
 * Calls GET /api/v1/invoices with optional filtering and pagination parameters.
 */
export async function getInvoices(params = {}) {
  const query = new URLSearchParams();
  if (params.limit !== undefined) query.set('limit', params.limit);
  if (params.offset !== undefined) query.set('offset', params.offset);
  if (params.company_name) query.set('company_name', params.company_name.trim());
  if (params.invoice_number) query.set('invoice_number', params.invoice_number.trim());
  if (params.start_date) query.set('start_date', params.start_date);
  if (params.end_date) query.set('end_date', params.end_date);

  const qs = query.toString();
  const url = `${API_BASE}/invoices${qs ? `?${qs}` : ''}`;
  const response = await fetch(url, {
    credentials: 'same-origin',
    headers: {
      'Accept': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    },
  });
  return await handleResponse(response);
}

/**
 * 3. Invoice Details
 * Calls GET /api/v1/invoice/{id}
 */
export async function getInvoiceDetails(invoiceId) {
  if (!invoiceId) throw new Error("Invalid invoice identifier.");
  const response = await fetch(`${API_BASE}/invoice/${encodeURIComponent(invoiceId)}`, {
    credentials: 'same-origin',
    headers: {
      'Accept': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    },
  });
  return await handleResponse(response);
}

/**
 * 4. Upload Invoice PDF
 * Calls POST /api/v1/upload-invoice?async_process=true|false
 */
export async function uploadInvoice(file, asyncProcess = true) {
  if (!file) throw new Error("No file provided for upload.");
  const formData = new FormData();
  formData.append('file', file);

  const url = `${API_BASE}/upload-invoice?async_process=${asyncProcess ? 'true' : 'false'}`;
  const response = await fetch(url, {
    method: 'POST',
    credentials: 'same-origin',
    body: formData,
    headers: {
      'Accept': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    },
  });
  return await handleResponse(response);
}

/**
 * 5. Job Status & Polling
 * Calls GET /api/v1/jobs/{job_id}
 */
export async function getJobStatus(jobId) {
  if (!jobId) throw new Error("Invalid Job identifier.");
  const response = await fetch(`${API_BASE}/jobs/${encodeURIComponent(jobId)}`, {
    credentials: 'same-origin',
    headers: {
      'Accept': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    },
  });
  return await handleResponse(response);
}

/**
 * 6. Manual Job Retry
 * Calls POST /api/v1/jobs/{job_id}/retry
 */
export async function retryJob(jobId) {
  if (!jobId) throw new Error("Invalid Job identifier.");
  const response = await fetch(`${API_BASE}/jobs/${encodeURIComponent(jobId)}/retry`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: {
      'Accept': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    },
  });
  return await handleResponse(response);
}

/**
 * 7. PDF Download URL builder
 */
export function getInvoicePdfDownloadUrl(invoiceId) {
  return `${API_BASE}/invoice/${encodeURIComponent(invoiceId)}/pdf`;
}

/**
 * 8. Delete Invoice
 * Calls DELETE /api/v1/invoice/{id}
 * Returns HTTP 204 on success.
 */
export async function deleteInvoice(invoiceId) {
  if (!invoiceId) throw new Error("Invalid invoice identifier.");
  const response = await fetch(`${API_BASE}/invoice/${encodeURIComponent(invoiceId)}`, {
    method: 'DELETE',
    credentials: 'same-origin',
    headers: {
      'Accept': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    },
  });
  if (response.status === 204) {
    return;
  }
  return await handleResponse(response);
}
