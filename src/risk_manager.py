import math
from src.config import (
    CAPITAL_REFERENCE_DEFAULT,
    R_MAX_PCT_STANDARD,
    R_MAX_PCT_REDUCED,
    MAX_ALLOCATION_PER_LINE_PCT,
    MIN_CASH_RESERVE_PCT,
    MAX_SECTOR_POSITIONS,
    MAX_SIMULTANEOUS_POSITIONS,
    WEEKLY_DRAWDOWN_LIMIT_PCT,
    TARGET_TP1_DEFAULT,
    TARGET_TP2_DEFAULT,
    HOLDING_PERIOD_DAYS,
    HOLDING_PERIOD_MIN_DAYS,
    HOLDING_PERIOD_MAX_DAYS,
)


def calculate_trade_sizing(
    capital_total=CAPITAL_REFERENCE_DEFAULT,
    entry_price=0.0,
    stop_loss_price=0.0,
    macro_regime="RÉGIME RISK-ON (Favorable)",
    is_drawdown_circuit_breaker=False,
    tp1_pct=TARGET_TP1_DEFAULT,
    tp2_pct=TARGET_TP2_DEFAULT,
):
    """
    Calcule le dimensionnement exact du trade selon le Principe du R-Max (Section 6.B).
    Formule :
      Distance Stop-Loss (%) = (Prix Entrée - Prix Stop-Loss) / Prix Entrée
      R-Max (€) = Capital Total * (1.0% en Risk-On, 0.5% en Neutre/Vigilance ou Drawdown)
      Allocation Nominale (€) = min( R-Max (€) / Distance Stop-Loss (%), 0.25 * Capital Total )
    """
    if entry_price <= 0:
        return {
            "shares_to_buy": 0,
            "shares_to_buy_float": 0.0,
            "suggested_nominal": 0.0,
            "r_max_amount": 0.0,
            "r_max_pct": 0.0,
            "stop_distance_pct": 0.0,
            "entry_price": 0.0,
            "stop_loss_price": 0.0,
            "take_profit_1_price": 0.0,
            "take_profit_2_price": 0.0,
            "error": "Prix d'entrée nul ou invalide.",
        }
    if stop_loss_price >= entry_price or stop_loss_price <= 0:
        stop_loss_price = entry_price * 0.97

    # 1. Distance au Stop-Loss
    stop_distance_pct = (entry_price - stop_loss_price) / entry_price
    if stop_distance_pct <= 0:
        stop_distance_pct = 0.03

    # 2. Détermination du taux R-Max selon le régime macro et l'état de drawdown
    if "RISK-OFF" in macro_regime.upper():
        r_max_pct = 0.0
    elif (
        is_drawdown_circuit_breaker
        or "NEUTRE" in macro_regime.upper()
        or "VIGILANCE" in macro_regime.upper()
        or "CONTRARIENNE" in macro_regime.upper()
    ):
        r_max_pct = R_MAX_PCT_REDUCED  # 0.5%
    else:
        r_max_pct = R_MAX_PCT_STANDARD  # 1.0%

    r_max_amount = capital_total * r_max_pct

    # 3. Allocation Nominale Théorique & Plafond de 25% par ligne
    max_line_nominal = capital_total * MAX_ALLOCATION_PER_LINE_PCT
    if r_max_pct > 0 and stop_distance_pct > 0:
        raw_nominal = r_max_amount / stop_distance_pct
        suggested_nominal = min(raw_nominal, max_line_nominal)
    else:
        suggested_nominal = 0.0

    # 4. Nombre d'actions entier (Comptes cash / au comptant sans fractionnement)
    shares_count = math.floor(suggested_nominal / entry_price) if entry_price > 0 else 0
    actual_nominal = shares_count * entry_price
    actual_monetary_risk = shares_count * (entry_price - stop_loss_price)

    # 5. Cibles de gains TP1 et TP2
    tp1_price = entry_price * (1 + tp1_pct / 100)
    tp2_price = entry_price * (1 + tp2_pct / 100)

    potential_gain_tp1_pct = (
        ((tp1_price - entry_price) / entry_price * 100) if entry_price > 0 else tp1_pct
    )
    potential_gain_tp2_pct = (
        ((tp2_price - entry_price) / entry_price * 100) if entry_price > 0 else tp2_pct
    )
    potential_loss_pct = stop_distance_pct * 100

    potential_gain_tp1_amount = shares_count * (tp1_price - entry_price)
    potential_gain_tp2_amount = shares_count * (tp2_price - entry_price)
    potential_loss_amount_per_share = entry_price - stop_loss_price

    # 6. Ratios Rendement / Risque (R:R)
    rr_tp1 = (
        (tp1_price - entry_price) / potential_loss_amount_per_share
        if potential_loss_amount_per_share > 0
        else 0.0
    )
    rr_tp2 = (
        (tp2_price - entry_price) / potential_loss_amount_per_share
        if potential_loss_amount_per_share > 0
        else 0.0
    )

    # 7. Règle Breakeven (+0.80%) & Trailing Stop vers TP2
    breakeven_trigger_price = entry_price * 1.008
    breakeven_stop_price = entry_price
    trailing_tp1_stop_price = entry_price * (1 + tp1_pct / 100)

    # 8. Réserve de liquidités minimale (25% à 30%)
    cash_reserve_required = capital_total * MIN_CASH_RESERVE_PCT

    return {
        "capital_reference": capital_total,
        "entry_price": entry_price,
        "stop_loss_price": stop_loss_price,
        "stop_distance_pct": potential_loss_pct,
        "r_max_pct": r_max_pct * 100,
        "r_max_amount": r_max_amount,
        "max_line_limit": max_line_nominal,
        "suggested_nominal": suggested_nominal,
        "actual_nominal": actual_nominal,
        "shares_count": shares_count,
        "actual_monetary_risk": actual_monetary_risk,
        "cash_reserve_required": cash_reserve_required,
        "tp1_price": tp1_price,
        "tp1_pct": potential_gain_tp1_pct,
        "tp1_gain_amount": potential_gain_tp1_amount,
        "tp2_price": tp2_price,
        "tp2_pct": potential_gain_tp2_pct,
        "tp2_gain_amount": potential_gain_tp2_amount,
        "breakeven_trigger_price": breakeven_trigger_price,
        "breakeven_stop_price": breakeven_stop_price,
        "breakeven_rule": f"Dès que le cours touche {breakeven_trigger_price:.2f} € (+0.80%), remonter immédiatement le Stop au PRU ({entry_price:.2f} €) pour risque nul.",
        "trailing_rule": f"À TP1 ({tp1_price:.2f} €), encaisser 50% de la position et placer le Stop sur le solde à TP1 pour viser TP2 ({tp2_price:.2f} €).",
        "risk_reward_tp1": rr_tp1,
        "risk_reward_tp2": rr_tp2,
        "holding_period_days": HOLDING_PERIOD_DAYS,
        "time_stop": f"Invalidation temporelle : Clôture obligatoire à J+{HOLDING_PERIOD_DAYS} ouvrés si TP non atteint",
        "holding_range": f"{HOLDING_PERIOD_MIN_DAYS} à {HOLDING_PERIOD_MAX_DAYS} jours (cible médiane {HOLDING_PERIOD_DAYS}j ouvrés)",
    }


def calculate_confluence_score(
    sharia_res,
    macro_barometer,
    drop_details,
    has_qualified_drop,
    tech_setup,
    has_blackout,
    trade_plan,
    fund_quality=None,
    sector_strength=None,
):
    """
    Calcule le Score de Confluence Globale (0 à 10 points) et attribue le verdict final (Section 4.8).

    Barème de Confluence (10 Points) :
    1. Conformité Sharia (Filtre obligatoire, 0 pt)
    2. Qualification du Dip (2.5 pts) : Baisse conjoncturelle optimale (+1.5), modérée (+1.0), en zone Fibo (+1.0)
    3. Analyse Technique & Divergence (3.5 pts) : SMA 200 haussière (+1), Divergence RSI (+1.0), Breakout (+0.5), QQE Buy (+1.0)
    4. Dynamique Flux & R:R (2.5 pts) : Volume / Sniper signal (+1.5), Higher Lows (+1.0)
    5. Contexte Macro & Secteur (1.5 pts) : Risk-On (+0.5), Saison Favorable (+0.5), Surréaction (+0.5)
    """
    score = 0.0
    breakdown = []
    fund_quality = fund_quality or {}
    sector_strength = sector_strength or {}

    # 1. Conformité Sharia (Filtre)
    sharia_status = sharia_res.get("status", "DONNÉES INSUFFISANTES")
    if sharia_status == "CONFORME":
        breakdown.append(
            {
                "criterion": "1. Conformité Sharia (AAOIFI)",
                "points": 0.0,
                "max": 0.0,
                "status": "Validé 🕌 (Filtre)",
            }
        )
    else:
        breakdown.append(
            {
                "criterion": "1. Conformité Sharia (AAOIFI)",
                "points": 0.0,
                "max": 0.0,
                "status": f"{sharia_status} ❌ (Filtre non validé)",
            }
        )

    # 2. Qualification du Dip (Max 2.5)
    drop_pct = drop_details.get("drop_pct", 0.0)
    drop_nature = drop_details.get("nature", "")
    dip_pts = 0.0
    if has_qualified_drop and -8.0 <= drop_pct <= -3.0 and "CONJONCTURELLE" in drop_nature.upper():
        dip_pts += 1.5
    elif -3.0 < drop_pct <= -1.5:
        dip_pts += 1.0
        
    if tech_setup.get("mrc_oversold", False): # Approximation zone Fibo
        dip_pts += 1.0
        
    dip_pts = min(2.5, dip_pts)
    score += dip_pts
    breakdown.append(
        {
            "criterion": "2. Qualification du Repli",
            "points": dip_pts,
            "max": 2.5,
            "status": f"{drop_pct:.2f}% | Fibo: {'Oui' if tech_setup.get('mrc_oversold') else 'Non'}",
        }
    )

    # 3. Analyse Technique / RSI (Max 3.5)
    tech_pts = 0.0
    if tech_setup.get("is_above_sma200", False):
        tech_pts += 1.0
    if tech_setup.get("rsi_divergence", {}).get("has_divergence", False) or tech_setup.get("support_rejection", False):
        tech_pts += 1.0
    if tech_setup.get("qqe_buy_signal", False):
        tech_pts += 1.0
    # Breakout proxy
    if tech_setup.get("rsi", 50) > 50 and tech_setup.get("is_above_sma20", False):
        tech_pts += 0.5
        
    tech_pts = min(3.5, tech_pts)
    score += tech_pts
    breakdown.append(
        {
            "criterion": "3. Technique / RSI / QQE",
            "points": tech_pts,
            "max": 3.5,
            "status": f"RSI: {tech_setup.get('rsi', 50):.1f} | QQE Buy: {'Oui' if tech_setup.get('qqe_buy_signal') else 'Non'}",
        }
    )

    # 4. Dynamique Flux / R:R (Max 2.5)
    flux_pts = 0.0
    if tech_setup.get("volume_confirmed", False):
        flux_pts += 1.5
    if trade_plan.get("risk_reward_tp1", 0) >= 0.8:
        flux_pts += 1.0
        
    flux_pts = min(2.5, flux_pts)
    score += flux_pts
    breakdown.append(
        {
            "criterion": "4. Volume & R:R",
            "points": flux_pts,
            "max": 2.5,
            "status": f"R:R 1:{trade_plan.get('risk_reward_tp1', 0):.2f} | Vol Confirmé: {'Oui' if tech_setup.get('volume_confirmed') else 'Non'}",
        }
    )

    # 5. Macro / Secteur (Max 1.5)
    macro_pts = 0.0
    regime = macro_barometer.get("regime", "")
    rel_status = sector_strength.get("relative_strength", "EN LIGNE")
    if "RISK-ON" in regime.upper():
        macro_pts += 0.5
    elif "NEUTRE" in regime.upper():
        macro_pts += 0.25
        
    if rel_status == "SURPERFORMANCE":
        macro_pts += 0.5
        
    if "CONJONCTURELLE" in drop_nature.upper():
        macro_pts += 0.5
        
    macro_pts = min(1.5, macro_pts)
    score += macro_pts
    breakdown.append(
        {
            "criterion": "5. Macro & Secteur",
            "points": macro_pts,
            "max": 1.5,
            "status": f"{regime} | Secteur: {rel_status}",
        }
    )

    # Filtres éliminatoires (Hard Filters) & Verdict Décisionnel
    is_large_cap = fund_quality.get("is_large_cap", True)
    has_min_liquidity = fund_quality.get("has_min_liquidity", True)

    if sharia_status == "NON CONFORME":
        verdict = "ÉVITER - HORS CRITÈRES (Non conforme Sharia)"
        decision_badge = "danger"
        synthesis = "Exclusion immédiate : le titre ne satisfait pas aux critères éthiques Sharia (AAOIFI)."
    elif sharia_status == "DONNÉES INSUFFISANTES":
        verdict = "ÉVITER - HORS CRITÈRES (Données Sharia insuffisantes)"
        decision_badge = "danger"
        synthesis = "Arrêt de l'analyse : Données financières ou bilan insuffisants pour certifier la conformité AAOIFI."
    elif not is_large_cap:
        verdict = "ÉVITER - HORS CRITÈRES (Cap < 2 Mrd)"
        decision_badge = "danger"
        synthesis = (
            "Capitalisation boursière inférieure au filtre institutionnel de 2 Mrd €/$."
        )
    elif not has_min_liquidity:
        verdict = "ÉVITER - HORS CRITÈRES (Liquidité < 1 M€/$)"
        decision_badge = "danger"
        synthesis = (
            "Volume quotidien moyen inférieur à 1 M€/$. Risque de slippage trop élevé."
        )
    elif has_blackout:
        verdict = "ÉVITER - HORS CRITÈRES (Blackout Résultats < 10j)"
        decision_badge = "danger"
        synthesis = "Publication de résultats ou événement majeur sous 10 jours ouvrés. Risque de gap non maîtrisable."
    elif "RISK-OFF" in regime.upper():
        verdict = "GEL TOTAL DES ACHATS (Macro Risk-Off)"
        decision_badge = "danger"
        synthesis = "Le baromètre macroéconomique global impose la conservation des liquidités (Cash is a position)."
    elif (
        not tech_setup.get("is_above_sma200", True)
        and not "CONTRARIENNE" in regime.upper()
        and not has_div
    ):
        verdict = "ATTENDRE REPLI SUR SUPPORT (Sous SMA 200)"
        decision_badge = "neutral"
        synthesis = "Titre sous sa SMA 200 sans divergence haussière confirmée. Attendre une structure de retournement."
    elif score >= 7 and (has_qualified_drop or has_div or has_rejection):
        verdict = "ACHETER LE REBOND"
        decision_badge = "success"
        synthesis = f"Excellente confluence ({score}/10). Excès vendeur conjoncturel sur support clé avec catalyseur technique."
    elif score >= 4:
        verdict = "ATTENDRE REPLI SUR SUPPORT"
        decision_badge = "neutral"
        synthesis = f"Configuration en observation (Score {score}/10). Attendre un test propre du support ou une mèche de rejet."
    else:
        verdict = "ÉVITER - HORS CRITÈRES"
        decision_badge = "danger"
        synthesis = f"Score de confluence insuffisant ({score}/10). Pas d'avantage statistique pour un swing trade 10 jours."

    return {
        "confluence_score": score,
        "score_max": 10,
        "verdict": verdict,
        "decision_badge": decision_badge,
        "synthesis": synthesis,
        "breakdown": breakdown,
    }
