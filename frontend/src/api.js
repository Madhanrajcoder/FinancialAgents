export async function api(path, token, options = {}) {
  const headers = new Headers(options.headers)
  if (token) headers.set('Authorization', `Bearer ${token}`)
  const response = await fetch(`/api${path}`, { ...options, headers, cache: 'no-store' })
  if (response.status === 204) return null
  const body = await response.json().catch(() => null)
  if (!response.ok) {
    const error = new Error(body?.detail || 'The request could not be completed. Try again.')
    error.status = response.status
    error.code = body?.code
    throw error
  }
  return body
}

export function jsonRequest(method, body) {
  return { method, body: JSON.stringify(body), headers: { 'Content-Type': 'application/json' } }
}

const moneyFormat = new Intl.NumberFormat('en-IN', {
  style: 'currency', currency: 'INR', maximumFractionDigits: 2, minimumFractionDigits: 0,
})

export function money(value) {
  return value == null ? '—' : moneyFormat.format(value)
}

export function showDate(value) {
  return value ? new Intl.DateTimeFormat('en-IN', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'Asia/Kolkata' })
    .format(new Date(value)) : '—'
}
