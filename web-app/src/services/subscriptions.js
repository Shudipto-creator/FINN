// Subscription aggregation shared by the Subscriptions page.
//
// The page receives subscriptions from two feeds:
//   - FINN bank accounts ("Bank subscriptions") — contractual records with a
//     billing frequency and status;
//   - imported statement charges ("Detected subscriptions") — repeated rows
//     observed in uploaded statements.
// The same real-world subscription can appear in both feeds, so the headline
// metrics must merge and de-duplicate them before counting or summing —
// otherwise the totals silently drop or double-count subscriptions.

const GENERIC_TOKENS = new Set([
  'monthly', 'quarterly', 'weekly', 'annual', 'yearly',
  'subscription', 'subscriptions', 'payment', 'payments',
  'charge', 'charges', 'recurring', 'bill', 'bills',
  'the', 'inc', 'ltd', 'llc', 'co',
])

/** Lower-case, strip punctuation and cadence filler words for matching. */
export function normaliseMerchant(name) {
  return String(name || '')
    .toLowerCase()
    .replace(/[^a-z0-9一-鿿]+/g, ' ')
    .split(' ')
    .filter((token) => token && !GENERIC_TOKENS.has(token))
    .join(' ')
    .trim()
}

/** True when two names plausibly describe the same subscription. */
export function sameSubscription(a, b) {
  const na = normaliseMerchant(a)
  const nb = normaliseMerchant(b)
  if (!na || !nb) return false
  if (na === nb) return true
  // Containment on whole tokens only ("netflix" matches "netflix com", but
  // "plan" alone cannot match "planning"). Short keys under 4 characters are
  // too ambiguous to merge on.
  const [short, long] = na.length <= nb.length ? [na, nb] : [nb, na]
  return short.length >= 4 && ` ${long} `.includes(` ${short} `)
}

/**
 * Monthly estimate for a group of observed statement charges.
 *
 * Uses the observed cadence instead of assuming every recurring charge is
 * monthly: a weekly ¥6 coffee is ~¥26/month, a yearly ¥399 plan is ~¥33/month.
 * Single observations fall back to the per-charge amount (assumed monthly).
 */
export function estimateMonthlyFromCharges(group) {
  const perCharge = Number(group.average) || 0
  const dates = (group.rows || [])
    .map((row) => row.date)
    .filter(Boolean)
    .sort()
  if (dates.length < 2) return perCharge
  const spanDays = (new Date(dates[dates.length - 1]) - new Date(dates[0])) / 86400000
  const avgGap = spanDays / (dates.length - 1)
  if (!(avgGap > 0)) return perCharge
  // Clamp so pathological date data cannot inflate the total: one charge per
  // day at most (×30.5), one charge per ~5 months at least (×0.2).
  const factor = Math.min(30.5, Math.max(0.2, 30.44 / avgGap))
  return perCharge * factor
}

const TERMINAL_STATES = new Set(['CANCELLED', 'EXPIRED'])

/**
 * Merge bank subscriptions and statement groups into one list.
 *
 * Matching names collapse into a single entry (the bank record is preferred
 * while its contract is live because it knows the billing frequency; when the
 * bank record is cancelled but charges keep appearing, the observed statement
 * spend wins and the entry counts as live again).
 */
export function mergeSubscriptionSources(bankItems, statementGroups) {
  const merged = (bankItems || []).map((item) => ({
    name: item.merchant,
    monthly: Number(item.monthly_equivalent) || 0,
    currency: item.currency || 'CNY',
    source: 'bank',
    live: !TERMINAL_STATES.has(String(item.status || '').toUpperCase()),
    subscription_id: item.subscription_id,
    status: item.status,
  }))
  for (const group of statementGroups || []) {
    const statementMonthly = estimateMonthlyFromCharges(group)
    const match = merged.find((item) => sameSubscription(item.name, group.name))
    if (match) {
      match.source = 'both'
      if (!match.live) {
        match.monthly = statementMonthly
        match.live = true
      }
    } else {
      merged.push({
        name: group.name,
        monthly: statementMonthly,
        currency: 'CNY',
        source: 'statement',
        live: true,
      })
    }
  }
  return merged
}
