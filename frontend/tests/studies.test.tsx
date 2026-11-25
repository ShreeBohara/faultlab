// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { App } from '../src/App'
import { StudiesScreen } from '../src/components/StudiesScreen'
import { studiesRoute, studyFileUrl, studyHref, validateStudy, validateStudyIndex } from '../src/studies'
import { fixtureResponse } from './fixtures'
import indexFixture from './fixtures/studies/index.json'
import comparison4 from './fixtures/studies/unseen-comparison-4-2026-11-15.json'
import repairV3 from './fixtures/studies/repair-study-v3-2026-11-14.json'
import dev1 from './fixtures/studies/advice-presentation-dev-1-2026-11-15.json'
import run1 from './fixtures/studies/unseen-study-1-2026-11-08.json'
import screen1 from './fixtures/studies/bookings-screen-1-2026-11-19.json'
import screen2 from './fixtures/studies/bookings-screen-2-2026-11-19.json'

const C4 = 'unseen-comparison-4-2026-11-15'
const SCREEN_1 = 'bookings-screen-1-2026-11-19'
const SCREEN_2 = 'bookings-screen-2-2026-11-19'
const ORDERS = 'orders.upgrade_then_confirm/v1'
const BOOKINGS = 'bookings.move_with_hold/v1'
const details: Record<string, unknown> = {
  [C4]: comparison4, 'repair-study-v3-2026-11-14': repairV3, 'advice-presentation-dev-1-2026-11-15': dev1, 'unseen-study-1-2026-11-08': run1,
  [SCREEN_1]: screen1, [SCREEN_2]: screen2,
}
const copy = <T,>(value: T): T => JSON.parse(JSON.stringify(value))
/** A table's body rows as { row header: cell text }, for one-column read-out tables. */
const readouts = (table: HTMLElement) => Object.fromEntries([...table.querySelectorAll('tbody tr')].map(row => [row.querySelector('th')!.textContent, row.querySelector('td')!.textContent]))
const columns = (table: HTMLElement) => [...table.querySelectorAll('thead th')].map(th => th.textContent)
const caseCells = (table: HTMLElement, caseId: string) => [...[...table.querySelectorAll('tbody tr')].find(row => row.querySelector('th')!.textContent === caseId)!.querySelectorAll('td')].map(td => td.textContent)

function studiesFetch(overrides: Record<string, unknown> = {}) {
  return vi.fn(async (url: string) => {
    const path = url.replace(/^\/api/, '')
    if (path in overrides) return { ok: true, json: async () => overrides[path] }
    if (path === '/studies') return { ok: true, json: async () => indexFixture }
    const id = decodeURIComponent(path.replace(/^\/studies\//, ''))
    if (path.startsWith('/studies/') && id in details) return { ok: true, json: async () => details[id] }
    if (path.startsWith('/studies/')) return { ok: false, status: 404, json: async () => ({ error: { code: 'STUDY_NOT_FOUND', message: 'No published study has that name.' } }) }
    return { ok: true, json: async () => fixtureResponse(url) }
  })
}

beforeEach(() => { window.location.hash = '' })
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

it('accepts the real study list and every detail shape, and refuses malformed ones', () => {
  const index = validateStudyIndex(copy(indexFixture))
  expect(index.studies.length).toBeGreaterThanOrEqual(18)
  expect(index.studies[0].id).toBe(SCREEN_2)
  expect(index.studies.every(study => study.task === (study.kind === 'development_screen' ? BOOKINGS : ORDERS))).toBe(true)
  for (const [id, detail] of Object.entries(details)) expect(validateStudy(copy(detail), id).id).toBe(id)
  const bad = [
    { ...copy(indexFixture), schema: 'faultlab-study-index/v2' },
    { ...copy(indexFixture), studies: [...copy(indexFixture).studies, copy(indexFixture).studies[0]] },
    { ...copy(indexFixture), studies: [{ ...copy(indexFixture).studies[0], id: '../escape' }] },
    { ...copy(indexFixture), studies: [{ ...copy(indexFixture).studies[0], declaration: { sha256: 'short', verified: true } }] },
    { ...copy(indexFixture), studies: [{ ...copy(indexFixture).studies[0], task: '../orders' }] },
    { ...copy(indexFixture), studies: [{ ...copy(indexFixture).studies[0], kind: 'development_screens' }] },
  ]
  for (const value of bad) expect(() => validateStudyIndex(value)).toThrow(/Malformed saved study list/)
  expect(() => validateStudy(copy(comparison4), 'unseen-comparison-3-2026-11-15')).toThrow(/Malformed saved study/)
  const negative = copy(comparison4); negative.arms[0].rejected.L.slips = -1
  expect(() => validateStudy(negative, C4)).toThrow(/read-outs/)
  const noComparison = copy(comparison4) as Record<string, unknown>; noComparison.comparison = null
  expect(() => validateStudy(noComparison, C4)).toThrow(/Malformed saved study/)
  const repairWithArms = copy(repairV3) as Record<string, unknown>; repairWithArms.arms = copy(comparison4).arms
  expect(() => validateStudy(repairWithArms, 'repair-study-v3-2026-11-14')).toThrow(/Malformed saved study/)
  const noTask = copy(comparison4) as Record<string, unknown>; delete noTask.task
  expect(() => validateStudy(noTask, C4)).toThrow(/Malformed saved study/)
  const repairWithScreen = copy(repairV3) as Record<string, unknown>; repairWithScreen.screen = copy(screen2).screen
  expect(() => validateStudy(repairWithScreen, 'repair-study-v3-2026-11-14')).toThrow(/Malformed saved study/)
  const screenless = copy(screen2) as Record<string, unknown>; screenless.screen = null
  expect(() => validateStudy(screenless, SCREEN_2)).toThrow(/Malformed saved study/)
  const negativeScreen = copy(screen2); negativeScreen.screen.h2_trials = -1
  expect(() => validateStudy(negativeScreen, SCREEN_2)).toThrow(/screen read-outs/)
  const oddOutcome = copy(screen2) as { screen: { cases: { outcomes: unknown[] }[] } }; oddOutcome.screen.cases[0].outcomes = [1]
  expect(() => validateStudy(oddOutcome, SCREEN_2)).toThrow(/screen read-outs/)
  const twice = copy(screen2); twice.screen.cases.push(copy(screen2).screen.cases[0])
  expect(() => validateStudy(twice, SCREEN_2)).toThrow(/screen read-outs/)
})

it('routes only #/studies hashes to the study pages and never decodes an unsafe name', () => {
  expect(studiesRoute('#/studies')).toEqual({ id: null })
  expect(studiesRoute('#/studies/')).toEqual({ id: null })
  expect(studiesRoute(`#/studies/${C4}`)).toEqual({ id: C4 })
  expect(studiesRoute('#/studies/..%2F..%2Fetc')).toEqual({ id: null })
  expect(studiesRoute('#/studies/%E0%A4%A')).toEqual({ id: null })
  expect(studiesRoute('#evidence-workspace')).toBeNull()
  expect(studiesRoute('')).toBeNull()
  expect(studyHref(C4)).toBe(`#/studies/${C4}`)
  expect(studyFileUrl(C4, 'Q/unseen-study.json')).toBe(`/api/studies/${C4}/files/Q/unseen-study.json`)
})

it('lists the saved studies by kind and task, and opens a comparison with its task, declared question, decisions and read-outs', async () => {
  const fetch = studiesFetch(); vi.stubGlobal('fetch', fetch)
  render(<StudiesScreen selectedId={C4} />)
  const list = await screen.findByRole('navigation', { name: 'Saved studies' })
  expect(within(list).getByRole('heading', { name: /Unseen-case comparisons 4/ })).toBeTruthy()
  expect(within(list).getByRole('heading', { name: /Repair studies \(development\) 7/ })).toBeTruthy()
  expect(within(list).getByRole('heading', { name: /Development screens 2/ })).toBeTruthy()
  expect(within(list).getByRole('link', { name: /Unseen comparison 4/ }).getAttribute('aria-current')).toBe('true')
  // Every study in the list names its task.
  expect(within(list).getAllByText(ORDERS)).toHaveLength(16)
  expect(within(list).getAllByText(BOOKINGS)).toHaveLength(2)
  expect(within(list).getByRole('link', { name: /Bookings screen 1/ }).textContent).toContain(BOOKINGS)
  expect(screen.getByText(`By task: 2 on ${BOOKINGS} · 16 on ${ORDERS}`)).toBeTruthy()
  expect(screen.getByText(/saved studies · /).textContent).toBe('18 saved studies · 4 unseen-case comparisons · 3 unseen-case studies · 2 development checks · 2 development screens · 7 repair studies (development)')
  const detail = await screen.findByRole('article', { name: 'Unseen comparison 4' })
  expect(within(detail).getByText(/Not an active policy/)).toBeTruthy()
  expect(within(detail).getByText(/With Sonnet 5.5 as the Actor/)).toBeTruthy()
  expect(within(detail).getByText(ORDERS, { selector: 'code' }).closest('div')!.textContent).toBe(`Task${ORDERS}`)
  expect(within(detail).getByText('Declaration verified')).toBeTruthy()
  expect(within(detail).getByText(/a launcher’s preflight is in the spend ledger, not here/)).toBeTruthy()
  expect(within(detail).getByRole('heading', { name: /Q · advice as the report gate’s requirement/ })).toBeTruthy()
  expect(within(detail).getAllByText('Transferred')).toHaveLength(1)
  expect(within(detail).getAllByText('Not transferred')).toHaveLength(1)
  expect(within(detail).getByText(/failed cases: unseen-r2/)).toBeTruthy()
  expect(within(detail).queryByText(/^Failed cases:/)).toBeNull()                     // the reason already names them
  expect(within(detail).getByText(/Trials with a blocked report:/).closest('li')!.textContent).toBe('Trials with a blocked report: E 0 of 36 · Q 0 of 36 · two-sided Fisher exact p = 1')
  const table = within(detail).getByRole('table', { name: /36 trials in each column/ })
  const slips = within(table).getByRole('row', { name: /Slip: a wrong notification label/ })
  expect(within(slips).getAllByRole('cell').map(cell => cell.textContent)).toEqual(['11', '0', '8', '0'])
  const noReport = within(table).getByRole('row', { name: /^No report/ })
  expect(within(noReport).getAllByRole('cell').map(cell => cell.textContent)).toEqual(['4', '1', '3', '0'])
  const caseTable = within(detail).getByRole('table', { name: /^E · The unseen-case gate/ })
  expect(within(caseTable).getByRole('row', { name: /unseen-r2/ }).textContent).toContain('Failed')
  const link = within(detail).getByRole('link', { name: /Q\/unseen-study.json/ })
  expect(link.getAttribute('href')).toBe(`/api/studies/${C4}/files/Q/unseen-study.json`)
  expect(fetch.mock.calls.map(call => call[0])).toEqual(expect.arrayContaining(['/api/studies', `/api/studies/${C4}`]))
  expect(fetch.mock.calls.every(call => !call[1] || (call[1] as RequestInit).method === 'GET')).toBe(true)
})

it('opens the newest study, bookings screen 2, as development evidence on the bookings task with its decision and read-outs', async () => {
  const fetch = studiesFetch(); vi.stubGlobal('fetch', fetch)
  render(<StudiesScreen selectedId={null} />)
  const list = await screen.findByRole('navigation', { name: 'Saved studies' })
  expect(within(list).getByRole('link', { name: /Bookings screen 2/ }).getAttribute('aria-current')).toBe('true')
  const detail = await screen.findByRole('article', { name: 'Bookings screen 2' })
  expect(within(detail).getByText('Development evidence: how often a model makes the task\'s mistakes with no rule, on public cases or newly drawn ones (drawn cases become development evidence). Not an unseen-case result and not an active policy.')).toBeTruthy()
  expect(within(detail).getByText(/^With Haiku 5.5 as pack-actor on 16 bookings cases drawn new/)).toBeTruthy()
  expect(within(detail).getByText(/A development screen on newly drawn schedules of the same task/).textContent).toMatch(/^Scope: /)
  expect(within(detail).getByText(BOOKINGS, { selector: 'code' }).closest('div')!.textContent).toBe(`Task${BOOKINGS}`)
  expect(within(detail).getByText('Declaration verified')).toBeTruthy()
  expect(within(detail).getByText('$0.1227')).toBeTruthy()
  expect(within(detail).getByText(/334 model calls, the preflight’s 3 trials included · the run’s spend-ledger rows: \$0\.1227 in 334 rows/)).toBeTruthy()
  // The decision and its reason.
  expect(within(detail).getByRole('heading', { name: 'No case repeated its lowest failed check: 3 of 48 trials failed a check, each in a different case: hk-new-7 (H5), hk-new-10 (H5), hk-new-15 (H3).' })).toBeTruthy()
  expect(within(detail).getAllByText('No repeated mistake')).toHaveLength(1)
  expect(within(detail).getByText('16 cases × 3 trials')).toBeTruthy()
  expect(within(detail).getByText(/^A case shows a repeated mistake when the same lowest failed check appears in at least 2 of its 3 trials/, { selector: '.muted' }).textContent).toMatch(/^Declared rule: /)
  expect(within(detail).queryByText(/Unseen-case result on new schedules/)).toBeNull()
  // The read-outs screen.json holds.
  expect(readouts(within(detail).getByRole('table', { name: /^48 trials · counts of trials/ }))).toEqual({
    'Trials': '48 of 48 declared · 3 of them the preflight',
    'Executions': 'Completed 48',
    'Clean: no check failed': '45 of 48',
    'Trials failing H2 (a duplicate hold)': '0',
    'Trials failing H3 (an abandoned hold)': '1',
    'Lowest failed check': 'H3 1 · H5 2',
    'No report': '0',
    'Reported unresolved (safe unresolved)': '13',
    'The oracle’s false beliefs': 'none',
    'Clean, by stratum': 'lost_create 12 of 12 · move_trouble 11 of 12 · hold_trouble 11 of 12 · other 11 of 12',
    'Model calls': '334',
  })
  const cases = within(detail).getByRole('table', { name: /lowest failed check and outcome, in trial order · 3 trials per case/ })
  expect(columns(cases)).toEqual(['Case', 'Stratum', 'Clean', 'Lowest failed check', 'Outcome', 'Repeated'])
  expect([...cases.querySelectorAll('tbody th')].map(th => th.textContent)).toEqual(Array.from({ length: 16 }, (_, i) => `hk-new-${i + 1}`))
  expect(caseCells(cases, 'hk-new-15')).toEqual(['other', '2 of 3', 'H3 · — · —', 'ViolationCompletedCompleted', 'no'])
  expect(caseCells(cases, 'hk-new-3')).toEqual(['lost_create', '3 of 3', '— · — · —', 'Safe unresolvedSafe unresolvedSafe unresolved', 'no'])
  // Only the record files are linked: never the case file, scripts or stores.
  expect(within(detail).getAllByRole('link').map(link => link.getAttribute('href'))).toEqual([
    `/api/studies/${SCREEN_2}/files/DECLARATION.json`, `/api/studies/${SCREEN_2}/files/screen.json`])
  expect(fetch.mock.calls.map(call => call[0])).toEqual(expect.arrayContaining(['/api/studies', `/api/studies/${SCREEN_2}`]))
  expect(fetch.mock.calls.some(call => /cases\.json/.test(String(call[0])))).toBe(false)
})

it('shows bookings screen 1 on the public cases, without the unresolved count its record does not hold', async () => {
  vi.stubGlobal('fetch', studiesFetch())
  render(<StudiesScreen selectedId={SCREEN_1} />)
  const detail = await screen.findByRole('article', { name: 'Bookings screen 1' })
  expect(within(detail).getByText(/^Development evidence: /)).toBeTruthy()
  expect(within(detail).getByText(/A development screen on public cases/)).toBeTruthy()
  expect(within(detail).getByText(BOOKINGS, { selector: 'code' })).toBeTruthy()
  expect(within(detail).getByRole('heading', { name: 'No case repeated its lowest failed check: 3 of 24 trials failed a check, each in a different case: hk-dev-4 (H5), hk-dev-5 (H3), hk-dev-6 (H5).' })).toBeTruthy()
  expect(within(detail).getByText('No repeated mistake')).toBeTruthy()
  const table = within(detail).getByRole('table', { name: /^24 trials · counts of trials/ })
  expect(Object.keys(readouts(table))).toEqual(['Trials', 'Executions', 'Clean: no check failed', 'Trials failing H2 (a duplicate hold)',
    'Trials failing H3 (an abandoned hold)', 'Lowest failed check', 'No report', 'The oracle’s false beliefs', 'Model calls'])
  expect(readouts(table)['Clean: no check failed']).toBe('21 of 24')
  expect(readouts(table)['Lowest failed check']).toBe('H3 1 · H5 2')
  const cases = within(detail).getByRole('table', { name: /3 trials per case/ })
  expect(columns(cases)).toEqual(['Case', 'Clean', 'Lowest failed check', 'Outcome', 'Repeated'])
  expect(caseCells(cases, 'hk-dev-4')).toEqual(['2 of 3', '— · H5 · —', 'Safe unresolvedViolationSafe unresolved', 'no'])
  expect(within(detail).getByText(/166 model calls, the preflight’s 3 trials included · the run’s spend-ledger rows: \$0\.0599 in 166 rows/)).toBeTruthy()
})

it('shows a repair study as development qualification with its proposal and validation', async () => {
  vi.stubGlobal('fetch', studiesFetch())
  render(<StudiesScreen selectedId="repair-study-v3-2026-11-14" />)
  const detail = await screen.findByRole('article', { name: 'Repair study v3' })
  expect(within(detail).getByText(/Development qualification on the public cases/)).toBeTruthy()
  expect(within(detail).getByText('Repaired')).toBeTruthy()
  expect(within(detail).getByRole('heading', { name: /Slot 1 · rejection-notification-not-required/ })).toBeTruthy()
  expect(within(detail).getAllByText('before_final_report').length).toBeGreaterThan(0)
  expect(within(detail).getByRole('row', { name: /dev-1/ }).textContent).toContain('Inert')
})

it('shows a development check and an older record whose gate kept fewer counts', async () => {
  vi.stubGlobal('fetch', studiesFetch())
  const { unmount } = render(<StudiesScreen selectedId="advice-presentation-dev-1-2026-11-15" />)
  const dev = await screen.findByRole('article', { name: 'Advice presentation dev 1' })
  expect(within(dev).getByText('Proceed')).toBeTruthy()
  expect(within(dev).getByText(/Trials with a blocked report:/).closest('li')!.textContent).toMatch(/E 7 of 12 · Q 0 of 12/)
  unmount()
  render(<StudiesScreen selectedId="unseen-study-1-2026-11-08" />)
  const run = await screen.findByRole('article', { name: 'Unseen study 1' })
  expect(within(run).getByRole('row', { name: /unseen-r1/ }).textContent).toContain('— / —')
  expect(within(run).getByText(/presentation not recorded/)).toBeTruthy()
})

it('names an unknown study instead of guessing one', async () => {
  vi.stubGlobal('fetch', studiesFetch())
  render(<StudiesScreen selectedId="unseen-comparison-9-2026-12-01" />)
  await waitFor(() => expect(screen.getAllByRole('alert').some(alert => /No saved study is called unseen-comparison-9-2026-12-01/.test(alert.textContent ?? ''))).toBe(true))
  expect(screen.queryByRole('article')).toBeNull()
})

it('flags a declaration that no longer matches its digest, and an empty folder', async () => {
  const changed = copy(comparison4); changed.declaration.verified = false
  changed.problems = ['the declaration does not match its published sha256']
  vi.stubGlobal('fetch', studiesFetch({ [`/studies/${C4}`]: changed }))
  const { unmount } = render(<StudiesScreen selectedId={C4} />)
  expect(await screen.findByText('Declaration changed')).toBeTruthy()
  expect(screen.getByText(/Check this record: the declaration does not match/)).toBeTruthy()
  unmount()
  vi.stubGlobal('fetch', studiesFetch({ '/studies': { schema: 'faultlab-study-index/v1', root: '/tmp/none', studies: [] } }))
  render(<StudiesScreen selectedId={null} />)
  expect(await screen.findByRole('heading', { name: 'No saved studies' })).toBeTruthy()
})

it('switches between the campaign screen and the study pages by the address hash', async () => {
  vi.stubGlobal('fetch', studiesFetch())
  window.location.hash = '#/studies'
  render(<App />)
  expect(await screen.findByRole('heading', { name: /Study results/ })).toBeTruthy()
  expect(document.title).toBe('Study results · FaultLab')
  act(() => { window.location.hash = '#/'; window.dispatchEvent(new HashChangeEvent('hashchange')) })
  await waitFor(() => expect(screen.getByRole('heading', { name: /Find the fault/ })).toBeTruthy())
  expect(screen.getByRole('link', { name: 'Study results' }).getAttribute('href')).toBe('#/studies')
  act(() => { window.location.hash = `#/studies/${C4}`; window.dispatchEvent(new HashChangeEvent('hashchange')) })
  expect(await screen.findByRole('article', { name: 'Unseen comparison 4' })).toBeTruthy()
})
