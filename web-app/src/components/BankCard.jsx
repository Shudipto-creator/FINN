import { useLanguage } from '../context/LanguageContext.jsx'
import { currencyLabel, formatMoney } from '../services/useDemoBankData.js'
import fluidTexture from '../assets/card-fluid.webp'

// The card face is a dark "metal card" in both themes — like a physical card
// resting on the page. Every fact rendered on it (balance, last four digits,
// holder, expiry, status) comes from the live FINN feed; when a fact is
// missing the row is omitted rather than filled with invented placeholders.

function expiryLabel(expiresOn) {
  if (!expiresOn) return ''
  const match = String(expiresOn).match(/^(\d{4})-(\d{2})/)
  return match ? `${match[2]}/${match[1].slice(2)}` : String(expiresOn)
}

function maskedNumber(card, account) {
  const lastFour = card?.last_four || String(account?.accountNumber || '').slice(-4)
  return /^\d{4}$/.test(lastFour) ? `•••• •••• •••• ${lastFour}` : ''
}

export default function BankCard({ account, card, loading, error }) {
  const { t, language } = useLanguage()
  const currency = account?.currency || card?.currency || 'CNY'
  const accountType = account
    ? String(account.product || (account.accountType !== 'Other' ? account.accountType : '') || '').replaceAll('_', ' ')
    : ''
  const cardIsActive = card
    ? String(card.card_status || '').toUpperCase() === 'ACTIVE'
    : ['active', 'enabled'].includes(String(account?.status || '').toLowerCase())
  const amount = loading
    ? t('Loading…')
    : account
      ? formatMoney(account.availableBalance ?? account.balance, currency, language)
      : '—'
  const note = error
    ? t('Bank unavailable')
    : account
      ? (t(accountType) || account.id || t('Account'))
      : t('No account available')
  const number = loading ? '•••• •••• •••• ••••' : maskedNumber(card, account)
  const holder = loading ? '' : card?.holder_name || ''
  const expires = loading ? '' : expiryLabel(card?.expires_on)
  const kind = loading ? '' : String(card?.card_type || '').toUpperCase()

  return (
    <section className="bank-card" aria-label={t('Bank card')}>
      <div
        className="bank-card-fluid"
        aria-hidden="true"
        style={{ backgroundImage: `url(${fluidTexture})` }}
      />
      <div className="bank-card-sheen" aria-hidden="true" />
      <div className="bank-card-content">
        <header className="bank-card-top">
          <span className="bank-card-brand">FINN<span className="bank-card-brand-dot">·</span></span>
          <span className="bank-card-status-wrap">
            {kind && <span className="bank-card-kind">{kind}</span>}
            {cardIsActive && <span className="bank-card-status"><i />{t('Active')}</span>}
          </span>
        </header>

        <div className="bank-card-balance">
          <p className="bank-card-label">{t('AVAILABLE BALANCE')}</p>
          <p className="bank-card-amount">{amount}</p>
          <p className="bank-card-note">{note}<span className="bank-card-currency"> · {currencyLabel(currency)}</span></p>
        </div>

        <div className="bank-card-identity">
          <div className="bank-card-chip-row" aria-hidden="true">
            <svg className="bank-card-chip" viewBox="0 0 44 34" role="presentation">
              <defs>
                <linearGradient id="chipGold" x1="0" y1="0" x2="1" y2="1">
                  <stop offset="0" stopColor="#f2d98a" />
                  <stop offset="0.45" stopColor="#c9962f" />
                  <stop offset="1" stopColor="#e8c26a" />
                </linearGradient>
              </defs>
              <rect x="0.6" y="0.6" width="42.8" height="32.8" rx="6" fill="url(#chipGold)" stroke="#8a6516" strokeWidth="0.8" />
              <path d="M15 1v32M29 1v32M1 12h13M30 12h13M1 22h13M30 22h13M15 8h14v18H15z" stroke="#8a6516" strokeWidth="1" fill="none" opacity="0.75" />
            </svg>
            <svg className="bank-card-waves" viewBox="0 0 20 24" role="presentation">
              <g fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" opacity="0.7">
                <path d="M4 8a7 7 0 0 1 0 8" />
                <path d="M8.5 5.5a11 11 0 0 1 0 13" />
                <path d="M13 3a15 15 0 0 1 0 18" />
              </g>
            </svg>
          </div>
          {number && <p className="bank-card-number">{number}</p>}
          {(holder || expires) && (
            <dl className="bank-card-meta">
              {holder && (
                <div className="bank-card-meta-item">
                  <dt>{t('Card holder')}</dt>
                  <dd>{holder}</dd>
                </div>
              )}
              {expires && (
                <div className="bank-card-meta-item bank-card-meta-expiry">
                  <dt>{t('Expires')}</dt>
                  <dd>{expires}</dd>
                </div>
              )}
            </dl>
          )}
        </div>
      </div>
    </section>
  )
}
