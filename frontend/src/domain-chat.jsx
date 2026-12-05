import { useEffect, useRef, useState } from 'react'
import { ArrowUpRight, Send, Trash2 } from 'lucide-react'
import { api, jsonRequest } from './api'
import { Notice } from './notice'

const BOTS = {
  budget: {
    name: 'Budget',
    scope: 'Uploaded bank statements, income, spending, and budget targets.',
    prompts: [
      'Which category took the largest share of my uploaded bank statement last month?',
      'How much did I spend versus my monthly budget in my latest imported month?',
    ],
  },
  portfolio: {
    name: 'Portfolio',
    scope: 'Uploaded and synced holdings, recorded trades, and related news.',
    prompts: [
      'Which holding in my uploaded CAS or holdings statement has the highest weight or drawdown?',
      'Which recent headlines are relevant to the holdings in my account?',
    ],
  },
  itr: {
    name: 'ITR',
    scope: 'Recorded sales, income, and tagged deductions for Indian tax preparation.',
    prompts: [
      'Which sales in my records look like STCG vs. LTCG and could require ITR-2?',
      'Which tagged 80C or 80D records are available for my latest financial year?',
    ],
  },
}

export function AgentChats({ token, onOpenVault }) {
  const [domain, setDomain] = useState('budget')
  return <div className="form-stack">
    <div className="tabs" role="group" aria-label="Chat bot">
      {Object.entries(BOTS).map(([id, bot]) =>
        <button key={id} type="button" aria-pressed={domain === id} onClick={() => setDomain(id)}>{bot.name}</button>)}
    </div>
    <DomainChat key={domain} domain={domain} token={token} onOpenVault={onOpenVault} />
  </div>
}

function DomainChat({ domain, token, onOpenVault }) {
  const bot = BOTS[domain]
  const path = '/chat/' + domain
  const [thread, setThread] = useState(null)
  const [draft, setDraft] = useState('')
  const [pending, setPending] = useState('')
  const [error, setError] = useState('')
  const [activity, setActivity] = useState('loading')
  const [reload, setReload] = useState(0)
  const request = useRef(null)
  const retry = useRef(null)
  const log = useRef(null)
  const followBottom = useRef(true)

  useEffect(() => {
    const controller = new AbortController()
    request.current = controller
    setActivity('loading')
    setError('')
    setPending('')
    followBottom.current = true
    api(path + '/history', token, { signal: controller.signal }).then(result => {
      if (!controller.signal.aborted) setThread(result)
    }).catch(err => {
      if (!controller.signal.aborted) setError(err.message)
    }).finally(() => {
      if (!controller.signal.aborted) setActivity('')
    })
    return () => { request.current?.abort() }
  }, [path, token, reload])

  useEffect(() => {
    if (log.current && followBottom.current) log.current.scrollTop = log.current.scrollHeight
  }, [thread, pending])

  async function send(question) {
    const text = question.trim()
    if (!text || activity || !thread) return
    const previous = retry.current
    const requestId = previous?.text === text ? previous.id : crypto.randomUUID()
    retry.current = { text, id: requestId }
    const controller = new AbortController()
    request.current = controller
    followBottom.current = true
    setDraft(text)
    setPending(text)
    setError('')
    setActivity('sending')
    try {
      const result = await api(path, token, { ...jsonRequest('POST', { question: text, request_id: requestId }), signal: controller.signal })
      if (controller.signal.aborted) return
      setThread(current => {
        const seen = new Set(current.messages.map(message => message.id))
        return { ...current, messages: [...current.messages, ...result.messages.filter(message => !seen.has(message.id))] }
      })
      retry.current = null
      setDraft('')
    } catch (err) {
      if (controller.signal.aborted) return
      setError(err.message)
      if (err.status === 409) {
        try {
          const fresh = await api(path + '/history', token, { signal: controller.signal })
          if (!controller.signal.aborted) setThread(fresh)
        } catch {
          // Keep the original send error and the draft available for retry.
        }
      }
    } finally {
      if (!controller.signal.aborted) {
        setPending('')
        setActivity('')
      }
    }
  }

  async function loadEarlier() {
    const controller = new AbortController()
    request.current = controller
    followBottom.current = false
    setActivity('earlier')
    setError('')
    try {
      const older = await api(path + '/history?before=' + encodeURIComponent(thread.next_before), token, { signal: controller.signal })
      if (!controller.signal.aborted) setThread(current => ({
        messages: [...older.messages, ...current.messages], next_before: older.next_before,
      }))
    } catch (err) {
      if (!controller.signal.aborted) setError(err.message)
    } finally {
      if (!controller.signal.aborted) setActivity('')
    }
  }

  async function clear() {
    if (!window.confirm(`Clear your ${bot.name} chat history?`)) return
    const controller = new AbortController()
    request.current = controller
    setActivity('clearing')
    setError('')
    try {
      await api(path + '/history', token, { method: 'DELETE', signal: controller.signal })
      if (!controller.signal.aborted) {
        setThread({ messages: [], next_before: null })
        setDraft('')
        retry.current = null
      }
    } catch (err) {
      if (!controller.signal.aborted) setError(err.message)
    } finally {
      if (!controller.signal.aborted) setActivity('')
    }
  }

  const messages = thread?.messages ?? []
  return <section className="panel section-panel form-stack domain-chat" aria-label={`${bot.name} chat`}>
    <div className="domain-chat-header">
      <div><h2>{bot.name} chat</h2><p className="muted">{bot.scope}</p></div>
      <button type="button" className="button secondary" onClick={clear} disabled={Boolean(activity) || !messages.length}>
        <Trash2 size={16} /> {activity === 'clearing' ? 'Clearing…' : 'Clear chat'}
      </button>
    </div>
    <Notice error={error} />
    {error.includes('model API key') && <button type="button" className="button secondary align-start" onClick={onOpenVault}>Open Vault settings</button>}
    {!thread && activity !== 'loading' && <button type="button" className="button secondary align-start" onClick={() => setReload(value => value + 1)}>Retry loading history</button>}
    {activity === 'loading' && <p className="muted" role="status">Loading {bot.name} history…</p>}
    {thread?.next_before && <button type="button" className="button secondary align-start" onClick={loadEarlier} disabled={Boolean(activity)}>
      {activity === 'earlier' ? 'Loading…' : 'Load earlier messages'}
    </button>}
    {messages.length || pending ? <div className="conversation" role="log" aria-label={`${bot.name} conversation`} ref={log}>
      {messages.map(message => <article key={message.id} className={`chat-turn ${message.role}`}>
        <strong>{message.role === 'user' ? 'You' : bot.name}</strong><p>{message.content}</p>
      </article>)}
      {pending && <article className="chat-turn user"><strong>You</strong><p>{pending}</p></article>}
    </div> : thread && <div className="domain-chat-start">
      <p>Start with a question about your records.</p>
      {bot.prompts.map(prompt => <button key={prompt} type="button" className="domain-prompt" onClick={() => send(prompt)} disabled={Boolean(activity)}>
        {prompt}<ArrowUpRight size={16} aria-hidden="true" />
      </button>)}
    </div>}
    {activity === 'sending' && <p role="status" className="muted">Preparing a reply…</p>}
    <form className="chat-composer" onSubmit={event => { event.preventDefault(); send(draft) }}>
      <label>Ask {bot.name}<textarea rows={2} maxLength={1200} value={draft} onChange={event => setDraft(event.target.value)}
        disabled={!thread || Boolean(activity)} placeholder={`Ask about your ${bot.name} records`} /></label>
      <button className="button primary" disabled={!thread || !draft.trim() || Boolean(activity)}><Send size={16} /> Send</button>
    </form>
  </section>
}
