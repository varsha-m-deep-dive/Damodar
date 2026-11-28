import React, { useEffect, useRef, useState } from 'react'
import { useApi, fetchApi, clearClientCache, prefetch, wait, dt, getToken, setToken, num } from './lib.js'
import SalesPage from './pages/Sales.jsx'
import ReceivablesPage from './pages/Receivables.jsx'
import PayablesPage from './pages/Payables.jsx'
import CashPage from './pages/Cash.jsx'
import MarginPage from './pages/Margin.jsx'
import ProductionPage from './pages/Production.jsx'
import ControlPage from './pages/Control.jsx'
import { Login, ResetPassword, readResetLink } from './pages/Auth.jsx'
import { AdminPage, AccountPage } from './pages/Admin.jsx'
import { Loading } from './components/ui.jsx'

const PAGES = [
  { id: 'sales', label: 'Sales', items: 15, Comp: SalesPage },
  { id: 'receivables', label: 'Receivables', items: 8, Comp: ReceivablesPage },
  { id: 'payables', label: 'Payables', items: 4, Comp: PayablesPage },
  { id: 'cash', label: 'Cash', items: 1, Comp: CashPage },
  { id: 'margin', label: 'Margin', items: 4, Comp: MarginPage },
  { id: 'production', label: 'Production', items: 5, Comp: ProductionPage },
  { id: 'control', label: 'Control', items: 1, Comp: ControlPage },
]
const EXTRA = [
  { id: 'account', label: 'My account' },
  { id: 'admin', label: 'Users & Sheets', admin: true },
]

// What each page asks for when it opens (same paths and params as the pages, in the same
// order, so they land in the client cache). Fetched in the background after the first page.
const PAGE_REQUESTS = {
  sales: [['/sales/overview'], ['/sales/realisation'], ['/sales/mix'],
    ['/sales/dimension', { dim: 'route' }], ['/sales/top-customers'], ['/sales/route-productivity'], ['/sales/returns'],
    ['/sales/forecast', { horizon: '12', measure: 'net_sales' }], ['/sales/festivals'], ['/sales/elasticity'],
    ['/sales/call-list'], ['/sales/lapsed'], ['/sales/churn'], ['/sales/rfm', { months: '12' }], ['/sales/cross-sell']],
  receivables: [['/receivables/summary'], ['/receivables/collections'], ['/receivables/expected'],
    ['/receivables/days-to-pay'], ['/receivables/risk'], ['/receivables/priority'],
    ['/receivables/predicted-dates'], ['/receivables/credit']],
  payables: [['/payables/summary'], ['/payables/days-to-pay'], ['/payables/concentration'], ['/payables/schedule', { cash: '' }]],
  cash: [['/cash/forecast', { opening: '0', other: '0', scenario: 'last_year' }]],
  margin: [['/margin/spread'], ['/margin/orders'], ['/margin/supplier-rates'], ['/margin/buy-timing']],
  production: [['/production/volume', { days: '90' }], ['/production/loss', { days: '90' }],
    ['/production/vs-sales', { days: '90' }], ['/production/plan'], ['/production/packaging', { days: '90' }]],
  control: [['/control/rate-outliers'], ['/control/backdated'], ['/control/packing-loss']],
}

const fromHash = () => {
  const h = window.location.hash.replace('#', '')
  return PAGES.some((p) => p.id === h) || EXTRA.some((p) => p.id === h) ? h : 'sales'
}

/** Decides between the sign-in screens and the dashboard. */
export default function App() {
  const [user, setUser] = useState(null)
  const [checking, setChecking] = useState(!!getToken())
  const [resetLink, setResetLink] = useState(readResetLink())

  useEffect(() => {
    const onHash = () => setResetLink(readResetLink())
    const onExpired = () => setUser(null)
    window.addEventListener('hashchange', onHash)
    window.addEventListener('auth:expired', onExpired)
    if (getToken()) {
      fetchApi('/auth/me', { t: Date.now() })
        .then((r) => setUser(r.user))
        .catch(() => setToken(null))
        .finally(() => setChecking(false))
    }
    return () => {
      window.removeEventListener('hashchange', onHash)
      window.removeEventListener('auth:expired', onExpired)
    }
  }, [])

  const signedIn = (u) => {
    clearClientCache()
    setUser(u)
    if (!PAGES.some((p) => `#${p.id}` === window.location.hash)) window.location.hash = 'sales'
  }
  const signOut = () => {
    setToken(null)
    clearClientCache()
    setUser(null)
  }

  if (resetLink) return <ResetPassword link={resetLink} onSignedIn={(u) => { setResetLink(null); signedIn(u) }} />
  if (checking) return <div className="auth-wrap"><Loading /></div>
  if (!user) return <Login onSignedIn={signedIn} />
  return <Dashboard user={user} onSignOut={signOut} onUserChange={setUser} />
}

function refreshSummary(refresh) {
  const r = refresh && refresh.sales
  if (!r) return null
  return r.mode === 'delta' ? `${num(r.rows_fetched)} new/changed sales lines` : 'full reload'
}

function Dashboard({ user, onSignOut, onUserChange }) {
  const [page, setPage] = useState(fromHash())
  const [refreshKey, setRefreshKey] = useState(0)
  const [refreshing, setRefreshing] = useState(false)
  const [elapsed, setElapsed] = useState(0)
  const [metaTick, setMetaTick] = useState(0)
  const meta = useApi('/meta', { r: refreshKey, p: metaTick || undefined })
  useEffect(() => {
    const on = () => setPage(fromHash())
    window.addEventListener('hashchange', on)
    return () => window.removeEventListener('hashchange', on)
  }, [])
  const isAdmin = user.role === 'admin'
  const extras = EXTRA.filter((p) => !p.admin || isAdmin)
  const current = PAGES.find((p) => p.id === page) || extras.find((p) => p.id === page) || PAGES[0]

  // Once the server has data, quietly load the other pages so switching is instant.
  const loadedOnce = !!(meta.data && meta.data.loading && meta.data.loading.cycles > 0)
  const restored = meta.data && meta.data.restored && meta.data.restored.count > 0 ? meta.data.restored : null
  // After a restart the server answers at once with the figures saved by its previous run.
  const serverReady = loadedOnce || !!restored
  useEffect(() => {  // while the server is still loading after a restart, check again every 5 s
    if (!meta.data || loadedOnce || !meta.data.loading) return
    const t = setTimeout(() => setMetaTick((n) => n + 1), 5000)
    return () => clearTimeout(t)
  }, [meta.data, loadedOnce])
  const showedSaved = useRef(false)
  useEffect(() => {  // pages opened with saved figures switch to the fresh ones once they are in
    if (restored && !loadedOnce) showedSaved.current = true
    if (loadedOnce && showedSaved.current) {
      showedSaved.current = false
      clearClientCache()
      setRefreshKey((k) => k + 1)
    }
  }, [loadedOnce, restored])
  useEffect(() => {
    if (!serverReady) return
    const t = setTimeout(() => {
      const order = [page, ...Object.keys(PAGE_REQUESTS).filter((p) => p !== page)]
      prefetch(order.flatMap((p) => PAGE_REQUESTS[p] || []))
    }, 1500)  // let the open page's own requests go first
    return () => clearTimeout(t)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serverReady, refreshKey])

  // The server refreshes in the background while the current figures stay on screen;
  // the page switches to the new figures once the refresh is done.
  const refresh = async (full) => {
    setRefreshing(true)
    const t0 = Date.now()
    try {
      await fetchApi('/cache/clear', { t: t0, full: full ? 1 : undefined })
      for (let i = 0; i < 200; i++) {  // gives up after ~5 minutes and shows what the server has
        await wait(1500)
        setElapsed(Math.round((Date.now() - t0) / 1000))
        const r = await fetchApi('/refresh/status', { t: Date.now() })
        if (!r.status.running && !r.status.queued) break
      }
    } catch (e) { /* ignore: show whatever the server has */ }
    clearClientCache()
    setRefreshKey((k) => k + 1)
    setRefreshing(false)
    setElapsed(0)
  }
  const updated = refreshSummary(meta.data && meta.data.refresh)
  const startingUp = meta.data && meta.data.loading && meta.data.loading.running && !loadedOnce

  let body
  if (current.id === 'admin') body = <AdminPage me={user} />
  else if (current.id === 'account') body = <AccountPage me={user} onChanged={onUserChange} onSignOut={onSignOut} />
  else body = <current.Comp />

  return (
    <div className="app">
      <aside className="sidebar">
        <div className="brand">Damodara Oil Mill<span>KPI dashboard</span></div>
        <nav>
          {PAGES.map((p) => (
            <a key={p.id} href={`#${p.id}`} className={p.id === current.id ? 'active' : ''}>
              {p.label}<em>{p.items}</em>
            </a>
          ))}
          <div className="nav-sep" />
          {extras.map((p) => (
            <a key={p.id} href={`#${p.id}`} className={p.id === current.id ? 'active' : ''}>{p.label}</a>
          ))}
        </nav>
        <div className="side-foot">
          {meta.data && (
            <>
              <div>{meta.data.current_company}</div>
              <div>Data as of <b>{dt(meta.data.as_of)}</b></div>
              {updated && <div className="muted-dark">Last refresh: {updated}</div>}
              {meta.data.demo_mode && <div className="demo">Demo mode: Excel extract</div>}
            </>
          )}
          {meta.error && <div className="error small">API not reachable: {meta.error}</div>}
          <button className="refresh" onClick={() => refresh(false)} disabled={refreshing}
            title="Reads only new and recently changed entries from Tally">
            {refreshing ? `Refreshing… ${elapsed ? elapsed + ' s' : ''}` : 'Refresh data'}
          </button>
          {isAdmin && (
            <button className="refresh subtle" onClick={() => refresh(true)} disabled={refreshing}
              title="Re-reads all history (slower). Use if an old entry was edited in Tally.">
              Full reload
            </button>
          )}
          <div className="who">
            <span title={user.email}>{user.name || user.email}</span>
            <button className="link-dark" onClick={onSignOut}>Sign out</button>
          </div>
        </div>
      </aside>
      <main key={refreshKey}>
        <h1>{current.label}</h1>
        {startingUp && (restored
          ? <div className="info">Showing the figures saved at {dt(restored.saved_at)}. Newer entries from Tally appear in a few minutes.</div>
          : <div className="warn">The server has just started and is loading data from Tally. Pages fill in as soon as it is ready.</div>)}
        {body}
      </main>
    </div>
  )
}
