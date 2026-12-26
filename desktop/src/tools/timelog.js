// Time log: start and stop a billable timer per client and project, add time afterwards, edit a
// finished entry, the week with totals and amounts in each client's currency, undo, CSV. Start, stop
// and add go to the outbox without the backend.
import { useQuery, useQueryClient, useValue } from '@hermes/plugin-sdk'
import { useState } from 'react'
import { jsx } from 'react/jsx-runtime'

import { alertBoth, post, qk, rest } from '../core.js'
import { DRAFT, useDraft } from '../drafts.js'
import { $outbox } from '../outbox.js'
import { $running, $tick, timelogAction } from '../live.js'
import { hoursLabel as hours } from '../timer.js'
import { Btn, ConnectionBanner, Copy, Field, h, Input, ToolHead, useProfile } from '../ui.js'
import { enterAdds } from './pad.js'

const time = iso => (iso ? iso.slice(11, 16) : '')
const tidy = text => String(text ?? '').replace(/\s+/g, ' ').trim()
const pad2 = n => String(n).padStart(2, '0')
const MAX_MINUTES = 365 * 24 * 60

export const CURRENCIES = ['EUR', 'USD', 'GBP', 'CHF']

const localDate = (d = new Date()) => `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`

function validDate(text) {
  const m = tidy(text).match(/^(\d{4})-(\d{2})-(\d{2})$/)
  if (!m) return null
  const [y, mo, d] = [+m[1], +m[2], +m[3]]
  const dt = new Date(Date.UTC(y, mo - 1, d))
  if (dt.getUTCFullYear() !== y || dt.getUTCMonth() + 1 !== mo || dt.getUTCDate() !== d) return null
  return `${m[1]}-${m[2]}-${m[3]}`
}

function validClock(text) {
  const t = tidy(text).match(/^(\d{1,2}):(\d{2})$/)
  if (!t || +t[1] > 23 || +t[2] > 59) return null
  return `${pad2(+t[1])}:${t[2]}`
}

/** A typed duration as positive minutes: plain minutes ('90'), H:MM ('1:30'), or hours/minutes
 *  ('2h', '1.5h', '2h 30m'). null when empty or unreadable. */
export function parseMinutes(text) {
  const s = tidy(text).toLowerCase()
  if (!s) return null
  if (/^\d+(?:\.\d+)?$/.test(s)) {
    const n = Number(s)
    return Number.isFinite(n) && n > 0 && n <= MAX_MINUTES ? n : null
  }
  const hm = s.match(/^(\d+):(\d{2})$/)
  if (hm) {
    const mi = +hm[2]
    if (mi > 59) return null
    const total = +hm[1] * 60 + mi
    return total > 0 && total <= MAX_MINUTES ? total : null
  }
  const unit = s.match(/^(?:(\d+(?:\.\d+)?)\s*h(?:ours?|rs?)?)?\s*(?:(\d+(?:\.\d+)?)\s*m(?:ins?|inutes?)?)?$/)
  if (unit && (unit[1] || unit[2])) {
    const total = Math.round(((unit[1] ? Number(unit[1]) * 60 : 0) + (unit[2] ? Number(unit[2]) : 0)) * 100) / 100
    return Number.isFinite(total) && total > 0 && total <= MAX_MINUTES ? total : null
  }
  return null
}

/** A typed currency as its three-letter code: 'EUR' for an empty field, null for anything else that
 *  is not three letters. */
export function currencyCode(text) {
  const code = tidy(text).toUpperCase()
  return !code ? 'EUR' : /^[A-Z]{3}$/.test(code) ? code : null
}

/** A total's amount as the page shows it: "202.80 €" for euros (and for a total without a currency,
 *  as older backends send it), "202.80 USD" for any other currency, "" without a rate. */
export function amountLabel(total) {
  if (!total || total.amount == null || total.amount === '') return ''
  const currency = total.currency || 'EUR'
  return currency === 'EUR' ? `${total.amount} €` : `${total.amount} ${currency}`
}

/** The rate row as the `client` op, or null while it cannot be saved (no client, or a currency that
 *  is not three letters). An empty rate clears the client's rate. */
export function rateOp(row) {
  const name = tidy(row.name)
  const currency = currencyCode(row.currency)
  if (!name || !currency) return null
  return { op: 'client', name, rate: row.rate === '' || row.rate == null ? null : Number(row.rate), currency, ...(row.from ? { from: row.from } : {}) }
}

const rateAmount = r => (r.rate == null ? 'no rate' : `${r.rate} ${r.currency || 'EUR'}`)

/** Every rate a client has, as { from, text }; `from` names it when it is taken out. */
export function rateLines(client) {
  if (!client) return []
  const rates = client.rates || (client.rate == null ? [] : [{ from: null, rate: client.rate, currency: client.currency }])
  return rates.map((r, i) => ({ from: r.from, text: `${rateAmount(r)} ${r.from ? `from ${r.from}` : rates[i + 1] ? `before ${rates[i + 1].from}` : 'for every entry'}` }))
}

/** What a save or a removal did, from the backend's `rate_change`. */
export function rateChangeText(c) {
  const what = `${rateAmount(c)} for ${c.name}`
  if (c.done === 'saved') return `Saved: ${what}${c.from ? ` from ${c.from}, until the next rate starts.` : ', for every entry.'}`
  return `Taken out: ${what}${c.from ? ` from ${c.from}` : ', the rate without a day'}. To bring it back, save it again with a day in "from".`
}

/** The manual-add form as an `add` op with date (YYYY-MM-DD), duration and/or start/end clock times.
 *  { ok: true, date, body } or { ok: false, error }. */
export function addOp(f, now = new Date()) {
  const client = tidy(f.client)
  if (!client) return { ok: false, error: 'An entry needs a client.' }
  const date = tidy(f.date) ? validDate(f.date) : localDate(now)
  if (!date) return { ok: false, error: 'Write a date like 2026-11-09.' }
  const fromRaw = tidy(f.from)
  const toRaw = tidy(f.to)
  const minsRaw = tidy(f.minutes)
  const from = fromRaw ? validClock(fromRaw) : null
  const to = toRaw ? validClock(toRaw) : null
  if (fromRaw && !from) return { ok: false, error: 'Write a time like 09:30.' }
  if (toRaw && !to) return { ok: false, error: 'Write a time like 09:30.' }
  const minutes = minsRaw ? parseMinutes(minsRaw) : null
  if (minsRaw && !minutes) return { ok: false, error: 'Write a duration like 90, 2h or 1:30.' }
  const fields = { client, project: tidy(f.project), note: tidy(f.note), date }
  if (from && to) {
    if (minutes) return { ok: false, error: 'Enter either From/To or a duration, not both.' }
    if (to < from) return { ok: false, error: 'The end lies before the start.' }
    fields.start = from
    fields.end = to
  } else if (minutes) {
    if (from) fields.start = from
    if (to) fields.end = to
    fields.minutes = minutes
  } else if (from || to) {
    return { ok: false, error: 'Enter both From and To, or a duration.' }
  } else {
    return { ok: false, error: 'Enter a duration (e.g. 90 or 2h) or From and To times.' }
  }
  return { ok: true, date, body: { op: 'add', fields, source: 'page' } }
}

/** What the edit row starts with: the entry's date, texts, times, and an optional duration override. */
export const editFields = entry => ({
  date: entry.start ? entry.start.slice(0, 10) : '',
  client: entry.client || '',
  project: entry.project || '',
  note: entry.note || '',
  from: time(entry.start),
  to: time(entry.end),
  duration: '',
})

// An entry's time keeps its UTC offset when edited: the row shows the wall time of the stored offset
// (Hermes' zone, or the Mac's for a click that came through the outbox), so edited dates and clock
// times stay on that same clock.
const ISO_RE = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?(Z|[+-]\d{2}:\d{2})?$/

function withDateTime(iso, day, hhmm) {
  const at = String(iso || '').match(ISO_RE)
  const clk = validClock(hhmm)
  if (!at || !clk || !day) return null
  return `${day}T${clk}:00${at[7] || ''}`
}

function shiftIsoMinutes(iso, minutes) {
  const at = String(iso || '').match(ISO_RE)
  if (!at) return null
  const ms = Date.UTC(+at[1], +at[2] - 1, +at[3], +at[4], +at[5], +(at[6] || 0)) + Math.round(minutes * 60000)
  const d = new Date(ms)
  return `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())}T${pad2(d.getUTCHours())}:${pad2(d.getUTCMinutes())}:${pad2(d.getUTCSeconds())}${at[7] || ''}`
}

/** The edit row as an `edit` op holding only what changed.
 *  { ok: true, body } (body null when nothing changed) or { ok: false, error }. */
export function editOp(entry, f) {
  const fields = {}
  for (const k of ['client', 'project', 'note']) if (tidy(f[k]) !== (entry[k] || '')) fields[k] = tidy(f[k])
  if ('client' in fields && !fields.client) return { ok: false, error: 'An entry needs a client.' }
  const entryStartDay = entry.start ? entry.start.slice(0, 10) : ''
  const entryEndDay = entry.end ? entry.end.slice(0, 10) : entryStartDay
  const day = f.date !== undefined ? validDate(f.date) : entryStartDay
  if (!day) return { ok: false, error: 'Write a date like 2026-11-09.' }
  const dateChanged = day !== entryStartDay
  const fromChanged = tidy(f.from) !== time(entry.start)
  const toChanged = tidy(f.to) !== time(entry.end)
  const durText = f.duration !== undefined ? tidy(f.duration) : ''
  if (durText && toChanged) return { ok: false, error: 'Change either To or duration, not both.' }
  if (dateChanged || fromChanged) {
    const iso = withDateTime(entry.start, day, f.from)
    if (!iso) return { ok: false, error: 'Write a time like 09:30.' }
    fields.start = iso
  }
  if (durText) {
    const mins = parseMinutes(durText)
    if (!mins) return { ok: false, error: 'Write a duration like 90, 2h or 1:30.' }
    const iso = shiftIsoMinutes(fields.start || entry.start, mins)
    if (!iso) return { ok: false, error: 'Could not compute the end time.' }
    fields.end = iso
  } else if (dateChanged || toChanged) {
    let endDay = day
    if (dateChanged && !toChanged && entryEndDay && entryStartDay && entryEndDay !== entryStartDay) {
      const spanDays = Math.round((Date.parse(`${entryEndDay}T12:00:00Z`) - Date.parse(`${entryStartDay}T12:00:00Z`)) / 86400000)
      endDay = shiftWeek(day, spanDays)
    }
    const iso = withDateTime(entry.end, endDay, f.to)
    if (!iso) return { ok: false, error: 'Write a time like 09:30.' }
    fields.end = iso
  }
  const start = fields.start || entry.start
  const end = fields.end || entry.end
  if (end && Date.parse(end) < Date.parse(start)) return { ok: false, error: 'The end lies before the start.' }
  return { ok: true, body: Object.keys(fields).length ? { op: 'edit', entry_id: entry.id, fields } : null }
}

/** A button handler whose failure becomes a toast instead of an unhandled rejection. */
const shown = fn => async () => {
  try {
    await fn()
  } catch (error) {
    alertBoth('Eselsbrücke', error.message, 'warning')
  }
}

function download(name, text) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/csv' }))
  const a = document.createElement('a')
  a.href = url
  a.download = name
  a.click()
  setTimeout(() => URL.revokeObjectURL(url), 2000)
}

export function TimelogTool() {
  const profile = useProfile()
  const client = useQueryClient()
  const [date, setDate] = useState(null)
  const key = qk(profile, 'timelog', date || 'this-week')
  const q = useQuery({ queryKey: key, queryFn: () => rest(date ? `/timelog?date=${date}` : '/timelog'), refetchInterval: 60000, retry: false })
  const running = useValue($running)
  const outbox = useValue($outbox)
  useValue($tick)
  const [f, setF] = useDraft(DRAFT.timelogForm, { client: '', project: '', note: '', date: '', from: '', to: '', minutes: '' })
  const [rate, setRate] = useState({ name: '', rate: '', currency: '', from: '' })
  const [rateChange, setRateChange] = useState(null) // what the last rate click did
  const [edit, setEdit] = useState(null) // the entry being edited: { id, date, client, project, note, from, to, duration }
  const set = k => v => setF({ ...f, [k]: v })
  const week = q.data && q.data.week
  const clients = (q.data && q.data.clients) || []

  const refresh = () => client.invalidateQueries({ queryKey: qk(profile, 'timelog') })
  const run = async body => {
    const sent = await timelogAction(body) // a refusal is already a toast there
    refresh()
    return sent
  }
  /** One click the backend answers at once: its answer, or null when it refused (the reason is a toast). */
  const click = async body => {
    try {
      // the answer is the week of `date`: without it a click in an earlier week would show this week
      const out = await post('/timelog', date ? { ...body, date } : body)
      client.setQueryData(key, out)
      return out
    } catch (error) {
      alertBoth('Eselsbrücke', error.message, 'warning')
      return null
    }
  }
  const addManual = async () => {
    const out = addOp({ ...f, date: f.date || localDate() })
    if (!out.ok) return alertBoth('Eselsbrücke', out.error, 'warning')
    const sent = await run(out.body)
    if (sent && (sent.ok || sent.queued)) {
      setF({ ...f, from: '', to: '', minutes: '', note: '' })
      if (week && (out.date < week.from || out.date > week.to)) setDate(out.date)
    }
    return undefined
  }
  const saveEdit = async entry => {
    const out = editOp(entry, edit)
    if (!out.ok) return alertBoth('Eselsbrücke', out.error, 'warning')
    // a refused edit keeps the fields open
    if (!out.body || (await click(out.body))) {
      setEdit(null)
      if (out.body && out.body.fields && out.body.fields.start) refresh()
    }
    return undefined
  }
  const editCell = (entry, k, label, props) => h(Input, { value: edit[k], onChange: v => setEdit({ ...edit, [k]: v }), 'aria-label': label,
    onKeyDown: e => (enterAdds(e) ? saveEdit(entry) : e.key === 'Escape' ? setEdit(null) : null), ...props })
  // a text field, not a time picker: the picker follows the computer's 12 or 24 hour setting, the rows are always 24 hour
  const clockCell = (entry, k, label, extra) => editCell(entry, k, label, { className: 'inp mono hm', placeholder: '09:30', maxLength: 5, inputMode: 'numeric', ...(extra || {}) })
  const rateBody = rateOp(rate)
  const rateName = tidy(rate.name)
  const changeRate = async body => {
    const out = await click(body)
    setRateChange((out && out.rate_change) || null)
    refresh() // the other weeks on this page may have another amount now
  }
  const fields = () => ({ client: f.client.trim(), project: f.project.trim(), note: f.note.trim() })
  const manualReady = Boolean(f.client.trim() && (tidy(f.minutes) || (tidy(f.from) && tidy(f.to))))
  const runningHours = running ? Math.max(0, Date.now() - new Date(running.start).getTime()) / 3600000 : 0

  return h('div', { className: 'col' },
    h(ToolHead, { title: 'Time log', blurb: 'Billable time per client and project. Every change is kept; undo reverts the newest.' },
      h('span', { className: 'row', style: { flexWrap: 'nowrap' } },
        h(Btn, { 'aria-label': 'Previous week', onClick: () => setDate(shiftWeek(week && week.from, -7)) }, '‹'),
        h('span', { className: 'small mono', style: { whiteSpace: 'nowrap' } }, week ? `${week.from} to ${week.to}` : '…'),
        h(Btn, { 'aria-label': 'Next week', onClick: () => setDate(shiftWeek(week && week.from, 7)) }, '›'),
        date ? h(Btn, { onClick: () => setDate(null) }, 'This week') : null)),
    h(ConnectionBanner, { what: 'Not connected to Hermes. Start, stop and add are kept and sync later; totals are from the last load.' }),
    outbox.filter(i => i.kind === 'timelog').length ? h('div', { className: 'banner' }, `${outbox.filter(i => i.kind === 'timelog').length} change(s) not synced yet.`) : null,
    running
      ? h('div', { className: 'panel row' },
        h('span', { className: 'chip live' }, '● running'),
        h('strong', null, running.client), running.project ? h('span', { className: 'muted' }, running.project) : null,
        h('span', { className: 'mono' }, hours(runningHours)),
        running.long_running ? h('span', { className: 'badge' }, 'over 10 h: still working?') : null,
        h('span', { className: 'grow' }),
        h(Btn, { pri: true, onClick: () => run({ op: 'stop', entry_id: running.id }) }, 'Stop'))
      : null,
    h('div', { className: 'panel col' },
      h('div', { className: 'row' },
        h(Field, { label: 'Client', className: 'grow' }, h(Input, { value: f.client, onChange: set('client'), list: 'esb-clients', placeholder: 'Acme' })),
        h(Field, { label: 'Project', className: 'grow' }, h(Input, { value: f.project, onChange: set('project') })),
        h(Field, { label: 'Note', className: 'grow' }, h(Input, { value: f.note, onChange: set('note') }))),
      h('datalist', { id: 'esb-clients' }, clients.map(c => jsx('option', { value: c.name }, c.name))),
      h('div', { className: 'row' },
        h(Btn, { pri: true, disabled: !f.client.trim(), onClick: () => run({ op: 'start', fields: fields(), source: 'page' }) }, 'Start timer'),
        h('span', { className: 'grow' }),
        h(Btn, { onClick: () => click({ op: 'undo' }) }, 'Undo last change')),
      h('div', { className: 'row tl-manual' },
        h('span', { className: 'muted small' }, 'Manual entry'),
        h(Input, { type: 'date', value: f.date || localDate(), onChange: set('date'), 'aria-label': 'Date', className: 'inp mono', style: { width: 136 } }),
        h(Input, { value: f.from, onChange: set('from'), placeholder: '09:00', maxLength: 5, inputMode: 'numeric', 'aria-label': 'From', className: 'inp mono', style: { width: 64 },
          onKeyDown: e => enterAdds(e) && addManual() }),
        h('span', { className: 'muted small' }, '–'),
        h(Input, { value: f.to, onChange: set('to'), placeholder: '11:00', maxLength: 5, inputMode: 'numeric', 'aria-label': 'To', className: 'inp mono', style: { width: 64 },
          onKeyDown: e => enterAdds(e) && addManual() }),
        h('span', { className: 'muted small' }, 'or'),
        h(Input, { value: f.minutes, onChange: set('minutes'), placeholder: 'min', 'aria-label': 'Duration', title: 'Minutes or duration, e.g. 90, 2h, 1:30', className: 'inp mono', style: { width: 78 },
          onKeyDown: e => enterAdds(e) && addManual() }),
        h(Btn, { disabled: !manualReady, onClick: addManual }, 'Add entry'))),
    week ? h('div', { className: 'panel' },
      h('table', { className: 'tl' },
        h('thead', null, h('tr', null, ['Day', 'From', 'To', 'Client', 'Project', 'Note', 'Hours', ''].map(x => jsx('th', { children: x }, x)))),
        h('tbody', null, week.entries.length ? week.entries.map(e => (edit && edit.id === e.id && !e.running
          ? jsx('tr', { children: [
            jsx('td', { className: 'day', children: editCell(e, 'date', 'Date', { type: 'date', className: 'inp mono day-inp' }) }, 'd'),
            jsx('td', { children: clockCell(e, 'from', 'From') }, 's'),
            jsx('td', { children: clockCell(e, 'to', 'To', { onChange: v => setEdit({ ...edit, to: v, duration: '' }) }) }, 'e'),
            jsx('td', { children: editCell(e, 'client', 'Client', { maxLength: 200, list: 'esb-clients', autoFocus: true }) }, 'c'),
            jsx('td', { children: editCell(e, 'project', 'Project', { maxLength: 200 }) }, 'p'),
            jsx('td', { children: editCell(e, 'note', 'Note', { maxLength: 200 }) }, 'n'),
            jsx('td', { className: 'n', children: editCell(e, 'duration', 'Duration', { className: 'inp mono dur', placeholder: hours(e.hours), title: 'Duration, e.g. 90, 2h, 1:30' }) }, 'h'),
            jsx('td', { children: h('span', { className: 'acts' },
              h('button', { type: 'button', className: 'link', onClick: () => saveEdit(e) }, 'save'),
              h('button', { type: 'button', className: 'link', onClick: () => setEdit(null) }, 'cancel')) }, 'x'),
          ] }, e.id)
          : jsx('tr', { children: [
            jsx('td', { className: 'day', children: e.start.slice(5, 10) }, 'd'), jsx('td', { children: time(e.start) }, 's'), jsx('td', { children: e.end ? time(e.end) : '…' }, 'e'),
            jsx('td', { children: e.client }, 'c'), jsx('td', { children: e.project }, 'p'),
            jsx('td', { children: [e.note, e.by === 'agent' ? ' ' : null, e.by === 'agent' ? jsx('span', { className: 'badge agent', children: 'agent' }, 'b') : null] }, 'n'),
            jsx('td', { className: 'n', children: hours(e.hours) }, 'h'),
            jsx('td', { children: e.running ? null : h('span', { className: 'acts' },
              h('button', { type: 'button', className: 'link', onClick: () => setEdit({ id: e.id, ...editFields(e) }) }, 'edit'),
              h('button', { type: 'button', className: 'link', onClick: () => click({ op: 'delete', entry_id: e.id }) }, 'delete')) }, 'x'),
          ] }, e.id))) : jsx('tr', { children: jsx('td', { colSpan: 8, className: 'muted', children: 'No time this week.' }) }))),
      week.skipped_lines ? h('p', { className: 'note' }, `${week.skipped_lines} damaged line(s) in the log were skipped.`) : null) : null,
    week && week.totals.length ? h('div', { className: 'panel col' },
      h('h3', null, `Totals: ${hours(week.hours)} h`),
      h('table', { className: 'tl' }, h('tbody', null, week.totals.map(t => jsx('tr', { children: [
        jsx('td', { children: t.client }, 'c'), jsx('td', { children: t.project }, 'p'),
        jsx('td', { className: 'n', children: hours(t.hours) }, 'h'),
        jsx('td', { className: 'n', children: amountLabel(t) }, 'a'),
      ] }, JSON.stringify([t.client, t.project, t.currency]))))),
      h('div', { className: 'row' },
        h(Btn, { onClick: shown(async () => { const r = await rest(`/timelog/export${week ? `?date=${week.from}` : ''}`); download(r.filename, r.csv) }) }, 'Download CSV'),
        h(CopyCsv, { from: week.from }))) : null,
    h('div', { className: 'panel col' }, h('div', { className: 'row' },
      h('span', { className: 'muted small' }, 'Hourly rate'),
      h(Input, { value: rate.name, onChange: v => setRate({ ...rate, name: v }), list: 'esb-clients', placeholder: 'Client' }),
      h(Input, { type: 'number', value: rate.rate, onChange: v => setRate({ ...rate, rate: v }), placeholder: 'per hour', 'aria-label': 'Rate per hour', style: { width: 110 } }),
      h(Input, { value: rate.currency, onChange: v => setRate({ ...rate, currency: v }), list: 'esb-currencies', placeholder: 'EUR', maxLength: 3, 'aria-label': 'Currency', style: { width: 70 } }),
      h('datalist', { id: 'esb-currencies' }, CURRENCIES.map(c => jsx('option', { value: c }, c))),
      h('span', { className: 'muted small' }, 'from'),
      h(Input, { type: 'date', value: rate.from, onChange: v => setRate({ ...rate, from: v }), 'aria-label': 'Rate counts from', className: 'inp mono', style: { width: 136 } }),
      h(Btn, { disabled: !rateBody, onClick: () => changeRate(rateBody) }, 'Save rate'),
      currencyCode(rate.currency) ? null : h('span', { className: 'note' }, 'A currency is three letters, like EUR.')),
      rateChange && rateChange.name === rateName ? h('p', { className: 'small', role: 'status' }, rateChangeText(rateChange)) : null,
      h('div', null, rateLines(clients.find(c => c.name === rateName)).map(line => jsx('div', { className: 'row small', children: [
        jsx('span', { className: 'mono', children: line.text }, 't'),
        jsx('button', { type: 'button', className: 'link', 'aria-label': `Take out ${line.text}`, onClick: () => changeRate({ op: 'client', name: rateName, remove: true, from: line.from }), children: 'take out' }, 'x'),
      ] }, line.from || 'always'))),
      h('p', { className: 'note' }, 'A rate counts for entries that start on the day in "from" or later, until the client\'s next rate starts. An empty "from" is today on the clock of Hermes. A client\'s first rate counts for every entry.')))
}

function CopyCsv({ from }) {
  const [csv, setCsv] = useState('')
  if (!csv) return h(Btn, { onClick: shown(async () => setCsv((await rest(`/timelog/export?date=${from}`)).csv)) }, 'Copy CSV…')
  return h(Copy, { text: csv, label: 'Copy CSV' })
}

function shiftWeek(from, days) {
  if (!from) return null
  const d = new Date(`${from}T12:00:00Z`)
  d.setUTCDate(d.getUTCDate() + days)
  return d.toISOString().slice(0, 10)
}
