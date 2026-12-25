"""
Worker Autonome Dédié - Agent 4 (Alpaca Trading Réel USD)
100% Indépendant et Isolé des Agents 1, 2 et 3 :
- Scan exclusif des actions américaines cotées en USD pendant les heures de Wall Street (15h30 - 22h00 CET)
- Gestion et pilotage des positions réelles (Tranches T1/T2/T3, TP1 50%, Breakeven, TP2, Time-Stop J+20)
- Heartbeat et état de santé écrits dans alpaca_live_state.json
"""

import os
import sys
import time
import json
import logging
from datetime import datetime, timezone
import pytz

# Setup path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.config import (
    ENABLE_AGENT_4_ALPACA_LIVE,
    ALPACA_LIVE_ENVELOPE_USD,
)
from src.alpaca_connector import (
    get_alpaca_account,
    get_alpaca_clock,
    is_alpaca_extended_hours,
    is_symbol_tradable_on_alpaca,
)
from src.db_connector import (
    get_watchlist_symbols,
    get_alpaca_live_config,
    get_alpaca_live_positions,
    get_recent_alpaca_live_daily_audits,
    log_alpaca_live_signal,
)
from src.sniper_scale_engine import generate_sniper_scale_analysis
from src.alpaca_live_engine import (
    is_live_trading_allowed,
    open_live_trade,
    monitor_and_update_live_positions,
    evaluate_defensive_shield_state,
)
from src.alpaca_audit_worker import run_daily_reconciliation_audit

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - [Agent 4 LIVE] - %(levelname)s - %(message)s"
)
logger = logging.getLogger("agent_trading.alpaca_live_worker")

STATE_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "alpaca_live_state.json")


def update_live_heartbeat(status="running", details=None):
    """Enregistre le heartbeat et l'état de l'Agent 4."""
    try:
        data = {
            "agent": "Agent 4 - Alpaca Live Trading",
            "status": status,
            "last_heartbeat": datetime.now(timezone.utc).isoformat(),
            "timestamp": int(time.time()),
            "details": details or {},
        }
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Erreur écriture heartbeat Agent 4 : {e}")


def get_usd_watchlist():
    """Filtre les symboles de la watchlist pour ne retenir que les actions US en USD."""
    all_syms = get_watchlist_symbols(only_active=True)
    usd_syms = []
    non_us_suffixes = [".PA", ".DE", ".AS", ".KS", ".L", ".MI", ".MC", ".BR", ".TO", ".AX"]
    for s in all_syms:
        sym = str(s).strip().upper()
        if not any(sym.endswith(suf) for suf in non_us_suffixes):
            usd_syms.append(sym)
    return list(set(usd_syms))


_LAST_DAILY_AUDIT_DATE = None


def _maybe_run_daily_audit():
    """Déclenche automatiquement l'audit de réconciliation quotidien chaque soir de bourse après 22h15 CET."""
    global _LAST_DAILY_AUDIT_DATE
    try:
        tz_paris = pytz.timezone("Europe/Paris")
        now_paris = datetime.now(timezone.utc).astimezone(tz_paris)
        if now_paris.weekday() >= 5:
            return
        if not ((now_paris.hour == 22 and now_paris.minute >= 15) or now_paris.hour == 23):
            return

        today_str = now_paris.date().isoformat()
        if _LAST_DAILY_AUDIT_DATE == today_str:
            return

        recent_audits = get_recent_alpaca_live_daily_audits(limit=3) or []
        if any(str(a.get("audit_date", ""))[:10] == today_str for a in recent_audits):
            _LAST_DAILY_AUDIT_DATE = today_str
            return

        logger.info(f"📋 [Agent 4] Déclenchement automatique de l'audit quotidien de réconciliation ({today_str})...")
        run_daily_reconciliation_audit(target_date=now_paris.date())
        _LAST_DAILY_AUDIT_DATE = today_str
    except Exception as e_aud:
        logger.error(f"⚠️ [Agent 4] Erreur lors de l'audit quotidien automatique : {e_aud}")


def run_alpaca_live_cycle():
    """Exécute un cycle de scan et de monitoring pour l'Agent 4."""
    _maybe_run_daily_audit()

    if not ENABLE_AGENT_4_ALPACA_LIVE:
        logger.info("⏸️ [Agent 4] Désactivé par configuration (ENABLE_AGENT_4_ALPACA_LIVE=false).")
        update_live_heartbeat("standby", {"message": "Désactivé par configuration"})
        return

    cfg = get_alpaca_live_config()
    if not cfg.get("trading_enabled", True):
        logger.info("🛑 [Agent 4] Kill-Switch actif dans la base de données. Scan en pause.")
        update_live_heartbeat("paused", {"message": "Kill-Switch actif"})
        return

    # Vérification de l'ouverture du marché US (horaires réguliers ou horaires élargis)
    clock = get_alpaca_clock()
    is_open = clock.get("is_open", False) if clock else False
    is_ext = (not is_open) and is_alpaca_extended_hours(clock)

    if not is_open and not is_ext:
        logger.info(f"🌙 [Agent 4] Marché US fermé hors horaires élargis (Prochaine ouverture: {clock.get('next_open') if clock else 'N/A'}). Scan ignoré.")
        update_live_heartbeat("market_closed", {"next_open": clock.get("next_open") if clock else None})
        return

    # 1. Monitoring et mise à jour des positions en cours (actif en horaires réguliers ET élargis)
    try:
        mon_res = monitor_and_update_live_positions()
        mode_lbl = "Horaires Élargis" if is_ext else "Marché Ouvert"
        logger.info(f"📊 [Agent 4 - {mode_lbl}] Surveillance positions : {mon_res.get('processed', 0)} actives analysées.")
    except Exception as e_mon:
        logger.error(f"⚠️ [Agent 4] Erreur lors du monitoring des positions : {e_mon}")

    # En horaires élargis (Pre-Market / After-Hours), on gère les sorties/TP/SL mais on n'ouvre pas de nouvelles entrées T1
    if is_ext:
        logger.info("🌅 [Agent 4] Horaires élargis (Pre-Market / After-Hours) : gestion TP/SL active, nouvelles entrées T1 en attente de l'ouverture US.")
        update_live_heartbeat("extended_hours", {"monitored": mon_res.get("processed", 0) if "mon_res" in locals() else 0})
        return

    # Si le Mode Bouclier Défensif est actif (manuel ou Macro Risk-Off / Exception Contrarienne / VIX),
    # on a déjà géré les TP1/TP2/TP3 et les renforts T2/T3 des positions engagées ci-dessus,
    # mais on bloque l'ouverture de tout nouveau trade T1.
    shield = evaluate_defensive_shield_state(cfg)
    if shield.get("active"):
        logger.info(f"🛡️ [Agent 4] Mode Bouclier Défensif ACTIF ({shield.get('reason')}) : TP et renforts T2/T3 actifs, nouveaux trades T1 bloqués.")
        update_live_heartbeat("defensive_shield", {
            "reason": shield.get("reason"),
            "macro_regime": shield.get("macro_regime"),
            "vix_value": shield.get("vix_value"),
            "monitored": mon_res.get("processed", 0) if "mon_res" in locals() else 0,
        })
        return

    # 2. Récupération des symboles US éligibles
    usd_symbols = get_usd_watchlist()
    if not usd_symbols:
        logger.info("ℹ️ [Agent 4] Aucun symbole US dans la watchlist.")
        update_live_heartbeat("running", {"active_symbols": 0})
        return

    # Positions déjà ouvertes pour éviter les doublons
    active_positions = get_alpaca_live_positions(active_only=True)
    active_symbols = set(p["symbol"].upper() for p in active_positions)

    # 3. Analyse technique et génération des signaux
    candidates_scanned = 0
    signals_found = 0

    for sym in usd_symbols:
        if sym in active_symbols:
            continue

        try:
            candidates_scanned += 1
            analysis = generate_sniper_scale_analysis(sym)
            if not analysis or "error" in analysis:
                continue

            verdict = analysis.get("verdict")
            currency = analysis.get("currency", "USD")

            if verdict == "DÉPLOIEMENT T1" and currency == "USD":
                signals_found += 1
                logger.info(f"⚡ [Agent 4 LIVE] SIGNAL DÉTECTÉ pour {sym} (Confluence: {analysis.get('confluence_score')}/10) !")

                # Enregistrement du signal
                log_alpaca_live_signal({
                    "symbol": sym,
                    "signal_type": "SNIPER_SCALE_USD",
                    "current_price": analysis.get("current_price"),
                    "confluence_score": analysis.get("confluence_score"),
                    "plan": analysis.get("plan"),
                    "action_plan": analysis.get("action_plan", "Déploiement Tranche 1"),
                    "executed": True,
                })

                # Exécution réelle Tranche 1
                open_res = open_live_trade({
                    "symbol": sym,
                    "entry_price": analysis.get("current_price"),
                    "scale_plan": analysis.get("plan"),
                    "confluence_score": analysis.get("confluence_score"),
                })

                if open_res.get("success"):
                    logger.info(f"✅ [Agent 4 LIVE] Trade T1 ouvert avec succès pour {sym} !")
                    active_symbols.add(sym)
                else:
                    logger.info(f"ℹ️ [Agent 4 LIVE] Ordre non exécuté pour {sym}: {open_res.get('reason')}")

        except Exception as e_sym:
            logger.error(f"❌ [Agent 4] Erreur analyse {sym} : {e_sym}")

    update_live_heartbeat("running", {
        "market_open": True,
        "scanned": candidates_scanned,
        "signals": signals_found,
        "active_positions_count": len(active_positions),
    })


def start_live_daemon():
    """Boucle principale du worker en tâche de fond (intervalle 3 minutes)."""
    logger.info("🟢 Démarrage du Worker Autonome Agent 4 (Alpaca Trading Réel)...")
    while True:
        try:
            run_alpaca_live_cycle()
        except Exception as e:
            logger.error(f"💥 Exception inattendue dans la boucle Agent 4 : {e}", exc_info=True)
            update_live_heartbeat("error", {"error": str(e)})

        time.sleep(180)  # Scan toutes les 3 minutes pendant les heures de marché


if __name__ == "__main__":
    start_live_daemon()
