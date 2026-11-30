// Four small status cards: Stream, Frames/s, Frames stored, Last answer time.
// - Stream:      the REAL state of the dashboard's WHEP connection (from LiveVideo),
//                plus whether the backend itself reads the stream (GET /status).
// - Frames/s, Frames stored: from GET /status.
// - Last answer time: how long the newest answer took (GET /qa, latency_ms).
// "Backend connected / model" is shown in the page header (App.jsx).

const time = (iso) => new Date(iso).toLocaleTimeString()

// Turn the detailed LiveVideo text into a short label (also used by the header pill).
export function streamLabel(videoState) {
  if (videoState === 'Live') return 'Live'
  if (videoState.startsWith('Connecting')) return 'Connecting…'
  return 'Retrying'
}

// One card: a small title, a big value, and an optional small line under it.
function Card({ title, value, valueClass = '', note }) {
  return (
    <div className="card">
      <p className="card-title">{title}</p>
      <p className={`card-value ${valueClass}`}>{value}</p>
      {note && <p className="meta">{note}</p>}
    </div>
  )
}

export default function StatusCards({ status, videoState, lastQa }) {
  const live = videoState === 'Live'
  const dash = '—' // shown until the backend has answered once
  return (
    <section className="cards" aria-label="Status">
      <Card
        title="Stream"
        value={streamLabel(videoState)}
        valueClass={live ? 'ok' : 'warn'}
        note={status && `Backend reads it: ${status.stream_connected ? 'yes' : 'no'}`}
      />
      <Card title="Frames/s" value={status ? status.fps : dash} />
      <Card title="Frames stored" value={status ? status.frames_stored : dash} />
      <Card
        title="Last answer time"
        value={lastQa ? `${(lastQa.latency_ms / 1000).toFixed(1)} s` : dash}
        note={lastQa ? `asked at ${time(lastQa.asked_at)}` : 'No questions yet'}
      />
    </section>
  )
}
