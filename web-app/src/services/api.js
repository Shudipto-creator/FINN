export const SESSION_EXPIRED_EVENT = 'finn:session-expired'

/**
 * A 401 on an authenticated request means the JWT in localStorage is invalid
 * or expired (e.g. the server SECRET_KEY was regenerated). Clear it and notify
 * AuthContext so the UI returns to sign-in instead of polling forever and
 * showing an empty "no bank data" dashboard.
 */
function ensureAuthorized(response) {
  if (response.status !== 401) return
  localStorage.removeItem('token')
  localStorage.removeItem('user')
  window.dispatchEvent(new Event(SESSION_EXPIRED_EVENT))
  throw new Error('Your session has expired — please sign in again.')
}

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || ''

/**
 * A failed request can report itself in three shapes: FastAPI's `detail`
 * (a string, or an array of validation errors), this backend's
 * `{"error": {"code", "message"}}` envelope, or a bare `message`.
 * Reading only `detail` used to turn every server error — including a plain
 * "Email already registered" — into "Could not connect to the FINN server.",
 * which sent people hunting for a dead server that was actually running.
 */
function apiErrorMessage(data, fallback) {
  if (data && typeof data === 'object') {
    const detail = data.detail
    if (Array.isArray(detail)) {
      const joined = detail.map((item) => item && item.msg).filter(Boolean).join(', ')
      if (joined) return joined
    } else if (typeof detail === 'string' && detail) {
      return detail
    }
    const envelope = (data.error && data.error.message) || data.message
    if (envelope) return envelope
  }
  return fallback
}

/**
 * `fetch` rejects instead of resolving when the backend is unreachable, and the
 * browser's raw "Failed to fetch" tells nobody what to do about it. Surface a
 * message that names the actual cause.
 */
async function safeFetch(url, options) {
  try {
    return await fetch(url, options)
  } catch {
    throw new Error(
      'Cannot reach the FINN server. Make sure the backend is running (python start_all.py), then try again.',
    )
  }
}

async function request(path, body, token) {
  const response = await safeFetch(`${API_BASE_URL}${path}`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify(body),
  })
  const data = await response.json().catch(() => ({}))
  if (!response.ok) {
    // Public endpoints (login, register) can legitimately return 401 for bad
    // credentials; only treat authenticated requests as a stale session.
    if (token) ensureAuthorized(response)
    throw new Error(apiErrorMessage(data, 'The FINN server rejected the request.'))
  }
  return data
}

export const login = (email, password) => request('/api/auth/login', { email, password })
// The existing backend stores the display name in its legacy company_name field.
export const register = ({ name, ...userData }) => request('/api/auth/register', { ...userData, company_name: name })
export const requestPasswordRecovery = (email) =>
  request('/api/auth/password-recovery/request', { email })
export const completePasswordRecovery = ({ email, challenge_id, code, new_password }) =>
  request('/api/auth/password-recovery/complete', { email, challenge_id, code, new_password })
export const chatWithCfoAi = (message, token, options = {}) => request('/api/banking/agent/chat', { message, ...options }, token)
export async function getCfoConversation(token, conversationId) {
  const query = conversationId ? `?conversation_id=${encodeURIComponent(conversationId)}` : ''
  const response = await safeFetch(`${API_BASE_URL}/api/banking/agent/chat/history${query}`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  })
  const data = await response.json().catch(() => ({}))
  if (!response.ok) {
    if (token) ensureAuthorized(response)
    throw new Error(apiErrorMessage(data, 'Could not load your FINN conversation.'))
  }
  return data
}
export const approveSandboxTransfer = (intent_id, approval_id, token) =>
  request('/api/banking/agent/transfer/approve', { intent_id, approval_id }, token)

async function billflowRequest(path, token, options = {}) {
  const response = await safeFetch(`${API_BASE_URL}/api/billflow${path}`, {
    ...options,
    headers: {
      ...(options.body instanceof FormData ? {} : { 'Content-Type': 'application/json' }),
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...options.headers,
    },
  })
  const data = await response.json().catch(() => ({}))
  if (!response.ok) {
    if (token) ensureAuthorized(response)
    throw new Error(apiErrorMessage(data, 'Could not load your bills.'))
  }
  return data
}

export const getBillflowOverview = (token) => billflowRequest('/overview', token)
export const getBillflowTransactions = (token, limit = 100) =>
  billflowRequest(`/transactions?limit=${encodeURIComponent(limit)}`, token)
export const getBillflowAnomalies = (token, types = ['all']) =>
  billflowRequest('/anomalies', token, {
    method: 'POST',
    body: JSON.stringify({ types }),
  })
export const categorizeBillflowTransactions = (token) =>
  billflowRequest('/categorize', token, { method: 'POST', body: JSON.stringify({}) })
export const importBillflowStatement = (file, token) => {
  const body = new FormData()
  body.append('file', file)
  return billflowRequest('/import', token, { method: 'POST', body })
}

/**
 * Uploaded bills: every bill gets a short id (BILL-XXXX) that the user can
 * paste into the CFO chat. Only bills uploaded here exist server-side, which
 * is what keeps chat analysis limited to in-app files.
 */
export const getBills = (token) => billflowRequest('/bills', token)
//: Monthly operating dashboard. Scoped to one bill when `billCode` is given,
//: whole ledger otherwise — the same rows the audit read, aggregated live.
export const getBusinessDashboard = (token, billCode = '', asOf = '') => {
  const params = new URLSearchParams()
  if (billCode) params.set('bill_code', billCode)
  if (asOf) params.set('as_of', asOf)
  const query = params.toString()
  return billflowRequest(`/business-dashboard${query ? `?${query}` : ''}`, token)
}
export const getBillDetail = (token, billCode, language = 'en') =>
  billflowRequest(`/bills/${encodeURIComponent(billCode)}?language=${encodeURIComponent(language)}`, token)
export const getBillReport = (token, billCode, period = 'monthly') =>
  billflowRequest(
    `/bills/${encodeURIComponent(billCode)}/report?period=${encodeURIComponent(period)}&format=json`,
    token,
  )

export async function downloadBillReport(token, billCode, period, format) {
  const response = await safeFetch(
    `${API_BASE_URL}/api/billflow/bills/${encodeURIComponent(billCode)}/report` +
      `?period=${encodeURIComponent(period)}&format=${encodeURIComponent(format)}`,
    { headers: token ? { Authorization: `Bearer ${token}` } : {} },
  )
  if (!response.ok) {
    if (token) ensureAuthorized(response)
    const data = await response.json().catch(() => ({}))
    throw new Error(apiErrorMessage(data, 'Could not download the report.'))
  }
  const blob = await response.blob()
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = `${billCode}-${period}-report.${format}`
  document.body.appendChild(link)
  link.click()
  link.remove()
  URL.revokeObjectURL(url)
}

export async function getBankSubscriptions(token) {
  const response = await safeFetch(`${API_BASE_URL}/api/banking/subscriptions`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  })
  const data = await response.json().catch(() => ({}))
  if (!response.ok) {
    if (token) ensureAuthorized(response)
    throw new Error(apiErrorMessage(data, 'Could not load your subscriptions.'))
  }
  return data
}

export async function cancelBankSubscription(subscriptionId, token, reason = '') {
  const response = await safeFetch(
    `${API_BASE_URL}/api/banking/subscriptions/${encodeURIComponent(subscriptionId)}/cancel`,
    {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: JSON.stringify(reason ? { reason } : {}),
    },
  )
  const data = await response.json().catch(() => ({}))
  if (!response.ok) {
    if (token) ensureAuthorized(response)
    throw new Error(apiErrorMessage(data, 'Could not cancel this subscription.'))
  }
  return data
}

async function contactsRequest(path, token, options = {}) {
  const response = await safeFetch(`${API_BASE_URL}/api/contacts${path}`, {
    ...options,
    headers: {
      ...(options.body ? { 'Content-Type': 'application/json' } : {}),
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...options.headers,
    },
  })
  if (response.status === 204) return null
  const data = await response.json().catch(() => ({}))
  if (!response.ok) {
    if (token) ensureAuthorized(response)
    const message = apiErrorMessage(data, '')
    if (response.status === 404 && message === 'Not Found') {
      throw new Error('Contacts service not available. Restart the backend, then refresh this page.')
    }
    throw new Error(message || 'Could not load your contacts.')
  }
  return data
}

export const getContacts = (token) => contactsRequest('', token)
export const searchContactCustomers = (name, token) =>
  contactsRequest(`/search?name=${encodeURIComponent(name)}`, token)
export const addContact = (customerId, token) =>
  contactsRequest('', token, {
    method: 'POST',
    body: JSON.stringify({ customer_id: customerId }),
  })
export const addContactByUserId = (userId, token) =>
  contactsRequest('/by-user-id', token, {
    method: 'POST',
    body: JSON.stringify({ user_id: userId }),
  })
export const previewContactByUserId = (userId, token) =>
  contactsRequest('/by-user-id/preview', token, {
    method: 'POST',
    body: JSON.stringify({ user_id: userId }),
  })
export const removeContact = (customerId, token) =>
  contactsRequest(`/${encodeURIComponent(customerId)}`, token, { method: 'DELETE' })

export async function getDemoBankData(token, count = 10) {
  const response = await safeFetch(`${API_BASE_URL}/api/banking/demo-data?count=${encodeURIComponent(count)}`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  })
  const data = await response.json().catch(() => ({}))
  if (!response.ok) {
    if (token) ensureAuthorized(response)
    throw new Error(apiErrorMessage(data, 'Could not load the demo bank data.'))
  }
  return data
}
