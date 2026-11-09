import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Target 127.0.0.1, not "localhost". On Windows "localhost" resolves to both
// ::1 and 127.0.0.1; if the proxy picks ::1 first it cannot reach uvicorn,
// which binds IPv4 only, and every /api call dies at the socket level. That
// failure reaches the browser as a rejected fetch ("Cannot reach the FINN
// server") even though the frontend itself loaded perfectly.
const BACKEND = 'http://127.0.0.1:8000'

// Without this, a proxy error just tears down the socket. The browser then
// reports a bare network failure, which is indistinguishable from "the whole
// app is offline". Answering 502 with a JSON body lets the UI say what broke.
function reportBackendDown(proxy) {
  proxy.on('error', (error, _req, res) => {
    const body = JSON.stringify({
      error: {
        code: 'BACKEND_UNREACHABLE',
        message:
          'The FINN backend is not reachable on 127.0.0.1:8000. ' +
          'Start it with `python start_all.py` and try again.',
      },
      detail: error.message,
    })
    if (res && !res.headersSent && typeof res.writeHead === 'function') {
      res.writeHead(502, { 'Content-Type': 'application/json' })
      res.end(body)
    } else if (res && typeof res.end === 'function') {
      res.end(body)
    }
  })
}

const apiProxy = {
  '/api': {
    target: BACKEND,
    changeOrigin: true,
    configure: reportBackendDown,
  },
}

export default defineConfig({
  plugins: [react()],
  server: {
    host: '0.0.0.0',
    // Fail loudly if the port is taken instead of silently moving to 5174,
    // which would leave the user on a URL the backend proxy never served.
    strictPort: true,
    proxy: apiProxy,
  },
  preview: {
    host: '0.0.0.0',
    strictPort: true,
    proxy: apiProxy,
  },
})
