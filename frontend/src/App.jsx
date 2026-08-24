import { useCallback, useEffect, useMemo, useState } from 'react'
import TradingPairs from './TradingPairs.jsx'

const REFRESH_MS = 5_000
const STATUSES = ['queued', 'pending', 'open', 'closed', 'cancelled', 'failed']

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  })
  const body = await res.json().catch(() => ({}))
  if (!res.ok) throw new Error(body.error || `Request failed (${res.status})`)
  return body
}

const money = (value, digits = 2) =>
  value === null || value === undefined || value === ''
    ? '—'
    : Number(value).toLocaleString(undefined, {
        minimumFractionDigits: digits,
        maximumFractionDigits: digits,
      })

const price = (value) =>
  value === null || value === undefined || value === ''
    ? '—'
    : Number(value).toLocaleString(undefined, { maximumFractionDigits: 8 })

const localTime = (iso) => (iso ? new Date(iso).toLocaleTimeString() : '—')

function Pnl({ value }) {
  if (value === null || value === undefined) return <span>—</span>
  const n = Number(value)
  return (
    <span className={n > 0 ? 'pos' : n < 0 ? 'neg' : ''}>
      {n > 0 ? '+' : ''}
      {money(n)}
    </span>
  )
}

function ExitLegs({ trade }) {
  if (trade.status !== 'open') return <span className="muted">—</span>
  const tp = Boolean(trade.tp_order_id)
  const sl = Boolean(trade.sl_order_id)
  return (
    <span>
      <span className={tp ? 'pos' : 'neg'}>{tp ? 'TP' : 'TP!'}</span>
      {' / '}
      <span className={sl ? 'pos' : 'neg'}>{sl ? 'SL' : 'SL!'}</span>
    </span>
  )
}

function TargetProfitCell({ trade, onSave }) {
  const [editing, setEditing] = useState(false)
  const [value, setValue] = useState(trade.target_profit ?? '')
  const [busy, setBusy] = useState(false)

  if (trade.status !== 'open') return <span>{money(trade.target_profit)}</span>

  if (!editing) {
    return (
      <div className="tp-edit">
        <span>{money(trade.target_profit)}</span>
        <button
          className="tiny"
          onClick={() => {
            setValue(trade.target_profit ?? '')
            setEditing(true)
          }}
          aria-label={`Edit target profit for trade ${trade.id}`}
        >
          Edit
        </button>
      </div>
    )
  }

  const save = async () => {
    setBusy(true)
    try {
      await onSave(trade.id, Number(value))
      setEditing(false)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="tp-edit">
      <input
        type="number"
        min="0.01"
        step="0.01"
        value={value}
        disabled={busy}
        onChange={(e) => setValue(e.target.value)}
        aria-label="Target profit in USDT"
      />
      <button className="primary tiny" onClick={save} disabled={busy || !(Number(value) > 0)}>
        Save
      </button>
      <button className="tiny" onClick={() => setEditing(false)} disabled={busy}>
        Cancel
      </button>
    </div>
  )
}

export default function App() {
  const [theme, setTheme] = useState(
    () =>
      localStorage.getItem('theme') ||
      (window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'),
  )
  const [trades, setTrades] = useState([])
  const [stats, setStats] = useState(null)
  const [settings, setSettings] = useState(null)
  const [symbols, setSymbols] = useState([])
  const [defaultLeverage, setDefaultLeverage] = useState(10)
  const [health, setHealth] = useState(null)
  const [targetProfit, setTargetProfit] = useState('')
  const [filter, setFilter] = useState('all')
  // Action failures stay until dismissed. Poll failures live separately so the
  // background refresh can never wipe out the reason an action failed.
  const [error, setError] = useState(null)
  const [connError, setConnError] = useState(null)
  const [notice, setNotice] = useState(null)
  const [syncing, setSyncing] = useState(false)

  useEffect(() => {
    document.documentElement.dataset.theme = theme
    localStorage.setItem('theme', theme)
  }, [theme])

  const load = useCallback(async () => {
    try {
      const [tradeData, settingsData, symbolData, healthData] = await Promise.all([
        api('/api/trades'),
        api('/api/settings'),
        api('/api/symbols'),
        api('/health'),
      ])
      setTrades(tradeData.trades || [])
      setStats(tradeData.stats || null)
      setSettings(settingsData)
      setSymbols(symbolData.symbols || [])
      setDefaultLeverage(symbolData.default_leverage ?? 10)
      setHealth(healthData)
      // Seed the input once; never overwrite what the user is typing.
      setTargetProfit((current) =>
        current === '' ? String(settingsData.target_profit ?? '') : current,
      )
      setConnError(null)
    } catch (err) {
      setConnError(err.message)
    }
  }, [])

  useEffect(() => {
    load()
    const id = setInterval(load, REFRESH_MS)
    return () => clearInterval(id)
  }, [load])

  const saveSettings = async (updates) => {
    try {
      setSettings(
        await api('/api/settings', { method: 'POST', body: JSON.stringify(updates) }),
      )
      setNotice('Saved')
      setError(null)
    } catch (err) {
      setError(err.message)
    }
  }

  const afterPairChange = async (message) => {
    setNotice(message)
    setError(null)
    await load()
  }

  const sync = async () => {
    setSyncing(true)
    try {
      const r = await api('/api/sync-trades', { method: 'POST' })
      setNotice(
        `Sync: ${r.filled} filled, ${r.closed} closed, ${r.cancelled} cancelled, ` +
          `${r.imported} imported, ${r.repaired} repaired`,
      )
      setError(null)
      await load()
    } catch (err) {
      setError(err.message)
    } finally {
      setSyncing(false)
    }
  }

  const updateTargetProfit = async (id, value) => {
    try {
      await api(`/api/trades/${id}/target-profit`, {
        method: 'PATCH',
        body: JSON.stringify({ target_profit: value }),
      })
      setNotice(`Trade ${id} TP moved`)
      setError(null)
      await load()
    } catch (err) {
      setError(err.message)
    }
  }

  const visible = useMemo(
    () => (filter === 'all' ? trades : trades.filter((t) => t.status === filter)),
    [trades, filter],
  )

  const netPnl = (stats?.realized_pnl ?? 0) + (stats?.unrealized_pnl ?? 0)
  const missingLegs = trades.filter(
    (t) => t.status === 'open' && (!t.tp_order_id || !t.sl_order_id),
  )

  return (
    <div className="app">
      <header className="topbar">
        <div>
          <h1>🌸 Bybit Money Management Bot ✨</h1>
          <div className="sub">
            {health
              ? `${health.testnet ? 'Testnet' : 'Mainnet'} · API ${
                  health.credentials_configured ? 'connected' : 'missing keys'
                } · webhook ${
                  health.webhook_authenticated ? 'secured' : 'open'
                } · queue ${health.queue_depth}`
              : 'Connecting…'}
          </div>
        </div>
        <div className="actions">
          <button onClick={sync} disabled={syncing}>
            {syncing ? 'Syncing…' : 'Sync now'}
          </button>
          <button onClick={load}>Refresh</button>
          <button
            onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')}
            aria-label="Toggle colour theme"
          >
            {theme === 'dark' ? '☀️ Day' : '🌙 Night'}
          </button>
        </div>
      </header>

      {health && !health.webhook_authenticated && (
        <div className="banner">
          WEBHOOK_SECRET is not set — anyone who can reach <code>/webhook</code> can open
          live positions.
        </div>
      )}
      {missingLegs.length > 0 && (
        <div className="banner error">
          {missingLegs.length} open trade(s) missing a TP or SL order (ids{' '}
          {missingLegs.map((t) => t.id).join(', ')}). The monitor retries every pass.
        </div>
      )}
      {connError && <div className="banner error">Connection: {connError}</div>}
      {error && (
        <div className="banner error dismissible">
          <span>{error}</span>
          <button className="tiny" onClick={() => setError(null)} aria-label="Dismiss error">
            ✕
          </button>
        </div>
      )}
      {notice && !error && (
        <div className="banner ok dismissible">
          <span>{notice}</span>
          <button className="tiny" onClick={() => setNotice(null)} aria-label="Dismiss message">
            ✕
          </button>
        </div>
      )}

      <section className="grid">
        <div className="card stat yellow">
          <div className="label">Net PnL</div>
          <div className="value">
            <Pnl value={netPnl} />
          </div>
        </div>
        <div className="card stat hotpink">
          <div className="label">Realized</div>
          <div className="value">
            <Pnl value={stats?.realized_pnl} />
          </div>
        </div>
        <div className="card stat blue">
          <div className="label">Unrealized</div>
          <div className="value">
            <Pnl value={stats?.unrealized_pnl} />
          </div>
        </div>
        <div className="card stat purple">
          <div className="label">Resting / Open</div>
          <div className="value">{stats ? `${stats.pending} / ${stats.open}` : '—'}</div>
        </div>
        <div className="card stat green">
          <div className="label">Win rate</div>
          <div className="value">
            {stats?.win_rate === null || stats?.win_rate === undefined
              ? '—'
              : `${stats.win_rate}%`}
          </div>
        </div>
        <div className="card stat orange">
          <div className="label">Cancelled / Failed</div>
          <div className="value">
            {stats ? `${stats.cancelled} / ${stats.failed}` : '—'}
          </div>
        </div>
      </section>

      <section className="card panel">
        <h2>🌸 Take profit</h2>
        <p className="hint">
          Sets position size for every trade placed afterwards: quantity = take profit ÷
          distance from the entry to the TP price. The take profit and stop loss prices
          themselves come from TradingView.
        </p>
        <div className="field-row">
          <div className="field">
            <label htmlFor="target-profit">Take profit per trade (USDT)</label>
            <input
              id="target-profit"
              type="number"
              min="0.01"
              step="0.01"
              value={targetProfit}
              onChange={(e) => setTargetProfit(e.target.value)}
            />
          </div>
          <div className="field">
            <button
              className="primary"
              onClick={() => saveSettings({ target_profit: Number(targetProfit) })}
              disabled={!(Number(targetProfit) > 0)}
            >
              Save take profit
            </button>
          </div>
        </div>
      </section>

      <TradingPairs
        symbols={symbols}
        defaultLeverage={defaultLeverage}
        api={api}
        onChange={afterPairChange}
        onError={setError}
      />

      <section className="card panel">
        <h2>💜 Bot controls</h2>
        <div className="field-row">
          <div className="field">
            <label htmlFor="trading-enabled">Trading</label>
            <div className="toggle">
              <input
                id="trading-enabled"
                type="checkbox"
                checked={Boolean(settings?.trading_enabled)}
                onChange={(e) => saveSettings({ trading_enabled: e.target.checked })}
              />
              <span>{settings?.trading_enabled ? 'Enabled' : 'Paused'}</span>
            </div>
          </div>
          <div className="field">
            <label htmlFor="max-concurrent">Max open trades per symbol</label>
            <input
              id="max-concurrent"
              type="number"
              min="1"
              max="10"
              step="1"
              value={settings?.max_concurrent_per_symbol ?? ''}
              onChange={(e) =>
                saveSettings({ max_concurrent_per_symbol: Number(e.target.value) })
              }
            />
          </div>
          <div className="field">
            <label htmlFor="status-filter">Filter trades</label>
            <select
              id="status-filter"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
            >
              <option value="all">All</option>
              {STATUSES.map((s) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </select>
          </div>
        </div>
      </section>

      <section className="card panel">
        <h2>🩵 Trades ({visible.length})</h2>
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>ID</th>
                <th>Signal</th>
                <th>Time</th>
                <th>Symbol</th>
                <th>Side</th>
                <th>Status</th>
                <th>Qty</th>
                <th>Limit</th>
                <th>Fill</th>
                <th>TP</th>
                <th>SL</th>
                <th>Lev</th>
                <th>Exits</th>
                <th>Target</th>
                <th>PnL</th>
                <th>Detail</th>
              </tr>
            </thead>
            <tbody>
              {visible.map((trade) => (
                <tr key={trade.id}>
                  <td className="num">{trade.id}</td>
                  <td className="muted">{trade.signal_id || '—'}</td>
                  <td>{localTime(trade.created_at)}</td>
                  <td>
                    <strong>{trade.symbol}</strong>
                  </td>
                  <td>
                    <span className={`badge ${trade.side.toLowerCase()}`}>
                      {trade.side}
                    </span>
                  </td>
                  <td>
                    <span className={`badge ${trade.status}`}>{trade.status}</span>
                  </td>
                  <td className="num">{price(trade.filled_qty ?? trade.qty)}</td>
                  <td className="num">{price(trade.limit_price)}</td>
                  <td className="num">{price(trade.entry_price)}</td>
                  <td className="num pos">{price(trade.tp_price)}</td>
                  <td className="num neg">{price(trade.sl_price)}</td>
                  <td className="num">{trade.leverage ? `${trade.leverage}x` : '—'}</td>
                  <td>
                    <ExitLegs trade={trade} />
                  </td>
                  <td className="num">
                    <TargetProfitCell trade={trade} onSave={updateTargetProfit} />
                  </td>
                  <td className="num">
                    <Pnl
                      value={
                        trade.status === 'open'
                          ? trade.unrealized_pnl
                          : trade.realized_pnl
                      }
                    />
                  </td>
                  <td className={trade.error ? 'error-text' : 'muted'}>
                    {trade.error || trade.close_reason || trade.source}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {visible.length === 0 && (
          <div className="empty">No trades yet. Waiting for TradingView webhooks 💗</div>
        )}
      </section>
    </div>
  )
}
