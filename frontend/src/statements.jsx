import { useEffect, useRef, useState } from 'react'
import { Download, FileText, FileUp, Plus, Trash2 } from 'lucide-react'
import { api } from './api'
import { Notice } from './notice'

const MAX_FILE_SIZE = 8 * 1024 * 1024
const TEMPLATE = [
  'txn_date,entry_type,symbol_or_merchant,amount,category,account,side,units,asset_type,sequence,deduction,external_id,market_symbol,source',
  '2026-12-01,expense,Groceries,1250.50,Food,bank,,,,,,groceries-001,,csv',
  '2026-12-02,income,Salary,50000,Salary,bank,,,,,,salary-001,,csv',
].join('\n')

function reviewCsv(rows, documentId) {
  const escape = value => '"' + value.replaceAll('"', '""') + '"'
  const lines = rows.map(row =>
    [row.txn_date, row.entry_type, row.symbol_or_merchant.trim(), row.amount, documentId + ':' + row.row_key].map(escape).join(','))
  return ['txn_date,entry_type,symbol_or_merchant,amount,external_id', ...lines].join('\n')
}

function importStatus(job) {
  if (job.result) return job.result.imported + ' imported · ' + job.result.duplicates + ' already present'
  if (job.working) return 'Processing…'
  if (job.error) return job.needsRate ? 'Exchange rate needed' : 'Needs attention'
  if (job.review) return 'Review needed'
  return 'Ready to import'
}

function requestFor(job, action, signal) {
  const headers = { 'Content-Type': 'application/octet-stream' }
  if (action === 'confirm') {
    return { method: 'POST', body: reviewCsv(job.rows, job.review.document_id), signal, headers: { 'Content-Type': 'text/csv' } }
  }
  if (job.password) headers['X-Statement-Password'] = encodeURIComponent(job.password)
  if (job.usdInr) headers['X-Statement-USD-INR'] = job.usdInr
  return { method: 'POST', body: job.file, headers, signal }
}

const ENDPOINT = { import: 'statement', review: 'review', 'ai-review': 'ai-review', confirm: 'csv' }

export function StatementUploads({ token, onImport, onBusyChange, advice, aside }) {
  const [jobs, setJobs] = useState([])
  const [selectedId, setSelectedId] = useState(null)
  const [busy, setBusy] = useState('')
  const nextId = useRef(0)
  const operation = useRef(null)
  const active = jobs.find(job => job.id === selectedId) || jobs[0]
  const waiting = jobs.filter(job => !job.result && !job.review && !job.error)
  const isPdf = active && (active.file.name.toLowerCase().endsWith('.pdf') || active.file.type === 'application/pdf'
    || /pdf password|password for this pdf/i.test(active.error))
  const canReview = active && !active.needsRate && active.file.size <= MAX_FILE_SIZE && (active.error || active.review)

  useEffect(() => () => { operation.current?.abort() }, [])

  function update(id, patch) {
    setJobs(current => current.map(job => job.id === id ? { ...job, ...patch } : job))
  }

  function addFiles(event) {
    const files = Array.from(event.target.files)
    event.target.value = ''
    if (!files.length) return
    const added = files.map(file => ({
      id: ++nextId.current, file, password: '', usdInr: '', rows: [],
      error: file.size > MAX_FILE_SIZE ? 'This file exceeds the 8 MB limit.' : '',
    }))
    setJobs(current => [...current, ...added])
    setSelectedId(added[0].id)
  }

  async function run(action, queue) {
    if (!queue.length || operation.current) return
    const controller = new AbortController()
    operation.current = controller
    setBusy(action)
    onBusyChange?.(true)
    let completed = false
    let needsAttention = null
    try {
      for (const job of queue) {
        if (controller.signal.aborted) break
        update(job.id, { working: true, error: '' })
        try {
          const result = await api('/uploads/' + ENDPOINT[action], token, requestFor(job, action, controller.signal))
          if (controller.signal.aborted) break
          const review = result.review || (action === 'review' || action === 'ai-review' ? result : null)
          if (review) {
            update(job.id, { review, rows: review.rows, working: false })
            needsAttention ??= job.id
          } else {
            update(job.id, { result, working: false, review: null, rows: [], password: '', usdInr: '', needsRate: false })
            completed = true
          }
        } catch (err) {
          if (controller.signal.aborted) break
          const needsRate = err.code === 'statement_usd_inr_required'
          update(job.id, { error: err.message, needsRate, working: false, ...(needsRate ? { review: null, rows: [] } : {}) })
          needsAttention ??= job.id
        }
      }
      if (!controller.signal.aborted) {
        if (needsAttention !== null) setSelectedId(needsAttention)
        if (completed) onImport?.()
      }
    } finally {
      operation.current = null
      if (!controller.signal.aborted) {
        setBusy('')
        onBusyChange?.(false)
      }
    }
  }

  return <>
    <div className={aside ? 'settings-layout' : undefined}>
      <section className={aside ? 'panel section-panel form-stack' : 'form-stack'}>
        <div>
          {aside && <h2>Import statements</h2>}
          <p className="muted">{advice || 'Choose bank or CAS PDFs, Excel workbooks, CSV, TSV, OFX, QFX, or statement images. Up to 8 MB per file.'}</p>
        </div>
        <label className="statement-picker">
          <FileUp size={18} aria-hidden="true" />
          <input aria-label="Statement files" type="file" multiple disabled={Boolean(busy)} onChange={addFiles} />
        </label>
        {jobs.length > 0 && <ul className="statement-queue" aria-label="Selected files">
          {jobs.map(job => <li key={job.id}>
            <button type="button" className="statement-queue-file" aria-pressed={active?.id === job.id} onClick={() => setSelectedId(job.id)}>
              <FileText size={17} aria-hidden="true" /><span>{job.file.name}</span><small>{importStatus(job)}</small>
            </button>
            <button type="button" className="icon-button" disabled={Boolean(busy)} aria-label={'Remove ' + job.file.name + ' from the list'}
              onClick={() => setJobs(current => current.filter(item => item.id !== job.id))}><Trash2 size={16} /></button>
          </li>)}
        </ul>}
        {(waiting.length > 0 || busy === 'import') && <button type="button" className="button primary align-start" disabled={Boolean(busy)}
          onClick={() => run('import', waiting)}><FileUp size={17} /> {busy === 'import' ? 'Importing files…' : waiting.length === 1 ? 'Import statement' : 'Import ' + waiting.length + ' files'}</button>}
        {active && <>
          {active.result && <Notice>{active.result.imported} imported · {active.result.duplicates} already present
            {active.result.warnings.map(warning => <p key={warning}>{warning}</p>)}</Notice>}
          <Notice error={active.error} />
          {isPdf && !active.result && <label>PDF password <span className="muted">if required for {active.file.name}</span>
            <input type="password" value={active.password} maxLength={256} autoComplete="off" disabled={Boolean(busy)}
              onChange={event => update(active.id, { password: event.target.value })} />
          </label>}
          {active.needsRate && <label>INR per 1 USD<input type="text" inputMode="decimal" maxLength={17} value={active.usdInr}
            disabled={Boolean(busy)} onChange={event => update(active.id, { usdInr: event.target.value })} /></label>}
          {active.error && active.file.size <= MAX_FILE_SIZE && <button type="button" className="button primary align-start"
            disabled={Boolean(busy) || (active.needsRate && !/^\d{1,8}(?:\.\d{1,8})?$/.test(active.usdInr))}
            onClick={() => run('import', [active])}>Retry import</button>}
          {canReview && <div className="form-stack">
            <div className="review-actions">
              <button className="button secondary" type="button" disabled={Boolean(busy)} onClick={() => run('review', [active])}>
                {busy === 'review' ? 'Reading locally…' : 'Open review'}</button>
              <button className="button secondary" type="button" disabled={Boolean(busy)} onClick={() => run('ai-review', [active])}>
                {busy === 'ai-review' ? 'Extracting…' : 'Extract with AI'}</button>
            </div>
            <p className="muted">AI extraction sends filtered transaction text from the selected file to your saved model provider.</p>
          </div>}
        </>}
      </section>
      {aside}
    </div>
    {active?.review && <TransactionReview key={active.id} job={active} busy={busy}
      updateRows={rows => update(active.id, { rows })} onConfirm={() => run('confirm', [active])} />}
  </>
}

function TransactionReview({ job, busy, updateRows, onConfirm }) {
  const { rows, review } = job
  const panel = useRef(null)
  const manualCount = useRef(0)

  useEffect(() => { panel.current?.scrollIntoView({ block: 'start' }) }, [review])

  function changeRow(key, field, value) {
    updateRows(rows.map(row => row.row_key === key ? { ...row, [field]: value } : row))
  }

  function addRow() {
    let rowKey
    do {
      rowKey = 'manual-' + (++manualCount.current)
    } while (rows.some(row => row.row_key === rowKey))
    updateRows([...rows, { txn_date: '', entry_type: 'expense', symbol_or_merchant: '', amount: '', row_key: rowKey }])
  }

  return <form className="panel section-panel form-stack statement-review" ref={panel}
    onSubmit={event => { event.preventDefault(); onConfirm() }}>
    <div><h2>Review transactions</h2><p className="muted">{job.file.name} · Verify dates, amounts and direction before importing.</p></div>
    {review.warnings.length > 0 && <Notice>{review.warnings.map(warning => <p key={warning}>{warning}</p>)}</Notice>}
    <details open={review.rows.length === 0}><summary>Show extracted statement text</summary>
      <ol className="statement-source">{review.source.map(line => <li key={line.line} value={line.line}>{line.text}</li>)}</ol>
    </details>
    {rows.length > 0 ? <div className="table-scroll"><table>
      <thead><tr><th>Transaction date</th><th>Description</th><th>Direction</th><th>Amount (₹)</th><th scope="col" aria-label="Actions" /></tr></thead>
      <tbody>{rows.map((row, index) => <tr key={row.row_key}>
        <td><input type="date" aria-label={'Date for row ' + (index + 1)} required value={row.txn_date} disabled={Boolean(busy)}
          onChange={event => changeRow(row.row_key, 'txn_date', event.target.value)} /></td>
        <td><input type="text" aria-label={'Description for row ' + (index + 1)} required maxLength={240} value={row.symbol_or_merchant} disabled={Boolean(busy)}
          onChange={event => changeRow(row.row_key, 'symbol_or_merchant', event.target.value)} />
          {row.source_line && <small className="muted">Source line {row.source_line}</small>}</td>
        <td><select aria-label={'Direction for row ' + (index + 1)} value={row.entry_type} disabled={Boolean(busy)}
          onChange={event => changeRow(row.row_key, 'entry_type', event.target.value)}>
          <option value="expense">Debit</option><option value="income">Credit</option>
        </select></td>
        <td><input type="number" aria-label={'Amount for row ' + (index + 1)} required min="0.00000001" step="any" value={row.amount} disabled={Boolean(busy)}
          onChange={event => changeRow(row.row_key, 'amount', event.target.value)} /></td>
        <td><button type="button" className="icon-button" disabled={Boolean(busy)} aria-label={'Remove transaction ' + (index + 1)}
          onClick={() => updateRows(rows.filter(item => item.row_key !== row.row_key))}><Trash2 size={17} /></button></td>
      </tr>)}</tbody>
    </table></div> : <p className="muted">Add transactions from the extracted text or try AI extraction.</p>}
    <div className="review-actions">
      <button type="button" className="button secondary" disabled={Boolean(busy)} onClick={addRow}><Plus size={17} /> Add transaction</button>
      <button className="button primary" disabled={Boolean(busy) || rows.length === 0}><FileUp size={17} />
        {busy === 'confirm' ? 'Importing…' : 'Import reviewed transactions'}</button>
    </div>
  </form>
}

export function Statements({ token, onImport }) {
  const template = <section className="panel section-panel"><span className="metric-icon"><FileText size={19} /></span><h2>CSV template</h2>
    <p className="muted">Use the template for bank entries, broker trades or holdings. Dates use YYYY-MM-DD and amounts use INR.</p>
    <a className="button secondary" href={'data:text/csv;charset=utf-8,' + encodeURIComponent(TEMPLATE)} download="financial-agent-template.csv">
      <Download size={17} /> Download CSV</a>
  </section>
  return <StatementUploads token={token} onImport={onImport} aside={template} />
}
