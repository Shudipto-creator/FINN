import { useCallback, useEffect, useRef, useState } from 'react'
import { AlertTriangle, CheckCircle2, ChevronLeft, Copy, Download, FileText, Info, RefreshCw, ShieldCheck, TrendingUp, Upload, XCircle } from 'lucide-react'
import { useAuth } from '../context/AuthContext.jsx'
import { useLanguage } from '../context/LanguageContext.jsx'
import BusinessDashboard from '../components/BusinessDashboard.jsx'
import { downloadBillReport, getBillDetail, getBills, importBillflowStatement } from '../services/api.js'
import { transactionDate, transactionRows, useDemoBankData } from '../services/useDemoBankData.js'
import { money } from '../services/money.js'

const PERIODS = ['weekly', 'monthly', 'annual']

const DOCUMENT_TYPES = {
  bank_statement: 'Bank statement',
  invoice: 'Invoice',
  profit_loss: 'Profit and loss',
  balance_sheet: 'Balance sheet',
  cash_flow_statement: 'Cash flow statement',
  tax_document: 'Tax document',
  financial_document: 'Financial document',
  other: 'Other document',
}

function Badge({ children, tone = 'neutral' }) {
  return <span className={`billflow-badge billflow-badge-${tone}`}>{children}</span>
}

const SEVERITY_ORDER = ['critical', 'high', 'medium', 'low', 'info']

const SEVERITY_LABELS = {
  critical: 'Critical',
  high: 'High',
  medium: 'Medium',
  low: 'Low',
  info: 'Note',
}

//: Check names come from the backend. Keeping the labels here (rather than
//: sending prose from the server) means every locale renders consistently.
const CHECK_LABELS = {
  document_structure: 'Structure',
  field_completeness: 'Field completeness',
  balance_reconciliation: 'Balance reconciliation',
  totals_reconciliation: 'Declared totals',
  currency_consistency: 'Currency',
  content_sanitisation: 'Hidden content',
  file_container: 'File container',
}

const LAYOUT_STRATEGIES = {
  table: 'Table columns',
  line_scan: 'Text pattern',
  ocr: 'OCR text',
  none: 'Not recognised',
  unknown: 'Unknown',
}

/**
 * Zero-trust report for one document: what was detected, which checks ran, and
 * every problem with its severity and evidence. Shown after an upload and again
 * when a stored bill is re-analysed, so both paths read identically.
 */
function AuditPanel({ audit, recomputed = false, t, language, describeType }) {
  if (!audit) return null
  const integrity = audit.integrity || {}
  const findings = integrity.findings || []
  const checks = integrity.checks || []
  const verdict = integrity.verdict || 'review'
  const tone = verdict === 'clean' ? 'good' : verdict === 'suspect' ? 'bad' : 'warn'
  const verdictLabel =
    verdict === 'clean' ? t('Verified') : verdict === 'suspect' ? t('Do not rely on this') : t('Needs review')
  const text = (item) => (language === 'zh' ? item.message_zh || item.message : item.message)
  const severityTone = (severity) =>
    severity === 'critical' || severity === 'high' ? 'bad' : severity === 'medium' ? 'warn' : 'neutral'
  const ordered = [...findings].sort(
    (a, b) => SEVERITY_ORDER.indexOf(a.severity) - SEVERITY_ORDER.indexOf(b.severity),
  )
  const currency = audit.currency || {}
  const detectedLanguage = audit.language || {}
  const layout = audit.layout || {}

  return <section className="billflow-card billflow-audit">
    <div className="section-heading">
      <div><p className="eyebrow">{t('DOCUMENT AUDIT')}</p><h2>{t('What was read and what was checked')}</h2></div>
      <div className="billflow-audit-verdict">
        <Badge tone={tone}>{verdictLabel}</Badge>
        {typeof integrity.score === 'number' && <span className="billflow-audit-score">{integrity.score}/100</span>}
      </div>
    </div>

    <p className="billflow-audit-headline">
      {language === 'zh' ? audit.summary?.headline_zh : audit.summary?.headline}
    </p>

    <div className="billflow-audit-meta">
      <div><span>{t('Document type')}</span><b>{describeType(audit.document_type) || t('unknown')}</b></div>
      <div><span>{t('Language')}</span><b>{(language === 'zh' ? detectedLanguage.name_zh : detectedLanguage.name) || '—'}</b></div>
      <div>
        <span>{t('Currency')}</span>
        <b>
          {currency.code || t('Undetected')}
          {currency.inferred ? ` · ${t('inferred')}` : ''}
        </b>
      </div>
      <div><span>{t('Layout')}</span><b>{t(LAYOUT_STRATEGIES[layout.strategy] || LAYOUT_STRATEGIES.unknown)}</b></div>
      <div><span>{t('Rows read')}</span><b>{layout.rows_parsed ?? 0}{layout.rows_seen ? ` / ${layout.rows_seen}` : ''}</b></div>
    </div>

    {recomputed && <p className="billflow-audit-note">
      {t('This bill was imported before the audit existed, so only the checks that work from the stored rows could be re-run.')}
    </p>}

    {checks.length > 0 && <ul className="billflow-audit-checks">
      {checks.map((check) => <li key={check.name} className={`is-${check.status}`}>
        {check.status === 'pass' ? <CheckCircle2 size={13}/>
          : check.status === 'fail' ? <XCircle size={13}/>
          : check.status === 'warn' ? <AlertTriangle size={13}/>
          : <Info size={13}/>}
        <span>{t(CHECK_LABELS[check.name] || check.name)}</span>
        <em>{language === 'zh' ? check.detail_zh || check.detail : check.detail}</em>
      </li>)}
    </ul>}

    {ordered.length > 0 ? <ul className="billflow-audit-findings">
      {ordered.map((finding) => <li key={`${finding.code}-${finding.rows.join('-')}`} className={`is-${finding.severity}`}>
        <div className="billflow-audit-finding-head">
          <Badge tone={severityTone(finding.severity)}>{t(SEVERITY_LABELS[finding.severity] || finding.severity)}</Badge>
          <b>{text(finding)}</b>
        </div>
        {finding.detail && <p>{finding.detail}</p>}
        {finding.row_count > 0 && <small>
          {t('Rows')}: {finding.rows.join(', ')}
          {finding.row_count > finding.rows.length ? ` +${finding.row_count - finding.rows.length}` : ''}
        </small>}
      </li>)}
    </ul> : <p className="billflow-audit-clean">
      {t('No inconsistencies, missing fields or tampering signals were found.')}
    </p>}
  </section>
}

/**
 * Bills page — deliberately two destinations:
 *
 * 1. "Bills" is a clean inbox: upload and the bill list, nothing else. No
 *    charts, no KPI cards, no dashboard chrome — that clutter is what this
 *    layout exists to remove.
 * 2. "Document Audit" is the analysis destination. It carries BOTH the
 *    Robust Analytics business dashboard (KPIs, charts, insights) and the
 *    zero-trust document audit, stacked together, so one click on "Analyse"
 *    gives management the full picture for that bill.
 */
export default function BillsPage({ onBack, backLabel = 'Me' }) {
  const { t, language } = useLanguage()
  const { token } = useAuth()
  const { data, loading, error } = useDemoBankData()
  const transactions = transactionRows(data)

  const [view, setView] = useState('bills')
  const [bills, setBills] = useState([])
  const [billsError, setBillsError] = useState('')
  const [feedback, setFeedback] = useState('')
  const [rejection, setRejection] = useState(null)
  const [busy, setBusy] = useState(false)
  const [period, setPeriod] = useState('monthly')
  const [copied, setCopied] = useState('')
  const [detail, setDetail] = useState(null)
  const [detailCode, setDetailCode] = useState('')
  const [detailBusy, setDetailBusy] = useState(false)
  const [detailError, setDetailError] = useState('')
  //: Audit of the file that was just uploaded. Kept separately from ``detail``
  //: so the report is visible even when the upload was rejected.
  const [uploadAudit, setUploadAudit] = useState(null)
  const fileInput = useRef(null)

  const loadBills = useCallback(async () => {
    if (!token) return
    try {
      const result = await getBills(token)
      setBills(result.items || [])
      setBillsError('')
    } catch (loadError) {
      setBillsError(loadError.message || t('Could not load your uploaded bills.'))
    }
  }, [token, t])

  useEffect(() => {
    loadBills()
  }, [loadBills])

  const describeType = (value) => (value ? t(DOCUMENT_TYPES[value] || value) : '')

  const onUpload = async (event) => {
    const file = event.target.files?.[0]
    if (!file) return
    setBusy(true)
    setFeedback('')
    setRejection(null)
    setUploadAudit(null)
    try {
      const result = await importBillflowStatement(file, token)
      // Every outcome carries the audit, including a rejection: the report is
      // how the user sees which check failed and on which row.
      setUploadAudit(result.audit || null)
      if (result.status === 'imported' || result.status === 'duplicate_file') {
        const kind = describeType(result.document_type)
        const confidence =
          typeof result.confidence === 'number' ? ` (${Math.round(result.confidence * 100)}%)` : ''
        setFeedback(
          t('Uploaded as {type}{confidence}. Bill ID {id} — paste it in the chat to analyse it.')
            .replace('{type}', kind)
            .replace('{confidence}', confidence)
            .replace('{id}', result.bill_code || ''),
        )
        // Land on the combined analysis view scoped to the fresh document.
        if (result.bill_code) {
          setDetailCode(result.bill_code)
          setDetail(null)
        }
      } else if (result.status === 'duplicate_rows') {
        // Not a rejection: the file was read correctly, but every row is
        // already in the ledger. Show the reason without the error panel.
        setFeedback(
          result.message ||
            t('Those transactions are already in your ledger. Nothing new was added.'),
        )
      } else {
        // A rejection is the one case where the user needs the reason, not just
        // a message: show what the reader saw and what it expects instead.
        setFeedback(result.message || t('That file could not be read as a bill.'))
        setRejection({
          status: result.status,
          documentType: result.document_type,
          confidence: result.confidence,
          evidence: result.evidence || [],
          errors: result.errors || [],
        })
      }
      // The upload result is a document verdict first: show its audit, and
      // with it the business dashboard, in the combined section.
      setView('audit')
      await loadBills()
    } catch (uploadError) {
      setFeedback(uploadError.message || t('Upload failed.'))
    } finally {
      setBusy(false)
      if (fileInput.current) fileInput.current.value = ''
    }
  }

  const copyId = async (code) => {
    try {
      await navigator.clipboard.writeText(code)
      setCopied(code)
      setTimeout(() => setCopied(''), 1800)
    } catch {
      setCopied('')
    }
  }

  const download = async (code, format) => {
    try {
      await downloadBillReport(token, code, period, format)
    } catch (downloadError) {
      setFeedback(downloadError.message || t('Download failed.'))
    }
  }

  //: "Analyse" is a jump, not a toggle: it loads the bill and lands on the
  //: Document Audit section where the dashboard and the audit live together.
  const analyse = async (code) => {
    setDetailBusy(true)
    setDetailCode(code)
    setDetailError('')
    setView('audit')
    try {
      const result = await getBillDetail(token, code, language)
      setDetail(result)
    } catch (loadError) {
      setDetailError(loadError.message || t('Could not analyse this bill.'))
      setDetail(null)
    } finally {
      setDetailBusy(false)
    }
  }

  const spending = transactions.reduce((total, transaction) => {
    const amount = Number(transaction.amount)
    return Number.isFinite(amount) && amount < 0 ? total + Math.abs(amount) : total
  }, 0)
  const income = transactions.reduce((total, transaction) => {
    const amount = Number(transaction.amount)
    return Number.isFinite(amount) && amount > 0 ? total + amount : total
  }, 0)

  return <section className="billflow-page">
    <header className="welcome billflow-welcome">
      <button className="parameters-back" onClick={onBack} aria-label={t(`Back to ${backLabel}`)}><ChevronLeft size={20}/><span>{t(backLabel)}</span></button>
      <div><h1>{t('Bills')}<span className="orange">.</span></h1><p className="subhead">{t('Upload a statement, then analyse it in the chat by its ID.')}</p></div>
    </header>

    {error && <p className="billflow-feedback billflow-error" role="alert">{error}</p>}
    {feedback && <p className="billflow-feedback" role="status">{feedback}</p>}
    {billsError && <p className="billflow-feedback billflow-error" role="alert">{billsError}</p>}

    <nav className="billflow-actions billflow-view-tabs" aria-label={t('Bills sections')}>
      <button
        className={`billflow-secondary-action${view === 'bills' ? ' is-active' : ''}`}
        onClick={() => setView('bills')}
      ><FileText size={14}/>{t('Bills')}</button>
      <button
        className={`billflow-secondary-action${view === 'audit' ? ' is-active' : ''}`}
        onClick={() => setView('audit')}
      ><ShieldCheck size={14}/>{t('Document Audit')}</button>
    </nav>

    {view === 'bills' ? (<>
      <section className="billflow-card">
        <div className="section-heading">
          <div><p className="eyebrow">{t('UPLOADED')}</p><h2>{t('My bills')}</h2></div>
          <div className="billflow-actions">
            <select value={period} onChange={(event) => setPeriod(event.target.value)} aria-label={t('Report period')}>
              {PERIODS.map((value) => <option key={value} value={value}>{t(value)}</option>)}
            </select>
            <button className="billflow-secondary-action" disabled={busy} onClick={() => fileInput.current?.click()}>
              {busy ? <RefreshCw size={16}/> : <Upload size={16}/>}{t('Upload statement')}
            </button>
            <input ref={fileInput} type="file" accept=".csv,.txt,.xlsx,.xls,.pdf,.docx,.png,.jpg,.jpeg" hidden onChange={onUpload}/>
          </div>
        </div>

        {bills.length ? <div className="billflow-transactions">{bills.map((bill) => <article className="billflow-transaction" key={bill.bill_code}>
          <span className="billflow-transaction-icon"><FileText size={16}/></span>
          <div>
            <b>{bill.bill_code} <button className="billflow-link" onClick={() => copyId(bill.bill_code)} title={t('Copy bill ID')}><Copy size={13}/>{copied === bill.bill_code ? t('Copied') : t('Copy ID')}</button></b>
            <small>{bill.filename} · {t('{count} transactions').replace('{count}', String(bill.transaction_count))} · {bill.date_range_start || '?'} → {bill.date_range_end || '?'}</small>
            {bill.document_type && <small className="billflow-bill-type">
              <Badge tone={bill.document_type === 'other' ? 'warn' : 'good'}>{describeType(bill.document_type)}</Badge>
              {typeof bill.confidence === 'number' ? ` ${Math.round(bill.confidence * 100)}%` : ''}
              {bill.verdict && <Badge tone={bill.verdict === 'clean' ? 'good' : bill.verdict === 'suspect' ? 'bad' : 'warn'}>
                {bill.verdict === 'clean' ? t('Verified') : bill.verdict === 'suspect' ? t('Do not rely on this') : t('Needs review')}
              </Badge>}
              {bill.issue_count > 0 ? ` · ${t('{count} issues').replace('{count}', String(bill.issue_count))}` : ''}
              {bill.currency ? ` · ${bill.currency}` : ''}
            </small>}
          </div>
          <div className="billflow-actions">
            <button className="billflow-secondary-action" onClick={() => analyse(bill.bill_code)} disabled={detailBusy && detailCode === bill.bill_code}>
              <TrendingUp size={14}/>{detailBusy && detailCode === bill.bill_code ? t('Loading…') : t('Analyse')}
            </button>
            <button className="billflow-secondary-action" onClick={() => download(bill.bill_code, 'csv')}><Download size={14}/>CSV</button>
            <button className="billflow-secondary-action" onClick={() => download(bill.bill_code, 'pdf')}><Download size={14}/>PDF</button>
          </div>
        </article>)}</div> : <div className="billflow-empty"><FileText size={18}/><span>{t('No bills uploaded yet. Upload a CSV or PDF statement to get an ID.')}</span></div>}
      </section>

      {loading && !data ? <div className="billflow-empty"><span>{t('Loading transactions…')}</span></div> : <>
        <div className="billflow-metrics">
          <article className="billflow-metric"><span>{t('Total spending')}</span><strong>{money(spending, language)}</strong><small>{t('{count} transactions').replace('{count}', String(transactions.filter((transaction) => Number(transaction.amount) < 0).length))}</small></article>
          <article className="billflow-metric"><span>{t('Income')}</span><strong>{money(income, language)}</strong><small>{t('Net')}: {money(income - spending, language)}</small></article>
        </div>

        <section className="billflow-card">
          <div className="section-heading"><div><p className="eyebrow">{t('LATEST')}</p><h2>{t('Recent transactions')}</h2></div><span className="billflow-count">{transactions.length}</span></div>
          {transactions.length ? <div className="billflow-transactions">{transactions.slice(0, 8).map((transaction) => <article className="billflow-transaction" key={transaction.id}>
            <span className="billflow-transaction-icon"><FileText size={16}/></span>
            <div><b>{transaction.description || t('Transaction')}</b><small>{transaction.categoryId ? t(transaction.categoryId) : t('Transaction')} · {transactionDate(transaction, language)}</small></div>
            <strong>{Number(transaction.amount) < 0 ? '−' : '+'}{money(Math.abs(Number(transaction.amount) || 0), language)}</strong>
          </article>)}</div> : <div className="billflow-empty"><FileText size={18}/><span>{t('No transactions to show yet.')}</span></div>}
        </section>
      </>}
    </>) : <>
      {/* The analysis destination: business dashboard first, then the audit. */}
      <BusinessDashboard billCode={detailCode} billLabel={detail?.bill?.filename || detailCode}/>

      {detailError && <p className="billflow-feedback billflow-error" role="alert">{detailError}</p>}

      {rejection && <div className="billflow-feedback billflow-error" role="alert">
        <b>{t('Why this file was not imported')}</b>
        <p className="billflow-rejection-line">
          {t('Detected')}: {describeType(rejection.documentType) || t('unknown')}
          {typeof rejection.confidence === 'number' ? ` · ${Math.round(rejection.confidence * 100)}%` : ''}
        </p>
        {rejection.evidence.length > 0 && <ul className="billflow-evidence">
          {rejection.evidence.map((item) => <li key={item}>{item}</li>)}
        </ul>}
        {rejection.errors.length > 0 && <p className="billflow-rejection-line">{rejection.errors[0]}</p>}
      </div>}

      <AuditPanel audit={uploadAudit} t={t} language={language} describeType={describeType}/>

      {detail && <AuditPanel
        audit={detail.audit}
        recomputed={detail.audit_recomputed}
        t={t}
        language={language}
        describeType={describeType}
      />}

      {!uploadAudit && !detail?.audit && !rejection && <div className="billflow-empty">
        <ShieldCheck size={18}/>
        <span>{t('Upload a statement or open a bill’s analysis to see its document audit: what was detected, what was checked and every issue found.')}</span>
      </div>}
    </>}
  </section>
}
