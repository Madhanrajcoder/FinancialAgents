import { CircleAlert, ShieldCheck } from 'lucide-react'

export function Notice({ error, children }) {
  if (!error && !children) return null
  return <div className={`notice ${error ? 'notice-error' : ''}`} role={error ? 'alert' : 'status'}>
    {error ? <CircleAlert size={17} /> : <ShieldCheck size={17} />}
    <div>{error || children}</div>
  </div>
}
