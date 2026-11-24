import { useEffect, useState } from 'react'

export default function App() {
  const [health, setHealth] = useState('checking...')

  useEffect(() => {
    fetch('/api/health')
      .then((r) => (r.ok ? r.json() : Promise.reject(r.statusText)))
      .then((data) => setHealth(data.status))
      .catch((err) => setHealth(`error: ${err}`))
  }, [])

  return (
    <main>
      <h1>DevHub starter</h1>
      <p>React + Vite + FastAPI</p>
      <p>
        API: <strong>{health}</strong>
      </p>
      <ul>
        <li><code>make api</code> で FastAPI (8000)</li>
        <li><code>make web</code> で Vite (5173)</li>
      </ul>
    </main>
  )
}
