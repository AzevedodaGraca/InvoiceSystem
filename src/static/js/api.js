/**
 * ============================================================================
 * InvoiceSystem API Client Module
 * Stage 5.4 — Visual Validation, Final Adjustments & Full English UI
 * ============================================================================
 */

const API_BASE = '/api/v1';

/**
 * Helper to process fetch responses and extract clean error messages.
 * Prevents leaking raw internal tracebacks to the UI.
 */
async function handleResponse(response) {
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
    const err = new Error(errorDetail);
    err.status = response.status;
    err.data = responseData;
    throw err;
  }
  return await response.json();
}

/**
 * 1. Dashboard Summary
 * Calls GET /api/v1/dashboard/summary
 * @returns {Promise<{
 *   total_invoices_count: number,
 *   total_amount_eur: string|number,
 *   totals_by_currency: Object.<string, string|number>,
 *   recent_invoices: Array<Object>
 * }>}
 */
export async function getDashboardSummary() {
  const response = await fetch(`${API_BASE}/dashboard/summary`, {
    headers: { 'Accept': 'application/json' },
  });
  return await handleResponse(response);
}

/**
 * 2. Invoices List
 * Calls GET /api/v1/invoices with optional filtering and pagination parameters.
 * @param {Object} params
 * @param {number} [params.limit=20]
 * @param {number} [params.offset=0]
 * @param {string} [params.company_name]
 * @param {string} [params.invoice_number]
 * @param {string} [params.start_date] YYYY-MM-DD
 * @param {string} [params.end_date] YYYY-MM-DD
 * @returns {Promise<Array<Object>>}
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
    headers: { 'Accept': 'application/json' },
  });
  return await handleResponse(response);
}

/**
 * 3. Invoice Details
 * Calls GET /api/v1/invoice/{id}
 * @param {string} invoiceId
 * @returns {Promise<{
 *   job_id: string,
 *   status: string,
 *   error_message?: string,
 *   invoice: Object
 * }>}
 */
export async function getInvoiceDetails(invoiceId) {
  if (!invoiceId) throw new Error("Invalid invoice identifier.");
  const response = await fetch(`${API_BASE}/invoice/${encodeURIComponent(invoiceId)}`, {
    headers: { 'Accept': 'application/json' },
  });
  return await handleResponse(response);
}

/**
 * 4. Upload Invoice PDF
 * Calls POST /api/v1/upload-invoice?async_process=true|false
 * @param {File} file PDF File instance
 * @param {boolean} [asyncProcess=true]
 * @returns {Promise<{
 *   filename: string,
 *   message: string,
 *   job_id?: string,
 *   invoice?: Object
 * }>}
 */
export async function uploadInvoice(file, asyncProcess = true) {
  if (!file) throw new Error("No file provided for upload.");
  const formData = new FormData();
  formData.append('file', file);

  const url = `${API_BASE}/upload-invoice?async_process=${asyncProcess ? 'true' : 'false'}`;
  const response = await fetch(url, {
    method: 'POST',
    body: formData,
    headers: { 'Accept': 'application/json' },
  });
  return await handleResponse(response);
}

/**
 * 5. Job Status & Polling
 * Calls GET /api/v1/jobs/{job_id}
 * @param {string} jobId
 * @returns {Promise<{
 *   job_id: string,
 *   status: string,
 *   retry_count: number,
 *   error_message?: string,
 *   created_at: string,
 *   updated_at: string,
 *   invoice?: Object
 * }>}
 */
export async function getJobStatus(jobId) {
  if (!jobId) throw new Error("Invalid Job identifier.");
  const response = await fetch(`${API_BASE}/jobs/${encodeURIComponent(jobId)}`, {
    headers: { 'Accept': 'application/json' },
  });
  return await handleResponse(response);
}

/**
 * 6. Manual Job Retry
 * Calls POST /api/v1/jobs/{job_id}/retry
 * @param {string} jobId
 * @returns {Promise<Object>}
 */
export async function retryJob(jobId) {
  if (!jobId) throw new Error("Invalid Job identifier.");
  const response = await fetch(`${API_BASE}/jobs/${encodeURIComponent(jobId)}/retry`, {
    method: 'POST',
    headers: { 'Accept': 'application/json' },
  });
  return await handleResponse(response);
}

/**
 * 7. PDF Download URL builder
 * @param {string} invoiceId
 * @returns {string} URL to download the original PDF file
 */
export function getInvoicePdfDownloadUrl(invoiceId) {
  return `${API_BASE}/invoice/${encodeURIComponent(invoiceId)}/pdf`;
}

/**
 * 8. Delete Invoice
 * Calls DELETE /api/v1/invoice/{id}
 * Returns HTTP 204 on success.
 * @param {string} invoiceId
 * @returns {Promise<void>}
 */
export async function deleteInvoice(invoiceId) {
  if (!invoiceId) throw new Error("Invalid invoice identifier.");
  const response = await fetch(`${API_BASE}/invoice/${encodeURIComponent(invoiceId)}`, {
    method: 'DELETE',
    headers: { 'Accept': 'application/json' },
  });
  if (response.status === 204) {
    return;
  }
  return await handleResponse(response);
}
