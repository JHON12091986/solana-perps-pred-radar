import math
import os
import time
from typing import Literal

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

load_dotenv()

app = FastAPI(title="Solana Perps & Prediction Alpha Lab V2", version="0.2.0")

PRICE_CACHE: dict[str, tuple[float, float]] = {}
CACHE_TTL_SECONDS = 45.0
PM_AMM_PROGRAM_ID = "EvWE8LGzzyZRDASKLnLBy9qZRuL8iaJYiPf2mRZh75yV"


class PerpSimRequest(BaseModel):
    symbol: str = Field(default="SOL-PERP", min_length=1, max_length=30)
    side: Literal["long", "short"] = "long"
    entry_price: float = Field(..., gt=0)
    account_equity_usd: float = Field(..., gt=0)
    risk_pct: float = Field(default=2.0, gt=0, le=100)
    leverage: float = Field(default=5.0, ge=1.0, le=100.0)
    stop_loss_pct: float = Field(default=3.0, gt=0, le=95)
    target_move_pct: float = Field(default=8.0, gt=0, le=500)


class PredEdgeRequest(BaseModel):
    market_title: str = Field(default="SOL closes above target this week", min_length=1, max_length=140)
    market_price_yes: float = Field(..., gt=0.001, lt=0.999)
    estimated_prob_yes: float = Field(..., gt=0.001, lt=0.999)
    stake_usd: float = Field(default=250.0, gt=0)


class PmAmmSimRequest(BaseModel):
    curve_mode: Literal["dynamic", "static"] = "dynamic"
    base_liquidity_l0: float = Field(default=50000.0, gt=10.0)
    time_to_expiry_days: float = Field(default=7.0, gt=0.01, le=365.0)
    total_horizon_days: float = Field(default=14.0, gt=0.01, le=365.0)
    current_prob_yes: float = Field(default=0.45, gt=0.01, lt=0.99)
    trade_side: Literal["buy_yes", "buy_no"] = "buy_yes"
    trade_size_usd: float = Field(default=2500.0, gt=0.0)
    commit_yes_usdg: float = Field(default=600.0, ge=0.0)
    commit_no_usdg: float = Field(default=400.0, ge=0.0)


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _norm_pdf(z: float) -> float:
    return math.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)


async def fetch_spot_price(coin_id: str = "solana") -> dict:
    now = time.time()
    cached = PRICE_CACHE.get(coin_id)
    if cached and (now - cached[1]) < CACHE_TTL_SECONDS:
        return {"coin_id": coin_id, "price_usd": cached[0], "source": "cache"}

    api_key = os.getenv("CG_PRO_API_KEY", "").strip()
    base_url = os.getenv("CG_BASE_URL", "https://api.coingecko.com/api/v3").rstrip("/")
    headers = {"accept": "application/json"}
    if api_key and "pro-api.coingecko.com" in base_url:
        headers["x-cg-pro-api-key"] = api_key

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                f"{base_url}/simple/price",
                params={"ids": coin_id, "vs_currencies": "usd", "include_24hr_change": "true"},
                headers=headers,
            )
            resp.raise_for_status()
            data = resp.json()
            if coin_id in data and "usd" in data[coin_id]:
                price = float(data[coin_id]["usd"])
                change_24h = data[coin_id].get("usd_24h_change")
                PRICE_CACHE[coin_id] = (price, now)
                return {
                    "coin_id": coin_id,
                    "price_usd": round(price, 6),
                    "change_24h_pct": round(float(change_24h), 2) if change_24h is not None else None,
                    "source": "coingecko_live",
                }
    except Exception:
        pass

    fallback = {"solana": 67.5, "bitcoin": 54716.0, "ethereum": 1617.0}
    return {
        "coin_id": coin_id,
        "price_usd": fallback.get(coin_id, 67.5),
        "change_24h_pct": None,
        "source": "fallback_reference",
    }


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "service": "Solana Perps & Prediction Alpha Lab V2",
        "pm_amm_program_id": PM_AMM_PROGRAM_ID,
    }


@app.get("/api/market/spot")
async def market_spot(coin_id: str = Query(default="solana", min_length=2, max_length=40)):
    return await fetch_spot_price(coin_id.lower())


@app.post("/api/perps/simulate")
def simulate_perp(req: PerpSimRequest):
    risk_budget_usd = req.account_equity_usd * (req.risk_pct / 100.0)
    position_size_usd = risk_budget_usd / (req.stop_loss_pct / 100.0)
    margin_required_usd = position_size_usd / req.leverage
    units = position_size_usd / req.entry_price

    liq_move_pct = (1.0 / req.leverage) * 0.90 * 100.0
    if req.side == "long":
        stop_price = req.entry_price * (1.0 - req.stop_loss_pct / 100.0)
        liq_price = max(0.0, req.entry_price * (1.0 - liq_move_pct / 100.0))
        target_price = req.entry_price * (1.0 + req.target_move_pct / 100.0)
    else:
        stop_price = req.entry_price * (1.0 + req.stop_loss_pct / 100.0)
        liq_price = req.entry_price * (1.0 + liq_move_pct / 100.0)
        target_price = max(0.0, req.entry_price * (1.0 - req.target_move_pct / 100.0))

    target_pnl_usd = position_size_usd * (req.target_move_pct / 100.0)
    rr_ratio = req.target_move_pct / req.stop_loss_pct

    return {
        "symbol": req.symbol.upper(),
        "side": req.side,
        "risk_budget_usd": round(risk_budget_usd, 2),
        "position_size_usd": round(position_size_usd, 2),
        "margin_required_usd": round(margin_required_usd, 2),
        "units": round(units, 6),
        "stop_price": round(stop_price, 6),
        "target_price": round(target_price, 6),
        "estimated_liq_price": round(liq_price, 6),
        "estimated_target_pnl_usd": round(target_pnl_usd, 2),
        "risk_reward_ratio": round(rr_ratio, 2),
        "margin_warning": margin_required_usd > req.account_equity_usd,
    }


@app.post("/api/prediction/edge")
def prediction_edge(req: PredEdgeRequest):
    edge = req.estimated_prob_yes - req.market_price_yes
    implied_decimal_odds = 1.0 / req.market_price_yes
    expected_value_usd = req.stake_usd * ((req.estimated_prob_yes * implied_decimal_odds) - 1.0)
    b = implied_decimal_odds - 1.0
    full_kelly = max(0.0, ((b * req.estimated_prob_yes) - (1.0 - req.estimated_prob_yes)) / b) if b > 0 else 0.0
    quarter_kelly_pct = round(full_kelly * 0.25 * 100.0, 2)

    return {
        "market_title": req.market_title,
        "market_price_yes": req.market_price_yes,
        "estimated_prob_yes": req.estimated_prob_yes,
        "edge_pct": round(edge * 100.0, 2),
        "expected_value_usd": round(expected_value_usd, 2),
        "suggested_quarter_kelly_bankroll_pct": quarter_kelly_pct,
        "signal": "POSITIVE EDGE" if edge > 0.03 else ("NEUTRAL / WATCH" if edge >= -0.03 else "OVERPRICED YES"),
    }


@app.post("/api/prediction/pm-amm")
def simulate_pm_amm(req: PmAmmSimRequest):
    ratio_t = max(0.0, min(1.0, req.time_to_expiry_days / req.total_horizon_days))
    if req.curve_mode == "dynamic":
        effective_l = req.base_liquidity_l0 * math.sqrt(ratio_t)
    else:
        effective_l = req.base_liquidity_l0

    impact_ratio = req.trade_size_usd / max(effective_l, 1.0)
    z_impact = impact_ratio * 0.65
    gaussian_factor = _norm_cdf(z_impact) - 0.5 + (_norm_pdf(z_impact) * 0.25)

    if req.trade_side == "buy_yes":
        new_prob_yes = min(0.99, req.current_prob_yes + gaussian_factor * 0.35)
        avg_exec_price = min(0.99, (req.current_prob_yes + new_prob_yes) / 2.0)
        est_shares = req.trade_size_usd / max(avg_exec_price, 0.01)
        est_slippage_pct = round(abs(avg_exec_price - req.current_prob_yes) / max(req.current_prob_yes, 0.01) * 100.0, 2)
    else:
        prob_no_start = 1.0 - req.current_prob_yes
        new_prob_no = min(0.99, prob_no_start + gaussian_factor * 0.35)
        new_prob_yes = max(0.01, 1.0 - new_prob_no)
        avg_exec_no = min(0.99, (prob_no_start + new_prob_no) / 2.0)
        est_shares = req.trade_size_usd / max(avg_exec_no, 0.01)
        est_slippage_pct = round(abs(avg_exec_no - prob_no_start) / max(prob_no_start, 0.01) * 100.0, 2)

    total_commit = req.commit_yes_usdg + req.commit_no_usdg
    vault_ready = total_commit >= 10.0
    vault_init_prob_yes = round(req.commit_yes_usdg / total_commit, 4) if total_commit > 0 else None

    return {
        "pm_amm_program_id": PM_AMM_PROGRAM_ID,
        "curve_mode": req.curve_mode,
        "effective_liquidity_l": round(effective_l, 2),
        "initial_prob_yes": round(req.current_prob_yes, 4),
        "post_trade_prob_yes": round(new_prob_yes, 4),
        "estimated_shares": round(est_shares, 2),
        "estimated_slippage_pct": est_slippage_pct,
        "commitment_vault": {
            "total_committed_usdg": round(total_commit, 2),
            "meets_min_threshold_10_usdg": vault_ready,
            "bootstrap_initial_prob_yes": vault_init_prob_yes,
            "status": "READY TO LAUNCH POOL" if vault_ready else "REFUND 1:1 IF BELOW 10 USDG",
        },
    }


@app.get("/", response_class=HTMLResponse)
def index():
    return """<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Solana Perps & Prediction Alpha Lab V2</title>
  <style>
    body { font-family: Arial, sans-serif; background: #0b0f17; color: #e6edf3; margin: 0; padding: 24px; }
    .topbar { max-width: 1200px; margin: 0 auto 18px; display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(350px, 1fr)); gap: 20px; max-width: 1200px; margin: auto; }
    .card { background: #131b2b; border: 1px solid #24324d; border-radius: 12px; padding: 18px; }
    h1 { margin: 0; font-size: 24px; }
    .sub { color: #8b9bb4; font-size: 13px; margin-top: 4px; }
    .pill { background: #182742; border: 1px solid #2e4978; padding: 8px 12px; border-radius: 8px; font-size: 12px; }
    label { display: block; margin-top: 9px; font-size: 12px; color: #9fb0c7; }
    input, select { width: 100%; padding: 8px; margin-top: 4px; border-radius: 6px; border: 1px solid #2d3e5e; background: #0c121e; color: #fff; box-sizing: border-box; }
    button { margin-top: 12px; width: 100%; padding: 10px; border: 0; border-radius: 8px; background: #14f195; color: #07110d; font-weight: bold; cursor: pointer; }
    button.secondary { background: #223554; color: #e6edf3; margin-top: 0; width: auto; padding: 8px 12px; }
    pre { background: #090d16; padding: 12px; border-radius: 8px; overflow-x: auto; font-size: 12px; color: #9ef6c8; margin-top: 12px; }
  </style>
</head>
<body>
  <div class="topbar">
    <div>
      <h1>Solana Perps & Prediction Alpha Lab V2</h1>
      <div class="sub">Perps Risk Engine • Prediction EV & Kelly • PREDICT pm-AMM & Commitment Vault Simulator</div>
    </div>
    <div style="display:flex; gap:10px; align-items:center; flex-wrap:wrap;">
      <div class="pill" id="spot_badge">SOL Spot: cargando...</div>
      <button class="secondary" onclick="loadSpotAndApply(true)">Fetch Live SOL</button>
    </div>
  </div>

  <div class="grid">
    <div class="card">
      <h2>1. Perps Risk & Liquidation</h2>
      <label>Symbol <input id="p_symbol" value="SOL-PERP" /></label>
      <label>Side
        <select id="p_side">
          <option value="long">long</option>
          <option value="short">short</option>
        </select>
      </label>
      <label>Entry Price (USD) <input id="p_entry" type="number" step="any" value="67.50" /></label>
      <label>Account Equity (USD) <input id="p_equity" type="number" step="any" value="5000" /></label>
      <label>Risk % <input id="p_risk" type="number" step="any" value="2" /></label>
      <label>Leverage (x) <input id="p_lev" type="number" step="any" value="5" /></label>
      <label>Stop Loss % <input id="p_sl" type="number" step="any" value="3" /></label>
      <label>Target Move % <input id="p_tp" type="number" step="any" value="8" /></label>
      <button onclick="runPerp()">Simulate Perp Trade</button>
      <pre id="p_out">Listo para simular...</pre>
    </div>

    <div class="card">
      <h2>2. Prediction Market Edge & Kelly</h2>
      <label>Market <input id="m_title" value="SOL closes above $75 this week" /></label>
      <label>YES Market Price (0.01 - 0.99) <input id="m_price" type="number" step="0.01" value="0.42" /></label>
      <label>Your Estimated Prob YES (0.01 - 0.99) <input id="m_prob" type="number" step="0.01" value="0.54" /></label>
      <label>Stake (USD) <input id="m_stake" type="number" step="any" value="250" /></label>
      <button onclick="runPred()">Calculate Edge & EV</button>
      <pre id="m_out">Listo para calcular...</pre>
    </div>

    <div class="card">
      <h2>3. PREDICT pm-AMM & Vault</h2>
      <label>Curve Mode
        <select id="pm_mode">
          <option value="dynamic">dynamic (L_t decays toward expiry)</option>
          <option value="static">static (constant L)</option>
        </select>
      </label>
      <label>Base Liquidity L0 <input id="pm_l0" type="number" step="any" value="50000" /></label>
      <label>Time to Expiry (days) <input id="pm_tte" type="number" step="any" value="7" /></label>
      <label>Total Horizon (days) <input id="pm_hor" type="number" step="any" value="14" /></label>
      <label>Current Prob YES <input id="pm_prob" type="number" step="0.01" value="0.45" /></label>
      <label>Trade Side
        <select id="pm_side">
          <option value="buy_yes">buy_yes</option>
          <option value="buy_no">buy_no</option>
        </select>
      </label>
      <label>Trade Size (USD) <input id="pm_size" type="number" step="any" value="2500" /></label>
      <label>Vault Commit YES (USDG) <input id="pm_yes" type="number" step="any" value="600" /></label>
      <label>Vault Commit NO (USDG) <input id="pm_no" type="number" step="any" value="400" /></label>
      <button onclick="runPmAmm()">Simulate pm-AMM & Vault</button>
      <pre id="pm_out">Listo para simular pm-AMM...</pre>
    </div>
  </div>

  <script>
    async function loadSpotAndApply(applyEntry) {
      const badge = document.getElementById('spot_badge');
      try {
        const res = await fetch('/api/market/spot?coin_id=solana');
        const data = await res.json();
        const chg = data.change_24h_pct !== null && data.change_24h_pct !== undefined ? ` (${data.change_24h_pct}%)` : '';
        badge.textContent = `SOL Spot: $${data.price_usd}${chg} [${data.source}]`;
        if (applyEntry && data.price_usd) {
          document.getElementById('p_entry').value = data.price_usd;
          await runPerp();
        }
      } catch (err) {
        badge.textContent = 'SOL Spot: error al consultar';
      }
    }

    async function runPerp() {
      const payload = {
        symbol: document.getElementById('p_symbol').value,
        side: document.getElementById('p_side').value,
        entry_price: Number(document.getElementById('p_entry').value),
        account_equity_usd: Number(document.getElementById('p_equity').value),
        risk_pct: Number(document.getElementById('p_risk').value),
        leverage: Number(document.getElementById('p_lev').value),
        stop_loss_pct: Number(document.getElementById('p_sl').value),
        target_move_pct: Number(document.getElementById('p_tp').value)
      };
      const res = await fetch('/api/perps/simulate', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload)
      });
      document.getElementById('p_out').textContent = JSON.stringify(await res.json(), null, 2);
    }

    async function runPred() {
      const payload = {
        market_title: document.getElementById('m_title').value,
        market_price_yes: Number(document.getElementById('m_price').value),
        estimated_prob_yes: Number(document.getElementById('m_prob').value),
        stake_usd: Number(document.getElementById('m_stake').value)
      };
      const res = await fetch('/api/prediction/edge', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload)
      });
      document.getElementById('m_out').textContent = JSON.stringify(await res.json(), null, 2);
    }

    async function runPmAmm() {
      const payload = {
        curve_mode: document.getElementById('pm_mode').value,
        base_liquidity_l0: Number(document.getElementById('pm_l0').value),
        time_to_expiry_days: Number(document.getElementById('pm_tte').value),
        total_horizon_days: Number(document.getElementById('pm_hor').value),
        current_prob_yes: Number(document.getElementById('pm_prob').value),
        trade_side: document.getElementById('pm_side').value,
        trade_size_usd: Number(document.getElementById('pm_size').value),
        commit_yes_usdg: Number(document.getElementById('pm_yes').value),
        commit_no_usdg: Number(document.getElementById('pm_no').value)
      };
      const res = await fetch('/api/prediction/pm-amm', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload)
      });
      document.getElementById('pm_out').textContent = JSON.stringify(await res.json(), null, 2);
    }

    loadSpotAndApply(false);
    runPerp();
    runPred();
    runPmAmm();
  </script>
</body>
</html>"""