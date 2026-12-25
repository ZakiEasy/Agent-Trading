import os
import sys
import time
import json
import logging
from datetime import datetime
import pytz
import concurrent.futures

# Set up path so we can import src modules
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from src.db_connector import (
    get_watchlist_symbols,
    log_trading_signal,
    log_robot_scan_history,
    purge_robot_logs,
)
from src.institutional_engine import generate_8_step_protocol_analysis
from src.sniper_scale_engine import generate_sniper_scale_analysis
from src.config import (
    CAPITAL_REFERENCE_DEFAULT,
    ENABLE_AGENT_1_SNIPER_STRICT,
    ENABLE_AGENT_2_SNIPER_SCALE,
    ENABLE_AGENT_3_ALPACA_SCALE,
)
from src.paper_trading_engine import execute_paper_trade, update_paper_positions
from src.market_data import fetch_market_data
from src.trading212_execution_engine import execution_engine

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)

ROBOT_STATE_FILE = os.path.join(os.path.dirname(__file__), "robot_state.json")


def is_market_open():
    """
    Vérifie si on est dans les heures d'ouverture des bourses (Europe + US).
    Ouverture : 08:00 heure de Paris (marchés allemands)
    Fermeture : 16:00 heure de New York (clôture US, gère automatiquement le décalage d'hiver).
    """
    paris_tz = pytz.timezone("Europe/Paris")
    ny_tz = pytz.timezone("America/New_York")

    now_utc = datetime.now(pytz.utc)
    now_paris = now_utc.astimezone(paris_tz)
    now_ny = now_utc.astimezone(ny_tz)

    if now_paris.weekday() >= 5:  # 5=Samedi, 6=Dimanche
        return False

    is_after_open = now_paris.time() >= datetime.strptime("08:00", "%H:%M").time()
    is_before_close = now_ny.time() <= datetime.strptime("16:00", "%H:%M").time()

    return is_after_open and is_before_close


def get_robot_mode():
    """Lit l'état du robot (normal ou active) depuis le fichier JSON."""
    if os.path.exists(ROBOT_STATE_FILE):
        try:
            with open(ROBOT_STATE_FILE, "r") as f:
                state = json.load(f)
                return state.get("mode", "normal")  # "normal" (10m) or "active" (1m)
        except Exception as e:
            logging.error(f"Erreur de lecture du mode : {e}")
    return "normal"


def update_robot_heartbeat(status="running", details=None):
    """Enregistre le heartbeat du robot dans robot_state.json pour le monitoring."""
    try:
        state = {}
        if os.path.exists(ROBOT_STATE_FILE):
            try:
                with open(ROBOT_STATE_FILE, "r") as f:
                    state = json.load(f)
            except:
                state = {}
        state.update({
            "status": status,
            "last_heartbeat": datetime.now(pytz.utc).isoformat(),
            "last_heartbeat_timestamp": int(datetime.now(pytz.utc).timestamp()),
            "details": details or {},
        })
        with open(ROBOT_STATE_FILE, "w") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        logging.error(f"Erreur écriture heartbeat: {e}")


def analyze_symbol_for_both_agents(sym):
    """
    Exécute l'analyse en concurrence pour les deux agents :
      - Agent 1 : Sniper V1 (Strict 1 ATR SL)
      - Agent 2 : Sniper & Scale (Hybride 3 Tranches & Macro SL)
    """
    sniper_res = None
    scale_res = None

    try:
        sniper_res = generate_8_step_protocol_analysis(sym, CAPITAL_REFERENCE_DEFAULT)
    except Exception as e:
        logging.error(f"Erreur analyse Sniper Strict pour {sym} : {e}")

    try:
        scale_res = generate_sniper_scale_analysis(sym)
    except Exception as e:
        logging.error(f"Erreur analyse Sniper & Scale pour {sym} : {e}")

    return {
        "symbol": sym,
        "sniper": sniper_res,
        "scale": scale_res,
    }


def run_scan():
    st_a1 = "ACTIF" if ENABLE_AGENT_1_SNIPER_STRICT else "STAND BY"
    st_a2 = "ACTIF" if ENABLE_AGENT_2_SNIPER_SCALE else "STAND BY"
    st_a3 = "ACTIF" if ENABLE_AGENT_3_ALPACA_SCALE else "STAND BY"
    logging.info(f"Lancement du scan multi-agents [Agent 1: {st_a1} | Agent 2: {st_a2} | Agent 3 (Alpaca): {st_a3}]...")
    if not (ENABLE_AGENT_1_SNIPER_STRICT or ENABLE_AGENT_2_SNIPER_SCALE or ENABLE_AGENT_3_ALPACA_SCALE):
        logging.info("⏸️ Tous les agents Paper (Agents 1, 2 et 3) sont en STAND BY. Scan et notifications Paper ignorés.")
        try:
            with open(os.path.join(os.path.dirname(__file__), "paper_health.json"), "w") as f:
                json.dump(
                    {
                        "last_execution": datetime.now(pytz.UTC).isoformat(),
                        "status": "standby",
                        "agents": [],
                        "standby_agents": ["sniper_strict", "sniper_scale", "alpaca_scale"],
                    },
                    f,
                )
        except Exception:
            pass
        return
    try:
        watchlist = get_watchlist_symbols(only_active=True)
        
        # Récupérer les paires (symbole, stratégie) actives en Paper Trading
        active_pairs = set()
        open_paper_symbols = []
        try:
            from src.db_connector import get_db_connection
            with get_db_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT DISTINCT symbol, strategy 
                        FROM public.paper_trading_positions 
                        WHERE status IN ('OPEN', 'OPEN_T1', 'T2_ACTIVE', 'T3_ACTIVE', 'TP1_HIT');
                    """)
                    for row in cur.fetchall():
                        sym_row = row[0]
                        strat_row = row[1] or "sniper_strict"
                        active_pairs.add((sym_row, strat_row))
                        open_paper_symbols.append(sym_row)
            open_paper_symbols = list(set(open_paper_symbols))
        except Exception as e:
            logging.error(f"Erreur recup symbols paper trading: {e}")

        all_symbols_to_fetch = list(set(watchlist + open_paper_symbols))

        if not all_symbols_to_fetch:
            logging.info("Watchlist et positions paper vides.")
            return

        # --- PAPER TRADING UPDATE (Prix de marché en temps réel) ---
        from src.utils.market_utils import is_market_open
        current_prices = {}
        for sym in all_symbols_to_fetch:
            try:
                # Sécurité stricte : Ne mettre à jour les positions que si le marché officiel est ouvert
                if not is_market_open(sym):
                    continue

                res = fetch_market_data(sym)
                if res and isinstance(res, tuple) and len(res) == 2:
                    _, data = res
                    if data is not None and hasattr(data, "empty") and not data.empty:
                        # Protection anti-données obsolètes (ex: fallback snapshot figé)
                        last_date = data.index[-1]
                        try:
                            last_dt = pd.to_datetime(last_date).tz_localize(None)
                            diff_days = (datetime.now() - last_dt).days
                            if diff_days > 4:
                                logging.warning(f"⚠️ Données obsolètes ignorées pour {sym} (dernière bougie il y a {diff_days} jours).")
                                continue
                        except Exception:
                            pass
                        current_prices[sym] = float(data.iloc[-1]["Close"])
            except Exception as e:
                logging.error(f"Erreur recup prix {sym}: {e}")

        try:
            update_paper_positions(current_prices)
            # Update health status
            try:
                active_agents = []
                if ENABLE_AGENT_1_SNIPER_STRICT: active_agents.append("sniper_strict")
                if ENABLE_AGENT_2_SNIPER_SCALE: active_agents.append("sniper_scale")
                if ENABLE_AGENT_3_ALPACA_SCALE: active_agents.append("alpaca_scale")
                with open(
                    os.path.join(os.path.dirname(__file__), "paper_health.json"), "w"
                ) as f:
                    json.dump(
                        {
                            "last_execution": datetime.now(pytz.UTC).isoformat(),
                            "status": "operational",
                            "agents": active_agents,
                            "standby_agents": [a for a in ["sniper_strict", "sniper_scale", "alpaca_scale"] if a not in active_agents],
                        },
                        f,
                    )
            except:
                pass
        except Exception as e_paper_update:
            logging.error(f"⚠️ Erreur MAJ Paper Trading: {e_paper_update}")

        # --- TRADING 212 LIVE MONITORING (Hors Paper Trading) ---
        try:
            execution_engine.update_positions_monitoring(current_prices)
        except Exception as e_t212_mon:
            logging.error(f"⚠️ Erreur monitoring Trading 212: {e_t212_mon}")

        # ----------------------------
        # FILTRE DES HORAIRES DE MARCHÉ RÉGULIERS (STRICT)
        # ----------------------------
        paris_tz = pytz.timezone('Europe/Paris')
        now_paris = datetime.now(paris_tz)
        is_weekend = now_paris.weekday() >= 5
        is_nocturnal = now_paris.hour >= 22 or now_paris.hour < 8

        if is_weekend:
            logging.info(f"⏸️  Week-end ({now_paris.strftime('%A %H:%M CET')}) : Les marchés boursiers sont fermés. Scan ignoré.")
            return

        if is_nocturnal:
            logging.info(f"🌙 Nuit ({now_paris.strftime('%H:%M CET')}) : Marchés fermés. Scan et ouvertures de trades ignorés jusqu'à 08h00 CET.")
            return

        from src.utils.market_utils import is_market_open
        
        valid_watchlist = []
        for sym in watchlist:
            if is_market_open(sym):
                valid_watchlist.append(sym)
            else:
                logging.debug(f"⏭️  Scan ignoré pour {sym}: Marché actuellement fermé.")

        if not valid_watchlist:
            logging.info("Aucun actif de la watchlist n'a son marché actuellement ouvert.")
            return

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            future_to_sym = {
                executor.submit(analyze_symbol_for_both_agents, sym): sym
                for sym in valid_watchlist
            }
            for future in concurrent.futures.as_completed(future_to_sym, timeout=90):
                try:
                    res_dual = future.result()
                    if not res_dual:
                        continue

                    sym = res_dual["symbol"]
                    analysis_sniper = res_dual.get("sniper")
                    analysis_scale = res_dual.get("scale")

                    # =========================================================
                    # 1. ÉVALUATION AGENT 1 : SNIPER STRICT SL (V5)
                    # =========================================================
                    if analysis_sniper and isinstance(analysis_sniper, dict) and "error" not in analysis_sniper:
                        r_dict = {
                            "symbol": analysis_sniper.get("symbol"),
                            "name": analysis_sniper.get("name", analysis_sniper.get("symbol")),
                            "category": analysis_sniper.get("category", "Autres"),
                            "category_icon": analysis_sniper.get("category_icon", "📦"),
                            "is_pea": analysis_sniper.get("is_pea", False),
                            "account_type": analysis_sniper.get("account_type", "CTO (US)"),
                            "sharia": analysis_sniper.get("sharia", "NON CONFORME"),
                            "price": analysis_sniper.get("current_price", 0.0),
                            "drop": analysis_sniper.get("drop", 0.0),
                            "drop_nature": "SURRÉACTION CONJONCTURELLE"
                            if analysis_sniper.get("pullback_valid")
                            else "REPLI EN COURS",
                            "avg_daily_volume": analysis_sniper.get("avg_daily_volume", 0.0),
                            "has_min_liquidity": True,
                            "sector_rel": "SURPERFORMANCE"
                            if analysis_sniper.get("trend_following_valid")
                            else "EN LIGNE",
                            "sector_etf": "SPY",
                            "rsi": analysis_sniper.get("rsi", 50.0),
                            "rsi_divergence": analysis_sniper.get("rsi_divergence", "AUCUNE"),
                            "confluence_score": analysis_sniper.get("confluence_score", 0),
                            "verdict": analysis_sniper.get("verdict", "ÉVITER - HORS CRITÈRES"),
                            "verdict_badge": analysis_sniper.get("verdict_badge", "badge-neutral"),
                            "verdict_action": analysis_sniper.get("verdict_action", ""),
                            "verdict_swing": analysis_sniper.get(
                                "verdict_swing", analysis_sniper.get("verdict", "ÉVITER")
                            ),
                            "verdict_swing_badge": analysis_sniper.get(
                                "verdict_swing_badge", "badge-neutral"
                            ),
                            "verdict_swing_action": analysis_sniper.get(
                                "verdict_swing_action", ""
                            ),
                            "verdict_sniper": analysis_sniper.get(
                                "verdict_sniper", "NON ÉLIGIBLE"
                            ),
                            "verdict_sniper_badge": analysis_sniper.get(
                                "verdict_sniper_badge", "badge-neutral"
                            ),
                            "verdict_sniper_action": analysis_sniper.get(
                                "verdict_sniper_action", ""
                            ),
                            "action_plan": analysis_sniper.get("action_plan", ""),
                            "execution_timing": analysis_sniper.get("execution_timing"),
                            "pricing_plan": analysis_sniper.get("pricing_plan", {}),
                            "pricing_plan_sniper": analysis_sniper.get("pricing_plan_sniper"),
                            "currency": analysis_sniper.get("currency", "EUR"),
                        }

                        # Enregistrement systématique de l'historique de scan
                        log_robot_scan_history(r_dict)

                        if (
                            "ACHAT" in str(r_dict["verdict_swing"])
                            or "ACHAT" in str(r_dict["verdict_sniper"])
                            or "ATTENDRE" in str(r_dict["verdict_sniper"])
                        ):
                            # Auto-exécution Paper Trading pour Agent 1 (Uniquement si actif)
                            if ENABLE_AGENT_1_SNIPER_STRICT and ("ACHAT" in str(r_dict["verdict_swing"]) or "ACHAT" in str(r_dict["verdict_sniper"])):
                                if (sym, "sniper_strict") not in active_pairs:
                                    try:
                                        pricing = r_dict.get("pricing_plan_sniper", {})
                                        if not pricing:
                                            pricing = r_dict.get("pricing_plan", {})
                                        entry = pricing.get("entry", r_dict.get("price", 0.0))
                                        sl = pricing.get("sl", pricing.get("stop_loss", 0.0))
                                        tp1 = pricing.get("tp1", pricing.get("take_profit_1", 0.0))
                                        tp2 = pricing.get("tp2", pricing.get("take_profit_2", 0.0))
                                        currency = r_dict.get("currency", "EUR")

                                        if entry > 0:
                                            proposal_id = f"PAPER_SNIPER_{sym}_{int(time.time())}"
                                            paper_proposal = {
                                                "proposal_id": proposal_id,
                                                "symbol": sym,
                                                "strategy": "sniper_strict",
                                                "currency": currency,
                                                "entry_price": entry,
                                                "stop_loss_price": sl,
                                                "tp1_price": tp1,
                                                "tp2_price": tp2,
                                                "trade_plan": {
                                                    "strategy_type": "Agent 1 : Sniper Strict SL (1 ATR)",
                                                    "entry_price": entry,
                                                    "stop_loss_price": sl,
                                                    "tp1_price": tp1,
                                                    "tp2_price": tp2,
                                                    "currency_symbol": "€" if currency == "EUR" else "$",
                                                    "sector": r_dict.get("category", "Unknown"),
                                                },
                                            }
                                            paper_res = execute_paper_trade(paper_proposal)
                                            if paper_res.get("status") == "success":
                                                active_pairs.add((sym, "sniper_strict"))
                                                logging.info(f"🟢 [Agent 1 Sniper Strict] Trade exécuté pour {sym}")

                                                # Notification Telegram Agent 1
                                                try:
                                                    from src.notification_engine import send_telegram_message
                                                    cur_s = "€" if currency == "EUR" else "$"
                                                    msg = (
                                                        f"🤖 <b>NOUVEAU SIGNAL [AGENT 1 : SNIPER STRICT] : {sym}</b>\n\n"
                                                        f"• <b>Verdict :</b> {r_dict.get('verdict_swing', '')} | {r_dict.get('verdict_sniper', '')}\n"
                                                        f"• <b>Entrée :</b> {entry:.2f} {cur_s}\n"
                                                        f"• <b>Stop-Loss (1 ATR) :</b> {sl:.2f} {cur_s}\n"
                                                        f"• <b>TP1 (50%) :</b> {tp1:.2f} {cur_s}\n\n"
                                                        f"🔍 <i>{r_dict.get('action_plan', '')}</i>"
                                                    )
                                                    send_telegram_message(msg)
                                                except Exception as e_tg:
                                                    logging.error(f"Erreur Telegram Agent 1 : {e_tg}")
                                    except Exception as ex_p:
                                        logging.error(f"Erreur exécution Paper Trading Agent 1 pour {sym}: {ex_p}")

                                # Proposition Trading 212 semi-automatique (Hors Paper Trading - Go Humain requis)
                                try:
                                    strat_t212 = "Sniper" if "ACHAT" in str(r_dict.get("verdict_sniper", "")) else "Mean Reversion"
                                    res_t212 = execution_engine.propose_trade(
                                        symbol=sym,
                                        entry_price=entry,
                                        strategy_type=strat_t212,
                                        custom_sl_price=sl,
                                        custom_tp1_price=tp1,
                                        custom_tp2_price=tp2,
                                        notes=f"Signal autonome robot ({strat_t212}) - Confluence: {r_dict.get('confluence_score', 'N/A')}/10"
                                    )
                                    if res_t212.get("success"):
                                        logging.info(f"📋 [Trading 212 Hors Paper] Proposition soumise pour {sym} ({strat_t212})")
                                except Exception as ex_t212:
                                    logging.error(f"Erreur proposition Trading 212 pour {sym}: {ex_t212}")

                            log_trading_signal(r_dict)

                    # =========================================================
                    # 2. ÉVALUATION AGENT 2 : HYBRIDE "SNIPER & SCALE" (Stand By)
                    # =========================================================
                    if ENABLE_AGENT_2_SNIPER_SCALE and analysis_scale and isinstance(analysis_scale, dict) and "error" not in analysis_scale:
                        scale_verdict = analysis_scale.get("verdict")
                        if scale_verdict == "DÉPLOIEMENT T1":
                            if (sym, "sniper_scale") not in active_pairs:
                                try:
                                    plan = analysis_scale.get("plan", {})
                                    p_t1 = plan.get("p_t1", analysis_scale.get("current_price", 0.0))
                                    p_tp1 = plan.get("tp1") or plan.get("tp1_tactical") or round(p_t1 * 1.015, 2)
                                    p_tp2 = plan.get("tp2") or plan.get("tp_nominal") or round(p_t1 * 1.025, 2)
                                    currency = analysis_scale.get("currency", "EUR")

                                    scale_proposal = {
                                        "proposal_id": f"PAPER_SCALE_{sym}_{int(time.time())}",
                                        "symbol": sym,
                                        "strategy": "sniper_scale",
                                        "currency": currency,
                                        "entry_price": p_t1,
                                        "stop_loss_price": plan.get("macro_sl"),
                                        "tp1_price": p_tp1,
                                        "tp2_price": p_tp2,
                                        "scale_plan": plan,
                                        "grade": analysis_scale.get("grade_info", {}).get("grade", "BBB"),
                                        "trade_plan": {
                                            "strategy_type": "Agent 2 : Sniper & Scale Hybride",
                                            "grade": analysis_scale.get("grade_info", {}).get("grade", "BBB"),
                                            "entry_price": p_t1,
                                            "p_t2": plan.get("p_t2"),
                                            "p_t3": plan.get("p_t3"),
                                            "pru_estime": plan.get("pru_cible_estime"),
                                            "macro_sl": plan.get("macro_sl"),
                                            "tp1": p_tp1,
                                            "tp2": p_tp2,
                                            "tp_nominal": p_tp2,
                                            "tp_relief": plan.get("tp_lissage"),
                                            "currency_symbol": "€" if currency == "EUR" else "$",
                                        },
                                    }

                                    scale_res = execute_paper_trade(scale_proposal)
                                    if scale_res.get("status") == "success":
                                        active_pairs.add((sym, "sniper_scale"))
                                        logging.info(f"🦅 [Agent 2 Sniper & Scale] Trade ouvert avec succès pour {sym} (T1 @ {p_t1:.2f}, TP1 @ {p_tp1:.2f})")

                                        # Notification Telegram Agent 2
                                        try:
                                            from src.notification_engine import send_telegram_message
                                            cur_s = "€" if currency == "EUR" else "$"
                                            dist_tp1_pct = ((p_tp1 - p_t1) / p_t1) * 100 if p_t1 > 0 else 1.5
                                            w1_pct = int(round(float(plan.get("w1") or 0.40) * 100))
                                            w2_pct = int(round(float(plan.get("w2") or 0.35) * 100))
                                            w3_pct = int(round(float(plan.get("w3") or 0.25) * 100))
                                            msg = (
                                                f"🦅 <b>NOUVEAU SIGNAL [AGENT 2 : SNIPER & SCALE] : {sym}</b>\n\n"
                                                f"• <b>Verdict :</b> DÉPLOIEMENT T1 (Confluence {analysis_scale.get('confluence_score')}/10)\n"
                                                f"• <b>Grade Forteresse :</b> {analysis_scale.get('grade_info', {}).get('grade')} ({w1_pct}% / {w2_pct}% / {w3_pct}%)\n"
                                                f"• <b>Tranche 1 (Sniper {w1_pct}%) :</b> {p_t1:.2f} {cur_s}\n"
                                                f"• 🎯 <b>TP1 Tactique (50% & BE) :</b> {p_tp1:.2f} {cur_s} (+{dist_tp1_pct:.1f}%)\n"
                                                f"• 🎯 <b>TP2 Cible Finale (50%) :</b> {p_tp2:.2f} {cur_s} (MM20 / VWAP)\n"
                                                f"• <b>Tranche 2 (Structure {w2_pct}%) :</b> {plan.get('p_t2'):.2f} {cur_s}\n"
                                                f"• <b>Tranche 3 (Capitulation {w3_pct}%) :</b> {plan.get('p_t3'):.2f} {cur_s}\n"
                                                f"• <b>Stop-Loss Macro :</b> {plan.get('macro_sl'):.2f} {cur_s} ({plan.get('atr_multiplier')} ATR Hebdo)\n"
                                                f"• <b>Sortie Soulagement :</b> {plan.get('tp_lissage'):.2f} {cur_s} (PRU + 3% si lissage)\n\n"
                                                f"🛡️ <i>Prise de profit tactique TP1 + lissage de cycle si repli.</i>"
                                            )
                                            send_telegram_message(msg)
                                        except Exception as e_tg2:
                                            logging.error(f"Erreur Telegram Agent 2 : {e_tg2}")
                                    else:
                                        logging.info(f"ℹ️ [Agent 2 Sniper & Scale] Ordre non exécuté pour {sym}: {scale_res.get('message')}")
                                except Exception as ex_scale:
                                    logging.error(f"Erreur exécution Paper Trading Agent 2 pour {sym}: {ex_scale}")

                    # =========================================================
                    # 3. ÉVALUATION AGENT 3 : ALPACA "SNIPER & SCALE" (ACTIF)
                    # =========================================================
                    if ENABLE_AGENT_3_ALPACA_SCALE and analysis_scale and isinstance(analysis_scale, dict) and "error" not in analysis_scale:
                        scale_verdict = analysis_scale.get("verdict")
                        currency = analysis_scale.get("currency", "EUR")
                        if scale_verdict == "DÉPLOIEMENT T1" and currency == "USD":
                            if (sym, "alpaca_scale") not in active_pairs:
                                try:
                                    plan = analysis_scale.get("plan", {})
                                    p_t1 = plan.get("p_t1", analysis_scale.get("current_price", 0.0))
                                    p_tp1 = plan.get("tp1") or plan.get("tp1_tactical") or round(p_t1 * 1.015, 2)
                                    p_tp2 = plan.get("tp2") or plan.get("tp_nominal") or round(p_t1 * 1.025, 2)

                                    alpaca_proposal = {
                                        "proposal_id": f"ALPACA_SCALE_{sym}_{int(time.time())}",
                                        "symbol": sym,
                                        "strategy": "alpaca_scale",
                                        "currency": "USD",
                                        "entry_price": p_t1,
                                        "stop_loss_price": plan.get("macro_sl"),
                                        "tp1_price": p_tp1,
                                        "tp2_price": p_tp2,
                                        "scale_plan": plan,
                                        "grade": analysis_scale.get("grade_info", {}).get("grade", "BBB"),
                                        "trade_plan": {
                                            "strategy_type": "Agent 3 : Alpaca Sniper & Scale ($)",
                                            "grade": analysis_scale.get("grade_info", {}).get("grade", "BBB"),
                                            "entry_price": p_t1,
                                            "p_t2": plan.get("p_t2"),
                                            "p_t3": plan.get("p_t3"),
                                            "pru_estime": plan.get("pru_cible_estime"),
                                            "macro_sl": plan.get("macro_sl"),
                                            "tp1": p_tp1,
                                            "tp2": p_tp2,
                                            "tp_nominal": p_tp2,
                                            "tp_relief": plan.get("tp_lissage"),
                                            "currency_symbol": "$",
                                            "broker": "Alpaca Paper Trading",
                                        },
                                    }

                                    alpaca_res = execute_paper_trade(alpaca_proposal)
                                    if alpaca_res.get("status") == "success":
                                        active_pairs.add((sym, "alpaca_scale"))
                                        logging.info(f"🦙 [Agent 3 Alpaca Scale] Trade ouvert avec succès pour {sym} (T1 @ {p_t1:.2f}, TP1 @ {p_tp1:.2f})")

                                        # Notification Telegram Agent 3
                                        try:
                                            from src.notification_engine import send_telegram_message
                                            dist_tp1_pct = ((p_tp1 - p_t1) / p_t1) * 100 if p_t1 > 0 else 1.5
                                            order_id_info = f" (Alpaca Order: {alpaca_res.get('alpaca_order_id')})" if alpaca_res.get("alpaca_order_id") else ""
                                            w1_pct = int(round(float(plan.get("w1") or 0.40) * 100))
                                            w2_pct = int(round(float(plan.get("w2") or 0.35) * 100))
                                            w3_pct = int(round(float(plan.get("w3") or 0.25) * 100))
                                            msg = (
                                                f"🦙 <b>NOUVEAU SIGNAL [AGENT 3 : ALPACA SNIPER & SCALE] : {sym}</b>\n\n"
                                                f"• <b>Broker :</b> Alpaca Paper Trading (API Connectée){order_id_info}\n"
                                                f"• <b>Verdict :</b> DÉPLOIEMENT T1 (Confluence {analysis_scale.get('confluence_score')}/10)\n"
                                                f"• <b>Grade Forteresse :</b> {analysis_scale.get('grade_info', {}).get('grade')} ({w1_pct}% / {w2_pct}% / {w3_pct}%)\n"
                                                f"• <b>Tranche 1 (Sniper {w1_pct}%) :</b> {p_t1:.2f} $\n"
                                                f"• 🎯 <b>TP1 Tactique (50% & BE) :</b> {p_tp1:.2f} $ (+{dist_tp1_pct:.1f}%)\n"
                                                f"• 🎯 <b>TP2 Cible Finale (50%) :</b> {p_tp2:.2f} $ (MM20 / VWAP)\n"
                                                f"• <b>Tranche 2 (Structure {w2_pct}%) :</b> {plan.get('p_t2'):.2f} $\n"
                                                f"• <b>Tranche 3 (Capitulation {w3_pct}%) :</b> {plan.get('p_t3'):.2f} $\n"
                                                f"• <b>Stop-Loss Macro :</b> {plan.get('macro_sl'):.2f} $ ({plan.get('atr_multiplier')} ATR Hebdo)\n"
                                                f"• <b>Sortie Soulagement :</b> {plan.get('tp_lissage'):.2f} $ (PRU + 3% si lissage)\n\n"
                                                f"⚡ <i>Ordre passé en direct sur Alpaca Paper Market (Enveloppe 10 000 $).</i>"
                                            )
                                            send_telegram_message(msg)
                                        except Exception as e_tg3:
                                            logging.error(f"Erreur Telegram Agent 3 : {e_tg3}")
                                    else:
                                        logging.info(f"ℹ️ [Agent 3 Alpaca Scale] Ordre non exécuté pour {sym}: {alpaca_res.get('message')}")
                                except Exception as ex_alpaca:
                                    logging.error(f"Erreur exécution Agent 3 Alpaca pour {sym}: {ex_alpaca}")

                except concurrent.futures.TimeoutError:
                    pass
                except Exception as e:
                    logging.error(f"Erreur d'analyse pour un symbole : {e}")

    except Exception as e:
        logging.error(f"Erreur critique dans le scan : {e}", exc_info=True)


def main():
    logging.info("Démarrage du robot de trading autonome multi-agents (robot_worker.py)...")
    while True:
        mode = get_robot_mode()
        sleep_interval = 60 if mode == "active" else 120

        # Purge des anciens logs à chaque itération (garde 2h)
        purge_robot_logs()

        # Nettoyage automatique des propositions expirées (24h)
        try:
            execution_engine.clean_expired_proposals(24)
        except Exception as e:
            logging.error(f"Erreur nettoyage propositions : {e}")

        # Enregistrement du heartbeat
        update_robot_heartbeat(status="scanning")

        # Exécution ou vérification de l'audit quotidien et météo des marchés
        try:
            from src.audit_weather_engine import generate_daily_audit
            today_str = datetime.now().strftime("%Y-%m-%d")
            latest_audit_file = os.path.join(os.path.dirname(__file__), "data", "audits", f"audit_{today_str}.json")
            if not os.path.exists(latest_audit_file):
                generate_daily_audit(today_str)
        except Exception as e_aud:
            logging.error(f"Erreur audit quotidien automatique : {e_aud}")

        # Le Paper Trading tourne 24/7 pour les deux agents
        run_scan()

        update_robot_heartbeat(status="idle", details={"next_scan_seconds": sleep_interval})

        logging.info(
            f"Attente de {sleep_interval} secondes avant le prochain scan (mode={mode})."
        )
        time.sleep(sleep_interval)


if __name__ == "__main__":
    main()
