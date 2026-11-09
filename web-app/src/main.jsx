import React from 'react'
import { createRoot } from 'react-dom/client'
import App from './App.jsx'
import './style.css'
import { AuthProvider } from './context/AuthContext.jsx'
import { LanguageProvider } from './context/LanguageContext.jsx'

createRoot(document.getElementById('root')).render(
  <AuthProvider>
    <LanguageProvider><App /></LanguageProvider>
  </AuthProvider>,
)

if (import.meta.env.PROD && 'serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/sw.js').catch((error) => {
      console.error('PWA service worker registration failed:', error)
    })
  })
} else if ('serviceWorker' in navigator) {
  // A production build served on localhost:5173 leaves a service worker
  // registered for that origin. It survives switching back to the dev server
  // and answers cache-first, so the browser keeps running an old bundle (and
  // keeps showing stale errors) no matter what the server does. In dev, drop it.
  navigator.serviceWorker.getRegistrations().then((registrations) => {
    registrations.forEach((registration) => registration.unregister())
  })
}
