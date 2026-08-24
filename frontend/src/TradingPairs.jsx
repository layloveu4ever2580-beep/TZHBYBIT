import { useState } from 'react'

/**
 * Add and manage the USDT perpetual pairs the bot is allowed to trade, each
 * with its own leverage. Signals for symbols that are not listed are rejected.
 */
export default function TradingPairs({ symbols, defaultLeverage, api, onChange, onError }) {
  const [symbol, setSymbol] = useState('')
  const [leverage, setLeverage] = useState(String(defaultLeverage ?? 10))
  const [busy, setBusy] = useState(false)
  const [drafts, setDrafts] = useState({})

  const add = async () => {
    if (!symbol.trim()) return
    setBusy(true)
    try {
      const r = await api('/api/symbols', {
        method: 'POST',
        body: JSON.stringify({
          symbol: symbol.trim().toUpperCase(),
          leverage: Number(leverage),
        }),
      })
      setSymbol('')
      const applied = r.symbol.leverage
      onChange(
        r.clamped
          ? `${r.symbol.symbol} added at ${applied}x (clamped from ${leverage}x, exchange max ${r.symbol.max_leverage}x)`
          : `${r.symbol.symbol} added at ${applied}x`,
      )
    } catch (err) {
      onError(err.message)
    } finally {
      setBusy(false)
    }
  }

  const saveLeverage = async (row) => {
    const next = Number(drafts[row.symbol] ?? row.leverage)
    if (!(next > 0)) return
    try {
      const r = await api(`/api/symbols/${row.symbol}`, {
        method: 'PATCH',
        body: JSON.stringify({ leverage: next }),
      })
      setDrafts((d) => ({ ...d, [row.symbol]: undefined }))
      const applied = r.symbol.leverage
      onChange(
        applied === next
          ? `${row.symbol} applied on Bybit at ${applied}x`
          : `${row.symbol} clamped to ${applied}x (contract max ${r.symbol.max_leverage}x)`,
      )
    } catch (err) {
      onError(err.message)
    }
  }

  const toggle = async (row) => {
    try {
      await api(`/api/symbols/${row.symbol}`, {
        method: 'PATCH',
        body: JSON.stringify({ enabled: !row.enabled }),
      })
      onChange(`${row.symbol} ${row.enabled ? 'disabled' : 'enabled'}`)
    } catch (err) {
      onError(err.message)
    }
  }

  const remove = async (row) => {
    try {
      await api(`/api/symbols/${row.symbol}`, { method: 'DELETE' })
      onChange(`${row.symbol} removed`)
    } catch (err) {
      onError(err.message)
    }
  }

  return (
    <section className="card panel">
      <h2>🎀 Trading pairs</h2>
      <p className="hint">
        USDT perpetual futures only. Leverage is applied on Bybit the moment you save it,
        and clamped to the exchange maximum for that contract. Signals for symbols that
        are not listed here are rejected.
      </p>

      <div className="field-row">
        <div className="field">
          <label htmlFor="new-symbol">Symbol</label>
          <input
            id="new-symbol"
            placeholder="e.g. DOGEUSDT"
            value={symbol}
            disabled={busy}
            onChange={(e) => setSymbol(e.target.value.toUpperCase())}
            onKeyDown={(e) => e.key === 'Enter' && add()}
          />
        </div>
        <div className="field">
          <label htmlFor="new-leverage">Leverage (x)</label>
          <input
            id="new-leverage"
            type="number"
            min="1"
            max="150"
            step="1"
            value={leverage}
            disabled={busy}
            onChange={(e) => setLeverage(e.target.value)}
          />
        </div>
        <div className="field">
          <button
            className="primary"
            onClick={add}
            disabled={busy || !symbol.trim() || !(Number(leverage) >= 1)}
          >
            {busy ? 'Checking…' : 'Add pair'}
          </button>
        </div>
      </div>

      <div className="table-wrap" style={{ marginTop: 16 }}>
        <table className="pairs">
          <thead>
            <tr>
              <th>Symbol</th>
              <th>Leverage</th>
              <th>Exchange max</th>
              <th>Status</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {symbols.map((row) => {
              const draft = drafts[row.symbol]
              const overMax = row.max_leverage && row.leverage > row.max_leverage
              return (
                <tr key={row.symbol}>
                  <td>
                    <strong>{row.symbol}</strong>
                  </td>
                  <td className="num">
                    <div className="tp-edit">
                      <input
                        className="lev-input"
                        type="number"
                        min="1"
                        max={row.max_leverage || 150}
                        step="1"
                        value={draft ?? row.leverage}
                        aria-label={`Leverage for ${row.symbol}`}
                        onChange={(e) =>
                          setDrafts((d) => ({ ...d, [row.symbol]: e.target.value }))
                        }
                      />
                      {/* Always available: re-saving the same value re-applies it
                          on Bybit, which is how a drifted account gets resynced. */}
                      <button
                        className="primary tiny"
                        onClick={() => saveLeverage(row)}
                        title={`Apply ${draft ?? row.leverage}x on Bybit`}
                      >
                        Apply
                      </button>
                    </div>
                  </td>
                  <td className="num">
                    {row.max_leverage ? (
                      <span className={overMax ? 'neg' : 'muted'}>
                        {row.max_leverage}x{overMax ? ' — over limit' : ''}
                      </span>
                    ) : (
                      <span className="muted">—</span>
                    )}
                  </td>
                  <td>
                    <span className={`badge ${row.enabled ? 'on' : 'off'}`}>
                      {row.enabled ? 'trading' : 'paused'}
                    </span>
                  </td>
                  <td>
                    <div className="tp-edit">
                      <button className="tiny" onClick={() => toggle(row)}>
                        {row.enabled ? 'Pause' : 'Resume'}
                      </button>
                      <button className="tiny danger" onClick={() => remove(row)}>
                        Remove
                      </button>
                    </div>
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      {symbols.length === 0 && (
        <div className="empty">No pairs yet. Add one above before sending signals.</div>
      )}
    </section>
  )
}
