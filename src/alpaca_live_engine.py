"""
Moteur d'Exécution & de Gestion des Trades Réels Alpaca (Agent 4)
100% Indépendant et Découplé des Agents 1, 2 et 3 :
- Exécution exclusive sur compte Alpaca Live (USD)
- Gestion des 3 tranches (T1, T2, T3) avec recalcul dynamique du PRU et des TP
- Réinitialisation du Time-Stop J+20 lors du déploiement de chaque tranche
- Prise de profit tactique TP1 (50%) + déplacement automatique du Stop au Break-Even
- Sortie TP2 finale
- Mode de validation humaine au démarrage pour tout Stop-Loss ou Time-Stop
- Blocage formel de tout appel de virement/transfert
"""

import time
import logging
from datetime import datetime, timedelta, timezone
import pytz

from src.config import (
    ALPACA_LIVE_ENVELOPE_USD,
    ALPACA_ADMIN_PIN,
)
from src.alpaca_connector import (
    get_alpaca_account,
    get_alpaca_clock,
    get_alpaca_position,
    is_alpaca_extended_hours,
    place_alpaca_order,
    close_alpaca_position,
    is_symbol_tradable_on_alpaca,
)
from src.db_connector import (
    get_alpaca_live_config,
    update_alpaca_live_config,
    get_alpaca_live_positions,
    get_alpaca_live_position_by_proposal,
    get_alpaca_live_position_by_symbol,
    save_or_update_alpaca_live_position,
    log_alpaca_live_order,
    log_alpaca_live_audit,
)
from src.notification_engine import send_alpaca_telegram_message
from src.market_data import fetch_market_data
from src.macro_regime import get_macro_barometer

logger = logging.getLogger("agent_trading.alpaca_live_engine")

# Marge de sécurité anti-slippage (1.5%) pour les ordres market afin d'empêcher tout passage sur marge
ANTI_MARGIN_SLIPPAGE_BUFFER = 0.015


def evaluate_defensive_shield_state(cfg=None) -> dict:
    """
    Évalue si le Mode Bouclier Défensif est actif (manuellement ou automatiquement via la Macro) :
    - Déclenchement manuel : cfg['defensive_mode_manual'] == True
    - Déclenchement auto Macro (si cfg['defensive_mode_auto_macro'] == True) :
      * Régime global en 'EXCEPTION CONTRARIENNE' ou 'RISK-OFF' / 'PANIC RUNAWAY'
      * Indicateur VIX en 'EXCEPTION CONTRARIENNE' ou 'RISK-OFF'
    Comportement lorsque le Bouclier est actif :
    - Vente autorisée si un TP (TP1, TP2, TP3) est atteint (et Stop suiveur si TP déjà débloqué)
    - Nouveaux trades (Tranche 1) bloqués
    - Ventes Stop-Loss (et Time-Stop) bloquées si aucun TP n'a encore été atteint
    - Achats de renfort (Tranches T2 et T3) autorisés sur les positions déjà engagées
    """
    if cfg is None:
        cfg = get_alpaca_live_config() or {}

    manual_active = bool(cfg.get("defensive_mode_manual", False))
    auto_macro_enabled = bool(cfg.get("defensive_mode_auto_macro", True))

    regime_str = "INCONNU"
    vix_status = "INCONNU"
    vix_val = 0.0
    macro_triggered = False
    macro_reasons = []

    try:
        barometer = get_macro_barometer() or {}
        regime_str = str(barometer.get("regime") or "INCONNU")
        indicators = barometer.get("indicators") or {}
        vix_info = indicators.get("VIX") or {}
        vix_status = str(vix_info.get("status") or "INCONNU")
        raw_vix = ((barometer.get("raw") or {}).get("VIX") or {}).get("value")
        vix_val = float(raw_vix) if raw_vix is not None else 0.0

        reg_up = regime_str.upper()
        vix_up = vix_status.upper()

        if "EXCEPTION" in reg_up or "CONTRARIEN" in reg_up:
            macro_triggered = True
            macro_reasons.append(f"Régime Macro : {regime_str}")
        elif "RISK-OFF" in reg_up or "PANIC" in reg_up or not barometer.get("allowed_to_trade", True):
            macro_triggered = True
            macro_reasons.append(f"Régime Macro : {regime_str}")

        if "EXCEPTION" in vix_up or "CONTRARIEN" in vix_up:
            macro_triggered = True
            macro_reasons.append(f"VIX Exception ({vix_val:.2f})")
        elif "RISK-OFF" in vix_up:
            macro_triggered = True
            macro_reasons.append(f"VIX Risk-Off ({vix_val:.2f})")
    except Exception as e_mac:
        logger.warning(f"⚠️ Impossible d'évaluer le baromètre macro pour le Mode Bouclier : {e_mac}")

    active = manual_active or (auto_macro_enabled and macro_triggered)
    reasons = []
    if manual_active:
        reasons.append("Activé manuellement")
    if auto_macro_enabled and macro_triggered:
        reasons.append("Auto-Macro (" + ", ".join(macro_reasons) + ")")

    return {
        "active": active,
        "manual_active": manual_active,
        "auto_macro_enabled": auto_macro_enabled,
        "macro_triggered": macro_triggered,
        "macro_regime": regime_str,
        "vix_status": vix_status,
        "vix_value": round(vix_val, 2),
        "reason": " + ".join(reasons) if reasons else "Inactif (Marché normal)",
    }


def is_live_trading_allowed():
    """
    Vérifie l'ensemble des conditions de sécurité requises pour autoriser un ordre réel :
    1. Compte Alpaca Live actif et non bloqué
    2. Marché US ouvert (horloge Alpaca)
    3. Kill-Switch désactivé dans la configuration
    """
    cfg = get_alpaca_live_config()
    if not cfg.get("trading_enabled", True):
        logger.warning("🛑 [Agent 4] Trading désactivé (Kill-Switch actif dans alpaca_live_config).")
        return False, "Kill-Switch actif : le trading réel est suspendu."

    account = get_alpaca_account()
    if not account or account.get("status") != "ACTIVE":
        return False, f"Compte Alpaca non disponible ou inactif (Status: {account.get('status') if account else 'Inconnu'})."

    if account.get("trading_blocked"):
        return False, "Le compte Alpaca a son trading bloqué par le broker."

    clock = get_alpaca_clock()
    if not clock or not clock.get("is_open"):
        return False, "Marché US actuellement fermé selon l'horloge Alpaca."

    return True, "Trading réel autorisé."


def _get_effective_cash_usd(account=None, force_refresh=True) -> float:
    """
    Retourne le cash réellement disponible sans marge (jamais négatif).
    Prend le minimum entre cash et non_marginable_buying_power si fourni par Alpaca.
    """
    if account is None:
        account = get_alpaca_account(force_refresh=force_refresh)
    if not account:
        return 0.0
    cash = float(account.get("cash", 0.0))
    nmbp = account.get("non_marginable_buying_power")
    if nmbp is not None:
        cash = min(cash, float(nmbp))
    return round(max(0.0, cash), 2)


def _compute_reserved_tranches_cash(exclude_proposal_id=None) -> float:
    """
    Calcule le montant total de cash déjà engagé pour les tranches de renfort T2/T3
    non encore exécutées des positions actives (OPEN_T1, T2_ACTIVE).
    """
    try:
        positions = get_alpaca_live_positions(active_only=True) or []
    except Exception as e:
        logger.warning(f"⚠️ Impossible de calculer la réserve T2/T3 : {e}")
        return 0.0

    reserved = 0.0
    for pos in positions:
        if exclude_proposal_id and pos.get("proposal_id") == exclude_proposal_id:
            continue
        status = pos.get("status") or ""
        if status not in ("OPEN_T1", "T2_ACTIVE"):
            continue
        tranches = pos.get("tranches_info") or {}
        if status == "OPEN_T1":
            t2 = tranches.get("t2") or {}
            if not t2.get("executed"):
                nom_t2 = float(t2.get("nominal") or 0.0)
                if nom_t2 <= 0:
                    nom_t2 = float(t2.get("qty") or 0.0) * float(t2.get("target_price") or 0.0)
                reserved += max(0.0, nom_t2)
        t3 = tranches.get("t3") or {}
        if not t3.get("executed"):
            nom_t3 = float(t3.get("nominal") or 0.0)
            if nom_t3 <= 0:
                nom_t3 = float(t3.get("qty") or 0.0) * float(t3.get("target_price") or 0.0)
            reserved += max(0.0, nom_t3)

    return round(reserved, 2)


def _check_cash_for_buy_order(symbol: str, qty: float, ref_price: float, label: str = "BUY"):
    """
    Vérifie en temps réel (force_refresh=True) que le cash disponible couvre
    le coût estimé de l'ordre d'achat + la marge anti-slippage (zéro marge strict).
    Retourne (ok: bool, available_cash: float, required_cash: float, reason: str).
    """
    available_cash = _get_effective_cash_usd(force_refresh=True)
    estimated_cost = round(float(qty) * float(ref_price), 2)
    required_cash = round(estimated_cost * (1.0 + ANTI_MARGIN_SLIPPAGE_BUFFER), 2)
    if available_cash < required_cash:
        reason = (
            f"Cash insuffisant (anti-marge {label}) pour {symbol} : "
            f"disponible {available_cash:.2f} $ < requis {required_cash:.2f} $ "
            f"(estimé {estimated_cost:.2f} $ + {ANTI_MARGIN_SLIPPAGE_BUFFER*100:.1f}% anti-slippage)."
        )
        logger.warning(f"🛑 [Agent 4 ANTI-MARGE] {reason}")
        return False, available_cash, required_cash, reason
    return True, available_cash, required_cash, "OK"


def calculate_line_budget(symbol, current_price):
    """
    Calcule le budget nominal alloué à une ligne d'actions en respectant l'enveloppe
    et le plafond d'allocation par ligne (max 20% par défaut).
    La base de calcul est min(enveloppe, valeur_portefeuille) afin de ne pas réduire
    artificiellement la taille des lignes à chaque ouverture de position, tout en
    plafonnant le budget au cash réellement libre après déduction des tranches T2/T3
    réservées et d'une marge anti-slippage (zéro marge strict).
    """
    cfg = get_alpaca_live_config()
    account = get_alpaca_account(force_refresh=True)
    envelope_usd = float(cfg.get("capital_envelope_usd") or ALPACA_LIVE_ENVELOPE_USD)

    portfolio_value = float(account.get("portfolio_value", 0.0)) if account else 0.0
    available_cash = _get_effective_cash_usd(account=account)

    if available_cash <= 0:
        logger.warning(f"🛑 [Agent 4 ANTI-MARGE] Cash disponible nul ou négatif ({available_cash:.2f} $) pour {symbol}.")
        return 0.0

    reserved_cash = _compute_reserved_tranches_cash()
    free_cash = max(0.0, round(available_cash - reserved_cash, 2))
    safe_free_cash = round(free_cash / (1.0 + ANTI_MARGIN_SLIPPAGE_BUFFER), 2)

    # Base de dimensionnement : valeur du portefeuille plafonnée à l'enveloppe autorisée
    base_capital = min(envelope_usd, portfolio_value) if portfolio_value > 0 else min(envelope_usd, available_cash)

    max_alloc_pct = float(cfg.get("max_allocation_per_trade_pct") or 20.0) / 100.0
    target_line_budget = base_capital * max_alloc_pct

    # Sécurité anti-marge : on ne dépasse jamais le cash libre après réserves T2/T3 et marge anti-slippage
    nominal_budget = min(target_line_budget, safe_free_cash)

    # Minimum vital pour 1 trade
    if nominal_budget < 10.0:
        logger.warning(
            f"⚠️ Budget alloué trop faible ({nominal_budget:.2f} $) pour {symbol} "
            f"(cash={available_cash:.2f}$, réservé T2/T3={reserved_cash:.2f}$, libre={free_cash:.2f}$)."
        )
        return 0.0

    return round(nominal_budget, 2)


def open_live_trade(proposal):
    """
    Ouvre une position réelle Tranche 1 (T1) pour un signal qualifié de l'Agent 4.
    Exécute la pondération dynamique T1 selon le Grade Fondamental (AAA: 35%, BBB: 40%).
    """
    allowed, reason = is_live_trading_allowed()
    if not allowed:
        logger.info(f"⏭️ Ouverture refusée pour {proposal.get('symbol')} : {reason}")
        return {"success": False, "reason": reason}

    shield = evaluate_defensive_shield_state()
    if shield.get("active"):
        block_msg = f"Mode Bouclier Défensif actif ({shield.get('reason')}) : nouveaux trades T1 bloqués."
        logger.info(f"🛡️ Ouverture T1 bloquée pour {proposal.get('symbol')} : {block_msg}")
        return {"success": False, "reason": block_msg}

    symbol = str(proposal.get("symbol", "")).strip().upper()
    tradable, t_msg = is_symbol_tradable_on_alpaca(symbol)
    if not tradable:
        return {"success": False, "reason": t_msg}

    # Vérification anti-doublon strict
    existing = get_alpaca_live_position_by_symbol(symbol)
    if existing:
        return {"success": False, "reason": f"Position réelle déjà active pour {symbol} (Statut: {existing.get('status')})"}

    current_price = float(proposal.get("entry_price") or proposal.get("current_price") or 0.0)
    if current_price <= 0:
        return {"success": False, "reason": "Prix d'entrée invalide (<= 0)"}

    # Budget total de la ligne
    total_line_budget = calculate_line_budget(symbol, current_price)
    if total_line_budget < 10.0:
        return {"success": False, "reason": f"Budget insuffisant ({total_line_budget} $)"}

    plan = proposal.get("scale_plan") or proposal.get("plan") or {}
    from src.sniper_scale_engine import get_tranche_weights_for_grade
    grade_str = proposal.get("grade") or plan.get("grade") or (proposal.get("grade_info") or {}).get("grade", "BBB")
    if plan.get("w1") and plan.get("w2") and plan.get("w3"):
        w1, w2, w3 = float(plan["w1"]), float(plan["w2"]), float(plan["w3"])
    else:
        w1, w2, w3 = get_tranche_weights_for_grade(grade_str)

    w1_pct = int(round(w1 * 100))
    w2_pct = int(round(w2 * 100))
    w3_pct = int(round(w3 * 100))

    # Tranche 1 = w1 du budget (35% AAA / 40% BBB)
    budget_t1 = round(total_line_budget * w1, 2)
    qty_t1 = round(budget_t1 / current_price, 4)
    if qty_t1 <= 0:
        return {"success": False, "reason": f"Quantité T1 nulle pour {symbol}"}

    p_t1 = current_price
    p_t2 = float(plan.get("p_t2") or round(p_t1 * 0.95, 2))
    p_t3 = float(plan.get("p_t3") or round(p_t1 * 0.90, 2))
    macro_sl = float(plan.get("macro_sl") or round(p_t1 * 0.85, 2))
    tp1 = float(plan.get("tp1") or plan.get("tp1_tactical") or round(p_t1 * 1.015, 2))

    raw_mm20 = float(
        plan.get("tp3_mm20")
        or plan.get("tp3")
        or plan.get("mm20_daily")
        or plan.get("tp2")
        or plan.get("tp_nominal")
        or round(p_t1 * 1.025, 2)
    )
    mm20_target = round(max(p_t1 * 1.025, raw_mm20), 2)
    tp2_3pct = round(p_t1 * 1.03, 2)
    if mm20_target > tp2_3pct:
        tp2 = tp2_3pct
        tp3 = mm20_target
    else:
        tp2 = mm20_target
        tp3 = None

    proposal_id = f"ALPACA_LIVE_{symbol}_{int(time.time())}"

    # Vérification anti-marge temps réel juste avant l'envoi de l'ordre T1
    cash_ok_t1, _, _, cash_err_t1 = _check_cash_for_buy_order(symbol, qty_t1, p_t1, label="T1")
    if not cash_ok_t1:
        log_alpaca_live_audit("ANTI_MARGIN_BLOCK_T1", details={"symbol": symbol, "qty": qty_t1, "price": p_t1, "reason": cash_err_t1})
        return {"success": False, "reason": cash_err_t1}

    # Passage de l'ordre réel sur Alpaca
    logger.info(f"🚀 [Agent 4 LIVE] Envoi ordre T1 : ACHAT {qty_t1} {symbol} @ ~{p_t1:.2f} $...")
    order_res = place_alpaca_order(
        symbol=symbol,
        qty=qty_t1,
        side="buy",
        order_type="market",
        time_in_force="day"
    )

    if not order_res.get("success"):
        logger.error(f"❌ Échec ordre Alpaca T1 pour {symbol} : {order_res.get('error')}")
        return {"success": False, "reason": order_res.get("error")}

    fill_price = float(order_res.get("filled_avg_price") or p_t1)
    filled_qty = float(order_res.get("filled_qty") or qty_t1)
    nominal_t1 = round(fill_price * filled_qty, 2)

    # Audit de l'ordre
    log_alpaca_live_order({
        "order_id": order_res.get("order_id"),
        "client_order_id": proposal_id,
        "symbol": symbol,
        "side": "buy",
        "type": "market",
        "qty": qty_t1,
        "filled_qty": filled_qty,
        "filled_avg_price": fill_price,
        "status": order_res.get("status"),
        "raw": order_res.get("raw"),
    })

    # Structure tranches_info
    tranches_info = {
        "total_line_budget": total_line_budget,
        "grade": grade_str,
        "w1": w1,
        "w2": w2,
        "w3": w3,
        "t1": {
            "executed": True,
            "qty": filled_qty,
            "price": fill_price,
            "nominal": nominal_t1,
            "weight_pct": w1_pct,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "order_id": order_res.get("order_id"),
        },
        "t2": {
            "target_price": p_t2,
            "executed": False,
            "qty": round((total_line_budget * w2) / p_t2, 4) if p_t2 > 0 else 0,
            "nominal": round(total_line_budget * w2, 2),
            "weight_pct": w2_pct,
        },
        "t3": {
            "target_price": p_t3,
            "executed": False,
            "qty": round((total_line_budget * w3) / p_t3, 4) if p_t3 > 0 else 0,
            "nominal": round(total_line_budget * w3, 2),
            "weight_pct": w3_pct,
        },
        "pru": fill_price,
        "total_qty": filled_qty,
        "tp1_tactical": tp1,
        "tp2_nominal": tp2,
        "tp3_mm20": tp3,
        "mm20_daily": raw_mm20,
        "tp1_executed": False,
        "tp2_executed": False,
        "stop_loss": macro_sl,
    }

    # Sauvegarde en base PostgreSQL dédiée
    pos_data = {
        "proposal_id": proposal_id,
        "symbol": symbol,
        "status": "OPEN_T1",
        "entry_price": fill_price,
        "quantity": filled_qty,
        "current_price": fill_price,
        "nominal_invested": nominal_t1,
        "stop_loss_price": macro_sl,
        "tp1_price": tp1,
        "tp2_price": tp2,
        "realized_pnl": 0.0,
        "unrealized_pnl": 0.0,
        "tranches_info": tranches_info,
        "last_tranche_at": datetime.now(timezone.utc),
        "alpaca_position_id": order_res.get("order_id"),
    }
    save_or_update_alpaca_live_position(pos_data)

    # Notification Telegram sur le canal dédié
    tp_lines = (
        f"• 🎯 <b>TP1 (50% & BE) :</b> {tp1:.2f} $ (+{((tp1 - fill_price)/fill_price)*100:.1f}%)\n"
        f"• 🎯 <b>TP2 (+3% - 25% pos.) :</b> {tp2:.2f} $\n"
        f"• 🚀 <b>TP3 (MM20 - 25% solde) :</b> {tp3:.2f} $\n"
        if tp3 else
        f"• 🎯 <b>TP1 (50% & BE) :</b> {tp1:.2f} $ (+{((tp1 - fill_price)/fill_price)*100:.1f}%)\n"
        f"• 🎯 <b>TP2 Cible Finale :</b> {tp2:.2f} $\n"
    )
    msg = (
        f"🏛️ <b>[ALPACA LIVE RÉEL] NOUVEAU TRADE DÉPLOYÉ (T1) : {symbol}</b>\n\n"
        f"• <b>Grade :</b> {grade_str} (Profil {w1_pct}% / {w2_pct}% / {w3_pct}%)\n"
        f"• <b>Achat T1 ({w1_pct}%) :</b> {filled_qty} titres @ <b>{fill_price:.2f} $</b> (<b>{nominal_t1:.2f} $</b> investis / budget {total_line_budget:.2f} $)\n"
        f"{tp_lines}"
        f"• <b>Tranche 2 prévue ({w2_pct}%) :</b> Prix cible <b>{p_t2:.2f} $</b> ({tranches_info['t2']['nominal']:.2f} $)\n"
        f"• <b>Tranche 3 prévue ({w3_pct}%) :</b> Prix cible <b>{p_t3:.2f} $</b> ({tranches_info['t3']['nominal']:.2f} $)\n"
        f"• 🛑 <b>Stop-Loss Macro :</b> {macro_sl:.2f} $\n"
        f"• ⏳ <b>Time-Stop :</b> 20 jours de bourse (Reset sur T2/T3)\n\n"
        f"<i>Ordre réel exécuté sur Alpaca Markets (ID: {order_res.get('order_id')})</i>"
    )
    send_alpaca_telegram_message(msg)

    return {"success": True, "proposal_id": proposal_id, "symbol": symbol, "order": order_res}


def _has_unlocked_tp(status: str, tranches: dict) -> bool:
    """Retourne True si la position a déjà débloqué au moins un Take-Profit (TP1, TP2 ou TP3)."""
    if status in ("TP1_HIT", "TP2_HIT", "TP3_HIT"):
        return True
    if not isinstance(tranches, dict):
        return False
    return bool(
        tranches.get("tp1_executed")
        or tranches.get("tp2_executed")
        or tranches.get("tp3_executed")
    )


def _log_close_order_if_present(close_res: dict, sym: str, proposal_id: str, suffix: str, fallback_qty: float, fallback_price: float):
    """Enregistre systématiquement l'ordre de vente retourné par close_alpaca_position dans alpaca_live_orders."""
    if not isinstance(close_res, dict) or not close_res.get("order_id"):
        return
    try:
        log_alpaca_live_order({
            "order_id": close_res.get("order_id"),
            "client_order_id": f"{proposal_id}_{suffix}",
            "symbol": sym,
            "side": "sell",
            "type": (close_res.get("raw") or {}).get("type", "market"),
            "qty": float(close_res.get("qty") or fallback_qty),
            "filled_qty": float(close_res.get("filled_qty") or fallback_qty),
            "filled_avg_price": float(close_res.get("filled_avg_price") or fallback_price),
            "status": close_res.get("status", "accepted"),
            "raw": close_res.get("raw"),
        })
    except Exception as e_log:
        logger.warning(f"⚠️ Impossible de journaliser l'ordre de clôture {sym} : {e_log}")


def _apply_close_result_to_pos(pos: dict, close_res: dict, price: float, pru: float, target_closed_status: str) -> float:
    """
    Met à jour pos après close_alpaca_position en gérant le cas d'une clôture partielle
    en horaires élargis (actions entières vendues, reliquat fractionné conservé jusqu'à l'ouverture).
    Retourne le PnL total réalisé cumulé.
    """
    prev_realized = float(pos.get("realized_pnl") or 0.0)
    if close_res.get("partial_extended_close"):
        sold_qty = float(close_res.get("filled_qty") or close_res.get("qty") or 0.0)
        rem_qty = float(close_res.get("remaining_fractional") or 0.0)
        sold_price = float(close_res.get("filled_avg_price") or price)
        partial_pnl = round((sold_price - pru) * sold_qty, 2)
        total_realized = round(prev_realized + partial_pnl, 2)
        pos["quantity"] = rem_qty
        pos["nominal_invested"] = round(rem_qty * pru, 2)
        pos["unrealized_pnl"] = round((price - pru) * rem_qty, 2)
        pos["realized_pnl"] = total_realized
        return total_realized

    qty_total = float(pos.get("quantity") or 0.0)
    sold_price = float(close_res.get("filled_avg_price") or price)
    final_pnl = round((sold_price - pru) * qty_total, 2)
    total_realized = round(prev_realized + final_pnl, 2)
    pos["status"] = target_closed_status
    pos["quantity"] = 0.0
    pos["unrealized_pnl"] = 0.0
    pos["realized_pnl"] = total_realized
    return total_realized


def monitor_and_update_live_positions(current_prices=None):
    """
    Boucle d'état et de surveillance des positions réelles Alpaca (Agent 4) :
    1. Met à jour le prix de marché et le PnL non réalisé.
    2. Gère le déploiement de la Tranche 2 (T2) et Tranche 3 (T3) :
       - Recalcul immédiat du PRU pondéré.
       - Recalcul des TP1 et TP2.
       - RESET du compteur Time-Stop J+20 à NOW.
    3. Gère l'atteinte du TP1 (50% vendus au marché, Stop déplacé au PRU / Break-Even).
    4. Gère l'atteinte du TP2 (vente des 50% restants, clôture avec gain).
    5. Gère la rupture du Stop-Loss ou l'expiration du Time-Stop (J+20) :
       - Si validation humaine requise : passage en PENDING_STOP_APPROVAL + Alerte Telegram.
       - Si confirmée ou automatique : liquidation au marché sur Alpaca.
    """
    positions = get_alpaca_live_positions(active_only=True)
    if not positions:
        return {"processed": 0, "updates": []}

    cfg = get_alpaca_live_config()
    time_stop_days = int(cfg.get("time_stop_days") or 20)
    require_human_val = cfg.get("require_human_validation_for_stops", True)
    shield = evaluate_defensive_shield_state(cfg)
    shield_active = bool(shield.get("active"))

    clock = get_alpaca_clock()
    is_regular_open = bool(clock and clock.get("is_open"))
    in_extended_hours = (not is_regular_open) and is_alpaca_extended_hours(clock)

    results = []
    now_utc = datetime.now(timezone.utc)

    for pos in positions:
        sym = pos["symbol"]
        proposal_id = pos["proposal_id"]
        status = pos["status"]
        qty_total = float(pos["quantity"])
        pru = float(pos["entry_price"])
        stop_loss = float(pos["stop_loss_price"])
        tp1 = float(pos["tp1_price"])
        tp2 = float(pos["tp2_price"])
        tranches = pos.get("tranches_info") or {}

        # 1. Récupération du prix actuel
        price = None
        if current_prices and sym in current_prices:
            price = current_prices[sym]
        else:
            try:
                # Lecture via broker ou market data
                alp_p = get_alpaca_position(sym)
                if alp_p and alp_p.get("current_price"):
                    price = float(alp_p["current_price"])
                    # Synchronisation automatique du PRU officiel Alpaca en cas d'écart > 0.5% (fill réel vs prix estimé)
                    alp_pru = float(alp_p.get("avg_entry_price") or 0.0)
                    alp_qty = float(alp_p.get("qty") or 0.0)
                    if alp_pru > 0 and pru > 0 and abs(alp_qty - qty_total) <= 0.001:
                        if abs(alp_pru - pru) / pru > 0.005:
                            old_pru = pru
                            pru = round(alp_pru, 4)
                            pos["entry_price"] = pru
                            pos["nominal_invested"] = round(qty_total * pru, 2)
                            tranches["pru"] = pru
                            if not _has_unlocked_tp(status, tranches):
                                tp1 = round(pru * 1.015, 2)
                                tp2 = round(pru * 1.03, 2)
                                pos["tp1_price"] = tp1
                                pos["tp2_price"] = tp2
                                tranches["tp1_tactical"] = tp1
                                tranches["tp2_nominal"] = tp2
                            elif status == "TP1_HIT":
                                stop_loss = pru
                                pos["stop_loss_price"] = pru
                            pos["tranches_info"] = tranches
                            logger.info(f"🔄 [Agent 4] PRU synchronisé avec Alpaca pour {sym} : {old_pru:.4f}$ -> {pru:.4f}$")
                else:
                    _, df = fetch_market_data(sym)
                    if df is not None and not df.empty:
                        price = float(df.iloc[-1]["Close"])
            except Exception as e_p:
                logger.error(f"Erreur cours {sym}: {e_p}")

        if not price or price <= 0:
            continue

        unrealized_pnl = round((price - pru) * qty_total, 2)
        pos["current_price"] = price
        pos["unrealized_pnl"] = unrealized_pnl

        # 2. Vérification du Time-Stop J+20
        last_tranche_dt = pos.get("last_tranche_at")
        if isinstance(last_tranche_dt, str):
            try:
                last_tranche_dt = datetime.fromisoformat(last_tranche_dt.replace("Z", "+00:00"))
            except:
                last_tranche_dt = now_utc
        elif not last_tranche_dt:
            last_tranche_dt = now_utc

        days_held = (now_utc - last_tranche_dt).days

        has_tp_unlocked = _has_unlocked_tp(status, tranches)

        # --- A. CAS DU TIME-STOP J+20 ---
        if days_held >= time_stop_days and status not in ("PENDING_STOP_APPROVAL", "CLOSED", "STOPPED", "CLOSED_TIME_STOP"):
            if not has_tp_unlocked and shield_active:
                logger.info(f"🛡️ [Agent 4 Bouclier Défensif] Time-Stop J+{days_held} bloqué pour {sym} (aucun TP atteint, {shield.get('reason')}).")
            elif has_tp_unlocked or not require_human_val:
                # Clôture automatique sans validation humaine si un TP a déjà été débloqué (ou si validation désactivée)
                close_res = close_alpaca_position(sym, extended_hours=in_extended_hours, fallback_price=price)
                if close_res.get("success"):
                    total_realized = _apply_close_result_to_pos(pos, close_res, price, pru, "CLOSED_TIME_STOP")
                    save_or_update_alpaca_live_position(pos)
                    _log_close_order_if_present(close_res, sym, proposal_id, "TIMESTOP", qty_total, price)
                    log_alpaca_live_audit(
                        "AUTO_TIME_STOP_EXECUTED",
                        details={
                            "symbol": sym,
                            "proposal_id": proposal_id,
                            "days_held": days_held,
                            "tp_unlocked": has_tp_unlocked,
                            "extended_hours": in_extended_hours,
                            "runner_pnl": unrealized_pnl,
                            "total_realized_pnl": total_realized,
                        },
                    )
                    ext_note = " [Horaires Élargis]" if in_extended_hours else ""
                    send_alpaca_telegram_message(
                        f"⌛ <b>[ALPACA LIVE - TIME-STOP AUTO J+{time_stop_days}{ext_note}] : {sym}</b>\n\n"
                        f"• <b>Vente automatique sans validation humaine</b> ({'TP déjà débloqué' if has_tp_unlocked else 'Mode auto'}) : {qty_total} titres @ {price:.2f} $\n"
                        f"• <b>PnL Reliquat :</b> {unrealized_pnl:+.2f} $\n"
                        f"• 💰 <b>PnL Total Réalisé du Trade :</b> {total_realized:+.2f} $"
                    )
                    results.append({"symbol": sym, "action": "CLOSED_TIME_STOP_AUTO", "tp_unlocked": has_tp_unlocked, "total_pnl": total_realized})
                elif close_res.get("extended_hours_fractional_skip"):
                    logger.info(f"⏳ [Agent 4 Extended] Time-Stop {sym} reporté à l'ouverture (reliquat fractionné < 1 action).")
                else:
                    logger.error(f"❌ [Agent 4 LIVE] Échec clôture auto Time-Stop {sym}: {close_res.get('error')}")
                continue
            else:
                pos["status"] = "PENDING_STOP_APPROVAL"
                save_or_update_alpaca_live_position(pos)
                msg = (
                    f"⚠️ <b>[ALPACA LIVE - VALIDATION TIME-STOP REQUISE] : {sym}</b>\n\n"
                    f"• <b>Durée de détention :</b> {days_held} jours (Limite : {time_stop_days} jours — Aucun TP encore débloqué)\n"
                    f"• <b>Cours actuel :</b> {price:.2f} $ (PRU: {pru:.2f} $)\n"
                    f"• <b>PnL Latent :</b> {unrealized_pnl:.2f} $\n\n"
                    f"👉 <i>Validation humaine requise pour liquider la ligne ou prolonger le trade depuis la page /alpaca-live.</i>"
                )
                send_alpaca_telegram_message(msg)
                results.append({"symbol": sym, "action": "PENDING_TIME_STOP", "days": days_held})
                continue

        # --- B. CAS DU STOP-LOSS RUPTURE ---
        if price <= stop_loss and status not in ("PENDING_STOP_APPROVAL", "CLOSED", "STOPPED", "CLOSED_TIME_STOP"):
            is_forced_sl = bool(tranches.get("forced_stop_loss"))
            is_stop_extended = False
            ext_until_raw = tranches.get("stop_extended_until")
            if ext_until_raw:
                try:
                    ext_until_dt = datetime.fromisoformat(str(ext_until_raw).replace("Z", "+00:00"))
                    if ext_until_dt.tzinfo is None:
                        ext_until_dt = ext_until_dt.replace(tzinfo=timezone.utc)
                    if now_utc < ext_until_dt:
                        is_stop_extended = True
                except Exception:
                    pass

            if not has_tp_unlocked and is_stop_extended and not is_forced_sl:
                logger.debug(
                    f"⏳ [Agent 4] Stop-Loss ignoré pour {sym} (prolongation humaine active jusqu'au {ext_until_raw})."
                )
            elif not has_tp_unlocked and shield_active and not is_forced_sl:
                logger.info(
                    f"🛡️ [Agent 4 Bouclier Défensif] Vente Stop-Loss bloquée pour {sym} "
                    f"(cours {price:.2f}$ <= stop {stop_loss:.2f}$, aucun TP atteint — {shield.get('reason')}). "
                    f"Poursuite vers vérification des renforts T2/T3."
                )
            elif has_tp_unlocked or is_forced_sl or not require_human_val:
                # Exécution automatique immédiate :
                # - soit un TP (TP1/TP2/TP3) a déjà été débloqué (gain sécurisé, pas d'attente humaine),
                # - soit un Stop-Loss forcé spécifique a été posé sur cette ligne (forced_stop_loss=True),
                # - soit la validation humaine globale est désactivée.
                close_res = close_alpaca_position(sym, extended_hours=in_extended_hours, fallback_price=price)
                if close_res.get("success"):
                    total_realized = _apply_close_result_to_pos(pos, close_res, price, pru, "STOPPED")
                    save_or_update_alpaca_live_position(pos)
                    _log_close_order_if_present(close_res, sym, proposal_id, "STOP", qty_total, price)
                    if has_tp_unlocked:
                        reason_label = "Stop Break-Even / Suiveur (TP déjà débloqué)"
                    elif is_forced_sl:
                        reason_label = "Stop-Loss Forcé Exécuté"
                    else:
                        reason_label = "Stop-Loss automatique"
                    log_alpaca_live_audit(
                        "AUTO_STOP_EXECUTED",
                        details={
                            "symbol": sym,
                            "proposal_id": proposal_id,
                            "price": price,
                            "stop_loss": stop_loss,
                            "tp_unlocked": has_tp_unlocked,
                            "extended_hours": in_extended_hours,
                            "runner_pnl": unrealized_pnl,
                            "total_realized_pnl": total_realized,
                        },
                    )
                    ext_note = " [Horaires Élargis]" if in_extended_hours else ""
                    send_alpaca_telegram_message(
                        f"🛡️ <b>[ALPACA LIVE - {reason_label.upper()}{ext_note}] : {sym}</b>\n\n"
                        f"• <b>Vente automatique sans validation humaine :</b> {qty_total} titres @ {price:.2f} $ (Stop: {stop_loss:.2f} $)\n"
                        f"• <b>PnL Reliquat :</b> {unrealized_pnl:+.2f} $\n"
                        f"• 💰 <b>PnL Total Réalisé du Trade :</b> {total_realized:+.2f} $"
                    )
                    results.append({"symbol": sym, "action": "STOPPED_AUTO", "tp_unlocked": has_tp_unlocked, "total_pnl": total_realized})
                elif close_res.get("extended_hours_fractional_skip"):
                    logger.info(f"⏳ [Agent 4 Extended] Stop-Loss {sym} reporté à l'ouverture (reliquat fractionné < 1 action).")
                else:
                    logger.error(f"❌ [Agent 4 LIVE] Échec clôture auto Stop-Loss {sym}: {close_res.get('error')}")
                continue
            else:
                pos["status"] = "PENDING_STOP_APPROVAL"
                save_or_update_alpaca_live_position(pos)
                msg = (
                    f"🚨 <b>[ALPACA LIVE - ALERTE STOP-LOSS] : {sym}</b>\n\n"
                    f"• <b>Seuil Stop touché :</b> {price:.2f} $ <= {stop_loss:.2f} $\n"
                    f"• <b>PRU :</b> {pru:.2f} $ (Aucun TP encore débloqué)\n"
                    f"• <b>Perte latente :</b> {unrealized_pnl:.2f} $\n\n"
                    f"👉 <i>Validation humaine requise sur /alpaca-live pour confirmer la coupure de la position ou poursuivre le lissage PRU.</i>"
                )
                send_alpaca_telegram_message(msg)
                results.append({"symbol": sym, "action": "PENDING_STOP_APPROVAL"})
                continue

        # --- C. DÉPLOIEMENT TRANCHE 2 (T2) --- (Horaires réguliers uniquement pour éviter les spreads élargis)
        t2_data = tranches.get("t2", {})
        p_t2 = float(t2_data.get("target_price", 0.0))
        if not in_extended_hours and status == "OPEN_T1" and not t2_data.get("executed") and price <= p_t2 and p_t2 > 0:
            qty_t2 = float(t2_data.get("qty", 0.0))
            if qty_t2 > 0:
                if shield_active and not t2_data.get("approved_under_shield"):
                    if not t2_data.get("pending_approval"):
                        t2_data["pending_approval"] = True
                        t2_data["pending_since"] = now_utc.isoformat()
                        tranches["t2"] = t2_data
                        pos["tranches_info"] = tranches
                        save_or_update_alpaca_live_position(pos)
                        w2_pct_msg = int(round(float(t2_data.get("weight_pct") or (float(tranches.get("w2") or 0.35) * 100))))
                        est_nom2 = round(price * qty_t2, 2)
                        est_pru2 = round((float(pos["nominal_invested"]) + est_nom2) / (qty_total + qty_t2), 2) if (qty_total + qty_t2) > 0 else price
                        msg = (
                            f"🛡️ <b>[ALPACA LIVE - BOUCLIER : VALIDATION RENFORT T2 REQUISE] : {sym}</b>\n\n"
                            f"• <b>Seuil Tranche 2 atteint :</b> {price:.2f} $ &lt;= {p_t2:.2f} $\n"
                            f"• <b>Renfort T2 prévu ({w2_pct_msg}%) :</b> {qty_t2} titres (~{est_nom2:.2f} $)\n"
                            f"• <b>PRU actuel :</b> {pru:.2f} $ → <b>PRU estimé après T2 :</b> {est_pru2:.2f} $\n"
                            f"• <b>Mode Bouclier :</b> {shield.get('reason')}\n\n"
                            f"👉 <i>Validation humaine requise sur /alpaca-live pour exécuter ou reporter ce renfort T2.</i>"
                        )
                        send_alpaca_telegram_message(msg)
                        results.append({"symbol": sym, "action": "PENDING_T2_APPROVAL", "price": price})
                    continue

                # Garde-fou anti-marge strict avant achat Tranche 2 (zéro marge)
                cash_ok_t2, avail_cash_t2, req_cash_t2, cash_err_t2 = _check_cash_for_buy_order(sym, qty_t2, price, label="T2")
                if not cash_ok_t2:
                    if not t2_data.get("cash_blocked_notified"):
                        t2_data["cash_blocked_notified"] = True
                        tranches["t2"] = t2_data
                        pos["tranches_info"] = tranches
                        save_or_update_alpaca_live_position(pos)
                        log_alpaca_live_audit(
                            "ANTI_MARGIN_BLOCK_T2",
                            details={
                                "symbol": sym,
                                "proposal_id": proposal_id,
                                "qty": qty_t2,
                                "price": price,
                                "available_cash": avail_cash_t2,
                                "required_cash": req_cash_t2,
                            },
                        )
                        send_alpaca_telegram_message(
                            f"🛑 <b>[ALPACA LIVE - ANTI-MARGE] RENFORT T2 BLOQUÉ : {sym}</b>\n\n"
                            f"• <b>Cash disponible :</b> {avail_cash_t2:.2f} $\n"
                            f"• <b>Montant requis (avec marge anti-slippage) :</b> {req_cash_t2:.2f} $\n"
                            f"• <i>Ordre bloqué pour empêcher tout passage en cash négatif (marge interdite).</i>"
                        )
                    results.append({"symbol": sym, "action": "T2_BLOCKED_INSUFFICIENT_CASH", "available_cash": avail_cash_t2, "required_cash": req_cash_t2})
                    continue

                t2_data.pop("cash_blocked_notified", None)
                logger.info(f"📥 [Agent 4 LIVE] Déclenchement Tranche 2 : ACHAT {qty_t2} {sym} @ ~{price:.2f} $...")
                ord_t2 = place_alpaca_order(sym, qty=qty_t2, side="buy", order_type="market")
                if ord_t2.get("success"):
                    f_price2 = float(ord_t2.get("filled_avg_price") or price)
                    f_qty2 = float(ord_t2.get("filled_qty") or qty_t2)
                    nom_t2 = round(f_price2 * f_qty2, 2)

                    # Recalcul dynamique du PRU
                    old_nom = float(pos["nominal_invested"])
                    new_nom = round(old_nom + nom_t2, 2)
                    new_qty = round(qty_total + f_qty2, 4)
                    new_pru = round(new_nom / new_qty, 4) if new_qty > 0 else f_price2

                    # Recalcul dynamique des TP basés sur le nouveau PRU
                    new_tp1 = round(new_pru * 1.015, 2) # +1.5% tactical rebound
                    new_tp2 = round(new_pru * 1.03, 2)  # +3.0% TP2 target
                    mm20_ref = float(tranches.get("mm20_daily") or tranches.get("tp3_mm20") or 0.0)
                    new_tp3 = round(mm20_ref, 2) if mm20_ref > new_tp2 else None

                    # Mise à jour des structures
                    t2_data["executed"] = True
                    t2_data["pending_approval"] = False
                    t2_data["price"] = f_price2
                    t2_data["qty"] = f_qty2
                    t2_data["nominal"] = nom_t2
                    t2_data["timestamp"] = now_utc.isoformat()
                    t2_data["order_id"] = ord_t2.get("order_id")

                    tranches["t2"] = t2_data
                    tranches["pru"] = new_pru
                    tranches["total_qty"] = new_qty
                    tranches["tp1_tactical"] = new_tp1
                    tranches["tp2_nominal"] = new_tp2
                    tranches["tp3_mm20"] = new_tp3

                    pos["status"] = "T2_ACTIVE"
                    pos["quantity"] = new_qty
                    pos["entry_price"] = new_pru
                    pos["nominal_invested"] = new_nom
                    pos["tp1_price"] = new_tp1
                    pos["tp2_price"] = new_tp2
                    pos["tranches_info"] = tranches
                    pos["last_tranche_at"] = now_utc # RESET Time-Stop à J+20 !

                    save_or_update_alpaca_live_position(pos)
                    log_alpaca_live_order({
                        "order_id": ord_t2.get("order_id"),
                        "client_order_id": f"{proposal_id}_T2",
                        "symbol": sym,
                        "side": "buy",
                        "type": "market",
                        "qty": qty_t2,
                        "filled_qty": f_qty2,
                        "filled_avg_price": f_price2,
                        "status": ord_t2.get("status"),
                        "raw": ord_t2.get("raw"),
                    })

                    w2_pct_msg = int(round(float(t2_data.get("weight_pct") or (float(tranches.get("w2") or 0.35) * 100))))
                    msg = (
                        f"📥 <b>[ALPACA LIVE] TRANCHE 2 EXÉCUTÉE : {sym}</b>\n\n"
                        f"• <b>Achat T2 ({w2_pct_msg}%) :</b> {f_qty2} titres @ {f_price2:.2f} $ ({nom_t2:.2f} $)\n"
                        f"• 🎯 <b>NOUVEAU PRU Recalculé :</b> {new_pru:.2f} $ (Total titres: {new_qty})\n"
                        f"• 🎯 <b>Nouveau TP1 (+1.5%) :</b> {new_tp1:.2f} $\n"
                        f"• 🎯 <b>Nouveau TP2 (+3.5%) :</b> {new_tp2:.2f} $\n"
                        f"• ⏳ <b>Time-Stop :</b> Remis à zéro (20 jours à compter d'aujourd'hui)\n"
                    )
                    send_alpaca_telegram_message(msg)
                    results.append({"symbol": sym, "action": "T2_DEPLOYED", "new_pru": new_pru})
                    continue

        # --- D. DÉPLOIEMENT TRANCHE 3 (T3) --- (Horaires réguliers uniquement pour éviter les spreads élargis)
        t3_data = tranches.get("t3", {})
        p_t3 = float(t3_data.get("target_price", 0.0))
        if not in_extended_hours and status == "T2_ACTIVE" and not t3_data.get("executed") and price <= p_t3 and p_t3 > 0:
            qty_t3 = float(t3_data.get("qty", 0.0))
            if qty_t3 > 0:
                if shield_active and not t3_data.get("approved_under_shield"):
                    if not t3_data.get("pending_approval"):
                        t3_data["pending_approval"] = True
                        t3_data["pending_since"] = now_utc.isoformat()
                        tranches["t3"] = t3_data
                        pos["tranches_info"] = tranches
                        save_or_update_alpaca_live_position(pos)
                        w3_pct_msg = int(round(float(t3_data.get("weight_pct") or (float(tranches.get("w3") or 0.25) * 100))))
                        est_nom3 = round(price * qty_t3, 2)
                        est_pru3 = round((float(pos["nominal_invested"]) + est_nom3) / (qty_total + qty_t3), 2) if (qty_total + qty_t3) > 0 else price
                        msg = (
                            f"🛡️ <b>[ALPACA LIVE - BOUCLIER : VALIDATION RENFORT T3 REQUISE] : {sym}</b>\n\n"
                            f"• <b>Seuil Tranche 3 atteint :</b> {price:.2f} $ &lt;= {p_t3:.2f} $\n"
                            f"• <b>Renfort T3 prévu ({w3_pct_msg}%) :</b> {qty_t3} titres (~{est_nom3:.2f} $)\n"
                            f"• <b>PRU actuel :</b> {pru:.2f} $ → <b>PRU estimé après T3 :</b> {est_pru3:.2f} $\n"
                            f"• <b>Mode Bouclier :</b> {shield.get('reason')}\n\n"
                            f"👉 <i>Validation humaine requise sur /alpaca-live pour exécuter ou reporter ce renfort T3.</i>"
                        )
                        send_alpaca_telegram_message(msg)
                        results.append({"symbol": sym, "action": "PENDING_T3_APPROVAL", "price": price})
                    continue

                # Garde-fou anti-marge strict avant achat Tranche 3 (zéro marge)
                cash_ok_t3, avail_cash_t3, req_cash_t3, cash_err_t3 = _check_cash_for_buy_order(sym, qty_t3, price, label="T3")
                if not cash_ok_t3:
                    if not t3_data.get("cash_blocked_notified"):
                        t3_data["cash_blocked_notified"] = True
                        tranches["t3"] = t3_data
                        pos["tranches_info"] = tranches
                        save_or_update_alpaca_live_position(pos)
                        log_alpaca_live_audit(
                            "ANTI_MARGIN_BLOCK_T3",
                            details={
                                "symbol": sym,
                                "proposal_id": proposal_id,
                                "qty": qty_t3,
                                "price": price,
                                "available_cash": avail_cash_t3,
                                "required_cash": req_cash_t3,
                            },
                        )
                        send_alpaca_telegram_message(
                            f"🛑 <b>[ALPACA LIVE - ANTI-MARGE] RENFORT T3 BLOQUÉ : {sym}</b>\n\n"
                            f"• <b>Cash disponible :</b> {avail_cash_t3:.2f} $\n"
                            f"• <b>Montant requis (avec marge anti-slippage) :</b> {req_cash_t3:.2f} $\n"
                            f"• <i>Ordre bloqué pour empêcher tout passage en cash négatif (marge interdite).</i>"
                        )
                    results.append({"symbol": sym, "action": "T3_BLOCKED_INSUFFICIENT_CASH", "available_cash": avail_cash_t3, "required_cash": req_cash_t3})
                    continue

                t3_data.pop("cash_blocked_notified", None)
                logger.info(f"📥 [Agent 4 LIVE] Déclenchement Tranche 3 : ACHAT {qty_t3} {sym} @ ~{price:.2f} $...")
                ord_t3 = place_alpaca_order(sym, qty=qty_t3, side="buy", order_type="market")
                if ord_t3.get("success"):
                    f_price3 = float(ord_t3.get("filled_avg_price") or price)
                    f_qty3 = float(ord_t3.get("filled_qty") or qty_t3)
                    nom_t3 = round(f_price3 * f_qty3, 2)

                    old_nom = float(pos["nominal_invested"])
                    new_nom = round(old_nom + nom_t3, 2)
                    new_qty = round(qty_total + f_qty3, 4)
                    new_pru = round(new_nom / new_qty, 4) if new_qty > 0 else f_price3

                    # Recalcul TP1 & TP2 (lissage cycle)
                    new_tp1 = round(new_pru * 1.015, 2)
                    new_tp2 = round(new_pru * 1.025, 2)

                    t3_data["executed"] = True
                    t3_data["pending_approval"] = False
                    t3_data["price"] = f_price3
                    t3_data["qty"] = f_qty3
                    t3_data["nominal"] = nom_t3
                    t3_data["timestamp"] = now_utc.isoformat()
                    t3_data["order_id"] = ord_t3.get("order_id")

                    tranches["t3"] = t3_data
                    tranches["pru"] = new_pru
                    tranches["total_qty"] = new_qty
                    tranches["tp1_tactical"] = new_tp1
                    tranches["tp2_nominal"] = new_tp2

                    pos["status"] = "T3_ACTIVE"
                    pos["quantity"] = new_qty
                    pos["entry_price"] = new_pru
                    pos["nominal_invested"] = new_nom
                    pos["tp1_price"] = new_tp1
                    pos["tp2_price"] = new_tp2
                    pos["tranches_info"] = tranches
                    pos["last_tranche_at"] = now_utc # RESET Time-Stop à J+20 !

                    save_or_update_alpaca_live_position(pos)
                    log_alpaca_live_order({
                        "order_id": ord_t3.get("order_id"),
                        "client_order_id": f"{proposal_id}_T3",
                        "symbol": sym,
                        "side": "buy",
                        "type": "market",
                        "qty": qty_t3,
                        "filled_qty": f_qty3,
                        "filled_avg_price": f_price3,
                        "status": ord_t3.get("status"),
                        "raw": ord_t3.get("raw"),
                    })

                    w3_pct_msg = int(round(float(t3_data.get("weight_pct") or (float(tranches.get("w3") or 0.25) * 100))))
                    msg = (
                        f"📥 <b>[ALPACA LIVE] TRANCHE 3 EXÉCUTÉE : {sym}</b>\n\n"
                        f"• <b>Achat T3 ({w3_pct_msg}%) :</b> {f_qty3} titres @ {f_price3:.2f} $ ({nom_t3:.2f} $)\n"
                        f"• 🎯 <b>NOUVEAU PRU Recalculé :</b> {new_pru:.2f} $ (Total titres: {new_qty})\n"
                        f"• 🎯 <b>Nouveau TP1 (+1.5%) :</b> {new_tp1:.2f} $\n"
                        f"• 🎯 <b>Nouveau TP2 (+2.5%) :</b> {new_tp2:.2f} $\n"
                        f"• ⏳ <b>Time-Stop :</b> Remis à zéro (20 jours à compter d'aujourd'hui)\n"
                    )
                    send_alpaca_telegram_message(msg)
                    results.append({"symbol": sym, "action": "T3_DEPLOYED", "new_pru": new_pru})
                    continue

        # --- E. ATTEINTE DU TP1 (PRISE DE PROFIT 50% & BREAK-EVEN) ---
        if status in ("OPEN_T1", "T2_ACTIVE", "T3_ACTIVE") and price >= tp1:
            sell_qty = round(qty_total * 0.50, 4)
            if sell_qty > 0:
                logger.info(f"🎯 [Agent 4 LIVE] Vente TP1 (50%) : {sell_qty} {sym} @ ~{price:.2f} $...")
                ord_tp1 = place_alpaca_order(
                    sym,
                    qty=sell_qty,
                    side="sell",
                    order_type="market",
                    extended_hours=in_extended_hours,
                    fallback_price=price,
                )
                if ord_tp1.get("success"):
                    f_price = float(ord_tp1.get("filled_avg_price") or price)
                    f_sold = float(ord_tp1.get("filled_qty") or sell_qty)
                    realized_pnl_tp1 = round((f_price - pru) * f_sold, 2)

                    remaining_qty = round(qty_total - f_sold, 4)
                    remaining_nominal = round(remaining_qty * pru, 2)

                    tranches["tp1_executed"] = True
                    tranches["tp1_realized_pnl"] = realized_pnl_tp1
                    tranches.pop("stop_extended_until", None)

                    pos["status"] = "TP1_HIT"
                    pos["quantity"] = remaining_qty
                    pos["nominal_invested"] = remaining_nominal
                    pos["realized_pnl"] = round(float(pos.get("realized_pnl") or 0.0) + realized_pnl_tp1, 2)
                    pos["stop_loss_price"] = pru # Stop au Break-Even strict !
                    pos["tranches_info"] = tranches

                    save_or_update_alpaca_live_position(pos)
                    log_alpaca_live_order({
                        "order_id": ord_tp1.get("order_id"),
                        "client_order_id": f"{proposal_id}_TP1",
                        "symbol": sym,
                        "side": "sell",
                        "type": "market",
                        "qty": sell_qty,
                        "filled_qty": f_sold,
                        "filled_avg_price": f_price,
                        "status": ord_tp1.get("status"),
                        "raw": ord_tp1.get("raw"),
                    })

                    tp3_val = float(tranches.get("tp3_mm20") or 0.0)
                    next_tp_line = (
                        f"• 🎯 <b>Objectif TP2 (+3% - vente 50% du reste) :</b> {tp2:.2f} $\n"
                        f"• 🚀 <b>Objectif TP3 Final (MM20 - 25% solde) :</b> {tp3_val:.2f} $\n"
                        if tp3_val > tp2 else
                        f"• 🎯 <b>Objectif restant (TP2) :</b> {tp2:.2f} $\n"
                    )
                    msg = (
                        f"🎯 <b>[ALPACA LIVE] TP1 ATTEINT : {sym} !</b>\n\n"
                        f"• <b>Vente 50% réalisée :</b> {f_sold} titres @ {f_price:.2f} $\n"
                        f"• 💰 <b>Gain Réalisé :</b> +{realized_pnl_tp1:.2f} $ (+{((f_price - pru)/pru)*100:.1f}%)\n"
                        f"• 🛡️ <b>STOP-LOSS DÉPLACÉ AU BREAK-EVEN :</b> {pru:.2f} $ (Trade désormais garanti sans perte !)\n"
                        f"{next_tp_line}"
                    )
                    send_alpaca_telegram_message(msg)
                    results.append({"symbol": sym, "action": "TP1_HIT", "pnl": realized_pnl_tp1})
                    continue

        # --- F. ATTEINTE DU TP2 (SOIT VENTE 50% DU RESTE À +3% VERS TP3 MM20, SOIT CLÔTURE TOTALE) ---
        if status == "TP1_HIT" and price >= tp2:
            tp3_target = float(tranches.get("tp3_mm20") or 0.0)
            # Cas 1 : Forte hausse (MM20 > +3%) -> On vend 50% du reste (25% de la pos. initiale) à +3% et on passe en TP2_HIT vers TP3 (MM20)
            if tp3_target > tp2 and not tranches.get("tp2_executed"):
                sell_qty_tp2 = round(qty_total * 0.50, 4)
                if sell_qty_tp2 > 0:
                    logger.info(f"🚀 [Agent 4 LIVE] Vente TP2 (+3%, 50% du reste) : {sell_qty_tp2} {sym} @ ~{price:.2f} $ (Runner vers TP3 MM20 @ {tp3_target:.2f} $)...")
                    ord_tp2 = place_alpaca_order(
                        sym,
                        qty=sell_qty_tp2,
                        side="sell",
                        order_type="market",
                        extended_hours=in_extended_hours,
                        fallback_price=price,
                    )
                    if ord_tp2.get("success"):
                        f_price = float(ord_tp2.get("filled_avg_price") or price)
                        f_sold = float(ord_tp2.get("filled_qty") or sell_qty_tp2)
                        realized_pnl_tp2 = round((f_price - pru) * f_sold, 2)

                        remaining_qty = round(qty_total - f_sold, 4)
                        remaining_nominal = round(remaining_qty * pru, 2)
                        total_realized = round(float(pos.get("realized_pnl") or 0.0) + realized_pnl_tp2, 2)

                        tranches["tp2_executed"] = True
                        tranches["tp2_price_hit"] = tp2
                        tranches["tp2_realized_pnl"] = realized_pnl_tp2

                        pos["status"] = "TP2_HIT"
                        pos["quantity"] = remaining_qty
                        pos["nominal_invested"] = remaining_nominal
                        pos["realized_pnl"] = total_realized
                        pos["stop_loss_price"] = tp1  # Stop suiveur remonté au niveau du TP1 (+1.5% garanti sur le runner) !
                        pos["tp2_price"] = tp3_target # La cible affichée devient TP3 (MM20)
                        pos["tranches_info"] = tranches

                        save_or_update_alpaca_live_position(pos)
                        log_alpaca_live_order({
                            "order_id": ord_tp2.get("order_id"),
                            "client_order_id": f"{proposal_id}_TP2",
                            "symbol": sym,
                            "side": "sell",
                            "type": "market",
                            "qty": sell_qty_tp2,
                            "filled_qty": f_sold,
                            "filled_avg_price": f_price,
                            "status": ord_tp2.get("status"),
                            "raw": ord_tp2.get("raw"),
                        })

                        msg = (
                            f"🚀 <b>[ALPACA LIVE] TP2 (+3%) ATTEINT — PASSAGE EN TP3 (MM20) : {sym} !</b>\n\n"
                            f"• <b>Vente 50% du reste (25% initial) :</b> {f_sold} titres @ {f_price:.2f} $\n"
                            f"• 💰 <b>Gain Réalisé TP2 :</b> +{realized_pnl_tp2:.2f} $ (Cumul encaissé : +{total_realized:.2f} $)\n"
                            f"• 🛡️ <b>STOP SUIVEUR REMONTÉ À TP1 :</b> {tp1:.2f} $ (+1.5% garanti sur le solde !)\n"
                            f"• 🏆 <b>Objectif TP3 Final (MM20 sur les 25% restants : {remaining_qty} titres) :</b> {tp3_target:.2f} $\n"
                        )
                        send_alpaca_telegram_message(msg)
                        results.append({"symbol": sym, "action": "TP2_HIT", "pnl": realized_pnl_tp2, "tp3_target": tp3_target})
                        continue
            else:
                # Cas 2 : MM20 <= +3% -> Clôture intégrale sur TP2
                logger.info(f"🏆 [Agent 4 LIVE] Atteinte TP2 : Vente finale {qty_total} {sym} @ ~{price:.2f} $...")
                ord_tp2 = close_alpaca_position(sym, extended_hours=in_extended_hours, fallback_price=price)
                if ord_tp2.get("success"):
                    total_realized = _apply_close_result_to_pos(pos, ord_tp2, price, pru, "CLOSED")
                    save_or_update_alpaca_live_position(pos)
                    _log_close_order_if_present(ord_tp2, sym, proposal_id, "TP2_FINAL", qty_total, price)

                    msg = (
                        f"🏆 <b>[ALPACA LIVE] TP2 CIBLE FINALE ATTEINTE : {sym} !</b>\n\n"
                        f"• <b>Sortie intégrale :</b> {qty_total} titres @ {price:.2f} $\n"
                        f"• 🚀 <b>PROFIT TOTAL DU TRADE :</b> +{total_realized:.2f} $\n"
                    )
                    send_alpaca_telegram_message(msg)
                    results.append({"symbol": sym, "action": "CLOSED_TP2", "total_pnl": total_realized})
                    continue

        # --- G. ATTEINTE DU TP3 FINAL (MM20 SUR LES 25% RESTANTS) ---
        if status == "TP2_HIT":
            tp3_final = float(tranches.get("tp3_mm20") or tp2)
            if price >= tp3_final:
                logger.info(f"🏆 [Agent 4 LIVE] Atteinte TP3 (MM20) : Vente finale {qty_total} {sym} @ ~{price:.2f} $...")
                ord_tp3 = close_alpaca_position(sym, extended_hours=in_extended_hours, fallback_price=price)
                if ord_tp3.get("success"):
                    total_realized = _apply_close_result_to_pos(pos, ord_tp3, price, pru, "CLOSED")
                    save_or_update_alpaca_live_position(pos)
                    _log_close_order_if_present(ord_tp3, sym, proposal_id, "TP3_FINAL", qty_total, price)

                    msg = (
                        f"🏆 <b>[ALPACA LIVE] TP3 CIBLE FINALE (MM20) ATTEINTE : {sym} !</b>\n\n"
                        f"• <b>Sortie finale (25% solde) :</b> {qty_total} titres @ {price:.2f} $\n"
                        f"• 🚀 <b>PROFIT TOTAL DU TRADE (TP1 + TP2 + TP3) :</b> +{total_realized:.2f} $\n"
                    )
                    send_alpaca_telegram_message(msg)
                    results.append({"symbol": sym, "action": "CLOSED_TP3", "total_pnl": total_realized})
                    continue

        # Sauvegarde simple de la mise à jour des prix/PnL latent
        save_or_update_alpaca_live_position(pos)

    return {"processed": len(positions), "updates": results}


def approve_pending_stop(proposal_id, action="CLOSE"):
    """
    Action humaine de validation pour une position en attente de Stop (PENDING_STOP_APPROVAL)
    ou liquidation manuelle directe depuis l'interface.
    action : 'CLOSE' (liquidation au marché) ou 'EXTEND' (prolongation +20 jours avec mise en pause du Stop-Loss).
    """
    pos = get_alpaca_live_position_by_proposal(proposal_id)
    if not pos:
        return {"success": False, "error": "Position introuvable"}

    if action == "EXTEND" and pos.get("status") != "PENDING_STOP_APPROVAL":
        return {"success": False, "error": f"La position n'est pas en attente d'approbation (Statut actuel: {pos.get('status')})"}

    if action == "CLOSE" and pos.get("status") in ("CLOSED", "STOPPED", "STOP_BE", "CLOSED_TIME_STOP"):
        return {"success": False, "error": f"La position est déjà clôturée (Statut: {pos.get('status')})"}

    sym = pos["symbol"]
    qty = float(pos["quantity"])

    if action == "CLOSE":
        close_res = close_alpaca_position(sym)
        if close_res.get("success"):
            price = float(pos.get("current_price") or pos.get("entry_price"))
            pru = float(pos.get("entry_price"))
            pnl = round((price - pru) * qty, 2)
            pos["status"] = "STOPPED"
            pos["quantity"] = 0.0
            pos["realized_pnl"] = round(float(pos.get("realized_pnl") or 0.0) + pnl, 2)
            pos["unrealized_pnl"] = 0.0
            save_or_update_alpaca_live_position(pos)
            _log_close_order_if_present(close_res, sym, proposal_id, "MANUAL_CLOSE", qty, price)
            log_alpaca_live_audit("STOP_APPROVED_CLOSE", details={"symbol": sym, "proposal_id": proposal_id, "pnl": pnl})
            send_alpaca_telegram_message(f"✅ <b>[ALPACA LIVE] Liquidation confirmée par l'humain pour {sym}.</b> PnL: {pnl:+.2f} $")
            return {"success": True, "message": f"Position {sym} liquidée avec succès."}
        else:
            return {"success": False, "error": close_res.get("error")}

    elif action == "EXTEND":
        # Prolongation : restauration du statut réel de la position (TP2 > TP1 > T3 > T2 > T1)
        # + mise en pause de l'alerte Stop-Loss pendant toute la durée de prolongation (sinon re-déclenchement immédiat au cycle suivant)
        cfg = get_alpaca_live_config() or {}
        ext_days = int(cfg.get("time_stop_days") or 20)
        now_utc = datetime.now(timezone.utc)
        ext_until = now_utc + timedelta(days=ext_days)

        t_info = dict(pos.get("tranches_info") or {})
        if t_info.get("tp2_executed"):
            restored_status = "TP2_HIT"
        elif t_info.get("tp1_executed"):
            restored_status = "TP1_HIT"
        elif t_info.get("t3", {}).get("executed"):
            restored_status = "T3_ACTIVE"
        elif t_info.get("t2", {}).get("executed"):
            restored_status = "T2_ACTIVE"
        else:
            restored_status = "OPEN_T1"

        t_info["stop_extended_until"] = ext_until.isoformat()
        pos["status"] = restored_status
        pos["tranches_info"] = t_info
        pos["last_tranche_at"] = now_utc
        save_or_update_alpaca_live_position(pos)
        log_alpaca_live_audit(
            "STOP_EXTENDED",
            details={
                "symbol": sym,
                "proposal_id": proposal_id,
                "restored_status": restored_status,
                "stop_extended_until": ext_until.isoformat(),
            },
        )
        ext_date_str = ext_until.strftime("%d/%m/%Y")
        send_alpaca_telegram_message(
            f"🔄 <b>[ALPACA LIVE] Trade {sym} prolongé par l'humain (+{ext_days} jours).</b>\n"
            f"• Statut restauré : <b>{restored_status}</b>\n"
            f"• Alerte Stop-Loss mise en pause jusqu'au <b>{ext_date_str}</b> (objectifs TP1/TP2/TP3 maintenus)."
        )
        return {"success": True, "message": f"Trade {sym} prolongé (+{ext_days}J jusqu'au {ext_date_str}). Alerte Stop-Loss mise en pause."}

    return {"success": False, "error": "Action inconnue"}


def approve_pending_tranche(proposal_id, tranche_key="t2", action="BUY"):
    """
    Validation humaine d'un achat de renfort T2 ou T3 en Mode Bouclier Défensif.
    - action == 'BUY' : autorise l'achat de la tranche (et déclenche immédiatement un cycle de monitoring).
    - action == 'SKIP' : annule l'alerte en attente pour cette tranche.
    """
    pos = get_alpaca_live_position_by_proposal(proposal_id)
    if not pos:
        return {"success": False, "error": "Position introuvable"}

    t_key = str(tranche_key).lower().strip()
    if t_key not in ("t2", "t3"):
        return {"success": False, "error": "Tranche invalide (doit être t2 ou t3)"}

    tranches = pos.get("tranches_info") or {}
    t_data = tranches.get(t_key) or {}
    sym = pos["symbol"]

    if action == "BUY":
        t_data["approved_under_shield"] = True
        t_data["pending_approval"] = False
        tranches[t_key] = t_data
        pos["tranches_info"] = tranches
        save_or_update_alpaca_live_position(pos)
        log_alpaca_live_audit("TRANCHE_APPROVED_BUY", details={"symbol": sym, "proposal_id": proposal_id, "tranche": t_key.upper()})
        # Exécution immédiate si le marché régulier est ouvert
        monitor_and_update_live_positions()
        return {"success": True, "message": f"Renfort {t_key.upper()} validé pour {sym}."}

    elif action == "SKIP":
        t_data["pending_approval"] = False
        t_data["approved_under_shield"] = False
        tranches[t_key] = t_data
        pos["tranches_info"] = tranches
        save_or_update_alpaca_live_position(pos)
        log_alpaca_live_audit("TRANCHE_SKIPPED", details={"symbol": sym, "proposal_id": proposal_id, "tranche": t_key.upper()})
        send_alpaca_telegram_message(f"⏭️ <b>[ALPACA LIVE] Renfort {t_key.upper()} ignoré/reporté par l'humain pour {sym}.</b>")
        return {"success": True, "message": f"Renfort {t_key.upper()} reporté pour {sym}."}

    return {"success": False, "error": "Action inconnue"}
