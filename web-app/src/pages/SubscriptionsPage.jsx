import { useCallback, useEffect, useState } from 'react'
import { AlertCircle, BellRing, Check, ChevronLeft, RefreshCw, Repeat2, X } from 'lucide-react'
import { useAuth } from '../context/AuthContext.jsx'
import { useLanguage } from '../context/LanguageContext.jsx'
import {
  cancelBankSubscription,
  getBankSubscriptions,
  getBillflowAnomalies,
  getBillflowTransactions,
} from '../services/api.js'
import { mergeSubscriptionSources } from '../services/subscriptions.js'

function money(value, language, currency = 'CNY') {
  return new Intl.NumberFormat(language === 'zh' ? 'zh-CN' : 'en', {
    style: 'currency',
    currency: currency || 'CNY',
    maximumFractionDigits: 2,
  }).format(Number(value) || 0)
}

// Backend codes are SCREAMING_SNAKE_CASE. The app translates lower-case,
// space-separated labels, so normalise then sentence-case the result: a new
// status the dictionary does not know yet still reads as "Paused", not
// "PAUSED" or "paused".
function label(code, t) {
  const text = t(String(code || '').toLowerCase().replace(/_/g, ' '))
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : text
}

function recurringGroups(transactions) {
  const grouped = new Map()
  for (const transaction of transactions) {
    if (!transaction.is_recurring) continue
    const name = String(transaction.description || 'Subscription').trim()
    const key = name.toLocaleLowerCase()
    const current = grouped.get(key) || { name, rows: [], total: 0 }
    current.rows.push(transaction)
    current.total += Math.abs(Number(transaction.amount) || 0)
    grouped.set(key, current)
  }
  return [...grouped.values()]
    .map((group) => ({
      ...group,
      average: group.total / group.rows.length,
      lastDate: group.rows.map((row) => row.date).filter(Boolean).sort().at(-1),
      count: group.rows.length,
    }))
    .sort((a, b) => b.average - a.average)
}

export default function SubscriptionsPage({ onBack, backLabel = 'Me' }) {
  const { token } = useAuth()
  const { t, language } = useLanguage()
  const [transactions, setTransactions] = useState([])
  const [findings, setFindings] = useState([])
  const [bankSubscriptions, setBankSubscriptions] = useState({ items: [], summary: {} })
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  //: Subscription id awaiting inline confirmation. Cancelling is a real state
  //: change, so a first click only arms the row and a second click commits.
  const [pendingCancel, setPendingCancel] = useState(null)
  const [cancellingId, setCancellingId] = useState(null)

  const loadSubscriptions = useCallback(async () => {
    setError('')
    try {
      const [bankResult, transactionResult, anomalyResult] = await Promise.all([
        getBankSubscriptions(token).catch(() => ({ items: [], summary: {} })),
        getBillflowTransactions(token, 500),
        getBillflowAnomalies(token, ['forgotten_subscriptions']),
      ])
      setBankSubscriptions(bankResult)
      setTransactions(transactionResult.transactions || [])
      setFindings(anomalyResult.forgotten_subscriptions || [])
    } catch (loadError) {
      setError(loadError.message || t('Could not load subscription activity.'))
    } finally {
      setLoading(false)
    }
  }, [token, t])

  async function handleCancel(subscription) {
    if (cancellingId) return
    setCancellingId(subscription.subscription_id)
    setError('')
    setNotice('')
    try {
      const result = await cancelBankSubscription(subscription.subscription_id, token)
      setNotice(
        result.already_cancelled
          ? `${subscription.merchant}: ${t('Already cancelled')}.`
          : `${subscription.merchant}: ${t('Subscription cancelled.')}`,
      )
      setPendingCancel(null)
      // Reload so the totals and status badges reflect the server state rather
      // than an optimistic local guess.
      await loadSubscriptions()
    } catch (cancelError) {
      setError(cancelError.message || t('Could not cancel this subscription.'))
    } finally {
      setCancellingId(null)
    }
  }

  useEffect(() => {
    loadSubscriptions()
  }, [loadSubscriptions])

  // Headline metrics cover every subscription shown on the page: bank-account
  // records AND recurring statement charges, de-duplicated (the same real-world
  // subscription can appear in both feeds). Cancelled/expired bank records are
  // listed below but do not count toward the totals.
  const subscriptions = recurringGroups(transactions)
  const liveSubscriptions = mergeSubscriptionSources(bankSubscriptions.items || [], subscriptions)
    .filter((item) => item.live)
  const monthlyEstimate = liveSubscriptions.reduce((sum, item) => sum + item.monthly, 0)
  const annualEstimate = monthlyEstimate * 12
  const totalCurrency = liveSubscriptions.find((item) => item.currency)?.currency || 'CNY'
  const bankCount = liveSubscriptions.filter((item) => item.source !== 'statement').length
  const statementCount = liveSubscriptions.filter((item) => item.source === 'statement').length

  return <section className="billflow-page">
    <header className="welcome billflow-welcome">
      <button className="parameters-back" onClick={onBack} aria-label={t(`Back to ${backLabel}`)}><ChevronLeft size={20}/><span>{t(backLabel)}</span></button>
      <div><h1>{t('Subscriptions')}<span className="orange">.</span></h1><p className="subhead">{t('Find recurring charges and review what may be unused.')}</p></div>
    </header>

    <div className="billflow-actions">
      <button className="billflow-secondary-action" disabled={loading} onClick={() => { setNotice(''); setPendingCancel(null); loadSubscriptions() }}><RefreshCw size={16}/>{t('Refresh detection')}</button>
    </div>
    {error && <p className="billflow-feedback billflow-error" role="alert">{error}</p>}
    {notice && <p className="billflow-feedback" role="status">{notice}</p>}

    {loading ? <div className="billflow-empty"><RefreshCw size={18}/><span>{t('Checking recurring charges…')}</span></div> : <>
      <div className="billflow-metrics">
        <article className="billflow-metric"><span>{t('Detected subscriptions')}</span><strong>{liveSubscriptions.length}</strong><small>{bankCount} {t('from bank')} · {statementCount} {t('from statements')}</small></article>
        <article className="billflow-metric"><span>{t('Estimated monthly total')}</span><strong>{money(monthlyEstimate, language, totalCurrency)}</strong><small>{t('Estimated yearly')}: {money(annualEstimate, language, totalCurrency)}</small></article>
      </div>

      <section className="billflow-card">
        <div className="section-heading"><div><p className="eyebrow">{t('FINN ACCOUNTS')}</p><h2>{t('Bank subscriptions')}</h2></div><span className="billflow-count">{(bankSubscriptions.items || []).length}</span></div>
        {(bankSubscriptions.items || []).length ? <div className="billflow-transactions">{bankSubscriptions.items.map((subscription) => {
          // The service decides whether a row can still be cancelled; the UI
          // only renders that answer instead of keeping its own status list.
          const cancellable = Boolean(subscription.cancellable)
          const confirming = pendingCancel === subscription.subscription_id
          const busy = cancellingId === subscription.subscription_id
          return <article className="billflow-transaction subscription-transaction" key={subscription.subscription_id}>
            <span className="billflow-transaction-icon"><Repeat2 size={16}/></span>
            <div>
              <b>{subscription.merchant}</b>
              <small>
                {label(subscription.status, t)} · {label(subscription.frequency, t)} · {subscription.next_renewal_date ? `${t('Next renewal')} ${subscription.next_renewal_date}` : t('No renewal scheduled')}{subscription.account_last4 ? ` · ••${subscription.account_last4}` : ''}
                {subscription.cancelled_at ? ` · ${t('Cancelled {date}').replace('{date}', String(subscription.cancelled_at).slice(0, 10))}` : ''}
              </small>
            </div>
            <strong className="subscription-amount">{money(subscription.amount, language, subscription.currency)}<small>{t('per charge')}</small></strong>
            {cancellable && <div className="subscription-actions">
              {confirming ? <>
                <span className="subscription-confirm-label">{t('Cancel this subscription?')}</span>
                <button type="button" className="subscription-cancel-confirm" disabled={busy} onClick={() => handleCancel(subscription)}>
                  <Check size={13}/>{busy ? t('Cancelling…') : t('Confirm cancel')}
                </button>
                <button type="button" className="subscription-cancel-dismiss" disabled={busy} onClick={() => setPendingCancel(null)}>
                  <X size={13}/>{t('Keep it')}
                </button>
              </> : <button type="button" className="subscription-cancel" onClick={() => setPendingCancel(subscription.subscription_id)}>
                <X size={13}/>{t('Cancel subscription')}
              </button>}
            </div>}
          </article>
        })}</div> : <div className="billflow-empty"><BellRing size={18}/><span>{t('No bank subscriptions were found for your accounts.')}</span></div>}
        <p className="billflow-disclaimer">{t('Active subscriptions total')} {money(bankSubscriptions.summary?.monthly_recurring || 0, language, bankSubscriptions.summary?.currency)}/{t('month')} · {money(bankSubscriptions.summary?.annual_recurring || 0, language, bankSubscriptions.summary?.currency)}/{t('year')}</p>
      </section>

      <section className="billflow-card">
        <div className="section-heading"><div><p className="eyebrow">{t('RECURRING CHARGES')}</p><h2>{t('Detected subscriptions')}</h2></div><span className="billflow-count">{subscriptions.length}</span></div>
        {subscriptions.length ? <div className="billflow-transactions">{subscriptions.map((subscription) => <article className="billflow-transaction subscription-transaction" key={subscription.name.toLocaleLowerCase()}>
          <span className="billflow-transaction-icon"><Repeat2 size={16}/></span>
          <div><b>{subscription.name}</b><small>{t('{count} observed charges').replace('{count}', String(subscription.count))}{subscription.lastDate ? ` · ${t('Last seen')} ${subscription.lastDate}` : ''}</small></div>
          <strong>{money(subscription.average, language)}<small>{t('per charge')}</small></strong>
        </article>)}</div> : <div className="billflow-empty"><BellRing size={18}/><span>{t('No recurring charges found yet. Import a statement with repeated payments to detect subscriptions.')}</span></div>}
      </section>

      <section className="billflow-card">
        <div className="section-heading"><div><p className="eyebrow">{t('REVIEW')}</p><h2>{t('Possible forgotten subscriptions')}</h2></div><span className="billflow-count">{findings.length}</span></div>
        {findings.length ? <div className="billflow-findings">{findings.map((finding, index) => <article className="billflow-finding" key={`${finding.merchant}-${index}`}>
          <span className="billflow-finding-icon"><AlertCircle size={17}/></span>
          <div><b>{finding.description || finding.merchant}</b><p>{finding.reason}</p></div>
          <strong>{money(finding.annual_cost_estimate || finding.potential_savings, language)}<small>{t('per year est.')}</small></strong>
        </article>)}</div> : <p className="billflow-empty-copy">{t('No potentially forgotten subscriptions were detected.')}</p>}
      </section>

      <p className="billflow-disclaimer">{t('Cancelling stops future charges and cancels the linked direct debit. Past charges are not refunded.')} <span className="subscription-chat-hint">{t('You can also cancel an active subscription by asking FINN AI in chat.')}</span></p>
    </>}
  </section>
}
