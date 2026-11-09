import { useCallback } from 'react'

//: Currency symbols for every code the bill detector can return. Amounts are
//: printed in the detected currency — a USD statement must never be relabelled
//: with a yen sign.
export const CURRENCY_SYMBOLS = {
  CNY: '¥', JPY: '¥', KRW: '₩', USD: '$', EUR: '€', GBP: '£',
  HKD: 'HK$', TWD: 'NT$', SGD: 'S$', AUD: 'A$', CAD: 'C$',
  INR: '₹', RUB: '₽', THB: '฿', VND: '₫',
}

export function money(value, language, currency = 'CNY') {
  const code = String(currency || 'CNY').toUpperCase()
  const formatted = new Intl.NumberFormat(language === 'zh' ? 'zh-CN' : 'en', {
    maximumFractionDigits: 2,
  }).format(Number(value) || 0)
  const symbol = CURRENCY_SYMBOLS[code]
  return symbol ? `${symbol}${formatted}` : `${code} ${formatted}`
}

export function useMoney(currency, language) {
  return useCallback((value) => money(value, language, currency), [language, currency])
}
