import { useCallback, useEffect, useRef, useState } from 'react'
import * as echarts from 'echarts/core'
import { BarChart, LineChart, PieChart } from 'echarts/charts'
import { GridComponent, LegendComponent, TooltipComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import { AlertTriangle, BarChart3, Info, Lightbulb, TrendingDown, TrendingUp } from 'lucide-react'
import { useAuth } from '../context/AuthContext.jsx'
import { useLanguage } from '../context/LanguageContext.jsx'
import { getBusinessDashboard } from '../services/api.js'
import { money } from '../services/money.js'

echarts.use([BarChart, LineChart, PieChart, GridComponent, LegendComponent, TooltipComponent, CanvasRenderer])

//: Palette is read from the live site theme — brand orange with the same warm
//: neutrals the rest of the app uses. The TradeBuddy reference only supplied
//: the layout; none of its dark yellow-green colours are used here.
const PALETTES = {
  dark: {
    text: '#f4f3f1',
    muted: '#92928f',
    line: '#242523',
    card: '#101110',
    split: '#2c2d2a',
    series: ['#ff6433', '#e0a063', '#5f8b6a', '#627f91', '#c69a4d', '#b85e3d'],
  },
  light: {
    text: '#30332f',
    muted: '#747a73',
    line: '#dddfda',
    card: '#ffffff',
    split: '#e3e5e0',
    series: ['#ff6433', '#c96450', '#5f8b6a', '#627f91', '#c69a4d', '#b85e3d'],
  },
}

//: Chinese market convention for movement chips: up is red, down is green.
const UP_COLOR = '#c96450'
const DOWN_COLOR = '#5f8b6a'

const AR_BUCKETS = {
  current: 'Current (not due)',
  d31_60: '31–60 days',
  d61_90: '61–90 days',
  d90_plus: '90+ days overdue',
}

const INSIGHT_LABELS = {
  price_war_risk: 'Price war risk',
  margin_squeeze: 'Margin squeeze',
  concentration_risk: 'Customer concentration risk',
  overdue_receivables: 'Overdue receivables',
  receivables_data_gap: 'Receivables data gap',
}

const INSIGHT_SEVERITY = {
  price_war_risk: 'high',
  margin_squeeze: 'high',
  concentration_risk: 'medium',
  overdue_receivables: 'high',
  receivables_data_gap: 'info',
}

//: Recommendations carry the numbers that fired them, so the note is
//: actionable without opening another report.
const INSIGHT_TEXT = {
  price_war_risk:
    'Revenue up {rev}% while margin slipped {mgn}pp — a price-war pattern. Review discount policy and product mix before the next quoting round.',
  margin_squeeze:
    'Margin slipped {mgn}pp with revenue moving {rev}% — operating costs are outrunning sales. Audit procurement prices and product pricing.',
  concentration_risk:
    '{top} alone is {top1}% of sales (top-5: {top5}%). A single account drop would hit revenue hard — diversify the customer base.',
  overdue_receivables:
    '{pct}% of receivables are 90+ days past due. Escalate collection on those invoices and tighten credit terms for the same counterparties.',
  receivables_data_gap:
    'Collection rate and receivable aging need invoice fields: {fields}. Upload invoices with due/paid columns to turn these figures from sample into real.',
}

const KPI_LABELS = {
  revenue: 'Monthly revenue',
  gross_profit: 'Gross profit (cash basis)',
  gross_margin: 'Gross margin',
  collection_rate: 'Collection rate',
}

function currentTheme() {
  return document.documentElement.getAttribute('data-theme') === 'light' ? 'light' : 'dark'
}

function compact(value, language) {
  const number = Number(value) || 0
  const abs = Math.abs(number)
  if (language === 'zh') {
    if (abs >= 10000) return `${(number / 10000).toFixed(abs >= 100000 ? 0 : 1)}万`
    return String(Math.round(number))
  }
  if (abs >= 1000000) return `${(number / 1000000).toFixed(1)}M`
  if (abs >= 1000) return `${(number / 1000).toFixed(abs >= 10000 ? 0 : 1)}k`
  return String(Math.round(number))
}

/**
 * One ECharts canvas bound to the live theme and its container size.
 * The option is rebuilt through `build`, so data and palette changes both
 * flow in without stale merges.
 */
function Chart({ height = 260, build, theme }) {
  const hostRef = useRef(null)
  const chartRef = useRef(null)

  useEffect(() => {
    const host = hostRef.current
    if (!host) return undefined
    const chart = echarts.init(host, null, { renderer: 'canvas' })
    chartRef.current = chart
    const observer = new ResizeObserver(() => chart.resize())
    observer.observe(host)
    return () => {
      observer.disconnect()
      chart.dispose()
      chartRef.current = null
    }
  }, [])

  useEffect(() => {
    const chart = chartRef.current
    if (chart) chart.setOption(build(), true)
  }, [build, theme])

  return <div ref={hostRef} className="biz-chart-host" style={{ height }} />
}

function SampleTag({ basis, t }) {
  if (basis !== 'sample') return null
  return <span className="biz-sample-tag" title={t('Illustrative sample figures — the source documents do not carry the data this chart needs.')}>{t('Sample')}</span>
}

function MomChip({ mom, t }) {
  if (!mom || typeof mom.value !== 'number') return <span className="biz-mom is-flat">{t('no comparison')}</span>
  const up = mom.direction === 'up'
  const suffix = mom.unit === 'pp' ? 'pp' : '%'
  return (
    <span className={`biz-mom ${up ? 'is-up' : 'is-down'}`} style={{ color: up ? UP_COLOR : DOWN_COLOR }}>
      {up ? <TrendingUp size={13} /> : <TrendingDown size={13} />}
      {up ? '▲' : '▼'} {Math.abs(mom.value).toFixed(1)}{suffix}
    </span>
  )
}

export default function BusinessDashboard({ billCode = '', billLabel = '' }) {
  const { t, language } = useLanguage()
  const { token } = useAuth()
  const [payload, setPayload] = useState(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [theme, setTheme] = useState(currentTheme)

  //: Charts must follow the site light/dark switch without a reload.
  useEffect(() => {
    const observer = new MutationObserver(() => setTheme(currentTheme()))
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
    return () => observer.disconnect()
  }, [])

  useEffect(() => {
    let cancelled = false
    if (!token) return undefined
    setLoading(true)
    setError('')
    getBusinessDashboard(token, billCode)
      .then((result) => {
        if (!cancelled) setPayload(result)
      })
      .catch((loadError) => {
        if (!cancelled) setError(loadError.message || t('Could not load the business dashboard.'))
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [token, billCode, t])

  const palette = PALETTES[theme]
  const currency = payload?.currency || 'CNY'
  const fmt = useCallback((value) => money(value, language, currency), [language, currency])

  //: Option builders are recreated with the palette so every chart repaints
  //: in the right theme the moment the user toggles it.
  const trendOption = useCallback(() => {
    const rows = payload?.trend || []
    return {
      color: palette.series,
      tooltip: { trigger: 'axis', valueFormatter: (value) => fmt(value) },
      legend: { top: 0, right: 0, textStyle: { color: palette.muted, fontSize: 11 } },
      grid: { left: 8, right: 12, top: 34, bottom: 4, containLabel: true },
      xAxis: {
        type: 'category',
        data: rows.map((row) => row.month),
        axisLine: { lineStyle: { color: palette.split } },
        axisLabel: { color: palette.muted, fontSize: 11 },
        axisTick: { show: false },
      },
      yAxis: {
        type: 'value',
        splitLine: { lineStyle: { color: palette.split } },
        axisLabel: { color: palette.muted, fontSize: 11, formatter: (value) => compact(value, language) },
      },
      series: [
        {
          name: t('Revenue'),
          type: 'bar',
          barMaxWidth: 22,
          itemStyle: { borderRadius: [4, 4, 0, 0] },
          data: rows.map((row) => row.revenue),
        },
        {
          name: t('Gross profit'),
          type: 'line',
          smooth: true,
          symbolSize: 7,
          lineStyle: { width: 2.5 },
          areaStyle: { opacity: 0.1 },
          data: rows.map((row) => row.gross_profit),
        },
      ],
    }
  }, [payload, palette, fmt, language, t])

  const mixOption = useCallback(() => {
    const items = payload?.revenue_mix?.items || []
    return {
      color: palette.series,
      tooltip: { trigger: 'item', valueFormatter: (value) => fmt(value) },
      legend: {
        bottom: 0,
        left: 'center',
        textStyle: { color: palette.muted, fontSize: 11 },
        itemWidth: 10,
        itemHeight: 10,
      },
      series: [
        {
          type: 'pie',
          radius: ['46%', '72%'],
          center: ['50%', '44%'],
          avoidLabelOverlap: true,
          itemStyle: { borderRadius: 6, borderColor: palette.card, borderWidth: 2 },
          label: { color: palette.muted, fontSize: 11, formatter: '{b}\n{d}%' },
          labelLine: { lineStyle: { color: palette.split } },
          data: items.map((item) => ({ name: item.name, value: item.value })),
        },
      ],
    }
  }, [payload, palette, fmt])

  const customersOption = useCallback(() => {
    const items = [...(payload?.top_customers?.items || [])].reverse()
    return {
      color: palette.series,
      tooltip: {
        trigger: 'item',
        valueFormatter: (value) => fmt(value),
        formatter: (params) => {
          const item = items[params.dataIndex]
          return `${params.name}<br/>${fmt(params.value)}${item?.share_pct ? ` · ${item.share_pct}%` : ''}`
        },
      },
      grid: { left: 8, right: 46, top: 8, bottom: 4, containLabel: true },
      xAxis: {
        type: 'value',
        splitLine: { lineStyle: { color: palette.split } },
        axisLabel: { color: palette.muted, fontSize: 11, formatter: (value) => compact(value, language) },
      },
      yAxis: {
        type: 'category',
        data: items.map((item) => item.name),
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { color: palette.text, fontSize: 11, width: 96, overflow: 'truncate' },
      },
      series: [
        {
          type: 'bar',
          barMaxWidth: 18,
          itemStyle: { borderRadius: [0, 4, 4, 0] },
          label: { show: true, position: 'right', color: palette.muted, fontSize: 10, formatter: (p) => compact(p.value, language) },
          data: items.map((item) => item.value),
        },
      ],
    }
  }, [payload, palette, fmt, language])

  const agingOption = useCallback(() => {
    const items = payload?.ar_aging?.items || []
    const agingColors = ['#5f8b6a', '#c69a4d', '#e07a4d', '#c96450']
    return {
      color: agingColors,
      tooltip: { trigger: 'item', valueFormatter: (value) => `${value}%` },
      legend: { bottom: 0, left: 'center', textStyle: { color: palette.muted, fontSize: 11 }, itemWidth: 10, itemHeight: 10 },
      series: [
        {
          type: 'pie',
          radius: ['42%', '70%'],
          center: ['50%', '44%'],
          itemStyle: { borderRadius: 6, borderColor: palette.card, borderWidth: 2 },
          label: { color: palette.muted, fontSize: 11, formatter: '{b}\n{d}%' },
          labelLine: { lineStyle: { color: palette.split } },
          data: items.map((item) => ({
            name: t(AR_BUCKETS[item.bucket] || item.bucket),
            value: item.value,
          })),
        },
      ],
    }
  }, [payload, palette, t])

  const kpis = payload?.kpis || []
  const insights = payload?.insights || []
  const methodology = payload?.methodology || {}
  const scope = payload?.scope || {}
  const coverage = payload?.coverage || {}
  const anySample =
    payload &&
    (payload.trend_basis === 'sample' ||
      payload.revenue_mix?.basis === 'sample' ||
      payload.top_customers?.basis === 'sample' ||
      payload.ar_aging?.basis === 'sample' ||
      kpis.some((kpi) => kpi.basis === 'sample'))

  const requiredFields = [
    ...new Set(
      Object.values(methodology.required_fields || {})
        .filter((fields) => Array.isArray(fields) && fields.length)
        .map((fields) => fields.join(', ')),
    ),
  ]

  const insightText = (note) => {
    //: Translate the template first, then interpolate — the dictionary keys
    //: are the un-filled English sentences.
    const template = t(INSIGHT_TEXT[note.kind] || '')
    const data = note.data || {}
    return template
      .replace('{rev}', data.revenue_mom_pct ?? '—')
      .replace('{mgn}', data.margin_mom_pp ?? '—')
      .replace('{top}', data.top_customer || '—')
      .replace('{top1}', data.top1_share_pct ?? '—')
      .replace('{top5}', data.top5_share_pct ?? '—')
      .replace('{pct}', data.overdue_90_share_pct ?? '—')
      .replace('{fields}', (data.required_fields || []).join(', ') || '—')
  }

  return (
    <section className="billflow-card biz-dashboard" aria-label={t('Robust Analytics')}>
      <div className="section-heading">
        <div>
          <p className="eyebrow">{t('ROBUST ANALYTICS')}</p>
          <h2>{t('Monthly business dashboard')}</h2>
          <p className="biz-scope">
            {scope.type === 'bill'
              ? t('Scope: {bill}').replace('{bill}', billLabel || scope.bill_code || '')
              : t('Scope: all uploaded documents')}
            {coverage.latest_month ? ` · ${t('latest month')}: ${coverage.latest_month}` : ''}
            {coverage.month_count ? ` · ${t('{count} months of data').replace('{count}', String(coverage.month_count))}` : ''}
          </p>
        </div>
        {payload?.scope?.mixed_currency && (
          <span className="biz-sample-tag" title={t('The ledger mixes currencies. Figures use the dominant detected currency only.')}>
            {t('mixed currency')}
          </span>
        )}
      </div>

      {error && <p className="billflow-feedback billflow-error" role="alert">{error}</p>}
      {loading && !payload && <div className="billflow-empty"><span>{t('Loading the business dashboard…')}</span></div>}

      {payload && <>
        {anySample && (
          <p className="biz-methodology-note">
            <Info size={14} />
            <span>
              {t('Some figures are illustrative samples — the documents do not yet carry the fields behind them.')}
              {requiredFields.length ? ` ${t('Required data fields')}: ${requiredFields.join(' · ')}` : ''}
            </span>
          </p>
        )}

        <div className="biz-kpis">
          {kpis.map((kpi) => (
            <article className="biz-kpi-card" key={kpi.key}>
              <div className="biz-kpi-head">
                <span>{t(KPI_LABELS[kpi.key] || kpi.key)}</span>
                <SampleTag basis={kpi.basis} t={t} />
              </div>
              <strong>
                {kpi.unit === 'money' ? fmt(kpi.value) : `${Number(kpi.value ?? 0).toFixed(1)}%`}
              </strong>
              <MomChip mom={kpi.mom} t={t} />
            </article>
          ))}
        </div>

        <div className="biz-charts">
          <article className="biz-chart-card">
            <div className="biz-chart-head">
              <h3>{t('6-month revenue & profit trend')}</h3>
              <SampleTag basis={payload.trend_basis} t={t} />
            </div>
            <Chart theme={theme} build={trendOption} height={252} />
          </article>

          <article className="biz-chart-card">
            <div className="biz-chart-head">
              <h3>{t('Sales mix')}</h3>
              <SampleTag basis={payload.revenue_mix?.basis} t={t} />
            </div>
            <Chart theme={theme} build={mixOption} height={252} />
          </article>

          <article className="biz-chart-card">
            <div className="biz-chart-head">
              <h3>{t('Top 5 customers by sales')}</h3>
              <SampleTag basis={payload.top_customers?.basis} t={t} />
            </div>
            <Chart theme={theme} build={customersOption} height={252} />
          </article>

          <article className="biz-chart-card">
            <div className="biz-chart-head">
              <h3>{t('Accounts receivable aging')}</h3>
              <SampleTag basis={payload.ar_aging?.basis} t={t} />
            </div>
            <Chart theme={theme} build={agingOption} height={252} />
          </article>
        </div>

        <div className="biz-insights">
          <div className="biz-chart-head">
            <h3><Lightbulb size={15} />{t('Insights & recommendations')}</h3>
            <span className="biz-insight-count">{t('{count} notes').replace('{count}', String(insights.length))}</span>
          </div>
          {insights.length ? (
            <ul className="biz-insight-list">
              {insights.map((note) => {
                const severity = INSIGHT_SEVERITY[note.kind] || note.severity || 'info'
                return (
                  <li key={note.kind} className={`biz-insight is-${severity}`}>
                    <span className="biz-insight-icon">
                      {severity === 'info' ? <Info size={15} /> : <AlertTriangle size={15} />}
                    </span>
                    <div>
                      <b>{t(INSIGHT_LABELS[note.kind] || note.kind)}</b>
                      <p>{insightText(note)}</p>
                    </div>
                  </li>
                )
              })}
            </ul>
          ) : (
            <p className="biz-insight-empty">{t('No alerts fired this month — concentration, margin and overdue levels are within the advisory thresholds.')}</p>
          )}
        </div>

        <details className="biz-methodology">
          <summary><BarChart3 size={14} />{t('Methodology & required data fields')}</summary>
          <div className="biz-methodology-body">
            <ul>
              {Object.entries(methodology.formulas || {}).map(([key, formula]) => (
                <li key={key}><b>{t(KPI_LABELS[key] || key)}</b>: {formula}</li>
              ))}
            </ul>
            {Object.entries(methodology.required_fields || {}).map(([key, fields]) => (
              fields?.length ? (
                <p key={key} className="biz-required-fields">
                  {t('To make {metric} real, add columns')}: <code>{fields.join(', ')}</code>
                </p>
              ) : null
            ))}
            <p className="biz-required-fields">
              {t('Missing metrics fall back to a generic operating-analysis methodology and are labelled Sample everywhere they appear.')}
            </p>
          </div>
        </details>
      </>}
    </section>
  )
}
