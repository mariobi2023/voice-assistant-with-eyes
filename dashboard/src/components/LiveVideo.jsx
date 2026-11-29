// Live camera view from MediaMTX (WHEP). Retries every 3 s until a stream exists.
// The connection state lives in App so the Status panel can show it too:
//   state         = current text, e.g. "Live" or "Stream lost — retrying…"
//   onStateChange = function to update it
//   warning       = the latest alert ({ text }) or null: shown as an orange strip for 8 s
// The video box is PORTRAIT (3:4, at most 70% of the window height) and the video FILLS it
// (object-fit: cover in App.css): cropped at the edges, no grey bars, never stretched.
import { useEffect, useRef } from 'react'
import { startWhep } from '../whep.js'
import { WHEP_URL } from '../config.js'

export default function LiveVideo({ state, onStateChange: setState, warning }) {
  const videoRef = useRef(null)

  useEffect(() => {
    let pc = null
    let retryTimer = null
    let stopped = false

    async function connect() {
      try {
        pc = await startWhep(WHEP_URL, videoRef.current)
        if (stopped) return pc.close()
        setState('Live')
        // If the connection drops later (e.g. the publisher left), try again.
        pc.onconnectionstatechange = () => {
          if (['failed', 'disconnected', 'closed'].includes(pc.connectionState)) retry('Stream lost')
        }
      } catch (err) {
        retry(err.message)
      }
    }

    function retry(message) {
      if (stopped) return
      setState(`${message} — retrying…`)
      if (pc) pc.close()
      pc = null
      clearTimeout(retryTimer)
      retryTimer = setTimeout(connect, 3000)
    }

    connect()

    // Cleanup when the component is removed.
    return () => {
      stopped = true
      clearTimeout(retryTimer)
      if (pc) pc.close()
    }
  }, [])

  return (
    <section className="panel video-panel" aria-label="Live video">
      <h2>Live camera</h2>
      <div className="video-box">
        <video ref={videoRef} autoPlay muted playsInline />
        {/* role="alert": a screen reader on the dashboard announces new warnings. */}
        {warning && <p className="video-warning" role="alert">{warning.text}</p>}
      </div>
      <p className={state === 'Live' ? 'ok' : 'warn'} role="status">{state}</p>
    </section>
  )
}
