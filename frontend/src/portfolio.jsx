import { useCallback, useEffect, useRef, useState } from 'react'
import { ArrowUpRight, MessageSquareText, Newspaper, RefreshCw, Search, Send } from 'lucide-react'
import { api, jsonRequest, money, showDate } from './api'
import { Notice } from './notice'

const REFRESH_INTERVAL = 3 * 60 * 1000
const timeFormat = new Intl.DateTimeFormat('en-IN', { hour: 'numeric', minute: '2-digit', timeZone: 'Asia/Kolkata' })
const QUESTIONS = ['What risks should I watch?', 'What do the latest headlines mean for risk?']

function ChatAnswer({ text, articles }) {
  return text.split(/(\[\d{1,2}\])/g).map((part, index) => {
    const number = /^\[(\d+)\]$/.exec(part)
    const article = number && articles[Number(number[1]) - 1]
    return article ? <a className="citation" key={index} href={article.url} target="_blank" rel="noreferrer" title={article.title}>{part}</a> : part
  })
}

function CompanyWorkspace({ holdingId, company, label, token }) {
  const [news, setNews] = useState(null)
  const [newsError, setNewsError] = useState('')
  const [loadingNews, setLoadingNews] = useState(false)
  const [turns, setTurns] = useState([])
  const [question, setQuestion] = useState('')
  const [chatError, setChatError] = useState('')
  const [waiting, setWaiting] = useState(false)
  const newsRequest = useRef(null)
  const chatRequest = useRef(null)
  const conversation = useRef(null)

  const loadNews = useCallback(async () => {
    const target = holdingId ? { holding_id: holdingId } : { company }
    newsRequest.current?.abort()
    const controller = new AbortController()
    newsRequest.current = controller
    setLoadingNews(true)
    setNewsError('')
    try {
      const fresh = await api('/portfolio/news', token, { ...jsonRequest('POST', target), signal: controller.signal })
      if (!controller.signal.aborted) setNews(fresh)
    } catch (error) {
      if (!controller.signal.aborted) { setNews(null); setNewsError(error.message) }
    } finally {
      if (!controller.signal.aborted) setLoadingNews(false)
    }
  }, [holdingId, company, token])

  useEffect(() => {
    function refreshWhenVisible() {
      if (document.visibilityState === 'visible') loadNews()
    }
    refreshWhenVisible()
    const interval = window.setInterval(refreshWhenVisible, REFRESH_INTERVAL)
    document.addEventListener('visibilitychange', refreshWhenVisible)
    return () => {
      window.clearInterval(interval)
      document.removeEventListener('visibilitychange', refreshWhenVisible)
      newsRequest.current?.abort()
    }
  }, [loadNews])

  useEffect(() => () => chatRequest.current?.abort(), [])

  useEffect(() => {
    const list = conversation.current
    if (list) list.scrollTop = list.scrollHeight
  }, [turns, waiting])

  async function ask(text) {
    const prompt = text.trim()
    if (!prompt || chatRequest.current) return
    const controller = new AbortController()
    chatRequest.current = controller
    const target = holdingId ? { holding_id: holdingId } : { company }
    const userTurn = { role: 'user', text: prompt }
    setChatError('')
    setQuestion('')
    setWaiting(true)
    setTurns([...turns, userTurn])
    try {
      const result = await api('/portfolio/chat', token, {
        ...jsonRequest('POST', { ...target, question: prompt, history: turns.slice(-8).map(({ role, text }) => ({ role, text })) }),
        signal: controller.signal,
      })
      if (controller.signal.aborted) return
      setTurns(current => [...current, { role: 'assistant', text: result.answer, articles: result.news.articles }])
      setNews(current => current?.checked_at && result.news.checked_at && current.checked_at > result.news.checked_at ? current : result.news)
      setNewsError('')
    } catch (error) {
      if (!controller.signal.aborted) {
        setTurns(turns)
        setQuestion(prompt)
        setChatError(error.message)
      }
    } finally {
      chatRequest.current = null
      if (!controller.signal.aborted) setWaiting(false)
    }
  }

  return <div className="risk-columns">
    <section className="risk-subpanel" aria-label="Risk chat">
      <div className="risk-subheading"><MessageSquareText size={18} /><h3>Risk chat</h3></div>
      <div className="conversation" ref={conversation} role="log" aria-label="Chat messages" aria-live="polite">
        {turns.length === 0 && <div className="chat-empty">
          <p>Ask about {news?.company || label}.</p>
          <div className="prompt-options">{QUESTIONS.map(text => <button className="prompt-chip" key={text} onClick={() => ask(text)}>{text}</button>)}</div>
        </div>}
        {turns.map((turn, index) => <div className={`chat-turn ${turn.role}`} key={index}>
          <strong>{turn.role === 'user' ? 'You' : 'Portfolio assistant'}</strong>
          <p>{turn.role === 'user' ? turn.text : <ChatAnswer text={turn.text} articles={turn.articles} />}</p>
        </div>)}
        {waiting && <p className="muted">Checking current headlines and preparing your answer…</p>}
      </div>
      <Notice error={chatError} />
      <form className="chat-composer" onSubmit={event => { event.preventDefault(); ask(question) }}>
        <textarea rows={2} aria-label="Portfolio risk question" maxLength={1200} value={question} disabled={waiting}
          placeholder="Ask about company risk or a headline…" onChange={event => setQuestion(event.target.value)} />
        <button className="button primary" disabled={waiting || !question.trim()}><Send size={16} /> Send</button>
      </form>
    </section>
    <section className="risk-subpanel" aria-label="Latest company news">
      <div className="risk-subheading news-heading">
        <Newspaper size={18} /><h3>Latest company news</h3>
        <button className="icon-button" aria-label="Refresh company news" title="Refresh company news" disabled={loadingNews} onClick={loadNews}><RefreshCw size={17} /></button>
      </div>
      <p className="muted news-timestamp">{loadingNews ? 'Checking Google News…'
        : news?.checked_at ? `Checked ${showDate(news.checked_at)} at ${timeFormat.format(new Date(news.checked_at))} IST` : 'Google News · past 7 days'}</p>
      <Notice error={newsError || news?.message} />
      {news?.articles.length > 0 && <ul className="headline-list">{news.articles.map(article => <li key={article.url}>
        <a href={article.url} target="_blank" rel="noreferrer"><span>{article.title}</span><ArrowUpRight size={15} /></a>
        <span className="muted">{article.publisher} · {showDate(article.published_at)}</span>
      </li>)}</ul>}
      {news?.status === 'ok' && news.articles.length === 0 && <p className="muted section-empty">No matching headlines in the past 7 days.</p>}
    </section>
  </div>
}

export function PortfolioRisk({ token, positions }) {
  const holdings = positions.filter(position => position.id || position.name)
  const [choice, setChoice] = useState(null)
  const [search, setSearch] = useState('')
  const [lookup, setLookup] = useState('')
  const chosen = holdings.find(position => (position.id || position.name) === choice)
  const position = choice === 'lookup' ? null : chosen || holdings[0]
  const heading = position?.name || lookup
  const target = position?.id ? { holdingId: position.id } : { company: heading }

  function findCompany(event) {
    event.preventDefault()
    if (search.trim()) setLookup(search.trim())
  }

  return <section className="panel section-panel risk-panel">
    <div className="panel-title"><h2>Portfolio risk</h2><span className="muted">{positions.length} {positions.length === 1 ? 'holding' : 'holdings'}</span></div>
    <div className="risk-toolbar">
      {holdings.length > 0 && <label>Investment<select value={position ? position.id || position.name : 'lookup'} onChange={event => setChoice(event.target.value)}>
        {holdings.map(holding => <option key={holding.id || holding.name} value={holding.id || holding.name}>{holding.name}{holding.market_symbol ? ` · ${holding.market_symbol}` : ''}</option>)}
        <option value="lookup">Look up another company</option>
      </select></label>}
      {!position && <form className="company-search" onSubmit={findCompany}>
        <label>Company or ticker<input value={search} required maxLength={120} placeholder="e.g. Infosys or INFY" onChange={event => setSearch(event.target.value)} /></label>
        <button className="button secondary" disabled={!search.trim()}><Search size={17} /> Find company</button>
      </form>}
      {position && <div className="risk-valuation"><strong>{money(position.value_inr)}</strong><span className="muted">Imported {showDate(position.as_of)}</span>
        {position.change_pct != null && <span className={Number(position.change_pct) < 0 ? 'danger' : 'muted'}>{position.change_pct}% since {showDate(position.comparison_as_of)}</span>}
      </div>}
    </div>
    {heading ? <CompanyWorkspace key={position?.id || `lookup-${heading}`} {...target} token={token} label={heading} />
      : <p className="muted section-empty">Enter a company name or ticker to open its news and risk chat.</p>}
  </section>
}
