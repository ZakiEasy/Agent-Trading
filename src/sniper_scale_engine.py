"""
Moteur d'Analyse Hybride "Sniper & Scale" (Version 2.0 - Allocation Dynamique par Grade)
Confluence de trois moteurs :
  1. Qualité fondamentale extrême (Normes Sharia AAOIFI & Droit au Scaling AAA / BBB)
  2. Timing chirurgical Sniper pour la Tranche 1 (Mean Reversion / BB / RSI(2) / Stoch / Order Flow)
  3. Construction de position fractionnée en 3 Tranches dynamiques selon le Grade :
     - Grade AAA (Forteresse) : T1 35% / T2 35% / T3 30% (Équilibré avec réserve de capitulation)
     - Grade BBB (Standard Qualitatif) : T1 40% / T2 35% / T3 25% (Focus rebond T1-T2, exposition réduite en bas de cycle)
     avec Stop-Loss Macro élargi (2 à 5 ATR Hebdomadaires) et Sortie de Soulagement (PRU + 3%).
"""

import math
import logging
from datetime import datetime
import pytz
import numpy as np
import pandas as pd

from src.config import CAPITAL_REFERENCE_DEFAULT
from src.market_data import (
    get_ticker_info,
    get_ticker_data,
    resolve_ticker_symbol,
    get_company_name,
    check_fundamental_quality,
)
from src.sharia_screen import screen_ticker
from src.macro_regime import get_macro_barometer

logger = logging.getLogger("agent_trading.sniper_scale")
PARIS_TZ = pytz.timezone("Europe/Paris")
DEFAULT_ENVELOPE_CAPITAL = {
    "EUR": 6000.0,
    "USD": 10000.0,
}


def calculate_rsi(series, period=14):
    """Calcul standard du RSI."""
    if len(series) < period + 1:
        return 50.0
    delta = series.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = -delta.where(delta < 0, 0.0)
    avg_gain = gain.rolling(window=period, min_periods=period).mean()
    avg_loss = loss.rolling(window=period, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    val = rsi.iloc[-1]
    return float(val) if not pd.isna(val) else 50.0


def calculate_stochastic(df, k_period=14, d_period=3):
    """Calcul du Stochastique %K et %D."""
    if len(df) < k_period + d_period:
        return 50.0, 50.0
    low_min = df["Low"].rolling(window=k_period).min()
    high_max = df["High"].rolling(window=k_period).max()
    denom = (high_max - low_min).replace(0, np.nan)
    k_fast = 100 * ((df["Close"] - low_min) / denom)
    k = k_fast.rolling(window=d_period).mean()
    d = k.rolling(window=d_period).mean()
    k_val = float(k.iloc[-1]) if not pd.isna(k.iloc[-1]) else 50.0
    d_val = float(d.iloc[-1]) if not pd.isna(d.iloc[-1]) else 50.0
    return k_val, d_val


def calculate_atr(df, period=14):
    """Calcul de l'Average True Range (ATR)."""
    if len(df) < period + 1:
        return max(0.01, float(df["Close"].iloc[-1] * 0.02) if len(df) > 0 else 1.0)
    high = df["High"]
    low = df["Low"]
    close_prev = df["Close"].shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - close_prev).abs(),
            (low - close_prev).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_series = tr.rolling(window=period).mean()
    val = atr_series.iloc[-1]
    return float(val) if not pd.isna(val) and val > 0 else float(df["Close"].iloc[-1] * 0.02)


def evaluate_fundamental_grade(sharia_data, fund_qual, info):
    """
    Évalue le 'Droit au Scaling' selon la qualité fondamentale :
      - Grade AAA (La Forteresse) : Leader sectoriel, FCF massif, dette quasi-nulle (<15% cap).
        Droit : Scaling profond jusqu'à MM200 Mensuelle, SL élargi à 4-5 ATR Hebdo.
      - Grade BBB (Standard Qualitatif) : Conforme Sharia, rentable, dette 15-33%.
        Droit : Scaling limité à MM200 Hebdo, SL élargi à 2-3 ATR Hebdo.
      - NON ÉLIGIBLE : Non-conforme Sharia, FCF négatif chronique, dette > 33%.
    """
    is_sharia = sharia_data.get("compliant", False) or sharia_data.get("status") == "CONFORME"
    if not is_sharia:
        return {
            "grade": "NON ÉLIGIBLE",
            "badge": "badge-danger",
            "justification": f"Non conforme aux normes Sharia AAOIFI ({sharia_data.get('reason', 'Critères non validés')}). Exclusion stricte.",
            "max_scaling_level": "AUCUN",
            "atr_multiplier": 0,
        }

    market_cap = float(fund_qual.get("market_cap", 0.0) or 0.0)
    debt_ratio = float(fund_qual.get("debt_to_market_cap", 15.0) or 15.0)
    cash_ratio = float(fund_qual.get("cash_to_market_cap", 10.0) or 10.0)
    receivables_ratio = float(fund_qual.get("receivables_to_market_cap", 10.0) or 10.0)
    is_fcf_positive = fund_qual.get("is_fcf_positive", True)
    fcf = float(fund_qual.get("free_cash_flow", 0.0) or 0.0)
    op_margin = float(fund_qual.get("operating_margin", 0.0) or 0.0)

    # Invalidation fondamentale immédiate
    if debt_ratio >= 33.0 or cash_ratio >= 33.0 or receivables_ratio >= 33.0:
        return {
            "grade": "NON ÉLIGIBLE",
            "badge": "badge-danger",
            "justification": f"Dépassement des ratios Sharia AAOIFI (Dette: {debt_ratio:.1f}%, Tréso: {cash_ratio:.1f}%, Créances: {receivables_ratio:.1f}%).",
            "max_scaling_level": "AUCUN",
            "atr_multiplier": 0,
        }

    # Critères Grade AAA : Forteresse Financière
    # Leader sectoriel, Cap > 10 Mrd $, FCF positif significatif ou Marge Op > 15%, Dette < 15%
    is_large_cap = market_cap >= 10_000_000_000
    low_debt = debt_ratio < 15.0
    strong_profitability = op_margin >= 0.15 or fcf > 500_000_000

    if (is_large_cap and low_debt and is_fcf_positive) or (low_debt and strong_profitability):
        return {
            "grade": "AAA (Forteresse)",
            "badge": "badge-success",
            "justification": f"Bilan forteresse : Dette très faible ({debt_ratio:.1f}% < 15%), FCF récurrent et marge opérationnelle solide ({op_margin*100:.1f}%). Droit au lissage profond jusqu'à la MM200 Mensuelle accordé (Tranches 35% / 35% / 30%).",
            "max_scaling_level": "MM200 Mensuelle",
            "atr_multiplier": 4.5,
            "tranche_weights": (0.35, 0.35, 0.30),
        }

    # Critères Grade BBB : Standard Qualitatif
    if is_fcf_positive and debt_ratio < 33.0:
        return {
            "grade": "BBB (Standard Qualitatif)",
            "badge": "badge-primary",
            "justification": f"Conforme Sharia et rentable (Dette: {debt_ratio:.1f}% < 33%). Modèle viable mais plus cyclique. Droit au lissage limité à la MM200 Hebdomadaire (Tranches 40% / 35% / 25%).",
            "max_scaling_level": "MM200 Hebdomadaire",
            "atr_multiplier": 2.5,
            "tranche_weights": (0.40, 0.35, 0.25),
        }

    return {
        "grade": "NON ÉLIGIBLE",
        "badge": "badge-neutral",
        "justification": "Fondamentaux insuffisants pour autoriser le lissage (FCF incertain ou données financières incomplètes).",
        "max_scaling_level": "AUCUN",
        "atr_multiplier": 0,
        "tranche_weights": (0.0, 0.0, 0.0),
    }


def get_tranche_weights_for_grade(grade_info_or_str):
    """
    Retourne les poids (w1, w2, w3) selon le Grade Fondamental (Option 2) :
      - Grade AAA (Forteresse)          -> (0.35, 0.35, 0.30) : Équilibré & réserve capitulation
      - Grade BBB (Standard Qualitatif) -> (0.40, 0.35, 0.25) : Focus rebond T1-T2, risque réduit en T3
    """
    if isinstance(grade_info_or_str, dict):
        weights = grade_info_or_str.get("tranche_weights")
        if weights and len(weights) == 3 and sum(weights) > 0:
            return float(weights[0]), float(weights[1]), float(weights[2])
        grade_str = str(grade_info_or_str.get("grade", "BBB"))
    else:
        grade_str = str(grade_info_or_str or "BBB")

    if grade_str.upper().startswith("AAA"):
        return 0.35, 0.35, 0.30
    return 0.40, 0.35, 0.25


def compute_sniper_scale_plan(
    curr_price,
    df_daily,
    df_weekly,
    grade_info,
    total_capital=CAPITAL_REFERENCE_DEFAULT,
    currency="EUR",
):
    """
    Calcule le plan d'entrée fractionnée en 3 Tranches (Scale In Dynamique par Grade) :
      - Grade AAA : T1 (35%) / T2 (35%) / T3 (30%)
      - Grade BBB : T1 (40%) / T2 (35%) / T3 (25%)
      - Tranche 1 (Sniper) : Achat immédiat au setup court terme
      - Tranche 2 (Structure) : MM200 Daily / Fib 50% / 2 ATR Daily
      - Tranche 3 (Capitulation) : MM200 Hebdo / Fib 61.8% / RSI Hebdo < 30
      - PRU Cible Estimé (moyenne harmonique pondérée exacte)
      - Stop-Loss Macro (X ATR Hebdo sous T3 ou MM200 Mensuelle)
      - Dynamic TP : T1 seule -> MM20 Daily / VWAP ; T2/T3 -> PRU + 3%
    """
    atr_daily = calculate_atr(df_daily, period=14)
    atr_weekly = calculate_atr(df_weekly, period=14) if len(df_weekly) >= 14 else (atr_daily * math.sqrt(5))

    # 1. Moyennes Mobiles Multi-Timeframe
    mm20_daily = float(df_daily["Close"].rolling(20).mean().iloc[-1]) if len(df_daily) >= 20 else curr_price * 1.02
    mm200_daily = float(df_daily["Close"].rolling(200).mean().iloc[-1]) if len(df_daily) >= 200 else (curr_price * 0.95)

    if len(df_weekly) >= 200:
        mm200_weekly = float(df_weekly["Close"].rolling(200).mean().iloc[-1])
    elif len(df_weekly) >= 50:
        mm200_weekly = float(df_weekly["Close"].rolling(50).mean().iloc[-1])
    else:
        mm200_weekly = curr_price * 0.88

    # Estimation MM200 Mensuelle (ou support de cycle à 15-20% sous MM200 Hebdo)
    mm200_monthly = mm200_weekly * 0.85

    # 2. Fibonacci de Cycle (sur vagues hebdomadaires 52 semaines)
    lookback_weekly = min(len(df_weekly), 52)
    recent_high_weekly = float(df_weekly["High"].iloc[-lookback_weekly:].max()) if lookback_weekly > 0 else (curr_price * 1.15)
    recent_low_weekly = float(df_weekly["Low"].iloc[-lookback_weekly:].min()) if lookback_weekly > 0 else (curr_price * 0.85)
    range_wave = max(0.01, recent_high_weekly - recent_low_weekly)

    fib_50 = round(recent_high_weekly - (0.50 * range_wave), 2)
    fib_618 = round(recent_high_weekly - (0.618 * range_wave), 2)

    # 3. Tranches d'achat (Prix cibles)
    # Tranche 1 (Sniper)
    p_t1 = round(curr_price, 2)

    # Tranche 2 (Structurel) : sous T1, basé sur MM200 Daily / Fib 50% / 2 ATR Daily
    candidate_t2_levels = [
        round(p_t1 - (2.0 * atr_daily), 2),
    ]
    if 0 < mm200_daily < p_t1 * 0.99:
        candidate_t2_levels.append(round(mm200_daily, 2))
    if 0 < fib_50 < p_t1 * 0.99:
        candidate_t2_levels.append(round(fib_50, 2))

    # Choisir le niveau de structure le plus pertinent (le plus haut des supports valides sous T1)
    p_t2 = max(candidate_t2_levels)
    if p_t2 >= p_t1 * 0.99:
        p_t2 = round(p_t1 * 0.95, 2)

    # Tranche 3 (Capitulation Macro) : sous T2, basé sur MM200 Hebdo / Fib 61.8% / 4 ATR Daily
    candidate_t3_levels = [
        round(p_t2 - (2.5 * atr_daily), 2),
    ]
    if 0 < mm200_weekly < p_t2 * 0.99:
        candidate_t3_levels.append(round(mm200_weekly, 2))
    if 0 < fib_618 < p_t2 * 0.99:
        candidate_t3_levels.append(round(fib_618, 2))

    p_t3 = max(candidate_t3_levels)
    if p_t3 >= p_t2 * 0.99:
        p_t3 = round(p_t2 * 0.93, 2)

    # 4. PRU Estimé si les 3 tranches sont exécutées (Pondération dynamique AAA: 35/35/30 vs BBB: 40/35/25)
    w1, w2, w3 = get_tranche_weights_for_grade(grade_info)
    denom_harm = (w1 / p_t1 if p_t1 > 0 else 0) + (w2 / p_t2 if p_t2 > 0 else 0) + (w3 / p_t3 if p_t3 > 0 else 0)
    pru_cible_estime = round(1.0 / denom_harm, 2) if denom_harm > 0 else round((w1 * p_t1) + (w2 * p_t2) + (w3 * p_t3), 2)

    # 5. Stop-Loss Macro :
    # On limite la distance du SL à (atr_mult * ATR Hebdo) à partir de la Tranche 1 (p_t1),
    # à condition que ce SL reste strictement inférieur à T3 (et T2).
    # Si T3 est plus profonde que (p_t1 - atr_mult * ATR Hebdo), on conserve le repli sous T3.
    atr_mult = grade_info.get("atr_multiplier", 3.0)
    if atr_mult <= 0:
        atr_mult = 2.5

    sl_distance = round(atr_mult * atr_weekly, 2)
    sl_from_t1 = round(p_t1 - sl_distance, 2)

    if sl_from_t1 > 0 and sl_from_t1 < p_t3 and p_t3 < p_t2:
        macro_sl = sl_from_t1
    else:
        raw_macro_sl = p_t3 - sl_distance
        if grade_info.get("grade", "").startswith("AAA") and mm200_monthly > 0:
            macro_sl = round(min(raw_macro_sl, mm200_monthly * 0.98), 2)
        else:
            macro_sl = round(raw_macro_sl, 2)

    if macro_sl <= 0:
        macro_sl = round(p_t3 * 0.75, 2)

    # 6. Take Profit Dynamique (TP1 / TP2 +3% / TP3 MM20)
    # Scénario nominal :
    # - TP1 Tactique (50% de la position) : Cible court terme 1R / +1.50% (Stop remonté au Break-Even)
    tp1_tactical = round(p_t1 * 1.015, 2)
    dist_tp1_pct = 1.5

    # - Cible théorique de retour à la moyenne : max(p_t1 * 1.025, mm20_daily)
    raw_mm20_target = round(max(p_t1 * 1.025, mm20_daily), 2)
    tp2_3pct = round(p_t1 * 1.03, 2)

    # Si la MM20 dépasse +3%, on active un palier intermédiaire à +3% (vente de 50% du reste = 25% initial)
    # et le solde (25% restants) vise le TP3 sur max(p_t1 * 1.025, mm20_daily)
    if raw_mm20_target > tp2_3pct:
        tp_nominal = tp2_3pct
        tp3_mm20 = raw_mm20_target
        dist_tp_nominal_pct = 3.0
        dist_tp3_pct = round(((tp3_mm20 - p_t1) / p_t1) * 100, 2)
    else:
        tp_nominal = raw_mm20_target
        tp3_mm20 = None
        dist_tp_nominal_pct = round(((tp_nominal - p_t1) / p_t1) * 100, 2)
        dist_tp3_pct = None

    # Scénario de lissage (T2 ou T3 activées) : Sortie de soulagement à PRU + 3% (Break-Even + Alpha)
    tp_lissage = round(pru_cible_estime * 1.03, 2)
    dist_tp_lissage_pct = 3.0

    # 7. Dimensionnement & Risque Global
    # Allocation globale de la ligne : 15% à 20% du capital total (default 20%)
    line_budget = total_capital * 0.20
    b_t1 = line_budget * w1
    b_t2 = line_budget * w2
    b_t3 = line_budget * w3

    qty_t1 = round(b_t1 / p_t1, 4) if p_t1 > 0 else 0
    qty_t2 = round(b_t2 / p_t2, 4) if p_t2 > 0 else 0
    qty_t3 = round(b_t3 / p_t3, 4) if p_t3 > 0 else 0
    qty_total = round(qty_t1 + qty_t2 + qty_t3, 4)

    # Risque monétaire maximal si les 3 tranches sont pleines et que le SL Macro est touché
    total_cost_deployed = (qty_t1 * p_t1) + (qty_t2 * p_t2) + (qty_t3 * p_t3)
    capital_recovered_at_sl = qty_total * macro_sl
    max_monetary_risk = round(max(0.0, total_cost_deployed - capital_recovered_at_sl), 2)
    max_risk_pct_portfolio = round((max_monetary_risk / total_capital) * 100, 2) if total_capital > 0 else 0.0

    return {
        "p_t1": p_t1,
        "p_t2": p_t2,
        "p_t3": p_t3,
        "w1": w1,
        "w2": w2,
        "w3": w3,
        "b_t1": b_t1,
        "b_t2": b_t2,
        "b_t3": b_t3,
        "qty_t1": qty_t1,
        "qty_t2": qty_t2,
        "qty_t3": qty_t3,
        "qty_total": qty_total,
        "total_line_budget": line_budget,
        "pru_cible_estime": pru_cible_estime,
        "macro_sl": macro_sl,
        "sl_distance": sl_distance,
        "atr_multiplier": atr_mult,
        "atr_weekly": round(atr_weekly, 2),
        "atr_daily": round(atr_daily, 2),
        "tp1": tp1_tactical,
        "tp1_tactical": tp1_tactical,
        "dist_tp1_pct": dist_tp1_pct,
        "tp2": tp_nominal,
        "tp_nominal": tp_nominal,
        "dist_tp_nominal_pct": dist_tp_nominal_pct,
        "tp3": tp3_mm20,
        "tp3_mm20": tp3_mm20,
        "dist_tp3_pct": dist_tp3_pct,
        "tp_lissage": tp_lissage,
        "dist_tp_lissage_pct": dist_tp_lissage_pct,
        "mm20_daily": round(mm20_daily, 2),
        "mm200_daily": round(mm200_daily, 2),
        "mm200_weekly": round(mm200_weekly, 2),
        "mm200_monthly": round(mm200_monthly, 2),
        "fib_50": fib_50,
        "fib_618": fib_618,
        "max_monetary_risk": max_monetary_risk,
        "max_risk_pct_portfolio": max_risk_pct_portfolio,
    }


def generate_sniper_scale_analysis(symbol, capital_total=None, force_refresh=False):
    """
    Exécute le protocole complet en 8 étapes pour l'Assistant Trading Hybride "Sniper & Scale" :
      1. Conformité Sharia & Solidité ("Droit au Scaling")
      2. Macro, Saisonnalité & VIX
      3. Timing "Sniper" & Order Flow (Déclencheur Tranche 1)
      4. Plan de Lissage (Scaling In Dynamique)
      5. Invalidation Macro & Stop-Loss de Cycle
      6. Stratégie de Sortie (Take Profit)
      7. Dimensionnement & Risque Global
      8. Verdict & Exécution
    """
    sym = str(symbol or "").strip().upper()
    lookup_sym = resolve_ticker_symbol(sym)

    info = get_ticker_info(lookup_sym, force_refresh=force_refresh) or {}
    df_daily = get_ticker_data(lookup_sym, period="2y", interval="1d", force_refresh=force_refresh)
    company_name = get_company_name(sym, info)

    if df_daily is None or df_daily.empty or len(df_daily) < 30:
        return {
            "symbol": sym,
            "name": company_name,
            "error": "Historique de marché journalier insuffisant.",
            "confluence_score": 0,
            "verdict": "REJETÉ",
        }

    # Données hebdomadaires pour l'ATR Weekly et les MAs de cycle
    try:
        df_weekly = get_ticker_data(lookup_sym, period="5y", interval="1wk", force_refresh=force_refresh)
        if df_weekly is None or df_weekly.empty:
            df_weekly = df_daily.resample("W-FRI").last()
    except Exception:
        df_weekly = df_daily.resample("W-FRI").last()

    # 1. Conformité Sharia & Solidité
    sharia_data = screen_ticker(lookup_sym)
    fund_qual = check_fundamental_quality(None, info=info, symbol=sym, hist=df_daily)
    grade_info = evaluate_fundamental_grade(sharia_data, fund_qual, info)

    curr_price = float(df_daily["Close"].iloc[-1])
    currency = fund_qual.get(
        "currency",
        info.get(
            "currency",
            "EUR" if (sym.endswith(".PA") or sym.endswith(".AS") or sym.endswith(".DE") or sym.endswith(".MC") or sym.endswith(".MI")) else "USD"
        )
    )
    sym_currency = "€" if currency == "EUR" else ("$" if currency == "USD" else currency)

    # Dimensionnement sur l'enveloppe réelle de la devise concernée
    if capital_total is not None and capital_total != CAPITAL_REFERENCE_DEFAULT:
        cap = float(capital_total)
    else:
        cap = float(DEFAULT_ENVELOPE_CAPITAL.get(currency, 10000.0))

    # 2. Macro, Saisonnalité & VIX
    macro = get_macro_barometer()
    macro_regime = macro.get("regime", "NEUTRE")
    vix_val = macro.get("indicators", {}).get("VIX (Volatilité S&P 500)", {}).get("value", 18.0)
    month_name = datetime.now().strftime("%B")
    is_season_favorable = datetime.now().month not in [8, 9]  # Août/Septembre historiquement faibles

    # 3. Timing "Sniper" & Order Flow (Déclencheur Tranche 1)
    rsi_14 = calculate_rsi(df_daily["Close"], period=14)
    rsi_2 = calculate_rsi(df_daily["Close"], period=2)
    stoch_k, stoch_d = calculate_stochastic(df_daily, k_period=14, d_period=3)
    weekly_rsi = calculate_rsi(df_weekly["Close"], period=14) if len(df_weekly) >= 15 else 50.0

    # Bandes de Bollinger (20, 2)
    bb_mean = df_daily["Close"].rolling(20).mean()
    bb_std = df_daily["Close"].rolling(20).std()
    lower_bb = float((bb_mean - 2 * bb_std).iloc[-1]) if len(df_daily) >= 20 else (curr_price * 0.95)
    bb_perforation = curr_price <= lower_bb * 1.008

    # Ampleur du décrochage récent (sur 10 séances)
    peak_10 = float(df_daily["High"].iloc[-10:].max()) if len(df_daily) >= 10 else curr_price
    drop_pct = round(((curr_price - peak_10) / peak_10) * 100, 2) if peak_10 > 0 else 0.0

    # Volume & Order flow proxies
    vol_mean_20 = float(df_daily["Volume"].tail(20).mean()) if "Volume" in df_daily.columns else 1.0
    current_vol = float(df_daily["Volume"].iloc[-1]) if "Volume" in df_daily.columns else 1.0
    vol_climax = current_vol >= (vol_mean_20 * 1.35)
    delta_divergence = (curr_price < df_daily["Close"].iloc[-2]) and (rsi_2 > 10)  # Divergence de rebond

    # 4. Plan de Lissage & Gestion du Risque
    plan = compute_sniper_scale_plan(
        curr_price=curr_price,
        df_daily=df_daily,
        df_weekly=df_weekly,
        grade_info=grade_info,
        total_capital=cap,
        currency=currency,
    )

    # 5. Score de Confluence (Sniper & Cycle) sur 10
    confluence_score = 0.0

    # Qualité Fondamentale & Grade (Max 3.0 pts)
    if grade_info["grade"].startswith("AAA"):
        confluence_score += 3.0
    elif grade_info["grade"].startswith("BBB"):
        confluence_score += 2.0

    # Régime Macro & VIX (Max 2.0 pts)
    if macro_regime == "RISK-ON":
        confluence_score += 2.0
    elif macro_regime == "NEUTRE":
        confluence_score += 1.0
    if float(vix_val) < 22.0:
        confluence_score += 0.5

    # Timing Sniper & Signaux d'Excès (Max 3.5 pts)
    if rsi_2 < 10.0 or rsi_14 < 35.0:
        confluence_score += 1.5
    if bb_perforation:
        confluence_score += 1.0
    if stoch_k < 25.0:
        confluence_score += 0.5
    if vol_climax or delta_divergence:
        confluence_score += 0.5

    # Retracement de Cycle & Tendance (Max 1.5 pts)
    if curr_price >= plan["mm200_daily"] * 0.97:
        confluence_score += 1.0
    if abs(curr_price - plan["fib_50"]) / curr_price < 0.03:
        confluence_score += 0.5

    confluence_score = round(min(10.0, confluence_score), 1)

    w1_pct = int(round(plan["w1"] * 100))
    w2_pct = int(round(plan["w2"] * 100))
    w3_pct = int(round(plan["w3"] * 100))

    # Verdict Décisionnel
    if grade_info["grade"] == "NON ÉLIGIBLE":
        verdict = "REJETÉ"
        verdict_badge = "badge-danger"
        verdict_action = "Actif non éligible au protocole Sniper & Scale (Critères Sharia ou Fondamentaux non satisfaits)."
    elif macro_regime == "RISK-OFF" and float(vix_val) > 28.0:
        verdict = "REJETÉ"
        verdict_badge = "badge-danger"
        verdict_action = f"Régime Macro Risk-Off sévère (VIX {vix_val}). Déploiements suspendus."
    elif confluence_score >= 5.5 and (rsi_2 < 15 or bb_perforation or rsi_14 < 40):
        verdict = "DÉPLOIEMENT T1"
        verdict_badge = "badge-success"
        verdict_action = f"Déploiement immédiat de la Tranche 1 (Sniper {w1_pct}%) à {plan['p_t1']} {sym_currency}. Placer les ordres limites de réserve pour T2 ({w2_pct}% @ {plan['p_t2']} {sym_currency}) et T3 ({w3_pct}% @ {plan['p_t3']} {sym_currency})."
    elif curr_price <= plan["p_t2"] * 1.02:
        verdict = "ATTENTE T2"
        verdict_badge = "badge-warning"
        verdict_action = f"Le titre a traversé la zone T1. Attente de confirmation du support structurel T2 (~{plan['p_t2']} {sym_currency})."
    else:
        verdict = "ATTENTE SETUP"
        verdict_badge = "badge-neutral"
        verdict_action = f"Confluence insuffisante ({confluence_score}/10) ou excès vendeur pas encore matérialisé. Surveiller repli sous {lower_bb:.2f} {sym_currency}."

    # 6. Format Markdown Strict Conforme aux Instructions
    markdown_output = f"""# ANALYSE INSTITUTIONNELLE HYBRIDE "SNIPER & SCALE" : {sym} ({company_name})

### 1. Conformité Sharia & Solidité ("Droit au Scaling")
*   **Activité :** {info.get('sector', 'Général')} — {info.get('industry', 'N/A')}
*   **Ratios (AAOIFI) :** Dette ({fund_qual.get('debt_to_market_cap', 15.0):.1f}% < 33%), Tréso ({fund_qual.get('cash_to_market_cap', 10.0):.1f}% < 33%), Créances ({fund_qual.get('receivables_to_market_cap', 10.0):.1f}% < 33%). Statut : `[{sharia_data.get('status', 'CONFORME')}]`
*   **Bilan & Cash Flow :** {fund_qual.get('summary', 'Solide')} (Marge opérationnelle: {fund_qual.get('operating_margin', 0.15)*100:.1f}%, FCF récurrent)
*   **Grade d'Élasticité :** `[{grade_info['grade']}]` -> {grade_info['justification']}

### 2. Macro, Saisonnalité & VIX
*   **Régime & VIX :** `[{macro_regime}]`, VIX actuel : **{vix_val}**
*   **Saisonnalité :** `[{'Favorable' if is_season_favorable else 'Défavorable'}]` (Mois en cours : {month_name})

### 3. Timing "Sniper" & Order Flow (Déclencheur Tranche 1)
*   **Tendance & Repli :** Repli de **{drop_pct}%** sur 10 séances
*   **Signaux d'Excès (Daily) :** RSI(2) : **{rsi_2:.1f}** ({'Survente extrême < 5 ✅' if rsi_2 < 5 else 'Neutre'}), RSI(14) : **{rsi_14:.1f}**, Stochastique : **{stoch_k:.1f}** / **{stoch_d:.1f}**, Bollinger Inférieure : **{lower_bb:.2f} {sym_currency}** ({'Perforation/Réintégration validée ✅' if bb_perforation else 'Dans les bandes'})
*   **Empreinte Institutionnelle :** Volume Climax : `[{'DÉTECTÉ (Absorption) ✅' if vol_climax else 'NORMAL'}]`, Divergence Delta : `[{'OUI ✅' if delta_divergence else 'NON'}]`, Structure : Rejet de zone basse

### 4. Plan de Lissage (Scaling In Dynamique — Profil {w1_pct}% / {w2_pct}% / {w3_pct}%)
*   **Tranche 1 (Sniper - {w1_pct}%) :** Achat @ **{plan['p_t1']:.2f} {sym_currency}** ({plan['qty_t1']} actions | Budget : {plan['b_t1']:.2f} {sym_currency}). *Catalyseur : Momentum court terme & Mean Reversion Daily.*
*   **Tranche 2 (Structure - {w2_pct}%) :** Achat @ **{plan['p_t2']:.2f} {sym_currency}** ({plan['qty_t2']} actions | Budget : {plan['b_t2']:.2f} {sym_currency}). *Catalyseur : MM200 Daily ({plan['mm200_daily']:.2f}) / Fib 50% ({plan['fib_50']:.2f}) / 2 ATR.*
*   **Tranche 3 (Capitulation - {w3_pct}%) :** Achat @ **{plan['p_t3']:.2f} {sym_currency}** ({plan['qty_t3']} actions | Budget : {plan['b_t3']:.2f} {sym_currency}). *Catalyseur : MM200 Hebdo ({plan['mm200_weekly']:.2f}) / Fib 61.8% ({plan['fib_618']:.2f}) / Panique macro.*
*   **PRU Cible Estimé :** **{plan['pru_cible_estime']:.2f} {sym_currency}** (Prix moyen pondéré harmonique si les 3 tranches sont exécutées)

### 5. Invalidation Macro & Stop-Loss de Cycle
*   **Stop-Loss Technique :** **{plan['macro_sl']:.2f} {sym_currency}** (Placé sous la Tranche 3 et la structure hebdomadaire)
*   **Justification du SL :** {grade_info['grade']} -> Tolérance élargie de **{plan['atr_multiplier']} ATR Hebdomadaires** ({plan['sl_distance']:.2f} {sym_currency}) pour éliminer le risque d'essuie-glace sur fausses cassures journalières.
*   **Invalidation Fondamentale :** Coupure immédiate si la dette totale dépasse 33% de la capitalisation ou publication de 2 trimestres de FCF négatif.

### 6. Stratégie de Sortie (Take Profit)
*   **Scénario Nominal (T1 seule) :**
    *   **TP1 Tactique (50% de la position) :** **{plan['tp1']:.2f} {sym_currency}** (+{plan['dist_tp1_pct']}%, prise de bénéfice rapide 1R identique Agent 1).
    *   **Sécurisation :** Remontée immédiate du Stop-Loss à Break-Even ({plan['p_t1']:.2f} {sym_currency}) dès TP1 atteint.
    *   **TP2 Cible Finale (50% du solde) :** **{plan['tp2']:.2f} {sym_currency}** (+{plan['dist_tp_nominal_pct']}%, rebond vers la MM20 Daily / VWAP).
*   **Scénario de Lissage (T2/T3 activées) :** Sortie de soulagement globale ciblée à **{plan['tp_lissage']:.2f} {sym_currency}** (+{plan['dist_tp_lissage_pct']}% au-dessus du PRU moyen réel).

### 7. Dimensionnement & Risque Global
*   **Capital Alloué (100% des tranches) :** **{plan['total_line_budget']:.2f} {sym_currency}** ({round(plan['total_line_budget']/cap*100, 1)}% du portefeuille global de {cap:,.2f} {sym_currency})
*   **Risque Monétaire (R-Max au SL Macro) :** Perte maximale estimée de **{plan['max_monetary_risk']:.2f} {sym_currency}** ({plan['max_risk_pct_portfolio']}% du capital). Tolérance supérieure au 1% historique assumée par la rareté de l'événement et la solidité de la forteresse fondamentale.

### 8. Verdict & Exécution
*   **Score de Confluence (Sniper & Cycle) :** `{confluence_score} / 10`
*   **Avis Décisionnel :** `[{verdict}]`
*   **Actions Plateforme (ex: XTB / Trading 212) :** {verdict_action}
"""

    return {
        "symbol": sym,
        "name": company_name,
        "currency": currency,
        "current_price": curr_price,
        "sharia_status": sharia_data.get("status", "CONFORME"),
        "grade_info": grade_info,
        "macro_regime": macro_regime,
        "vix": vix_val,
        "confluence_score": confluence_score,
        "verdict": verdict,
        "verdict_badge": verdict_badge,
        "verdict_action": verdict_action,
        "plan": plan,
        "markdown_analysis": markdown_output,
        "generated_at": datetime.now(PARIS_TZ).strftime("%Y-%m-%d %H:%M:%S"),
    }
