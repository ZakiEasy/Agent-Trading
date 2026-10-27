import os
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from psycopg2.extras import RealDictCursor
from src.db_connector import get_db_connection

logger = logging.getLogger("agent_trading.paper")

EXCHANGE_RATES_TO_EUR = {
    "USD": 0.91,
    "EUR": 1.0,
    "KRW": 0.00067,
    "GBP": 1.19,
    "JPY": 0.0061,
    "CHF": 1.03,
}


def init_paper_trading_db():
    """Crée et met à jour les tables nécessaires au Paper Trading dans Supabase (PostgreSQL)."""
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                # 1. Table du compte Paper Trading (Multi-stratégies / Agents concurrents)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS public.paper_trading_account (
                        id SERIAL PRIMARY KEY,
                        strategy VARCHAR(50) DEFAULT 'sniper_strict',
                        balance_eur NUMERIC DEFAULT 0,
                        balance_usd NUMERIC DEFAULT 0,
                        initial_eur NUMERIC DEFAULT 10000,
                        initial_usd NUMERIC DEFAULT 10000,
                        updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
                    );
                """)

                # Mises à niveau si la table existait déjà
                cur.execute("ALTER TABLE public.paper_trading_account ADD COLUMN IF NOT EXISTS strategy VARCHAR(50) DEFAULT 'sniper_strict';")
                cur.execute("ALTER TABLE public.paper_trading_account ADD COLUMN IF NOT EXISTS initial_eur NUMERIC DEFAULT 10000;")
                cur.execute("ALTER TABLE public.paper_trading_account ADD COLUMN IF NOT EXISTS initial_usd NUMERIC DEFAULT 10000;")
                cur.execute("UPDATE public.paper_trading_account SET strategy = 'sniper_strict' WHERE id = 1 AND (strategy IS NULL OR strategy = '');")

                # Initialiser Agent 1 : Sniper Strict SL
                cur.execute("SELECT id FROM public.paper_trading_account WHERE strategy = 'sniper_strict' LIMIT 1;")
                if not cur.fetchone():
                    cur.execute("""
                        INSERT INTO public.paper_trading_account (strategy, balance_eur, balance_usd, initial_eur, initial_usd, updated_at)
                        VALUES ('sniper_strict', 6895.47, 10000.00, 10000.00, 10000.00, NOW());
                    """)

                # Initialiser Agent 2 : Sniper & Scale (Nouveau Paradigme)
                cur.execute("SELECT id FROM public.paper_trading_account WHERE strategy = 'sniper_scale' LIMIT 1;")
                if not cur.fetchone():
                    cur.execute("""
                        INSERT INTO public.paper_trading_account (strategy, balance_eur, balance_usd, initial_eur, initial_usd, updated_at)
                        VALUES ('sniper_scale', 6000.00, 10000.00, 6000.00, 10000.00, NOW());
                    """)
                    logger.info("✅ Compte Paper Trading Agent 2 (Sniper & Scale) initialisé (6000.00 €, 10000.00 $).")

                # 2. Table des positions Paper Trading (avec support du lissage par tranches)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS public.paper_trading_positions (
                        id SERIAL PRIMARY KEY,
                        proposal_id VARCHAR(255) UNIQUE,
                        symbol VARCHAR(50) NOT NULL,
                        strategy VARCHAR(50) DEFAULT 'sniper_strict',
                        status VARCHAR(50) DEFAULT 'OPEN', -- OPEN, OPEN_T1, T2_ACTIVE, T3_ACTIVE, TP1_HIT, CLOSED, CLOSED_RELIEF, CLOSED_T1_PROFIT, STOPPED, STOPPED_MACRO, STOP_BE
                        entry_price NUMERIC,
                        quantity NUMERIC,
                        nominal_invested NUMERIC,
                        currency VARCHAR(10) DEFAULT 'EUR',
                        stop_loss_price NUMERIC,
                        tp1_price NUMERIC,
                        tp2_price NUMERIC,
                        realized_pnl NUMERIC DEFAULT 0,
                        unrealized_pnl NUMERIC DEFAULT 0,
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                        closed_at TIMESTAMP WITH TIME ZONE,
                        trade_plan JSONB,
                        tranches_info JSONB
                    );
                """)
                cur.execute("ALTER TABLE public.paper_trading_positions ADD COLUMN IF NOT EXISTS strategy VARCHAR(50) DEFAULT 'sniper_strict';")
                cur.execute("ALTER TABLE public.paper_trading_positions ADD COLUMN IF NOT EXISTS tranches_info JSONB;")
                cur.execute("UPDATE public.paper_trading_positions SET strategy = 'sniper_strict' WHERE strategy IS NULL OR strategy = '';")

                conn.commit()
                logger.info("✅ Tables Paper Trading multi-stratégies vérifiées/créées.")
    except Exception as e:
        logger.error(f"⚠️ Erreur initialisation Paper Trading DB : {e}", exc_info=True)


def get_paper_account(strategy="sniper_strict"):
    """Récupère l'état du sous-compte Paper Trading pour la stratégie donnée."""
    try:
        with get_db_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT * FROM public.paper_trading_account WHERE strategy = %s LIMIT 1;",
                    (strategy,),
                )
                row = cur.fetchone()
                if not row:
                    cur.execute("SELECT * FROM public.paper_trading_account ORDER BY id ASC LIMIT 1;")
                    row = cur.fetchone()
                return row
    except Exception as e:
        logger.error(f"⚠️ Erreur get_paper_account ({strategy}) : {e}")
        return None


def get_all_paper_accounts():
    """Récupère l'ensemble des sous-comptes Paper Trading par stratégie."""
    try:
        with get_db_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM public.paper_trading_account ORDER BY id ASC;")
                rows = cur.fetchall()
                accounts = {}
                for r in rows:
                    strat = r.get("strategy") or ("sniper_strict" if r["id"] == 1 else "sniper_scale")
                    accounts[strat] = r
                return accounts
    except Exception as e:
        logger.error(f"⚠️ Erreur get_all_paper_accounts : {e}")
        return {}


def execute_paper_trade(proposal):
    """
    Exécute virtuellement une proposition de trade sur le compte Paper Trading approprié :
      - Agent 1 (sniper_strict) : Stop-Loss strict à 1 ATR, TP1 à 1-1.5R, Step Stop BE, TP2 MM20.
      - Agent 2 (sniper_scale) : Entrée Tranche 1 (25-30%), réserve pour T2 (35%) et T3 (40%), SL Macro élargi.
    """
    try:
        symbol = proposal.get("symbol")
        strategy = proposal.get("strategy", "sniper_strict")
        currency = proposal.get("currency", "EUR").upper()
        rate_to_eur = EXCHANGE_RATES_TO_EUR.get(currency, 1.0)
        USD_TO_EUR = 0.91

        account = get_paper_account(strategy=strategy)
        if not account:
            logger.warning(f"❌ Paper Trade rejeté pour {symbol}: Compte Paper Trading ({strategy}) introuvable.")
            return {"status": "error", "message": f"Compte ({strategy}) non trouvé"}

        balance_eur = float(account["balance_eur"])
        balance_usd = float(account["balance_usd"])

        # =========================================================================
        # BRANCHE A : STRATÉGIE HYBRIDE "SNIPER & SCALE" (Agent 2)
        # =========================================================================
        if strategy == "sniper_scale":
            plan = proposal.get("scale_plan") or proposal.get("plan") or {}
            currency = str(proposal.get("currency") or "EUR").upper()
            rate_to_eur = EXCHANGE_RATES_TO_EUR.get(currency, 1.0)

            # Enveloppe spécifique à la devise (indépendance stricte EUR vs USD)
            initial_cap = float(
                account.get(f"initial_{currency.lower()}")
                or (6000.0 if currency == "EUR" else 10000.0)
            )
            current_cash = float(account.get(f"balance_{currency.lower()}", 0.0))

            # Budget maximal de la ligne : 20% du capital de l'enveloppe
            total_line_budget = round(initial_cap * 0.20, 2)
            w1, w2, w3 = 0.25, 0.35, 0.40
            b_t1 = round(total_line_budget * w1, 2)
            b_t2 = round(total_line_budget * w2, 2)
            b_t3 = round(total_line_budget * w3, 2)

            # Vérification des engagements et réserves pour CETTE devise
            try:
                with get_db_connection() as conn:
                    with conn.cursor(cursor_factory=RealDictCursor) as cur:
                        cur.execute("""
                            SELECT id, symbol, status, quantity, entry_price, nominal_invested, tranches_info
                            FROM public.paper_trading_positions 
                            WHERE strategy = 'sniper_scale' 
                              AND currency = %s
                              AND status IN ('OPEN', 'OPEN_T1', 'T2_ACTIVE', 'T3_ACTIVE', 'TP1_HIT');
                        """, (currency,))
                        active_positions = cur.fetchall() or []
            except Exception as e_cnt:
                logger.warning(f"Erreur vérification positions Agent 2 ({currency}) : {e_cnt}")
                active_positions = []

            total_committed_and_reserved = 0.0
            total_pending_cash_needed = 0.0

            for pos in active_positions:
                pos_status = pos.get("status")
                pos_invested = float(pos.get("nominal_invested") or 0.0)
                t_info = pos.get("tranches_info") or {}
                if isinstance(t_info, str):
                    try:
                        t_info = json.loads(t_info)
                    except:
                        t_info = {}

                t2_data = t_info.get("t2", {})
                t3_data = t_info.get("t3", {})
                t2_cost = float(t2_data.get("cost", 0.0)) if t2_data.get("status") == "PENDING" else 0.0
                t3_cost = float(t3_data.get("cost", 0.0)) if t3_data.get("status") == "PENDING" else 0.0

                if pos_status in ("OPEN", "OPEN_T1", "T2_ACTIVE", "T3_ACTIVE"):
                    total_committed_and_reserved += (pos_invested + t2_cost + t3_cost)
                    total_pending_cash_needed += (t2_cost + t3_cost)
                elif pos_status == "TP1_HIT":
                    total_committed_and_reserved += pos_invested

            # Plafond d'engagement maximal de 80% de l'enveloppe (pour conserver 20% de cash réserve)
            max_allowed_envelope_budget = round(initial_cap * 0.80, 2)
            if (total_committed_and_reserved + total_line_budget) > max_allowed_envelope_budget:
                return {
                    "status": "error",
                    "message": (
                        f"Plafond d'engagement {currency} atteint : {total_committed_and_reserved:.2f} {currency} "
                        f"déjà engagés/réservés sur un max autorisé de {max_allowed_envelope_budget:.2f} {currency} "
                        f"(Garantie de couverture T2/T3 préservée)"
                    ),
                }

            p_t1 = float(proposal.get("entry_price") or plan.get("p_t1", 0.0))
            if p_t1 <= 0:
                return {"status": "error", "message": "Prix d'entrée Tranche 1 invalide"}

            # Prix d'exécution des tranches futures
            p_t2 = float(plan.get("p_t2") or round(p_t1 * 0.95, 2))
            p_t3 = float(plan.get("p_t3") or round(p_t2 * 0.93, 2))

            qty_t1 = round(b_t1 / p_t1, 4)
            cost_t1 = round(qty_t1 * p_t1, 2)

            qty_t2 = round(b_t2 / p_t2, 4) if p_t2 > 0 else 0
            cost_t2 = round(qty_t2 * p_t2, 2)

            qty_t3 = round(b_t3 / p_t3, 4) if p_t3 > 0 else 0
            cost_t3 = round(qty_t3 * p_t3, 2)

            # Vérification des liquidités pour la Tranche 1
            if current_cash < cost_t1:
                return {
                    "status": "error",
                    "message": f"Fonds {currency} insuffisants pour Tranche 1 ({current_cash:.2f} < {cost_t1:.2f})",
                }

            # Garantie que la trésorerie restante couvre 100% des tranches T2 et T3 prévues
            future_cash_needed = round(total_pending_cash_needed + b_t2 + b_t3, 2)
            remaining_cash_after_t1 = round(current_cash - cost_t1, 2)
            if remaining_cash_after_t1 < future_cash_needed:
                return {
                    "status": "error",
                    "message": (
                        f"Liquidités {currency} insuffisantes pour garantir toutes les étapes de lissage "
                        f"({remaining_cash_after_t1:.2f} < {future_cash_needed:.2f} {currency} requis)"
                    ),
                }

            # Débit du compte
            if currency == "USD":
                new_balance_usd = current_cash - cost_t1
                new_balance_eur = balance_eur
            else:
                new_balance_eur = current_cash - cost_t1
                new_balance_usd = balance_usd

            macro_sl = float(plan.get("macro_sl") or proposal.get("stop_loss_price") or (p_t3 * 0.75))
            # TP1 tactique (1R / +1.5% identique/proche Agent 1)
            tp1_tactical = float(plan.get("tp1") or plan.get("tp1_tactical") or proposal.get("tp1_price") or round(p_t1 * 1.015, 2))
            # TP2 nominal (MM20 / VWAP)
            tp2_nominal = float(plan.get("tp2") or plan.get("tp_nominal") or proposal.get("tp2_price") or round(p_t1 * 1.025, 2))
            pru_estime = float(plan.get("pru_cible_estime") or round((0.25 * p_t1) + (0.35 * p_t2) + (0.40 * p_t3), 2))
            tp_relief = float(plan.get("tp_lissage") or (pru_estime * 1.03))

            built_tranches_info = {
                "grade": proposal.get("grade", plan.get("grade", "BBB")),
                "active_tranches_count": 1,
                "current_pru": p_t1,
                "pru_cible_estime": pru_estime,
                "macro_sl": macro_sl,
                "tp1": tp1_tactical,
                "tp2": tp2_nominal,
                "tp_nominal": tp2_nominal,
                "tp_relief": tp_relief,
                "atr_weekly": plan.get("atr_weekly", 0.0),
                "atr_daily": plan.get("atr_daily", 0.0),
                "atr_multiplier": plan.get("atr_multiplier", 3.0),
                "t1": {
                    "price": p_t1,
                    "qty": qty_t1,
                    "cost": cost_t1,
                    "status": "FILLED",
                    "filled_at": datetime.now(timezone.utc).isoformat(),
                },
                "t2": {
                    "price": p_t2,
                    "qty": qty_t2,
                    "cost": cost_t2,
                    "status": "PENDING",
                    "catalyst": f"MM200 Daily ({plan.get('mm200_daily', 0)}) / Fib 50%",
                },
                "t3": {
                    "price": p_t3,
                    "qty": qty_t3,
                    "cost": cost_t3,
                    "status": "PENDING",
                    "catalyst": f"MM200 Hebdo ({plan.get('mm200_weekly', 0)}) / Fib 61.8%",
                },
            }

            proposal_id = proposal.get("proposal_id") or f"PAPER_SCALE_{symbol}_{int(datetime.now().timestamp())}"

            with get_db_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO public.paper_trading_positions (
                            proposal_id, symbol, strategy, status, entry_price, quantity, nominal_invested,
                            currency, stop_loss_price, tp1_price, tp2_price, trade_plan, tranches_info, created_at
                        ) VALUES (%s, %s, %s, 'OPEN_T1', %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                        ON CONFLICT (proposal_id) DO NOTHING;
                    """, (
                        proposal_id,
                        symbol,
                        "sniper_scale",
                        p_t1,
                        qty_t1,
                        cost_t1,
                        currency,
                        macro_sl,
                        tp1_tactical,
                        tp2_nominal,
                        json.dumps(proposal.get("trade_plan", {})),
                        json.dumps(built_tranches_info),
                    ))

                    cur.execute("""
                        UPDATE public.paper_trading_account
                        SET balance_eur = %s, balance_usd = %s, updated_at = NOW()
                        WHERE id = %s;
                    """, (new_balance_eur, new_balance_usd, account["id"]))
                    conn.commit()

            logger.info(f"🟢 [Agent 2 Sniper & Scale] Position ouverte {symbol} : T1 exécutée x{qty_t1} @ {p_t1} {currency} (Engagé: {cost_t1} {currency}, SL Macro: {macro_sl})")
            return {
                "status": "success",
                "message": f"Position Sniper & Scale ouverte (Tranche 1 : {cost_t1:.2f} {currency})",
                "strategy": "sniper_scale",
            }

        # =========================================================================
        # BRANCHE B : STRATÉGIE "SNIPER STRICT SL" (Agent 1 - V5 Standard)
        # =========================================================================
        entry_price = float(proposal.get("entry_price", 0))
        sl = float(proposal.get("stop_loss_price", 0))
        tp1 = float(proposal.get("tp1_price", 0))
        tp2 = float(proposal.get("tp2_price", 0))

        # Récupération des positions actives pour calculer le portefeuille global Agent 1
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT nominal_invested, currency, trade_plan FROM public.paper_trading_positions WHERE strategy = 'sniper_strict' AND status IN ('OPEN', 'TP1_HIT');")
                active_positions = cur.fetchall()

        invested_eur = 0.0
        invested_usd = 0.0
        sector_exposure_eur = {}

        for pos in active_positions:
            nom_pos = float(pos[0] or 0)
            cur_pos = pos[1]
            trade_plan_json = pos[2] or {}
            rate_pos = EXCHANGE_RATES_TO_EUR.get(cur_pos, 1.0)
            nom_pos_eur = nom_pos * rate_pos

            if cur_pos == "USD":
                invested_usd += nom_pos
            else:
                invested_eur += nom_pos

            if isinstance(trade_plan_json, dict):
                sec = trade_plan_json.get("sector", "Unknown")
                sector_exposure_eur[sec] = sector_exposure_eur.get(sec, 0) + nom_pos_eur

        total_cash_eur_equiv = balance_eur + (balance_usd * USD_TO_EUR)
        total_invested_eur_equiv = invested_eur + (invested_usd * USD_TO_EUR)
        global_portfolio_value_eur = total_cash_eur_equiv + total_invested_eur_equiv

        from src.risk_manager import calculate_trade_sizing
        macro_regime = proposal.get("macro_regime", "RISK-ON")
        global_portfolio_currency = global_portfolio_value_eur if currency == "EUR" else (global_portfolio_value_eur / USD_TO_EUR)

        sizing_plan = calculate_trade_sizing(
            capital_total=global_portfolio_currency,
            entry_price=entry_price,
            stop_loss_price=sl,
            macro_regime=macro_regime,
        )

        quantity = sizing_plan["shares_count"]
        cost = sizing_plan["actual_nominal"]

        if quantity <= 0 or cost <= 0:
            return {"status": "error", "message": "Quantité nulle (SL trop large ou capital insuffisant)"}

        # Plafond de ligne 20% et contraintes de liquidité
        max_cost_line = global_portfolio_value_eur * 0.20
        max_cost_cash = max(0.0, total_cash_eur_equiv - (global_portfolio_value_eur * 0.25))
        max_allowed_cost_eur = min(max_cost_line, max_cost_cash)

        cost_in_eur = cost * rate_to_eur
        if cost_in_eur > max_allowed_cost_eur:
            if max_allowed_cost_eur < (entry_price * rate_to_eur):
                return {"status": "error", "message": f"Violation Règles de Risque : budget autorisé ({max_allowed_cost_eur:.2f}€) insuffisant."}
            cost_in_eur = max_allowed_cost_eur
            cost = cost_in_eur / rate_to_eur
            quantity = round(cost / entry_price, 4)
            cost = quantity * entry_price
            cost_in_eur = cost * rate_to_eur

        # Débit compte Agent 1
        if currency == "USD":
            if balance_usd < cost:
                if balance_usd > entry_price:
                    quantity = round(balance_usd / entry_price, 4)
                    cost = quantity * entry_price
                    cost_in_eur = cost * rate_to_eur
                else:
                    return {"status": "error", "message": f"Fonds USD insuffisants ({balance_usd:.2f} < {cost:.2f})"}
            new_balance_usd = balance_usd - cost
            new_balance_eur = balance_eur
        else:
            if balance_eur < cost_in_eur:
                if balance_eur > (entry_price * rate_to_eur):
                    quantity = round(balance_eur / (entry_price * rate_to_eur), 4)
                    cost = quantity * entry_price
                    cost_in_eur = cost * rate_to_eur
                else:
                    return {"status": "error", "message": f"Fonds EUR insuffisants ({balance_eur:.2f}€ < {cost_in_eur:.2f}€)"}
            new_balance_eur = balance_eur - cost_in_eur
            new_balance_usd = balance_usd

        proposal_id = proposal.get("proposal_id") or f"PAPER_SNIPER_{symbol}_{int(datetime.now().timestamp())}"

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO public.paper_trading_positions (
                        proposal_id, symbol, strategy, status, entry_price, quantity, nominal_invested,
                        currency, stop_loss_price, tp1_price, tp2_price, trade_plan, created_at
                    ) VALUES (%s, %s, %s, 'OPEN', %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (proposal_id) DO NOTHING;
                """, (
                    proposal_id,
                    symbol,
                    "sniper_strict",
                    entry_price,
                    quantity,
                    cost,
                    currency,
                    sl,
                    tp1,
                    tp2,
                    json.dumps(proposal.get("trade_plan", {})),
                ))

                cur.execute("""
                    UPDATE public.paper_trading_account
                    SET balance_eur = %s, balance_usd = %s, updated_at = NOW()
                    WHERE id = %s;
                """, (new_balance_eur, new_balance_usd, account["id"]))
                conn.commit()

        logger.info(f"✅ [Agent 1 Sniper Strict] Paper Trade Exécuté : {symbol} x{quantity} ({cost:.2f} {currency})")
        return {"status": "success", "message": "Position Sniper Strict ouverte", "strategy": "sniper_strict"}

    except Exception as e:
        logger.error(f"⚠️ Erreur execute_paper_trade : {e}", exc_info=True)
        return {"status": "error", "message": str(e)}


def update_paper_positions(current_prices):
    """
    Vérifie et met à jour en temps réel l'ensemble des positions ouvertes pour les deux agents concurrents.
      - Agent 1 (sniper_strict) : Stop-Loss strict 1 ATR, TP1 (50% + Move SL à BE), TP2.
      - Agent 2 (sniper_scale) :
          * Exécution Tranche 2 si prix <= Tranche 2 -> Nouveau PRU moyen calculé, TP bascule sur PRU + 3%.
          * Exécution Tranche 3 si prix <= Tranche 3 -> Nouveau PRU moyen calculé, TP bascule sur PRU + 3%.
          * Sortie de Soulagement (PRU + 3%) si lissage actif.
          * Sortie Nominal TP1 (MM20/VWAP) si seule T1 a été engagée.
          * Stop-Loss Macro de cycle (invalidation ultime sous T3).
    """
    try:
        with get_db_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT * FROM public.paper_trading_positions 
                    WHERE status IN ('OPEN', 'OPEN_T1', 'T2_ACTIVE', 'T3_ACTIVE', 'TP1_HIT');
                """)
                positions = cur.fetchall()
                if not positions:
                    return

                accounts = get_all_paper_accounts()

                for pos in positions:
                    symbol = pos["symbol"]
                    if symbol not in current_prices:
                        continue

                    current_price = float(current_prices[symbol])
                    if current_price <= 0:
                        continue

                    strat = pos.get("strategy") or "sniper_strict"
                    acc = accounts.get(strat) or get_paper_account(strat)
                    if not acc:
                        continue

                    status = pos["status"]
                    entry = float(pos["entry_price"])
                    qty = float(pos["quantity"])
                    nominal = float(pos["nominal_invested"])
                    currency = pos.get("currency", "EUR").upper()
                    rate_to_eur = EXCHANGE_RATES_TO_EUR.get(currency, 1.0)

                    # -------------------------------------------------------------
                    # 1. GESTION AGENT 2 : HYBRIDE "SNIPER & SCALE"
                    # -------------------------------------------------------------
                    if strat == "sniper_scale":
                        tranches = pos.get("tranches_info") or {}
                        if isinstance(tranches, str):
                            try:
                                tranches = json.loads(tranches)
                            except:
                                tranches = {}

                        macro_sl = float(tranches.get("macro_sl", 0.0) or pos.get("stop_loss_price") or 0.0)
                        tp1 = float(pos.get("tp1_price") or tranches.get("tp1", entry * 1.015))
                        tp2 = float(pos.get("tp2_price") or tranches.get("tp2", tranches.get("tp_nominal", entry * 1.025)))
                        tp_relief = float(tranches.get("tp_relief", entry * 1.03))

                        # =====================================================
                        # A. STOP-LOSS MACRO (Invalidation Ultime pour tranches actives)
                        # =====================================================
                        if status != "TP1_HIT" and macro_sl > 0 and current_price <= macro_sl:
                            new_status = "STOPPED_MACRO"
                            cash_to_return = qty * current_price
                            pnl_to_realize = (current_price * qty) - nominal
                            realized_total = float(pos.get("realized_pnl") or 0) + float(pnl_to_realize)

                            cur.execute("""
                                UPDATE public.paper_trading_positions
                                SET status = %s, realized_pnl = %s, closed_at = NOW()
                                WHERE id = %s;
                            """, (new_status, realized_total, pos["id"]))

                            # Restitution des fonds
                            if currency == "USD":
                                acc["balance_usd"] = float(acc["balance_usd"]) + cash_to_return
                            else:
                                acc["balance_eur"] = float(acc["balance_eur"]) + (cash_to_return * rate_to_eur)

                            logger.info(f"🛑 [Agent 2 Sniper & Scale] Macro SL touché pour {symbol} à {current_price} {currency} (Perte: {pnl_to_realize:.2f} {currency})")

                            try:
                                from src.notification_engine import send_telegram_message
                                send_telegram_message(
                                    f"🛑 <b>STOP-LOSS MACRO EXÉCUTÉ [Sniper & Scale] : {symbol}</b>\n"
                                    f"• Prix de sortie : {current_price:.2f} {currency}\n"
                                    f"• PnL Réalisé : {pnl_to_realize:.2f} {currency}\n"
                                    f"• Tranches engagées : {status}"
                                )
                            except:
                                pass
                            continue

                        # =====================================================
                        # B. SCÉNARIO DE LISSAGE ACTIF (T2 ou T3 engagées)
                        # =====================================================
                        if status in ("T2_ACTIVE", "T3_ACTIVE"):
                            # Déclenchement Tranche 3 si T2 active et prix <= p_t3
                            t3 = tranches.get("t3", {})
                            if status == "T2_ACTIVE" and t3.get("status") == "PENDING":
                                p_t3 = float(t3.get("price", 0.0))
                                if p_t3 > 0 and current_price <= p_t3:
                                    q_t3 = float(t3.get("qty", 0.0))
                                    cost_t3 = float(t3.get("cost", q_t3 * current_price))
                                    cost_t3_eur = cost_t3 * rate_to_eur

                                    has_cash = (float(acc["balance_usd"]) >= cost_t3) if currency == "USD" else (float(acc["balance_eur"]) >= cost_t3_eur)
                                    if has_cash:
                                        if currency == "USD":
                                            acc["balance_usd"] = float(acc["balance_usd"]) - cost_t3
                                        else:
                                            acc["balance_eur"] = float(acc["balance_eur"]) - cost_t3_eur

                                        new_qty = round(qty + q_t3, 4)
                                        new_nominal = round(nominal + cost_t3, 2)
                                        new_pru = round(new_nominal / new_qty, 2)
                                        new_tp_relief = round(new_pru * 1.03, 2)

                                        t3["status"] = "FILLED"
                                        t3["filled_price"] = current_price
                                        t3["filled_at"] = datetime.now(timezone.utc).isoformat()
                                        tranches["t3"] = t3
                                        tranches["active_tranches_count"] = 3
                                        tranches["current_pru"] = new_pru
                                        tranches["tp_relief"] = new_tp_relief

                                        cur.execute("""
                                            UPDATE public.paper_trading_positions
                                            SET status = 'T3_ACTIVE', entry_price = %s, quantity = %s, nominal_invested = %s,
                                                tp2_price = %s, tranches_info = %s
                                            WHERE id = %s;
                                        """, (new_pru, new_qty, new_nominal, new_tp_relief, json.dumps(tranches), pos["id"]))

                                        logger.info(f"🔄 [Agent 2 Sniper & Scale] TRANCHE 3 (CAPITULATION) ACTIVÉE : {symbol} x{q_t3} @ {current_price} {currency}. Nouveau PRU : {new_pru} {currency}")
                                        try:
                                            from src.notification_engine import send_telegram_message
                                            send_telegram_message(
                                                f"🚨 <b>TRANCHE 3 CAPITULATION [Sniper & Scale] : {symbol}</b>\n"
                                                f"• Achat Panique : {q_t3} actions @ {current_price:.2f} {currency}\n"
                                                f"• PRU Final Forteresse : <b>{new_pru:.2f} {currency}</b>\n"
                                                f"• Cible Sortie Soulagement : <b>{new_tp_relief:.2f} {currency}</b>"
                                            )
                                        except:
                                            pass
                                        continue
                                    else:
                                        logger.warning(f"⚠️ [Agent 2 Sniper & Scale] Tranche 3 déclenchée pour {symbol} mais fonds insuffisants ({cost_t3:.2f} {currency} requis).")

                            # Sortie de soulagement (PRU + 3%)
                            if tp_relief > 0 and current_price >= tp_relief:
                                new_status = "CLOSED_RELIEF"
                                cash_to_return = qty * current_price
                                pnl_to_realize = (current_price * qty) - nominal

                                cur.execute("""
                                    UPDATE public.paper_trading_positions
                                    SET status = %s, realized_pnl = %s, closed_at = NOW()
                                    WHERE id = %s;
                                """, (new_status, pnl_to_realize, pos["id"]))

                                if currency == "USD":
                                    acc["balance_usd"] = float(acc["balance_usd"]) + cash_to_return
                                else:
                                    acc["balance_eur"] = float(acc["balance_eur"]) + (cash_to_return * rate_to_eur)

                                logger.info(f"🏆 [Agent 2 Sniper & Scale] SORTIE DE SOULAGEMENT VALIDÉE : {symbol} @ {current_price} {currency} (Gain net: +{pnl_to_realize:.2f} {currency})")

                                try:
                                    from src.notification_engine import send_telegram_message
                                    send_telegram_message(
                                        f"🏆 <b>SORTIE SOULAGEMENT VALIDÉE (PRU + 3%) [Sniper & Scale] : {symbol}</b>\n"
                                        f"• Sortie complète : {qty} actions @ {current_price:.2f} {currency}\n"
                                        f"• PRU d'entrée moyen : {entry:.2f} {currency}\n"
                                        f"• <b>Gain Net Réalisé : +{pnl_to_realize:.2f} {currency} (+3.0%)</b>"
                                    )
                                except:
                                    pass
                                continue

                        # =====================================================
                        # C. SCÉNARIO TRANCHE 1 SEULE (OPEN_T1 / TP1_HIT)
                        # =====================================================
                        # 1. Si TP1_HIT : gestion du solde (TP2 à MM20 ou Sortie Breakeven au PRU)
                        if status == "TP1_HIT":
                            if tp2 > 0 and current_price >= tp2:
                                # Vente des 50% restants à TP2 (MM20 / VWAP)
                                remaining_qty = qty
                                cash_to_return = remaining_qty * current_price
                                pnl_to_realize = (current_price - entry) * remaining_qty
                                realized_total = float(float(pos["realized_pnl"] or 0) + float(pnl_to_realize))

                                cur.execute("""
                                    UPDATE public.paper_trading_positions
                                    SET status = 'CLOSED', realized_pnl = %s, closed_at = NOW()
                                    WHERE id = %s;
                                """, (realized_total, pos["id"]))

                                if currency == "USD":
                                    acc["balance_usd"] = float(acc["balance_usd"]) + cash_to_return
                                else:
                                    acc["balance_eur"] = float(acc["balance_eur"]) + (cash_to_return * rate_to_eur)

                                logger.info(f"🎉 [Agent 2 Sniper & Scale] TP2 ATTEINT (CLÔTURE) : {symbol} @ {current_price} {currency} (Gain total: +{realized_total:.2f} {currency})")
                                try:
                                    from src.notification_engine import send_telegram_message
                                    cur_s = "€" if currency == "EUR" else "$"
                                    send_telegram_message(
                                        f"🎉 <b>TAKE PROFIT 2 ATTEINT (CLÔTURE) [AGENT 2 : SNIPER & SCALE] : {symbol}</b>\n\n"
                                        f"• <b>Cours de Sortie :</b> {current_price:.2f} {cur_s}\n"
                                        f"• <b>Gain 50% solde :</b> +{pnl_to_realize:.2f} {cur_s}\n"
                                        f"• 🏆 <b>GAIN NET TOTAL RÉALISÉ : +{realized_total:.2f} {cur_s}</b>\n"
                                        f"• <i>Position entièrement soldée avec succès.</i>"
                                    )
                                except:
                                    pass
                                continue

                            elif current_price <= entry:
                                # Sortie Breakeven sur le solde des 50%
                                remaining_qty = qty
                                cash_to_return = remaining_qty * current_price
                                pnl_to_realize = (current_price - entry) * remaining_qty
                                realized_total = float(float(pos["realized_pnl"] or 0) + float(pnl_to_realize))

                                cur.execute("""
                                    UPDATE public.paper_trading_positions
                                    SET status = 'STOP_BE', realized_pnl = %s, closed_at = NOW()
                                    WHERE id = %s;
                                """, (realized_total, pos["id"]))

                                if currency == "USD":
                                    acc["balance_usd"] = float(acc["balance_usd"]) + cash_to_return
                                else:
                                    acc["balance_eur"] = float(acc["balance_eur"]) + (cash_to_return * rate_to_eur)

                                logger.info(f"🛡️ [Agent 2 Sniper & Scale] SORTIE BREAKEVEN : {symbol} @ {current_price} {currency}")
                                try:
                                    from src.notification_engine import send_telegram_message
                                    cur_s = "€" if currency == "EUR" else "$"
                                    send_telegram_message(
                                        f"🛡️ <b>SORTIE BREAKEVEN [AGENT 2 : SNIPER & SCALE] : {symbol}</b>\n\n"
                                        f"• <b>Cours de Sortie :</b> {current_price:.2f} {cur_s} (PRU)\n"
                                        f"• 💰 <b>Gain Total Préservé : +{realized_total:.2f} {cur_s}</b>"
                                    )
                                except:
                                    pass
                                continue

                        # 2. Si statut 'OPEN' ou 'OPEN_T1' :
                        if status in ("OPEN", "OPEN_T1"):
                            # a) Rebond vers TP1 (Identique à l'Agent 1 : prise de 50% + Stop BE)
                            if tp1 > 0 and current_price >= tp1:
                                sold_qty = round(qty / 2.0, 4)
                                remaining_qty = round(qty - sold_qty, 4)
                                cash_to_return = sold_qty * current_price
                                pnl_to_realize = (current_price - entry) * sold_qty
                                new_nominal = round(nominal / 2.0, 2)

                                cur.execute("""
                                    UPDATE public.paper_trading_positions
                                    SET status = 'TP1_HIT', quantity = %s, nominal_invested = %s, stop_loss_price = %s, realized_pnl = %s
                                    WHERE id = %s;
                                """, (remaining_qty, new_nominal, entry, pnl_to_realize, pos["id"]))

                                if currency == "USD":
                                    acc["balance_usd"] = float(acc["balance_usd"]) + cash_to_return
                                else:
                                    acc["balance_eur"] = float(acc["balance_eur"]) + (cash_to_return * rate_to_eur)

                                logger.info(f"🎯 [Agent 2 Sniper & Scale] TP1 TACTIQUE ATTEINT : {symbol} x{sold_qty} @ {current_price} {currency} (+{pnl_to_realize:.2f} {currency}). Stop remonté à BE.")
                                try:
                                    from src.notification_engine import send_telegram_message
                                    cur_s = "€" if currency == "EUR" else "$"
                                    send_telegram_message(
                                        f"🎯 <b>TAKE PROFIT 1 TACTIQUE ATTEINT [AGENT 2 : SNIPER & SCALE] : {symbol}</b>\n\n"
                                        f"• <b>Cours Actuel :</b> {current_price:.2f} {cur_s} (Seuil TP1: {tp1:.2f} {cur_s})\n"
                                        f"• <b>Vente 50% exécutée :</b> +{pnl_to_realize:.2f} {cur_s}\n"
                                        f"• 🛡️ <b>Sécurisation :</b> Stop-Loss ajusté au PRU (Breakeven @ {entry:.2f} {cur_s})\n"
                                        f"• <i>Objectif TP2 (MM20: {tp2:.2f} {cur_s}) en cours sur les 50% restants.</i>"
                                    )
                                except:
                                    pass
                                continue

                            # b) Repli vers Tranche 2 (Renfort Structurel)
                            t2 = tranches.get("t2", {})
                            if t2.get("status") == "PENDING":
                                p_t2 = float(t2.get("price", 0.0))
                                if p_t2 > 0 and current_price <= p_t2:
                                    q_t2 = float(t2.get("qty", 0.0))
                                    cost_t2 = float(t2.get("cost", q_t2 * current_price))
                                    cost_t2_eur = cost_t2 * rate_to_eur

                                    has_cash = (float(acc["balance_usd"]) >= cost_t2) if currency == "USD" else (float(acc["balance_eur"]) >= cost_t2_eur)
                                    if has_cash:
                                        if currency == "USD":
                                            acc["balance_usd"] = float(acc["balance_usd"]) - cost_t2
                                        else:
                                            acc["balance_eur"] = float(acc["balance_eur"]) - cost_t2_eur

                                        new_qty = round(qty + q_t2, 4)
                                        new_nominal = round(nominal + cost_t2, 2)
                                        new_pru = round(new_nominal / new_qty, 2)
                                        new_tp_relief = round(new_pru * 1.03, 2)

                                        t2["status"] = "FILLED"
                                        t2["filled_price"] = current_price
                                        t2["filled_at"] = datetime.now(timezone.utc).isoformat()
                                        tranches["t2"] = t2
                                        tranches["active_tranches_count"] = 2
                                        tranches["current_pru"] = new_pru
                                        tranches["tp_relief"] = new_tp_relief

                                        cur.execute("""
                                            UPDATE public.paper_trading_positions
                                            SET status = 'T2_ACTIVE', entry_price = %s, quantity = %s, nominal_invested = %s,
                                                tp2_price = %s, tranches_info = %s
                                            WHERE id = %s;
                                        """, (new_pru, new_qty, new_nominal, new_tp_relief, json.dumps(tranches), pos["id"]))

                                        logger.info(f"🔄 [Agent 2 Sniper & Scale] TRANCHE 2 ACTIVÉE : {symbol} x{q_t2} @ {current_price} {currency}. Nouveau PRU : {new_pru} {currency} (TP Relief : {new_tp_relief})")

                                        try:
                                            from src.notification_engine import send_telegram_message
                                            cur_s = "€" if currency == "EUR" else "$"
                                            send_telegram_message(
                                                f"🦅 <b>TRANCHE 2 ACTIVÉE [Sniper & Scale] : {symbol}</b>\n\n"
                                                f"• Achat Renfort : {q_t2} actions @ {current_price:.2f} {cur_s}\n"
                                                f"• Nouveau PRU Moyen : <b>{new_pru:.2f} {cur_s}</b>\n"
                                                f"• Objectif Soulagement (PRU + 3%) : <b>{new_tp_relief:.2f} {cur_s}</b>"
                                            )
                                        except:
                                            pass
                                        continue
                                    else:
                                        logger.warning(f"⚠️ [Agent 2 Sniper & Scale] Tranche 2 déclenchée pour {symbol} mais fonds insuffisants ({cost_t2:.2f} {currency} requis).")

                    # -------------------------------------------------------------
                    # 2. GESTION AGENT 1 : "SNIPER STRICT SL" (Original)
                    # -------------------------------------------------------------
                    else:
                        sl = float(pos["stop_loss_price"] or 0)
                        tp1 = float(pos["tp1_price"] or 0)
                        tp2 = float(pos["tp2_price"] or 0)

                        new_status = status
                        pnl_to_realize = 0.0
                        cash_to_return = 0.0

                        if current_price <= sl and sl > 0:
                            if status == "TP1_HIT":
                                new_status = "STOP_BE"
                            else:
                                new_status = "STOPPED"
                            remaining_qty = qty if status == "OPEN" else qty / 2
                            cash_to_return = remaining_qty * current_price
                            pnl_to_realize = (current_price - entry) * remaining_qty

                        elif status == "OPEN" and tp1 > 0 and current_price >= tp1:
                            new_status = "TP1_HIT"
                            sold_qty = qty / 2
                            cash_to_return = sold_qty * current_price
                            pnl_to_realize = (current_price - entry) * sold_qty
                            cur.execute(
                                "UPDATE public.paper_trading_positions SET stop_loss_price = %s WHERE id = %s;",
                                (entry, pos["id"]),
                            )

                        elif status == "TP1_HIT" and tp2 > 0 and current_price >= tp2:
                            new_status = "CLOSED"
                            sold_qty = qty / 2
                            cash_to_return = sold_qty * current_price
                            pnl_to_realize = (current_price - entry) * sold_qty

                        if new_status != status:
                            realized_total = float(float(pos["realized_pnl"] or 0) + float(pnl_to_realize))
                            close_time_sql = "NOW()" if new_status in ["CLOSED", "STOPPED", "STOP_BE"] else "NULL"

                            cur.execute(f"""
                                UPDATE public.paper_trading_positions
                                SET status = %s, realized_pnl = %s, closed_at = {close_time_sql}
                                WHERE id = %s;
                            """, (new_status, realized_total, pos["id"]))

                            if currency == "USD":
                                acc["balance_usd"] = float(acc["balance_usd"]) + cash_to_return
                            else:
                                acc["balance_eur"] = float(acc["balance_eur"]) + cash_to_return

                            logger.info(f"🔄 [Agent 1 Sniper Strict] {symbol} -> {new_status}. PNL Réalisé: {pnl_to_realize:.2f} {currency}")

                            # Notification Telegram Agent 1 pour les sorties et prises de profit
                            try:
                                from src.notification_engine import send_telegram_message
                                cur_s = "€" if currency == "EUR" else "$"
                                if new_status == "TP1_HIT":
                                    msg = (
                                        f"🎯 <b>TAKE PROFIT 1 ATTEINT [AGENT 1 : SNIPER STRICT] : {symbol}</b>\n\n"
                                        f"• <b>Cours Actuel :</b> {current_price:.2f} {cur_s}\n"
                                        f"• <b>Vente 50% exécutée :</b> +{pnl_to_realize:.2f} {cur_s}\n"
                                        f"• 🛡️ <b>Sécurisation :</b> Stop-Loss ajusté au PRU (Breakeven @ {entry:.2f} {cur_s})\n"
                                        f"• <i>Objectif TP2 en cours sur les 50% restants.</i>"
                                    )
                                    send_telegram_message(msg)
                                elif new_status == "CLOSED":
                                    msg = (
                                        f"🎉 <b>TAKE PROFIT 2 ATTEINT (CLÔTURE) [AGENT 1 : SNIPER STRICT] : {symbol}</b>\n\n"
                                        f"• <b>Cours de Sortie :</b> {current_price:.2f} {cur_s}\n"
                                        f"• <b>Gain 50% solde :</b> +{pnl_to_realize:.2f} {cur_s}\n"
                                        f"• 🏆 <b>GAIN NET TOTAL RÉALISÉ : +{realized_total:.2f} {cur_s}</b>\n"
                                        f"• <i>Position entièrement soldée avec succès.</i>"
                                    )
                                    send_telegram_message(msg)
                                elif new_status == "STOP_BE":
                                    msg = (
                                        f"🛡️ <b>SORTIE BREAKEVEN [AGENT 1 : SNIPER STRICT] : {symbol}</b>\n\n"
                                        f"• <b>Cours de Sortie :</b> {current_price:.2f} {cur_s} (PRU)\n"
                                        f"• <b>Solde 50% coupé au point d'entrée</b>\n"
                                        f"• 💰 <b>Gain Net Total Préservé : +{realized_total:.2f} {cur_s}</b>"
                                    )
                                    send_telegram_message(msg)
                                elif new_status == "STOPPED":
                                    msg = (
                                        f"🛑 <b>STOP-LOSS 1 ATR EXÉCUTÉ [AGENT 1 : SNIPER STRICT] : {symbol}</b>\n\n"
                                        f"• <b>Cours de Sortie :</b> {current_price:.2f} {cur_s} (Seuil SL: {sl:.2f} {cur_s})\n"
                                        f"• <b>Perte Réalisée :</b> {pnl_to_realize:.2f} {cur_s}\n"
                                        f"• <i>Discipline institutionnelle : perte coupée strictement à 1 ATR.</i>"
                                    )
                                    send_telegram_message(msg)
                            except Exception as e_tg_ag1:
                                logger.error(f"Erreur notification Telegram Agent 1 sortie: {e_tg_ag1}")

                # Sauvegarder les soldes de tous les comptes modifiés
                for strat_name, acc_data in accounts.items():
                    cur.execute("""
                        UPDATE public.paper_trading_account
                        SET balance_eur = %s, balance_usd = %s, updated_at = NOW()
                        WHERE id = %s;
                    """, (float(acc_data["balance_eur"]), float(acc_data["balance_usd"]), acc_data["id"]))

                conn.commit()

    except Exception as e:
        logger.error(f"⚠️ Erreur update_paper_positions : {e}", exc_info=True)


def calculate_strategy_stats(positions, initial_capital_eur=10000.0):
    """Calcule les métriques de performance institutionnelles pour une série de positions."""
    closed = [p for p in positions if p["status"] not in ("OPEN", "OPEN_T1", "T2_ACTIVE", "T3_ACTIVE", "TP1_HIT")]
    active = [p for p in positions if p["status"] in ("OPEN", "OPEN_T1", "T2_ACTIVE", "T3_ACTIVE", "TP1_HIT")]

    total_closed = len(closed)
    wins = [p for p in closed if float(p.get("realized_pnl") or 0) > 0]
    losses = [p for p in closed if float(p.get("realized_pnl") or 0) < 0]
    breakevens = [p for p in closed if float(p.get("realized_pnl") or 0) == 0]

    win_count = len(wins)
    loss_count = len(losses)
    win_rate = round((win_count / total_closed * 100), 1) if total_closed > 0 else 0.0

    pnl_eur = sum(
        float(p.get("realized_pnl") or 0) * (EXCHANGE_RATES_TO_EUR.get(p.get("currency", "EUR"), 1.0))
        for p in closed
    )
    pnl_usd = sum(
        float(p.get("realized_pnl") or 0)
        for p in closed
        if p.get("currency") == "USD"
    )

    gross_profit = sum(
        float(p.get("realized_pnl") or 0) * (EXCHANGE_RATES_TO_EUR.get(p.get("currency", "EUR"), 1.0))
        for p in wins
    )
    gross_loss = abs(sum(
        float(p.get("realized_pnl") or 0) * (EXCHANGE_RATES_TO_EUR.get(p.get("currency", "EUR"), 1.0))
        for p in losses
    ))

    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (round(gross_profit, 2) if gross_profit > 0 else 0.0)

    avg_gain = round(gross_profit / win_count, 2) if win_count > 0 else 0.0
    avg_loss = round(gross_loss / loss_count, 2) if loss_count > 0 else 0.0

    return {
        "total_trades": total_closed,
        "active_trades": len(active),
        "win_count": win_count,
        "loss_count": loss_count,
        "breakeven_count": len(breakevens),
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "pnl_eur": round(pnl_eur, 2),
        "pnl_usd": round(pnl_usd, 2),
        "gross_profit_eur": round(gross_profit, 2),
        "gross_loss_eur": round(gross_loss, 2),
        "avg_gain_eur": avg_gain,
        "avg_loss_eur": avg_loss,
    }


def get_paper_trading_data():
    """Récupère l'intégralité des données du simulateur pour l'interface web (Multi-Agents)."""
    try:
        with get_db_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                accounts = get_all_paper_accounts()

                # Positions actives
                cur.execute("""
                    SELECT * FROM public.paper_trading_positions 
                    WHERE status IN ('OPEN', 'OPEN_T1', 'T2_ACTIVE', 'T3_ACTIVE', 'TP1_HIT') 
                    ORDER BY created_at DESC;
                """)
                active_positions = cur.fetchall()

                # Historique complet
                cur.execute("""
                    SELECT * FROM public.paper_trading_positions 
                    WHERE status NOT IN ('OPEN', 'OPEN_T1', 'T2_ACTIVE', 'T3_ACTIVE', 'TP1_HIT') 
                    ORDER BY closed_at DESC LIMIT 100;
                """)
                history = cur.fetchall()

                # Séparation par stratégie
                active_sniper = [p for p in active_positions if (p.get("strategy") or "sniper_strict") == "sniper_strict"]
                active_scale = [p for p in active_positions if (p.get("strategy") or "") == "sniper_scale"]

                history_sniper = [p for p in history if (p.get("strategy") or "sniper_strict") == "sniper_strict"]
                history_scale = [p for p in history if (p.get("strategy") or "") == "sniper_scale"]

                stats_sniper = calculate_strategy_stats(history_sniper + active_sniper)
                stats_scale = calculate_strategy_stats(history_scale + active_scale)
                stats_global = calculate_strategy_stats(history + active_positions)

                return {
                    "account": accounts.get("sniper_strict") or {},
                    "accounts": accounts,
                    "active_positions": active_positions,
                    "history": history,
                    "by_strategy": {
                        "sniper_strict": {
                            "account": accounts.get("sniper_strict") or {},
                            "active_positions": active_sniper,
                            "history": history_sniper,
                            "stats": stats_sniper,
                            "name": "Agent 1 : Sniper Strict (1 ATR)",
                            "description": "Stratégie Sniper V1 avec Stop-Loss strict à 1 ATR et TP1 + Step Stop BE",
                        },
                        "sniper_scale": {
                            "account": accounts.get("sniper_scale") or {},
                            "active_positions": active_scale,
                            "history": history_scale,
                            "stats": stats_scale,
                            "name": "Agent 2 : Sniper & Scale (Hybride)",
                            "description": "Stratégie Hybride avec lissage en 3 Tranches (25%/35%/40%), Stop Macro élargi et Sortie Soulagement",
                        },
                    },
                    "stats": stats_global,
                }
    except Exception as e:
        logger.error(f"⚠️ Erreur get_paper_trading_data: {e}", exc_info=True)
        return {"account": {}, "accounts": {}, "active_positions": [], "history": [], "by_strategy": {}, "stats": {}}


if __name__ == "__main__":
    init_paper_trading_db()
