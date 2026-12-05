import { useEffect, useId, useRef, useState } from 'react'
import { LockKeyhole, Plus, Save, Trash2, X } from 'lucide-react'
import { readRuleTable } from './agent-rule-table'
import { api, jsonRequest } from './api'
import { Notice } from './notice'

const SECRET_FIELDS = [
  ['llm_api_key', 'llm_key_saved', 'Model API key'],
  ['gmail_app_password', 'gmail_password_saved', 'Google App Password'],
  ['cas_password', 'cas_password_saved', 'CAS PDF password for Gmail'],
  ['indmoney_token', 'indmoney_token_saved', 'INDmoney access token'],
]

function secretInputs() {
  return Object.fromEntries(SECRET_FIELDS.map(([name]) => [name, '']))
}

export function Vault({ token, models, onSave }) {
  const [saved, setSaved] = useState(null)
  const [form, setForm] = useState(null)
  const [secrets, setSecrets] = useState(secretInputs)
  const [clear, setClear] = useState({})
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let active = true
    api('/vault', token).then(result => {
      if (active) { setSaved(result); setForm(previous => previous || result) }
    }).catch(err => { if (active) setError(err.message) })
    return () => { active = false }
  }, [token])

  function change(name, value) {
    setForm(current => ({ ...current, [name]: value }))
  }

  async function save(event) {
    event.preventDefault()
    setBusy(true)
    setError('')
    setMessage('')
    const fields = ['llm_provider', 'llm_model', 'gmail_email', 'daily_enabled']
    const changes = Object.fromEntries(fields.filter(field => form[field] !== saved[field]).map(field => [field, form[field] === '' ? null : form[field]]))
    for (const [field] of SECRET_FIELDS) {
      if (secrets[field]) changes[field] = secrets[field]
      else if (clear[field]) changes[field] = null
    }
    try {
      const result = await api('/vault', token, jsonRequest('PATCH', changes))
      setSaved(result)
      setForm(result)
      setSecrets(secretInputs())
      setClear({})
      setMessage('Vault settings saved.')
      onSave()
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  function secretField(name, savedFlag, label) {
    return <div className="secret-row" key={name}>
      <label>{label}<input type="password" autoComplete="new-password" value={secrets[name]} disabled={Boolean(clear[name])}
        placeholder={saved[savedFlag] ? 'Saved · enter a new value to replace' : 'Enter a value'}
        onChange={event => setSecrets(current => ({ ...current, [name]: event.target.value }))} /></label>
      {saved[savedFlag] && <label className="check"><input type="checkbox" checked={Boolean(clear[name])} onChange={event => {
        setClear(current => ({ ...current, [name]: event.target.checked }))
        setSecrets(current => ({ ...current, [name]: '' }))
      }} /> Remove saved value</label>}
    </div>
  }

  if (!form) return <Notice error={error}>{!error && 'Loading vault settings…'}</Notice>
  return <form className="form-stack vault-form" onSubmit={save}>
    <div className="settings-layout vault-grid">
      <section className="panel section-panel form-stack">
        <div><span className="metric-icon"><LockKeyhole size={18} /></span><h2>Model credentials</h2><p className="muted">Your key is encrypted and used for the three agent summaries.</p></div>
        <label>Provider<select value={form.llm_provider} onChange={event => setForm(current => ({ ...current, llm_provider: event.target.value, llm_model: models[event.target.value] }))}>
          <option value="gemini">Google Gemini</option><option value="groq">Groq</option><option value="openai">OpenAI</option></select></label>
        <label>Model<input type="text" maxLength={100} value={form.llm_model || ''} onChange={event => change('llm_model', event.target.value)} placeholder={models[form.llm_provider]} /></label>
        {secretField(...SECRET_FIELDS[0])}
      </section>
      <section className="panel section-panel form-stack">
        <div><h2>Email digests</h2><p className="muted">Scheduled digests run at 7:00 AM IST.</p></div>
        <label>Sign-in email for digests<input type="email" readOnly value={form.alert_email || ''} placeholder="Confirm your sign-in email" /></label>
        {!form.app_sender_configured && !form.gmail_password_saved && <p className="muted">Delivery needs an app sender or a Google App Password.</p>}
        <label className="check"><input type="checkbox" checked={form.daily_enabled} onChange={event => change('daily_enabled', event.target.checked)} /> Enable scheduled daily digests</label>
        <details open={form.gmail_password_saved || undefined}>
          <summary>Connect Gmail <span className="muted">optional</span></summary>
          <div className="form-stack gmail-fields">
            <p className="muted">Import unread bank alerts and statements labeled FinAlerts.</p>
            <label>Gmail address<input type="email" value={form.gmail_email || ''} placeholder={form.alert_email || 'Enter Gmail address'} onChange={event => change('gmail_email', event.target.value)} /></label>
            {secretField(...SECRET_FIELDS[1])}{secretField(...SECRET_FIELDS[2])}
          </div>
        </details>
      </section>
      <section className="panel section-panel form-stack">
        <div><h2>INDmoney portfolio</h2><p className="muted">Connect US and Indian holdings and quotes for the daily digest. Access tokens expire at 7:00 AM IST the day after generation. The scheduled digest needs a token generated that morning.</p></div>
        {secretField(...SECRET_FIELDS[3])}
        {saved.token_updated_at && <p className="muted">Token saved {new Date(saved.token_updated_at).toLocaleString('en-IN', {
          timeZone: 'Asia/Kolkata', dateStyle: 'medium', timeStyle: 'short',
        })} IST</p>}
      </section>
    </div>
    <Notice error={error}>{message}</Notice>
    <button className="button primary align-start" disabled={busy}><Save size={17} />{busy ? 'Saving…' : 'Save vault settings'}</button>
  </form>
}

const EMPTY_RULE = { id: 0, rule_pattern: '', rule_action: '' }
const EMPTY_DRAFTS = [EMPTY_RULE]

function isBlankRule(rule) {
  return !rule.rule_pattern.trim() && !rule.rule_action.trim()
}

export function AgentRules({ token }) {
  const [domain, setDomain] = useState('budget')
  const [rules, setRules] = useState(null)
  const [draftsByDomain, setDraftsByDomain] = useState({})
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [revision, refresh] = useState(0)
  const nextDraftId = useRef(1)
  const pasteHelpId = useId()
  const drafts = draftsByDomain[domain] || EMPTY_DRAFTS

  useEffect(() => {
    let active = true
    api(`/rules?domain=${domain}`, token).then(result => { if (active) setRules(result) })
      .catch(err => { if (active) setError(err.message) })
    return () => { active = false }
  }, [domain, token, revision])

  function setDrafts(rows) {
    setDraftsByDomain(current => ({ ...current, [domain]: rows.length ? rows : EMPTY_DRAFTS }))
    setError('')
    setMessage('')
  }

  function paste(event) {
    try {
      const rows = readRuleTable(event.clipboardData)
      if (!rows) return
      event.preventDefault()
      const emptyRow = drafts.find(isBlankRule)
      const pasted = rows.map((rule, index) => ({
        ...rule, id: index === 0 && emptyRow ? emptyRow.id : nextDraftId.current++,
      }))
      setDrafts([...drafts.filter(rule => !isBlankRule(rule)), ...pasted])
      setMessage(pasted.length === 1 ? '1 rule pasted. Review it before saving.' : `${pasted.length} rules pasted. Review them before saving.`)
    } catch (err) {
      event.preventDefault()
      setMessage('')
      setError(err.message)
    }
  }

  async function saveRules(event) {
    event.preventDefault()
    const newRules = []
    const patterns = new Set(rules?.map(rule => rule.rule_pattern))
    for (const [index, draft] of drafts.entries()) {
      if (isBlankRule(draft)) continue
      const rule_pattern = draft.rule_pattern.trim()
      const rule_action = draft.rule_action.trim()
      const row = `Row ${index + 1}`
      if (!rule_pattern || !rule_action) {
        setError(`${row} needs both a When value and an Instruction.`)
        return
      }
      if (Array.from(rule_pattern).length > 160 || Array.from(rule_action).length > 400) {
        setError(`${row} exceeds the character limit. Use up to 160 for When and 400 for Instruction.`)
        return
      }
      if (patterns.has(rule_pattern)) {
        setError(`${row} repeats a When value. Give each rule for this agent a unique When value.`)
        return
      }
      patterns.add(rule_pattern)
      newRules.push({ rule_pattern, rule_action })
    }
    if (!newRules.length) return
    setBusy(true)
    setError('')
    setMessage('')
    try {
      await api('/rules/batch', token, jsonRequest('POST', { agent_domain: domain, rules: newRules }))
      setDrafts([])
      setMessage(newRules.length === 1 ? '1 rule saved.' : `${newRules.length} rules saved.`)
      refresh(value => value + 1)
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  async function remove(id) {
    setBusy(true)
    setError('')
    setMessage('')
    try {
      await api(`/rules/${id}`, token, { method: 'DELETE' })
      refresh(value => value + 1)
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  return <section className="panel section-panel form-stack agent-rules">
    <div><h2>Summary instructions</h2><p className="muted">Each agent receives the first 30 saved rules for its own domain.</p></div>
    <div className="tabs" role="group" aria-label="Agent domain">{[['budget', 'Budget'], ['portfolio', 'Portfolio'], ['itr', 'ITR']].map(([id, name]) =>
      <button key={id} type="button" aria-pressed={domain === id} disabled={busy} onClick={() => {
        if (domain !== id) { setDomain(id); setRules(null); setError(''); setMessage('') }
      }}>{name}</button>)}</div>
    <form onSubmit={saveRules} className="form-stack" onPaste={paste}>
      <p id={pasteHelpId} className="muted">Click a cell and paste a two-column table from chat, Excel, or Google Sheets. Review the rows, then save them.</p>
      <div className="table-scroll rule-table-scroll">
        <table className="rule-table" aria-label="New rules">
          <thead><tr><th scope="col">When</th><th scope="col">Instruction</th><th scope="col" aria-label="Actions" /></tr></thead>
          <tbody>{drafts.map((rule, index) => <tr key={rule.id}>
            {['rule_pattern', 'rule_action'].map((field, column) => <td key={field}>
              <textarea rows={2} aria-label={`${column === 0 ? 'When' : 'Instruction'}, row ${index + 1}`}
                aria-describedby={index === 0 ? pasteHelpId : undefined}
                value={rule[field]} disabled={busy} onChange={event => {
                  setDrafts(drafts.map(draft => draft.id === rule.id ? { ...draft, [field]: event.target.value } : draft))
                }} />
            </td>)}
            <td><button className="icon-button" type="button" aria-label={`Clear draft row ${index + 1}`}
              disabled={busy || (drafts.length === 1 && isBlankRule(rule))}
              onClick={() => setDrafts(drafts.filter(draft => draft.id !== rule.id))}><X size={17} /></button></td>
          </tr>)}</tbody>
        </table>
      </div>
      <div className="review-actions">
        <button className="button secondary" type="button" disabled={busy}
          onClick={() => setDrafts([...drafts, { ...EMPTY_RULE, id: nextDraftId.current++ }])}><Plus size={17} /> Add row</button>
        <button className="button primary" disabled={busy || drafts.every(isBlankRule)}><Save size={17} /> Save rules</button>
      </div>
    </form>
    <Notice error={error}>{message}</Notice>
    <div>
      <h2>Saved rules</h2>
      {rules?.length ? <div className="table-scroll rule-table-scroll">
        <table className="rule-table" aria-label="Saved rules">
          <thead><tr><th scope="col">When</th><th scope="col">Instruction</th><th scope="col" aria-label="Actions" /></tr></thead>
          <tbody>{rules.map(rule => <tr key={rule.id}>
            <td>{rule.rule_pattern}</td>
            <td>{rule.rule_action}</td>
            <td><button className="icon-button" type="button" aria-label={`Remove rule ${rule.rule_pattern}`}
              disabled={busy} onClick={() => remove(rule.id)}><Trash2 size={17} /></button></td>
          </tr>)}</tbody>
        </table>
      </div> : <p className="muted">{rules ? 'No rules saved for this agent.' : 'Loading rules…'}</p>}
    </div>
  </section>
}
