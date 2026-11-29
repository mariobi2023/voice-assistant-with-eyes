// Main page: loads the data and places the panels ("tall video left" layout).
//   Header:   title · Live pill · "Backend connected · 2 fps · model …"
//   Main row: [Live camera ~45%, 3:4]  [4 status cards + Q&A history]   (stacks when narrow)
//   Bottom:   frame timeline (scrolls sideways, newest last)
import { useEffect, useState } from 'react'
import { getStatus, getFrames, getQa, subscribeAlerts } from './api.js'
import { REFRESH_MS, USE_MOCK, WARNING_SHOW_MS } from './config.js'
import LiveVideo from './components/LiveVideo.jsx'
import StatusCards, { streamLabel } from './components/StatusCards.jsx'
import QaHistory from './components/QaHistory.jsx'
import FrameTimeline from './components/FrameTimeline.jsx'

// The most recent Q&A entry (latest asked_at), whatever order the list arrives in.
function newestQa(items) {
  return items.reduce(
    (newest, item) => (!newest || new Date(item.asked_at) > new Date(newest.asked_at) ? item : newest),
    null,
  )
}

// The small line on the right of the header, from GET /status.
function backendLine(status, backendOk) {
  if (!backendOk) return 'Backend not reachable'
  if (!status) return 'Connecting to the backend…'
  return `Backend connected · ${status.fps} fps · model ${status.model}`
}

export default function App() {
  const [status, setStatus] = useState(null)
  const [frames, setFrames] = useState([])
  const [qa, setQa] = useState([])
  const [error, setError] = useState('')
  const [backendOk, setBackendOk] = useState(true) // false after a failed refresh
  // Real state of the WHEP video connection (set by LiveVideo, shown in the header and cards).
  const [videoState, setVideoState] = useState('Connecting…')
  const [warning, setWarning] = useState(null) // latest alert, shown on the video for 8 s

  // Load all data now, then again every REFRESH_MS.
  useEffect(() => {
    async function load() {
      try {
        const [s, f, q] = await Promise.all([getStatus(), getFrames(), getQa()])
        setStatus(s)
        setFrames(f)
        setQa(q)
        setError('')
        setBackendOk(true)
      } catch (err) {
        setError(err.message) // already a clear sentence (see api.js)
        setBackendOk(false)
      }
    }
    load()
    const timer = setInterval(load, REFRESH_MS)
    return () => clearInterval(timer) // stop refreshing when the page closes
  }, [])

  // Listen for live warnings (GET /events). Each new one replaces the previous one.
  useEffect(() => subscribeAlerts((alert) => setWarning({ ...alert, shownAt: Date.now() })), [])

  // Hide the warning WARNING_SHOW_MS after it arrived (a newer warning restarts the timer).
  useEffect(() => {
    if (!warning) return
    const timer = setTimeout(() => setWarning(null), WARNING_SHOW_MS)
    return () => clearTimeout(timer)
  }, [warning])

  const live = videoState === 'Live'

  return (
    <div className="page">
      <header className="header">
        <h1>Voice Assistant With Eyes</h1>
        <span className={`pill ${live ? 'pill-ok' : 'pill-warn'}`}>{streamLabel(videoState)}</span>
        {USE_MOCK && <span className="badge">MOCK DATA</span>}
        <p className={`header-info ${backendOk ? '' : 'warn'}`}>{backendLine(status, backendOk)}</p>
      </header>

      {error && <p className="error" role="alert">{error}</p>}

      <main>
        <div className="main-row">
          <LiveVideo state={videoState} onStateChange={setVideoState} warning={warning} />
          <div className="side">
            <StatusCards status={status} videoState={videoState} lastQa={newestQa(qa)} />
            <QaHistory items={qa} />
          </div>
        </div>
        <FrameTimeline frames={frames} />
      </main>
    </div>
  )
}
