"""
Worker d'Audit Quotidien & de Réconciliation - Agent 4 (Alpaca Trading Réel)
Exécuté chaque soir après la clôture des marchés US (22h15 CET) ou à la demande :
- Compare l'historique local (alpaca_live_orders, alpaca_live_positions) avec l'état officiel Alpaca API
- Détecte toute incohérence : positions orphelines, ordres hors robot, désynchronisation de quantité ou PRU
- Produit un rapport d'audit journalier stocké en base et notifié sur Telegram
"""

import os
import sys
import json
import logging
from datetime import datetime, date, timezone
import pytz

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.alpaca_connector import (
    get_alpaca_account,
    get_alpaca_positions,
    get_alpaca_orders,
    get_alpaca_activities,
)
from src.db_connector import (
    get_alpaca_live_positions,
    get_recent_alpaca_live_orders,
    save_alpaca_live_daily_audit,
    log_alpaca_live_audit,
)
from src.notification_engine import send_alpaca_telegram_message

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - [Agent 4 AUDIT] - %(levelname)s - %(message)s"
)
logger = logging.getLogger("agent_trading.alpaca_audit_worker")


def run_daily_reconciliation_audit(target_date=None):
    """
    Exécute l'audit complet de réconciliation entre la base PostgreSQL locale
    et le serveur de courtage Alpaca Markets.
    """
    audit_date = target_date or date.today()
    logger.info(f"🔍 Démarrage de l'audit de réconciliation Alpaca pour le {audit_date}...")

    inconsistencies = []
    status = "OK"

    # 1. Récupération des données Alpaca Officielles
    alpaca_account = get_alpaca_account(force_refresh=True) or {}
    alpaca_positions = get_alpaca_positions(force_refresh=True) or []
    alpaca_orders = get_alpaca_orders(status="all", limit=100) or []
    alpaca_activities = get_alpaca_activities(activity_types="FILL") or []

    # 2. Récupération des données locales
    local_active_positions = get_alpaca_live_positions(active_only=True) or []
    local_recent_orders = get_recent_alpaca_live_orders(limit=100) or []

    # Indexation pour comparaison
    alpaca_pos_map = {p["symbol"].upper(): p for p in alpaca_positions}
    local_pos_map = {p["symbol"].upper(): p for p in local_active_positions}

    # --- TEST 1 : COHÉRENCE DES POSITIONS OUVERTES ---
    # A. Positions chez Alpaca absentes de la base locale
    for sym, a_pos in alpaca_pos_map.items():
        if sym not in local_pos_map:
            inc = {
                "type": "ORPHAN_BROKER_POSITION",
                "symbol": sym,
                "severity": "CRITICAL",
                "details": f"Position ouverte sur Alpaca ({a_pos['qty']} titres) introuvable dans la base locale !",
                "alpaca_qty": a_pos["qty"],
                "local_qty": 0,
            }
            inconsistencies.append(inc)
            status = "DISCREPANCY"

    # B. Positions en base locale absentes d'Alpaca
    for sym, l_pos in local_pos_map.items():
        if sym not in alpaca_pos_map:
            inc = {
                "type": "PHANTOM_LOCAL_POSITION",
                "symbol": sym,
                "severity": "CRITICAL",
                "details": f"Position marquée active en base locale ({l_pos['quantity']} titres) mais inexistante sur Alpaca !",
                "alpaca_qty": 0,
                "local_qty": float(l_pos["quantity"]),
            }
            inconsistencies.append(inc)
            status = "DISCREPANCY"

    # C. Écart de quantité ou de PRU sur positions communes
    for sym in set(alpaca_pos_map.keys()).intersection(set(local_pos_map.keys())):
        a_p = alpaca_pos_map[sym]
        l_p = local_pos_map[sym]

        qty_diff = abs(float(a_p["qty"]) - float(l_p["quantity"]))
        if qty_diff > 0.001:
            inc = {
                "type": "QUANTITY_MISMATCH",
                "symbol": sym,
                "severity": "HIGH",
                "details": f"Écart de quantité pour {sym} : Alpaca={a_p['qty']} vs Local={l_p['quantity']}",
                "alpaca_qty": a_p["qty"],
                "local_qty": float(l_p["quantity"]),
            }
            inconsistencies.append(inc)
            status = "DISCREPANCY"

        pru_diff_pct = abs(float(a_p["avg_entry_price"]) - float(l_p["entry_price"])) / float(l_p["entry_price"]) * 100 if float(l_p["entry_price"]) > 0 else 0
        if pru_diff_pct > 1.0: # Plus de 1% d'écart de PRU
            inc = {
                "type": "PRU_MISMATCH",
                "symbol": sym,
                "severity": "MEDIUM",
                "details": f"Écart de PRU pour {sym} (>1%) : Alpaca={a_p['avg_entry_price']}$ vs Local={l_p['entry_price']}$",
                "alpaca_pru": a_p["avg_entry_price"],
                "local_pru": float(l_p["entry_price"]),
            }
            inconsistencies.append(inc)
            if status != "DISCREPANCY":
                status = "WARNING"

    # --- TEST 2 : COHÉRENCE DES ORDRES DU JOUR ---
    local_order_ids = set(
        str(o.get("alpaca_order_id") or o.get("order_id"))
        for o in local_recent_orders
        if (o.get("alpaca_order_id") or o.get("order_id"))
    )
    alpaca_orders_today = []
    matched_orders_count = 0

    for a_ord in alpaca_orders:
        created_str = a_ord.get("created_at", "")
        # Vérification si l'ordre date d'aujourd'hui
        if str(audit_date) in created_str:
            alpaca_orders_today.append(a_ord)
            ord_id = str(a_ord.get("id"))
            if ord_id in local_order_ids:
                matched_orders_count += 1
            else:
                inc = {
                    "type": "UNTRACKED_EXTERNAL_ORDER",
                    "symbol": a_ord.get("symbol"),
                    "order_id": ord_id,
                    "severity": "WARNING",
                    "details": f"Ordre Alpaca passé aujourd'hui ({a_ord.get('side')} {a_ord.get('qty')} {a_ord.get('symbol')}) non tracé dans alpaca_live_orders.",
                }
                inconsistencies.append(inc)
                if status != "DISCREPANCY":
                    status = "WARNING"

    # --- TEST 3 : STATUT DU COMPTE ET CASH ---
    cash_real = float(alpaca_account.get("cash", 0.0))
    equity_real = float(alpaca_account.get("equity", 0.0))

    # Rédaction du rapport de synthèse
    summary_lines = [
        f"📊 **RAPPORT D'AUDIT & RÉCONCILIATION ALPACA - {audit_date}**",
        f"• **Statut Global :** {'✅ PARFAIT (Zéro Incohérence)' if status == 'OK' else ('⚠️ AVERTISSEMENT' if status == 'WARNING' else '🚨 ANOMALIE DÉTECTÉE')}",
        f"• **Compte Réel Alpaca :** Equity: {equity_real:.2f} $ | Cash: {cash_real:.2f} $",
        f"• **Positions en direct :** {len(alpaca_positions)} sur Alpaca | {len(local_active_positions)} en base locale",
        f"• **Ordres du jour rapprochés :** {matched_orders_count} / {len(alpaca_orders_today)} ordres",
    ]

    if inconsistencies:
        summary_lines.append("\n**Détail des anomalies détectées :**")
        for idx, inc in enumerate(inconsistencies, 1):
            summary_lines.append(f"{idx}. [{inc['severity']}] {inc['type']} : {inc['details']}")
    else:
        summary_lines.append("\n✨ **Synchronisation parfaite :** Toutes les positions, tranches et ordres réels correspondent trait pour trait aux registres du broker Alpaca.")

    summary_report = "\n".join(summary_lines)

    # 3. Sauvegarde du rapport en base
    save_alpaca_live_daily_audit(
        audit_date=audit_date,
        status=status,
        local_positions_count=len(local_active_positions),
        alpaca_positions_count=len(alpaca_positions),
        orders_matched_count=matched_orders_count,
        inconsistencies=inconsistencies,
        summary_report=summary_report,
    )

    log_alpaca_live_audit("DAILY_RECONCILIATION_AUDIT", details={"date": str(audit_date), "status": status, "inconsistencies_count": len(inconsistencies)})

    # 4. Notification Telegram sur le canal dédié
    tg_msg = (
        f"📋 <b>[ALPACA LIVE] AUDIT QUOTIDIEN DE RÉCONCILIATION ({audit_date})</b>\n\n"
        f"• <b>Statut :</b> {'✅ <b>CONFORME (100% Synchro)</b>' if status == 'OK' else ('⚠️ <b>AVERTISSEMENT</b>' if status == 'WARNING' else '🚨 <b>DIVERGENCE CONSTATÉE</b>')}\n"
        f"• <b>Equity :</b> {equity_real:.2f} $ | <b>Cash :</b> {cash_real:.2f} $\n"
        f"• <b>Positions vérifiées :</b> {len(alpaca_positions)} Alpaca vs {len(local_active_positions)} Base Locale\n"
        f"• <b>Anomalies détectées :</b> {len(inconsistencies)}\n\n"
    )
    if inconsistencies:
        tg_msg += "⚠️ <i>Des écarts ont été consignés dans le rapport journalier consultable sur /alpaca-live.</i>"
    else:
        tg_msg += "✨ <i>Zéro divergence. L'historique local est en concordance exacte avec les registres d'Alpaca Markets.</i>"

    send_alpaca_telegram_message(tg_msg)
    logger.info(f"✅ Audit de réconciliation terminé avec le statut {status}.")

    return {
        "status": status,
        "date": str(audit_date),
        "inconsistencies": inconsistencies,
        "summary": summary_report,
    }


if __name__ == "__main__":
    run_daily_reconciliation_audit()
