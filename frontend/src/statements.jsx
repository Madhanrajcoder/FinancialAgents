import { useEffect, useRef, useState } from 'react'
import { Download, FileText, FileUp, Plus, Trash2 } from 'lucide-react'
import { api } from './api'
import { Notice } from './notice'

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

export function Statements({ token, onImport }) {
  const [file, setFile] = useState(null)
  const [password, setPassword] = useState('')
  const [usdInr, setUsdInr] = useState('')
  const [needsRate, setNeedsRate] = useState(false)
  const [error, setError] = useState('')
  const [result, setResult] = useState(null)
  const [review, setReview] = useState(null)
  const [rows, setRows] = useState([])
  const [busy, setBusy] = useState('')
  const manualRows = useRef(0)
  const reviewPanel = useRef(null)
  const canReview = Boolean(file && !needsRate && (review || error || busy === 'review' || busy === 'ai-review') && file.size <= 8 * 1024 * 1024)
  const isPdf = file?.name.toLowerCase().endsWith('.pdf') || file?.type === 'application/pdf' || /pdf password|password for this pdf/i.test(error)

  useEffect(() => {
    reviewPanel.current?.scrollIntoView({ block: 'start' })
  }, [review])

  function originalRequest() {
    const headers = { 'Content-Type': 'application/octet-stream' }
    if (password) headers['X-Statement-Password'] = encodeURIComponent(password)
    if (needsRate && usdInr) headers['X-Statement-USD-INR'] = usdInr
    return { method: 'POST', body: file, headers }
  }

  function imported(value) {
    setResult(value)
    setPassword('')
    setUsdInr('')
    setNeedsRate(false)
    setReview(null)
    setRows([])
    onImport()
  }

  function showReview(draft) {
    setReview(draft)
    setRows(draft.rows)
    manualRows.current = 0
  }

  async function submit(event) {
    event.preventDefault()
    setError('')
    setResult(null)
    if (!file) return
    if (file.size > 8 * 1024 * 1024) { setError('Select a file that is 8 MB or smaller.'); return }
    setBusy('import')
    try {
      const response = await api('/uploads/statement', token, originalRequest())
      if (response.review) showReview(response.review)
      else imported(response)
    } catch (err) {
      setError(err.message)
      if (err.code === 'statement_usd_inr_required') {
        setNeedsRate(true)
        setReview(null)
        setRows([])
      }
    } finally {
      setBusy('')
    }
  }

  async function openReview(useAi) {
    setBusy(useAi ? 'ai-review' : 'review')
    setError('')
    setResult(null)
    try {
      showReview(await api('/uploads/' + (useAi ? 'ai-review' : 'review'), token, originalRequest()))
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy('')
    }
  }

  function changeRow(key, field, value) {
    setRows(current => current.map(row => row.row_key === key ? { ...row, [field]: value } : row))
  }

  async function importReviewed(event) {
    event.preventDefault()
    if (!rows.length) return
    setBusy('confirm')
    setError('')
    try {
      imported(await api('/uploads/csv', token, {
        method: 'POST', body: reviewCsv(rows, review.document_id), headers: { 'Content-Type': 'text/csv' },
      }))
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy('')
    }
  }

  return <>
    <div className="settings-layout">
      <form className="panel section-panel form-stack" onSubmit={submit}>
        <div><h2>Import a statement</h2><p className="muted">Upload a bank or CAS PDF, an Excel workbook such as a Zerodha or INDmoney report, CSV, TSV, OFX, QFX, or a statement image up to 8 MB.</p></div>
        <label className="file-field"><FileUp size={25} /><strong>{file ? file.name : 'Choose a statement'}</strong>
          <input aria-label="Statement file" type="file" required disabled={Boolean(busy)}
            onChange={event => {
              setFile(event.target.files[0]); setPassword(''); setUsdInr(''); setNeedsRate(false)
              setResult(null); setError(''); setReview(null); setRows([])
            }} /></label>
        {isPdf && <label>PDF password <span className="muted">if required</span><input type="password" value={password} maxLength={256} autoComplete="off"
          onChange={event => setPassword(event.target.value)} /></label>}
        {needsRate && <label>INR per 1 USD<input type="text" inputMode="decimal" required maxLength={17}
          pattern="[0-9]{1,8}([.][0-9]{1,8})?" value={usdInr} onChange={event => setUsdInr(event.target.value)} /></label>}
        <Notice error={error}>{result && <>{result.imported} imported · {result.duplicates} already present{result.warnings.map(warning => <p key={warning}>{warning}</p>)}</>}</Notice>
        <button className="button primary align-start" disabled={!file || Boolean(busy)}><FileUp size={17} />
          {busy === 'import' ? 'Importing…' : 'Import statement'}</button>
        {canReview && <div className="form-stack">
          <div className="review-actions">
            <button className="button secondary" type="button" disabled={Boolean(busy)} onClick={() => openReview(false)}>
              {busy === 'review' ? 'Reading locally…' : 'Open review'}</button>
            <button className="button secondary" type="button" disabled={Boolean(busy)} onClick={() => openReview(true)}>
              {busy === 'ai-review' ? 'Extracting…' : 'Extract with AI'}</button>
          </div>
          <p className="muted">AI extraction sends filtered transaction text, including dates, amounts and descriptions, to your saved model provider.</p>
        </div>}
      </form>
      <section className="panel section-panel"><span className="metric-icon"><FileText size={19} /></span><h2>CSV template</h2>
        <p className="muted">Use the template for bank entries, broker trades or holdings. Dates use YYYY-MM-DD and amounts use INR.</p>
        <a className="button secondary" href={'data:text/csv;charset=utf-8,' + encodeURIComponent(TEMPLATE)} download="financial-agent-template.csv"><Download size={17} /> Download CSV</a>
      </section>
    </div>
    {review && <form className="panel section-panel form-stack statement-review" onSubmit={importReviewed} ref={reviewPanel}>
      <div><h2>Review transactions</h2><p className="muted">Verify the dates, amounts and debit or credit direction before importing.</p></div>
      {review.warnings.length > 0 && <Notice>{review.warnings.map(warning => <p key={warning}>{warning}</p>)}</Notice>}
      <details open={review.rows.length === 0}><summary>Show extracted statement text</summary>
        <ol className="statement-source">{review.source.map(line => <li key={line.line} value={line.line}>{line.text}</li>)}</ol>
      </details>
      {rows.length > 0 ? <div className="table-scroll"><table>
        <thead><tr><th>Transaction date</th><th>Description</th><th>Direction</th><th>Amount (₹)</th><th scope="col" aria-label="Actions" /></tr></thead>
        <tbody>{rows.map((row, index) => <tr key={row.row_key}>
          <td><input type="date" aria-label={'Date for row ' + (index + 1)} required value={row.txn_date} onChange={event => changeRow(row.row_key, 'txn_date', event.target.value)} /></td>
          <td><input type="text" aria-label={'Description for row ' + (index + 1)} required maxLength={240} value={row.symbol_or_merchant}
            onChange={event => changeRow(row.row_key, 'symbol_or_merchant', event.target.value)} />
            {row.source_line && <small className="muted">Source line {row.source_line}</small>}</td>
          <td><select aria-label={'Direction for row ' + (index + 1)} value={row.entry_type} onChange={event => changeRow(row.row_key, 'entry_type', event.target.value)}>
            <option value="expense">Debit</option><option value="income">Credit</option>
          </select></td>
          <td><input type="number" aria-label={'Amount for row ' + (index + 1)} required min="0.00000001" step="any" value={row.amount}
            onChange={event => changeRow(row.row_key, 'amount', event.target.value)} /></td>
          <td><button type="button" className="icon-button" disabled={Boolean(busy)} aria-label={'Remove transaction ' + (index + 1)}
            onClick={() => setRows(current => current.filter(item => item.row_key !== row.row_key))}><Trash2 size={17} /></button></td>
        </tr>)}</tbody>
      </table></div> : <p className="muted">Add transactions from the extracted text or try AI extraction.</p>}
      <div className="review-actions">
        <button type="button" className="button secondary" disabled={Boolean(busy)} onClick={() => {
          const row = { txn_date: '', entry_type: 'expense', symbol_or_merchant: '', amount: '', row_key: 'manual-' + (++manualRows.current) }
          setRows(current => [...current, row])
        }}><Plus size={17} /> Add transaction</button>
        <button className="button primary" disabled={Boolean(busy) || rows.length === 0}><FileUp size={17} />
          {busy === 'confirm' ? 'Importing…' : 'Import reviewed transactions'}</button>
      </div>
    </form>}
  </>
}
