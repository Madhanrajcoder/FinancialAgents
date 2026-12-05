import { useEffect, useState } from 'react'
import { ArrowUpRight, RefreshCw, Plus, Trash2, Wallet } from 'lucide-react'
import { api, jsonRequest, money, showDate } from './api'
import { Notice } from './notice'

export function SpendingReview({ token }) {
  const [month, setMonth] = useState('')
  const [result, setResult] = useState(null)
  const [error, setError] = useState('')
  const [working, setWorking] = useState(false)

  async function analyze(event) {
    event.preventDefault()
    setWorking(true)
    setError('')
    try {
      setResult(await api('/spending/analyze' + (month ? '?month=' + encodeURIComponent(month) : ''), token, { method: 'POST' }))
    } catch (failure) {
      setError(failure.message)
    } finally {
      setWorking(false)
    }
  }

  return <>
    <form className="panel section-panel form-stack" onSubmit={analyze}>
      <div><h2>Analyze bank spending</h2><p className="muted">Review imported transactions by category and get suggestions based on your monthly spending.</p></div>
      <div className="finance-toolbar">
        <label>Month<input type="month" value={month} max={new Intl.DateTimeFormat('sv-SE', { year: 'numeric', month: '2-digit', timeZone: 'Asia/Kolkata' }).format(new Date())}
          onChange={event => setMonth(event.target.value)} /></label>
        <button className="button primary" disabled={working}><Wallet size={17} />{working ? 'Analyzing…' : 'Analyze spending'}</button>
      </div>
      {!month && <span className="muted">Uses the latest month with imported expenses.</span>}
      <Notice error={error} />
    </form>
    {result && <>
      <section className="panel section-panel">
        <div className="panel-title"><h2>Monthly breakdown</h2><span className="muted">{result.month}</span></div>
        <dl className="measure-list"><div><dt>Incoming credits</dt><dd>{money(result.income_inr)}</dd></div>
          <div><dt>Total debits</dt><dd>{money(result.debits_inr)}</dd></div>
          <div><dt>Spending excluding transfers and savings</dt><dd>{money(result.tracked_spending_inr)}</dd></div></dl>
        {result.categories.length ? <ul className="category-list">{result.categories.map(category => <li key={category.name}>
          <div><span>{category.name} <small className="muted">· {category.transactions}</small></span><strong>{money(category.total_inr)}</strong></div>
          <progress aria-label={category.name} max="100" value={result.debits_inr > 0 ? Number(category.total_inr) / Number(result.debits_inr) * 100 : 0} />
          {category.recent_entries?.length > 0 && <details className="spending-transactions">
            <summary>{category.transactions > category.recent_entries.length
              ? 'Latest ' + category.recent_entries.length + ' transactions' : 'View transactions'}</summary>
            <ul>{category.recent_entries.map((row, index) => <li key={index}>
              <span>{row.description}{row.date && <small className="muted"> · {showDate(row.date)}</small>}</span>
              <strong>{money(row.amount_inr)}</strong>
            </li>)}</ul>
          </details>}
        </li>)}</ul> : <p className="muted section-empty">No expenses were imported for this month.</p>}
      </section>
      {(result.suggestions || result.message) && <section className="panel section-panel">
        <h2>Ways to reduce spending</h2>
        <Notice>{result.message}</Notice>
        {result.suggestions && <p className="spending-suggestions">{result.suggestions}</p>}
      </section>}
    </>}
  </>
}

const STORES = { amazon: 'Amazon India', flipkart: 'Flipkart' }

function WatchCard({ item, busy, check, remove, updatePrice, mailReady }) {
  const alert = item.price_watch_alerts?.[0]
  const [manualPrice, setManualPrice] = useState('')
  async function submitPrice(event) {
    event.preventDefault()
    if (await updatePrice(item.id, manualPrice)) setManualPrice('')
  }
  return <article className="panel section-panel form-stack">
    <div className="panel-title">
      <a className="product-link" href={item.product_url} target="_blank" rel="noreferrer">{item.title || STORES[item.marketplace]} <ArrowUpRight size={17} /></a>
      <button type="button" className="icon-button" aria-label={'Remove ' + (item.title || STORES[item.marketplace])}
        title="Remove watch" disabled={Boolean(busy)} onClick={() => remove(item.id)}><Trash2 size={17} /></button>
    </div>
    <dl className="measure-list watch-values">
      <div><dt>{item.last_price_source === 'manual' ? 'Last price (manual)' : 'Last price'}</dt><dd>{money(item.last_price)}</dd></div>
      <div><dt>Alert rule</dt><dd>{item.target_price == null ? 'Each price drop' : money(item.target_price) + ' or less'}</dd></div>
      <div><dt>Lowest observed</dt><dd>{money(item.lowest_price)}</dd></div>
    </dl>
    <p className="muted">{item.check_message || (item.price_checked_at ? 'Price recorded ' + showDate(item.price_checked_at) : 'Waiting for the first price check.')}</p>
    {alert?.status === 'sent' && <Notice>Price alert emailed {showDate(alert.sent_at)}.</Notice>}
    {alert?.status === 'pending' && <Notice>{mailReady ? 'Price alert email is queued.' : 'Price alert queued. Check the app sender and sign-in email settings.'}</Notice>}
    {alert?.status === 'sending' && <Notice>Price alert delivery is awaiting confirmation.</Notice>}
    <button className="button secondary align-start" type="button" onClick={() => check(item.id)} disabled={Boolean(busy)}>
      <RefreshCw size={15} />{busy === 'check-' + item.id ? 'Checking…' : 'Check price'}
    </button>
    <form className="finance-toolbar" onSubmit={submitPrice}>
      <label className="product-url">Manual price in INR<input type="number" required value={manualPrice} onChange={event => setManualPrice(event.target.value)}
        min="0.01" max="999999999999.99" step="0.01" /></label>
      <button className="button secondary" disabled={Boolean(busy) || !manualPrice}>
        {busy === 'manual-' + item.id ? 'Saving…' : 'Save price'}
      </button>
    </form>
  </article>
}

export function PriceWatch({ token }) {
  const [settings, setSettings] = useState(null)
  const [url, setUrl] = useState('')
  const [target, setTarget] = useState('')
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    api('/price-watches', token, { signal: controller.signal }).then(setSettings)
      .catch(failure => { if (!controller.signal.aborted) setError(failure.message) })
    return () => controller.abort()
  }, [token])

  async function add(event) {
    event.preventDefault()
    setBusy('new')
    setError('')
    try {
      const item = await api('/price-watches', token, jsonRequest('POST', { url, target_price: target || null }))
      setSettings(previous => ({ ...previous, watches: [item, ...previous.watches] }))
      setUrl('')
      setTarget('')
    } catch (failure) {
      setError(failure.message)
    } finally {
      setBusy('')
    }
  }

  async function modify(id, action, price) {
    setBusy(action + '-' + id)
    setError('')
    try {
      const path = '/price-watches/' + id
      const updated = action === 'manual'
        ? await api(path, token, jsonRequest('PATCH', { last_price: price }))
        : await api(path + (action === 'check' ? '/check' : ''), token, { method: action === 'check' ? 'POST' : 'DELETE' })
      setSettings(previous => ({ ...previous, watches: action === 'remove' ? previous.watches.filter(item => item.id !== id)
        : previous.watches.map(item => item.id === id ? updated : item) }))
      return true
    } catch (failure) {
      setError(failure.message)
      return false
    } finally {
      setBusy('')
    }
  }

  return <>
    <form className="panel section-panel form-stack" onSubmit={add}>
      <div><h2>Watch a product</h2><p className="muted">The first price sets a reference. Leave the target blank for an alert each time the price drops.</p></div>
      <div className="finance-toolbar">
        <label className="product-url">Product link<input type="url" required maxLength={2048} value={url} placeholder="Amazon India share link or Flipkart product URL"
          onChange={event => setUrl(event.target.value)} /></label>
        <label>Target price in INR (optional)<input type="number" min="0.01" max="999999999999.99" step="0.01" value={target}
          placeholder="Alert on each drop" onChange={event => setTarget(event.target.value)} /></label>
        <button className="button primary" disabled={!settings || Boolean(busy)}><Plus size={17} />{busy === 'new' ? 'Adding…' : 'Add to watchlist'}</button>
      </div>
      <Notice error={error} />
      {settings && !settings.sender_configured && <Notice>Configure the app’s designated SMTP sender to deliver price alerts.</Notice>}
      {settings?.sender_configured && !settings.email_ready && <Notice>Confirm your sign-in email to receive price alerts.</Notice>}
    </form>
    {settings?.watches.length > 0 && <div className="product-watch-grid">{settings.watches.map(item =>
      <WatchCard key={item.id} item={item} busy={busy} mailReady={settings.email_ready}
        check={id => modify(id, 'check')} remove={id => modify(id, 'remove')}
        updatePrice={(id, price) => modify(id, 'manual', price)} />)}</div>}
  </>
}
