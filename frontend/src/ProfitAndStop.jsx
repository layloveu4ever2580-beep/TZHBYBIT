import { useState } from 'react'

const MODES = [
  { value: 'webhook', label: 'Use the SL from TradingView' },
  { value: 'risk_reward', label: 'Auto: keep a reward : risk ratio' },
  { value: 'fixed_loss', label: 'Auto: fixed loss per trade' },
]

const money = (v, d = 2) =>
  v === null || v === undefined ? '—' : Number(v).toFixed(d)

/**
 * Take profit amount drives position size. When an auto stop-loss mode is
 * selected, the stop price for every later trade is derived from that same
 * take profit rather than taken from the webhook.
 */
export default function ProfitAndStop({ settings, symbols, api, onSave, onError }) {
  const [targetProfit, setTargetProfit] = useState(String(settings.target_profit ?? ''))
  const [riskReward, setRiskReward] = useState(String(settings.risk_reward ?? '2'))
  const [maxLoss, setMaxLoss] = useState(String(settings.max_loss ?? '5'))
  const [previewSymbol, setPreviewSymbol] = useState(symbols[0]?.symbol ?? 'BTCUSDT')
  const [previewPct, setPreviewPct] = useState('1')
  const [preview, setPreview] = useState(null)
  const [busy, setBusy] = useState(false)

  const mode = settings.sl_mode ?? 'webhook'

  const runPreview = async () => {
    setBusy(true)
    try {
      setPreview(
        await api('/api/preview-stop-loss', {
          method: 'POST',
          body: JSON.stringify({
            symbol: previewSymbol,
            side: 'Buy',
            tp_distance_pct: Number(previewPct),
          }),
        }),
      )
    } catch (err) {
      onError(err.message)
      setPreview(null)
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="card panel">
      <h2>🌸 Take profit &amp; stop loss</h2>
      <p className="hint">
        The take profit amount sets position size: quantity = target profit ÷ distance to
        the TP price. Pick an auto stop-loss mode and the bot works the stop price out
        from that same take profit for every trade placed afterwards, ignoring the SL in
        the webhook.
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
            onClick={() => onSave({ target_profit: Number(targetProfit) })}
            disabled={!(Number(targetProfit) > 0)}
          >
            Save take profit
          </button>
        </div>
      </div>

      <div className="field-row" style={{ marginTop: 14 }}>
        <div className="field">
          <label htmlFor="sl-mode">Stop loss source</label>
          <select
            id="sl-mode"
            value={mode}
            onChange={(e) => onSave({ sl_mode: e.target.value })}
          >
            {MODES.map((m) => (
              <option key={m.value} value={m.value}>
                {m.label}
              </option>
            ))}
          </select>
        </div>

        {mode === 'risk_reward' && (
          <>
            <div className="field">
              <label htmlFor="risk-reward">Reward : risk (1 : n)</label>
              <input
                id="risk-reward"
                type="number"
                min="0.1"
                step="0.1"
                value={riskReward}
                onChange={(e) => setRiskReward(e.target.value)}
              />
            </div>
            <div className="field">
              <button
                className="primary"
                onClick={() => onSave({ risk_reward: Number(riskReward) })}
                disabled={!(Number(riskReward) > 0)}
              >
                Save ratio
              </button>
            </div>
          </>
        )}

        {mode === 'fixed_loss' && (
          <>
            <div className="field">
              <label htmlFor="max-loss">Loss per trade (USDT)</label>
              <input
                id="max-loss"
                type="number"
                min="0.01"
                step="0.01"
                value={maxLoss}
                onChange={(e) => setMaxLoss(e.target.value)}
              />
            </div>
            <div className="field">
              <button
                className="primary"
                onClick={() => onSave({ max_loss: Number(maxLoss) })}
                disabled={!(Number(maxLoss) > 0)}
              >
                Save loss cap
              </button>
            </div>
          </>
        )}
      </div>

      {mode !== 'webhook' && (
        <>
          <p className="hint" style={{ marginTop: 14, marginBottom: 8 }}>
            Preview where the stop would land right now, at live prices. Nothing is
            ordered.
          </p>
          <div className="field-row">
            <div className="field">
              <label htmlFor="preview-symbol">Pair</label>
              <select
                id="preview-symbol"
                value={previewSymbol}
                onChange={(e) => setPreviewSymbol(e.target.value)}
              >
                {symbols.map((s) => (
                  <option key={s.symbol} value={s.symbol}>
                    {s.symbol}
                  </option>
                ))}
              </select>
            </div>
            <div className="field">
              <label htmlFor="preview-pct">TP distance (% from price)</label>
              <input
                id="preview-pct"
                type="number"
                min="0.01"
                step="0.1"
                value={previewPct}
                onChange={(e) => setPreviewPct(e.target.value)}
              />
            </div>
            <div className="field">
              <button onClick={runPreview} disabled={busy || !previewSymbol}>
                {busy ? 'Checking…' : 'Preview'}
              </button>
            </div>
          </div>

          {preview && (
            <div className="preview">
              <div className="preview-grid">
                <div>
                  <span>Entry</span>
                  <strong>{money(preview.entry, 6)}</strong>
                </div>
                <div>
                  <span>Take profit</span>
                  <strong className="pos">{money(preview.tp, 6)}</strong>
                </div>
                <div>
                  <span>Stop loss</span>
                  <strong className="neg">{money(preview.sl, 6)}</strong>
                </div>
                <div>
                  <span>Quantity</span>
                  <strong>{preview.qty}</strong>
                </div>
                <div>
                  <span>Leverage</span>
                  <strong>{preview.leverage}x</strong>
                </div>
                <div>
                  <span>Margin</span>
                  <strong>{money(preview.margin)}</strong>
                </div>
                <div>
                  <span>If TP hits</span>
                  <strong className="pos">+{money(preview.expected_profit)}</strong>
                </div>
                <div>
                  <span>If SL hits</span>
                  <strong className="neg">-{money(preview.expected_loss)}</strong>
                </div>
              </div>
              <p className="hint" style={{ margin: '10px 0 0' }}>
                Stop derived from: {preview.sl_source}
              </p>
            </div>
          )}
        </>
      )}
    </section>
  )
}
