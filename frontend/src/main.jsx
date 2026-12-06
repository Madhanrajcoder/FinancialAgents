import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { createClient } from '@supabase/supabase-js'
import {
  Activity, ArrowDownLeft, ArrowLeft, ArrowRight, ArrowUpRight, FileUp,
  LayoutGrid, LockKeyhole, LogOut, MessageSquareText, Play, ShieldCheck, SlidersHorizontal, Tags,
  TrendingDown, Wallet, ChartNoAxesColumnIncreasing,
} from 'lucide-react'
import '@fontsource-variable/inter'
import './styles.css'
import { api, money, showDate } from './api'
import { AgentRules, Vault } from './settings.jsx'
import { Statements } from './statements.jsx'
import { Notice } from './notice.jsx'
import { PortfolioRisk } from './portfolio.jsx'
import { PriceWatch, SpendingReview } from './finance-tools.jsx'
import { AgentChats } from './domain-chat.jsx'

const NAV = [
  ['overview', 'Overview', LayoutGrid], ['activity', 'Activity', Activity], ['statements', 'Statements', FileUp],
  ['spending', 'Spending review', Wallet], ['chat', 'Ask agents', MessageSquareText], ['prices', 'Price watch', Tags],
  ['rules', 'Agent rules', SlidersHorizontal], ['vault', 'Vault', LockKeyhole],
]

function Brand() {
  return <div className="brand"><span className="brand-mark"><ChartNoAxesColumnIncreasing size={21} strokeWidth={2.5} /></span><span>Financial Agents</span></div>
}

function SignIn({ client, setupError }) {
  const [mode, setMode] = useState('signin')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)

  async function submit(event) {
    event.preventDefault()
    setBusy(true)
    setError('')
    setMessage('')
    try {
      const result = mode === 'signup'
        ? await client.auth.signUp({ email, password, options: { emailRedirectTo: window.location.origin } })
        : await client.auth.signInWithPassword({ email, password })
      if (result.error) throw result.error
      if (mode === 'signup' && !result.data.session) setMessage('Check your email to confirm your account.')
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  return <div className="auth-shell">
    <div className="auth-story">
      <Brand />
      <div className="auth-content">
        <h1>Spending, investing, and tax prep in one place.</h1>
        <div className="auth-feature"><Wallet size={20} /><span>See where your monthly budget goes</span></div>
        <div className="auth-feature"><TrendingDown size={20} /><span>Track large outflows and portfolio drawdowns</span></div>
        <div className="auth-feature"><ShieldCheck size={20} /><span>Bring your own model key and Gmail account</span></div>
      </div>
    </div>
    <main className="auth-main">
      <form className="auth-form" onSubmit={submit}>
        <h2>{mode === 'signup' ? 'Create your account' : 'Sign in'}</h2>
        <p className="muted">{mode === 'signup' ? 'Set up your personal finance dashboard.' : 'Open your personal finance dashboard.'}</p>
        <Notice error={setupError || error}>{message}</Notice>
        <label>Email address<input type="email" required value={email} onChange={event => setEmail(event.target.value)} autoComplete="email" /></label>
        <label>Password<input type="password" required minLength={6} value={password} onChange={event => setPassword(event.target.value)} autoComplete={mode === 'signup' ? 'new-password' : 'current-password'} /></label>
        <button className="button primary" disabled={!client || busy}>{busy ? 'Please wait…' : mode === 'signup' ? 'Create account' : 'Sign in'}<ArrowRight size={17} /></button>
        <button type="button" className="text-button" onClick={() => { setMode(mode === 'signin' ? 'signup' : 'signin'); setError(''); setMessage('') }}>
          {mode === 'signin' ? 'Create an account' : 'Return to sign in'}
        </button>
      </form>
    </main>
  </div>
}

function MetricCard({ icon: Icon, name, value, detail }) {
  return <article className="panel metric-card"><span className="metric-icon"><Icon size={19} /></span><div className="metric-name">{name}</div>
    <strong>{value}</strong><span className="muted">{detail}</span></article>
}

function Overview({ summary, navigate, token }) {
  const { budget, portfolio, itr } = summary
  const categories = Object.entries(budget.categories_inr)
  const reductions = portfolio.position_reductions ?? []
  const flags = portfolio.drawdowns.length + portfolio.large_outflows.length + reductions.length
  const riskDetail = [
    `${portfolio.drawdowns.length} drawdowns`,
    `${portfolio.large_outflows.length} large outflows`,
    ...(portfolio.position_reductions ? [`${reductions.length} position reductions`] : []),
  ].join(' · ')
  const spend = Number(budget.spent_inr)
  const burn = budget.burn_pct == null ? null : Number(budget.burn_pct)
  return <>
    <section className="metrics" aria-label="Financial summary">
      <article className="spending-card">
        <span className="metric-icon"><Wallet size={19} /></span>
        <span className="metric-name">Month-to-date spending</span>
        <strong>{money(budget.spent_inr)}</strong>
        {burn != null && <div className="burn"><progress aria-label="Monthly budget used" value={Math.min(burn, 100)} max="100" />
            <span>{burn}% of {money(budget.limit_inr)} budget used</span></div>}
      </article>
      <MetricCard icon={ArrowDownLeft} name="Monthly income" value={money(budget.income_inr)} detail={budget.month} />
      <MetricCard icon={TrendingDown} name="Risk alerts" value={flags} detail={riskDetail} />
      <MetricCard icon={ArrowUpRight} name="Realized LTCG" value={money(itr.ltcg_inr)} detail={`FY ${itr.financial_year}`} />
    </section>
    <div className="overview-columns">
      <section className="panel section-panel">
        <div className="panel-title"><h2>Spending by category</h2><span className="muted">This month</span></div>
        {categories.length ? <ul className="category-list">{categories.map(([name, total]) => <li key={name}>
          <div><span>{name}</span><strong>{money(total)}</strong></div>
          <progress aria-label={name} max="100" value={spend ? Number(total) / spend * 100 : 0} />
        </li>)}</ul> : <div className="empty"><Wallet size={26} /><p>No expenses imported this month.</p>
          <button className="button secondary" onClick={() => navigate('statements')}><FileUp size={16} /> Import a statement</button></div>}
      </section>
      <section className="panel section-panel">
        <div className="panel-title"><h2>ITR preparation</h2><span className="muted">FY {itr.financial_year}</span></div>
        <dl className="measure-list"><div><dt>Short-term capital gains</dt><dd>{money(itr.stcg_inr)}</dd></div>
          <div><dt>Long-term capital gains</dt><dd>{money(itr.ltcg_inr)}</dd></div>
          <div><dt>80C tagged expenses</dt><dd>{money(itr['80C_inr'])}</dd></div>
          <div><dt>80D tagged expenses</dt><dd>{money(itr['80D_inr'])}</dd></div></dl>
        {itr.us_stock_tax_report && <details className="section-empty">
          <summary>INDmoney US stocks tax report</summary>
          <dl className="measure-list">
            <div><dt>Reported short-term gain or loss</dt><dd>{money(itr.us_stock_tax_report.stcg_inr)}</dd></div>
            <div><dt>Reported long-term gain or loss</dt><dd>{money(itr.us_stock_tax_report.ltcg_inr)}</dd></div>
            <div><dt>Gross dividends</dt><dd>{money(itr.us_stock_tax_report.dividends_inr)}</dd></div>
            <div><dt>Interest</dt><dd>{money(itr.us_stock_tax_report.interest_inr)}</dd></div>
            <div><dt>Tax withheld</dt><dd>{money(itr.us_stock_tax_report.withheld_inr)}</dd></div>
          </dl>
        </details>}
        {(itr.unmatched_sales > 0 || itr.unclassified_sales > 0 || itr.invalid_trades > 0) && <Notice>
          Review {itr.unmatched_sales} unmatched sale(s), {itr.unclassified_sales} unclassified sale(s) and {itr.invalid_trades} invalid trade(s). Gains shown are partial.
        </Notice>}
      </section>
    </div>
    {reductions.length > 0 && <section className="panel section-panel">
      <h2>INDmoney position exits and reductions</h2>
      <div className="table-scroll"><table>
        <thead><tr><th>Holding</th><th>Change</th><th>Shares reduced</th><th>Estimated value reduced</th><th>Invested amount reduced</th></tr></thead>
        <tbody>{reductions.map((row, index) => <tr key={index}>
          <td>{row.name} ({row.market})</td>
          <td className="capitalize">{row.kind}</td>
          <td>{row.quantity_drop}</td>
          <td>{money(row.quantity_value_drop_inr)}</td>
          <td>{money(row.invested_drop_inr)}</td>
        </tr>)}</tbody>
      </table></div>
    </section>}
    <PortfolioRisk token={token} positions={portfolio.positions} />
  </>
}

const SOURCE_NAMES = { csv: 'Statement upload', gmail_alert: 'Gmail alert', cas_pdf: 'CAS PDF', kite: 'Kite CSV', indmoney: 'INDmoney' }

function Ledger({ token, refreshKey }) {
  const [offset, setOffset] = useState(0)
  const [ledger, setLedger] = useState(null)
  const [error, setError] = useState('')
  useEffect(() => {
    let active = true
    api(`/ledger?offset=${offset}`, token).then(result => { if (active) { setLedger(result); setError('') } })
      .catch(err => { if (active) setError(err.message) })
    return () => { active = false }
  }, [token, offset, refreshKey])
  return <section className="panel section-panel">
    <h2>Ledger entries</h2><Notice error={error} />
    {ledger?.entries.length ? <>
      <div className="table-scroll"><table><thead><tr><th>Date</th><th>Name</th><th>Type</th><th>Source</th><th>Amount</th></tr></thead>
        <tbody>{ledger.entries.map(row => <tr key={row.id}><td>{showDate(row.txn_date)}</td><td>{row.symbol_or_merchant}</td>
          <td className="capitalize">{row.entry_type}</td><td>{SOURCE_NAMES[row.source] || row.source}</td><td>{money(row.amount)}</td></tr>)}</tbody></table></div>
      <div className="pagination"><button className="button secondary" disabled={!offset} onClick={() => setOffset(offset - 25)}><ArrowLeft size={16} /> Previous</button>
        <button className="button secondary" disabled={!ledger.has_more} onClick={() => setOffset(offset + 25)}>Next <ArrowRight size={16} /></button></div>
    </> : <p className="muted section-empty">{ledger ? 'No ledger entries yet.' : 'Loading entries…'}</p>}
  </section>
}

function Dashboard({ client, session, models }) {
  const [page, setPage] = useState('overview')
  const [summary, setSummary] = useState(null)
  const [summaryError, setSummaryError] = useState('')
  const [pipelineError, setPipelineError] = useState('')
  const [signOutError, setSignOutError] = useState('')
  const [pipeline, setPipeline] = useState(null)
  const [running, setRunning] = useState(false)
  const [refreshKey, refresh] = useState(0)
  const token = session.access_token
  const title = NAV.find(([id]) => id === page)[1]
  const showDigest = page !== 'prices' && page !== 'chat'
  useEffect(() => {
    let active = true
    api('/summary', token).then(result => { if (active) { setSummary(result); setSummaryError('') } })
      .catch(error => { if (active) setSummaryError(error.message) })
    return () => { active = false }
  }, [token, refreshKey])

  async function run() {
    setRunning(true)
    setPipelineError('')
    setPipeline(null)
    try {
      setPipeline(await api('/pipeline/run', token, { method: 'POST' }))
    } catch (error) {
      setPipelineError(error.message)
    } finally {
      setRunning(false)
      refresh(key => key + 1)
    }
  }

  return <div className="app-shell">
    <aside className="sidebar"><Brand />
      <nav aria-label="Dashboard">{NAV.map(([id, label, Icon]) => <button key={id} onClick={() => setPage(id)}
        className={id === page ? 'nav-item active' : 'nav-item'} aria-current={id === page ? 'page' : undefined}><Icon size={19} />{label}</button>)}</nav>
      <div className="profile"><div className="avatar" aria-hidden="true">{session.user.email?.[0]?.toUpperCase() || 'F'}</div>
        <div title={session.user.email} className="profile-email">{session.user.email}</div>
        <button className="icon-button" onClick={async () => {
          const { error } = await client.auth.signOut()
          if (error) setSignOutError(error.message)
        }} aria-label="Sign out" title="Sign out"><LogOut size={17} /></button></div>
    </aside>
    <main className="workspace">
      <header className="page-header"><div><h1>{page === 'overview' ? 'Financial overview' : title}</h1>
        {page === 'overview' && <p className="muted">{summary ? `As of ${showDate(summary.as_of)} IST` : 'Spending, portfolio risk and realized gains'}</p>}</div>
        {showDigest && <button className="button primary" onClick={run} disabled={running}><Play size={16} />{running ? 'Running digest…' : 'Run digest'}</button>}
      </header>
      <Notice error={signOutError} />
      {showDigest && <Notice error={pipelineError}>{pipeline && <>{pipeline.message} {pipeline.notes?.join(' ')}</>}</Notice>}
      {page === 'overview' && <>
        <Notice error={summaryError} />
        {summary ? <><Overview summary={summary} navigate={setPage} token={token} />
          {summary.last_run && <p className="muted run-status">Last digest run · {showDate(summary.last_run.run_date)} · {summary.last_run.status}</p>}</>
          : !summaryError && <p role="status" className="muted">Loading your overview…</p>}
      </>}
      {page === 'activity' && <Ledger token={token} refreshKey={refreshKey} />}
      {page === 'statements' && <Statements token={token} onImport={() => refresh(key => key + 1)} />}
      {page === 'spending' && <SpendingReview token={token} />}
      {page === 'chat' && <AgentChats token={token} onOpenVault={() => setPage('vault')} onImport={() => refresh(key => key + 1)} />}
      {page === 'prices' && <PriceWatch token={token} />}
      {page === 'rules' && <AgentRules token={token} />}
      {page === 'vault' && <Vault token={token} models={models} onSave={() => refresh(key => key + 1)} />}
    </main>
  </div>
}

function App() {
  const [config, setConfig] = useState(null)
  const [session, setSession] = useState(undefined)
  const [setupError, setSetupError] = useState('')
  useEffect(() => {
    let active = true
    let authSubscription
    api('/config').then(settings => {
      if (!active) return
      const client = createClient(settings.supabase_url, settings.supabase_key)
      setConfig({ client, models: settings.models })
      const { data } = client.auth.onAuthStateChange((_event, nextSession) => setSession(nextSession))
      authSubscription = data.subscription
    }).catch(error => { if (active) { setSetupError(error.message); setSession(null) } })
    return () => { active = false; authSubscription?.unsubscribe() }
  }, [])
  if (session === undefined) return <main className="startup" role="status"><Brand /> <span>Loading…</span></main>
  return session ? <Dashboard key={session.user.id} client={config.client} session={session} models={config.models} />
    : <SignIn client={config?.client} setupError={setupError} />
}

createRoot(document.getElementById('root')).render(<App />)
