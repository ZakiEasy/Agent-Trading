"""
Blueprint Flask pour l'Agent 4 (Alpaca Trading Réel)
Fournit :
- La page web dédiée de monitoring : /alpaca-live
- Les endpoints API REST de surveillance et d'actions d'urgence
- La sécurisation par Code PIN Administrateur et journal d'audit
"""

import hashlib
import time
import logging
from datetime import datetime, timezone
from flask import Blueprint, render_template, request, jsonify, session

from src.config import ALPACA_ADMIN_PIN
from src.alpaca_connector import (
    get_alpaca_account,
    get_alpaca_clock,
    get_alpaca_positions,
    is_alpaca_extended_hours,
)
from src.db_connector import (
    get_alpaca_live_config,
    update_alpaca_live_config,
    get_alpaca_live_positions,
    get_recent_alpaca_live_orders,
    get_recent_alpaca_live_daily_audits,
    get_recent_alpaca_live_signals,
    log_alpaca_live_audit,
)
from src.alpaca_live_engine import (
    approve_pending_stop,
    approve_pending_tranche,
    monitor_and_update_live_positions,
    evaluate_defensive_shield_state,
)
from src.alpaca_audit_worker import run_daily_reconciliation_audit
from src.notification_engine import send_alpaca_telegram_message

logger = logging.getLogger("agent_trading.alpaca_live_bp")
alpaca_live_bp = Blueprint("alpaca_live_bp", __name__)

# Gestionnaire anti-bruteforce en mémoire : { ip: {"attempts": int, "locked_until": timestamp} }
_PIN_ATTEMPTS = {}

SECTOR_MAPPING = {
    "MSFT": "Cloud, IA & GAFAM",
    "GOOGL": "Cloud, IA & GAFAM",
    "AAPL": "Cloud, IA & GAFAM",
    "AMZN": "Cloud, IA & GAFAM",
    "META": "Cloud, IA & GAFAM",
    "UBER": "Cloud, IA & GAFAM",
    "CRM": "Logiciels, SaaS & Cyber",
    "SAP": "Logiciels, SaaS & Cyber",
    "ESTC": "Logiciels, SaaS & Cyber",
    "ASAN": "Logiciels, SaaS & Cyber",
    "PANW": "Logiciels, SaaS & Cyber",
    "CRWD": "Logiciels, SaaS & Cyber",
    "SNOW": "Logiciels, SaaS & Cyber",
    "NOW": "Logiciels, SaaS & Cyber",
    "NVDA": "Semi-conducteurs & IA",
    "ARM": "Semi-conducteurs & IA",
    "AVGO": "Semi-conducteurs & IA",
    "TSM": "Semi-conducteurs & IA",
    "QCOM": "Semi-conducteurs & IA",
    "INTC": "Semi-conducteurs & IA",
    "AMD": "Semi-conducteurs & IA",
    "ASML": "Semi-conducteurs & IA",
    "MU": "Semi-conducteurs & IA",
    "DELL": "Serveurs, Matériel & Stockage",
    "SNDK": "Serveurs, Matériel & Stockage",
    "LLY": "Santé & Biotechnologies",
    "MRK": "Santé & Biotechnologies",
    "VRTX": "Santé & Biotechnologies",
    "ABBV": "Santé & Biotechnologies",
    "JNJ": "Santé & Biotechnologies",
    "XOM": "Énergie & Matières Premières",
    "CVX": "Énergie & Matières Premières",
    "CARR": "Industrie & Infrastructures",
    "CAT": "Industrie & Infrastructures",
    "GE": "Industrie & Infrastructures",
}


def _estimate_initial_envelope_invested(pos: dict) -> float:
    """Estime le montant engagé avant allègements TP1/TP2 pour calculer le % de gain réalisé."""
    nom = float(pos.get("nominal_invested") or 0.0)
    status = pos.get("status") or ""
    if status == "TP2_HIT":
        # Il reste 25% de la position initiale après TP1 (50%) et TP2 (50% du reste)
        return round(nom * 4.0, 2) if nom > 0 else 60.0
    if status == "TP1_HIT":
        # Il reste 50% de la position initiale après TP1 (50%)
        return round(nom * 2.0, 2) if nom > 0 else 60.0
    if nom > 0:
        return round(nom, 2)
    return 60.0


def _is_ip_locked(ip: str):
    now = time.time()
    record = _PIN_ATTEMPTS.get(ip)
    if record and record.get("locked_until", 0) > now:
        remaining = int(record["locked_until"] - now)
        return True, f"Trop de tentatives erronées. Réessayez dans {remaining} secondes."
    return False, ""


def _record_failed_attempt(ip: str):
    now = time.time()
    record = _PIN_ATTEMPTS.setdefault(ip, {"attempts": 0, "locked_until": 0})
    record["attempts"] += 1
    if record["attempts"] >= 5:
        record["locked_until"] = now + 900  # 15 minutes de blocage
        logger.warning(f"🚨 [Sécurité] IP {ip} verrouillée 15 min après 5 échecs de code PIN.")


def _reset_attempts(ip: str):
    if ip in _PIN_ATTEMPTS:
        del _PIN_ATTEMPTS[ip]


def _verify_pin(pin_input: str) -> bool:
    """Vérifie le code PIN saisi contre la config DB ou .env."""
    if not pin_input:
        return False
    pin_clean = str(pin_input).strip()

    # 1. Vérification contre ALPACA_ADMIN_PIN dans .env
    if ALPACA_ADMIN_PIN and pin_clean == ALPACA_ADMIN_PIN.strip():
        return True

    # 2. Vérification contre le hash stocké dans public.alpaca_live_config
    cfg = get_alpaca_live_config()
    db_hash = cfg.get("admin_pin_hash", "")

    sha256_input = hashlib.sha256(pin_clean.encode()).hexdigest()
    sha1_input = hashlib.sha1(pin_clean.encode()).hexdigest()

    if db_hash and (sha256_input == db_hash or sha1_input == db_hash or pin_clean == db_hash):
        return True

    return False


@alpaca_live_bp.route("/alpaca-live")
def alpaca_live_page():
    """Page dédiée de suivi en direct pour l'Agent 4."""
    return render_template("alpaca_live.html")


@alpaca_live_bp.route("/api/alpaca-live/dashboard", methods=["GET"])
def api_dashboard_data():
    """Données consolidées temps réel pour la page de suivi."""
    try:
        account = get_alpaca_account(force_refresh=True) or {}
        clock = get_alpaca_clock(force_refresh=True) or {}
        if clock is not None:
            clock["is_extended_hours"] = is_alpaca_extended_hours(clock)
        all_positions = get_alpaca_live_positions(active_only=False) or []
        positions = [p for p in all_positions if p.get("status") in ("OPEN_T1", "T2_ACTIVE", "T3_ACTIVE", "TP1_HIT", "TP2_HIT", "PENDING_STOP_APPROVAL")]
        all_closed_positions = [p for p in all_positions if p.get("status") in ("CLOSED", "STOP_BE", "STOPPED", "CLOSED_TIME_STOP")]
        closed_positions = all_closed_positions[:100]
        recent_orders = get_recent_alpaca_live_orders(limit=50)
        daily_audits = get_recent_alpaca_live_daily_audits(limit=10)
        signals = get_recent_alpaca_live_signals(limit=15)
        cfg = get_alpaca_live_config()

        # Filtrage sécurisé de la config (masquage du hash de PIN)
        safe_cfg = {
            "capital_envelope_usd": float(cfg.get("capital_envelope_usd") or 1000.0),
            "max_allocation_per_trade_pct": float(cfg.get("max_allocation_per_trade_pct") or 20.0),
            "r_max_risk_pct": float(cfg.get("r_max_risk_pct") or 1.0),
            "daily_circuit_breaker_pct": float(cfg.get("daily_circuit_breaker_pct") or 3.0),
            "time_stop_days": int(cfg.get("time_stop_days") or 20),
            "require_human_validation_for_stops": bool(cfg.get("require_human_validation_for_stops", True)),
            "trading_enabled": bool(cfg.get("trading_enabled", True)),
            "defensive_mode_manual": bool(cfg.get("defensive_mode_manual", False)),
            "defensive_mode_auto_macro": bool(cfg.get("defensive_mode_auto_macro", True)),
        }
        shield_state = evaluate_defensive_shield_state(cfg)

        # Calcul PnL global des positions actives
        total_unrealized_pnl = sum(float(p.get("unrealized_pnl") or 0.0) for p in positions)
        total_invested = sum(float(p.get("nominal_invested") or 0.0) for p in positions)

        # =====================================================================
        # 1. STATISTIQUES INSTITUTIONNELLES & JOURNAL DE TRADING (AGENT 4 LIVE)
        # =====================================================================
        winning_closed = [p for p in all_closed_positions if float(p.get("realized_pnl") or 0.0) > 0.001]
        losing_closed = [p for p in all_closed_positions if float(p.get("realized_pnl") or 0.0) < -0.001]
        breakeven_closed = [p for p in all_closed_positions if -0.001 <= float(p.get("realized_pnl") or 0.0) <= 0.001]

        # Positions actives ayant déjà sécurisé des gains partiels (TP1 / TP2 encaissés)
        active_tp_banked = [p for p in positions if float(p.get("realized_pnl") or 0.0) > 0.001]

        closed_count = len(all_closed_positions)
        win_closed_count = len(winning_closed)
        loss_closed_count = len(losing_closed)
        be_closed_count = len(breakeven_closed)
        active_banked_count = len(active_tp_banked)

        total_evaluated_count = closed_count + active_banked_count
        total_winning_ops = win_closed_count + active_banked_count

        win_rate_closed_pct = round((win_closed_count / closed_count) * 100.0, 1) if closed_count > 0 else 0.0
        win_rate_global_pct = round((total_winning_ops / total_evaluated_count) * 100.0, 1) if total_evaluated_count > 0 else 0.0

        gross_profit_closed = sum(float(p.get("realized_pnl") or 0.0) for p in winning_closed)
        banked_active_pnl = sum(float(p.get("realized_pnl") or 0.0) for p in active_tp_banked)
        gross_profit_global = gross_profit_closed + banked_active_pnl
        gross_loss_abs = abs(sum(float(p.get("realized_pnl") or 0.0) for p in losing_closed))

        net_realized_closed = gross_profit_closed - gross_loss_abs
        total_realized_pnl = net_realized_closed + banked_active_pnl

        avg_gain_closed_usd = round(gross_profit_closed / win_closed_count, 2) if win_closed_count > 0 else 0.0
        avg_gain_global_usd = round(gross_profit_global / total_winning_ops, 2) if total_winning_ops > 0 else 0.0
        avg_loss_usd = round(-gross_loss_abs / loss_closed_count, 2) if loss_closed_count > 0 else 0.0

        # Pourcentages moyens de gain et de perte sur le capital engagé par ligne
        win_pcts_closed = [
            (float(p.get("realized_pnl") or 0.0) / _estimate_initial_envelope_invested(p)) * 100.0
            for p in winning_closed
        ]
        win_pcts_global = win_pcts_closed + [
            (float(p.get("realized_pnl") or 0.0) / _estimate_initial_envelope_invested(p)) * 100.0
            for p in active_tp_banked
        ]
        loss_pcts = [
            (float(p.get("realized_pnl") or 0.0) / _estimate_initial_envelope_invested(p)) * 100.0
            for p in losing_closed
        ]

        avg_gain_closed_pct = round(sum(win_pcts_closed) / len(win_pcts_closed), 2) if win_pcts_closed else 0.0
        avg_gain_global_pct = round(sum(win_pcts_global) / len(win_pcts_global), 2) if win_pcts_global else 0.0
        avg_loss_pct = round(sum(loss_pcts) / len(loss_pcts), 2) if loss_pcts else 0.0

        profit_factor_closed = round(gross_profit_closed / gross_loss_abs, 2) if gross_loss_abs > 0 else (99.9 if gross_profit_closed > 0 else 0.0)
        profit_factor_global = round(gross_profit_global / gross_loss_abs, 2) if gross_loss_abs > 0 else (99.9 if gross_profit_global > 0 else 0.0)
        payoff_ratio = round(avg_gain_global_usd / abs(avg_loss_usd), 2) if abs(avg_loss_usd) > 0 else 0.0

        expectancy_closed_usd = round(net_realized_closed / closed_count, 2) if closed_count > 0 else 0.0
        expectancy_global_usd = round(total_realized_pnl / total_evaluated_count, 2) if total_evaluated_count > 0 else 0.0

        # Journal unifié (trades clôturés + positions actives avec TP1/TP2 encaissés)
        journal_entries = []
        for p in active_tp_banked:
            r_pnl = float(p.get("realized_pnl") or 0.0)
            u_pnl = float(p.get("unrealized_pnl") or 0.0)
            init_inv = _estimate_initial_envelope_invested(p)
            r_pct = round((r_pnl / init_inv) * 100.0, 2) if init_inv > 0 else 0.0
            st = p.get("status") or ""
            exit_lbl = "TP1 + TP2 Encaissés (Runner TP3 actif)" if st == "TP2_HIT" else "TP1 Encaissé (Stop BE actif)"
            journal_entries.append({
                "proposal_id": p.get("proposal_id"),
                "symbol": p.get("symbol"),
                "sector": SECTOR_MAPPING.get(p.get("symbol", ""), "Autres Actions US"),
                "created_at": p.get("created_at"),
                "closed_at": None,
                "is_active_runner": True,
                "status": st,
                "exit_label": exit_lbl,
                "entry_price": round(float(p.get("entry_price") or 0.0), 2),
                "current_price": round(float(p.get("current_price") or 0.0), 2),
                "initial_invested_est": init_inv,
                "remaining_invested": round(float(p.get("nominal_invested") or 0.0), 2),
                "realized_pnl": round(r_pnl, 2),
                "realized_pnl_pct": r_pct,
                "unrealized_pnl": round(u_pnl, 2),
                "total_trade_pnl": round(r_pnl + u_pnl, 2),
                "outcome": "WIN_PARTIAL",
            })

        for p in all_closed_positions:
            r_pnl = float(p.get("realized_pnl") or 0.0)
            init_inv = _estimate_initial_envelope_invested(p)
            r_pct = round((r_pnl / init_inv) * 100.0, 2) if init_inv > 0 else 0.0
            st = p.get("status") or "CLOSED"
            if r_pnl > 0.001 and st == "STOPPED":
                exit_lbl = "TP1/TP2 Encaissé + Reliquat Sorti sur Stop/BE"
            elif r_pnl > 0.001 and st == "CLOSED":
                exit_lbl = "Objectif Atteint / Clôture Gagnante"
            elif r_pnl < -0.001:
                exit_lbl = "Stop-Loss Exécuté"
            else:
                exit_lbl = f"Sortie Break-Even ({st})"
            journal_entries.append({
                "proposal_id": p.get("proposal_id"),
                "symbol": p.get("symbol"),
                "sector": SECTOR_MAPPING.get(p.get("symbol", ""), "Autres Actions US"),
                "created_at": p.get("created_at"),
                "closed_at": p.get("closed_at"),
                "is_active_runner": False,
                "status": st,
                "exit_label": exit_lbl,
                "entry_price": round(float(p.get("entry_price") or 0.0), 2),
                "current_price": round(float(p.get("current_price") or 0.0), 2),
                "initial_invested_est": init_inv,
                "remaining_invested": 0.0,
                "realized_pnl": round(r_pnl, 2),
                "realized_pnl_pct": r_pct,
                "unrealized_pnl": 0.0,
                "total_trade_pnl": round(r_pnl, 2),
                "outcome": "WIN" if r_pnl > 0.001 else ("LOSS" if r_pnl < -0.001 else "BE"),
            })

        best_entry = max(journal_entries, key=lambda x: x["realized_pnl"]) if journal_entries else None
        worst_entry = min(journal_entries, key=lambda x: x["realized_pnl"]) if journal_entries else None

        stats_payload = {
            "closed_trades_count": closed_count,
            "winning_closed_count": win_closed_count,
            "losing_closed_count": loss_closed_count,
            "breakeven_closed_count": be_closed_count,
            "active_tp_banked_count": active_banked_count,
            "total_evaluated_trades": total_evaluated_count,
            "total_winning_trades": total_winning_ops,
            "win_rate_closed_pct": win_rate_closed_pct,
            "win_rate_global_pct": win_rate_global_pct,
            "avg_gain_closed_usd": avg_gain_closed_usd,
            "avg_gain_closed_pct": avg_gain_closed_pct,
            "avg_gain_global_usd": avg_gain_global_usd,
            "avg_gain_global_pct": avg_gain_global_pct,
            "avg_loss_usd": avg_loss_usd,
            "avg_loss_pct": avg_loss_pct,
            "gross_profit_closed_usd": round(gross_profit_closed, 2),
            "gross_profit_global_usd": round(gross_profit_global, 2),
            "gross_loss_usd": round(gross_loss_abs, 2),
            "net_realized_closed_usd": round(net_realized_closed, 2),
            "banked_active_pnl_usd": round(banked_active_pnl, 2),
            "total_realized_pnl_usd": round(total_realized_pnl, 2),
            "total_latent_plus_realized_usd": round(total_realized_pnl + total_unrealized_pnl, 2),
            "profit_factor_closed": profit_factor_closed,
            "profit_factor_global": profit_factor_global,
            "payoff_ratio": payoff_ratio,
            "expectancy_closed_usd": expectancy_closed_usd,
            "expectancy_global_usd": expectancy_global_usd,
            "best_trade": {
                "symbol": best_entry["symbol"],
                "pnl": best_entry["realized_pnl"],
                "pct": best_entry["realized_pnl_pct"],
            } if best_entry else None,
            "worst_trade": {
                "symbol": worst_entry["symbol"],
                "pnl": worst_entry["realized_pnl"],
                "pct": worst_entry["realized_pnl_pct"],
            } if worst_entry else None,
            "journal_entries": journal_entries,
        }

        # =====================================================================
        # 2. DIVERSIFICATION & TRÉSORERIE ALPACA LIVE
        # =====================================================================
        portfolio_val = float(account.get("portfolio_value") or safe_cfg["capital_envelope_usd"] or 1000.0)
        cash_val = float(account.get("cash") or 0.0)
        buying_power_val = float(account.get("buying_power") or 0.0)
        envelope_val = safe_cfg["capital_envelope_usd"]
        max_line_usd = round(envelope_val * (safe_cfg["max_allocation_per_trade_pct"] / 100.0), 2)

        market_value_total = round(total_invested + total_unrealized_pnl, 2)
        cash_pct = round((cash_val / portfolio_val) * 100.0, 1) if portfolio_val > 0 else 0.0
        invested_pct = round((market_value_total / portfolio_val) * 100.0, 1) if portfolio_val > 0 else 0.0

        sector_buckets = {}
        tranches_buckets = {
            "OPEN_T1": {"label": "Tranche 1 (Entrée 35-40%)", "count": 0, "invested_usd": 0.0, "symbols": []},
            "T2_ACTIVE": {"label": "Tranche 2 (Renfort 70-75%)", "count": 0, "invested_usd": 0.0, "symbols": []},
            "T3_ACTIVE": {"label": "Tranche 3 (Pleine Ligne 100%)", "count": 0, "invested_usd": 0.0, "symbols": []},
            "TP1_HIT": {"label": "TP1 Encaissé (Stop Break-Even)", "count": 0, "invested_usd": 0.0, "symbols": []},
            "TP2_HIT": {"label": "TP2 Encaissé (Runner TP3 25%)", "count": 0, "invested_usd": 0.0, "symbols": []},
            "PENDING_STOP_APPROVAL": {"label": "Attente Validation Stop", "count": 0, "invested_usd": 0.0, "symbols": []},
        }

        reserved_tranches_usd = 0.0
        positions_alloc = []

        for p in positions:
            sym = p.get("symbol") or "N/A"
            sec = SECTOR_MAPPING.get(sym, "Autres Actions US")
            st = p.get("status") or "OPEN_T1"
            inv = float(p.get("nominal_invested") or 0.0)
            u_pnl = float(p.get("unrealized_pnl") or 0.0)
            r_pnl = float(p.get("realized_pnl") or 0.0)
            m_val = round(inv + u_pnl, 2)
            t_info = p.get("tranches_info") or {}
            grade = t_info.get("grade") or "A"

            # Estimation de la réserve de cash nécessaire pour T2/T3 sur les lignes non encore à T3 ni allégées
            w1 = float(t_info.get("w1") or (0.35 if str(grade).startswith("AAA") else 0.40))
            w2 = float(t_info.get("w2") or 0.35)
            if st == "OPEN_T1" and w1 > 0:
                full_line_est = inv / w1
                reserved_tranches_usd += max(0.0, full_line_est - inv)
            elif st == "T2_ACTIVE" and (w1 + w2) > 0:
                full_line_est = inv / (w1 + w2)
                reserved_tranches_usd += max(0.0, full_line_est - inv)

            b = sector_buckets.setdefault(sec, {
                "sector": sec,
                "count": 0,
                "invested_usd": 0.0,
                "market_value_usd": 0.0,
                "unrealized_pnl_usd": 0.0,
                "symbols": [],
            })
            b["count"] += 1
            b["invested_usd"] = round(b["invested_usd"] + inv, 2)
            b["market_value_usd"] = round(b["market_value_usd"] + m_val, 2)
            b["unrealized_pnl_usd"] = round(b["unrealized_pnl_usd"] + u_pnl, 2)
            b["symbols"].append(sym)

            if st in tranches_buckets:
                tranches_buckets[st]["count"] += 1
                tranches_buckets[st]["invested_usd"] = round(tranches_buckets[st]["invested_usd"] + inv, 2)
                tranches_buckets[st]["symbols"].append(sym)

            positions_alloc.append({
                "symbol": sym,
                "sector": sec,
                "status": st,
                "grade": grade,
                "quantity": float(p.get("quantity") or 0.0),
                "entry_price": round(float(p.get("entry_price") or 0.0), 2),
                "current_price": round(float(p.get("current_price") or 0.0), 2),
                "invested_usd": round(inv, 2),
                "market_value_usd": m_val,
                "unrealized_pnl_usd": round(u_pnl, 2),
                "realized_pnl_usd": round(r_pnl, 2),
                "weight_portfolio_pct": round((m_val / portfolio_val) * 100.0, 2) if portfolio_val > 0 else 0.0,
                "weight_invested_pct": round((m_val / market_value_total) * 100.0, 1) if market_value_total > 0 else 0.0,
                "line_limit_usage_pct": round((inv / max_line_usd) * 100.0, 1) if max_line_usd > 0 else 0.0,
            })

        sectors_list = sorted(sector_buckets.values(), key=lambda x: x["market_value_usd"], reverse=True)
        for s in sectors_list:
            s["pct_portfolio"] = round((s["market_value_usd"] / portfolio_val) * 100.0, 1) if portfolio_val > 0 else 0.0
            s["pct_invested"] = round((s["market_value_usd"] / market_value_total) * 100.0, 1) if market_value_total > 0 else 0.0

        positions_alloc.sort(key=lambda x: x["market_value_usd"], reverse=True)

        diversification_payload = {
            "portfolio_value_usd": round(portfolio_val, 2),
            "cash_usd": round(cash_val, 2),
            "buying_power_usd": round(buying_power_val, 2),
            "envelope_usd": round(envelope_val, 2),
            "max_line_usd": max_line_usd,
            "invested_cost_usd": round(total_invested, 2),
            "market_value_usd": market_value_total,
            "cash_pct": cash_pct,
            "invested_pct": invested_pct,
            "reserved_tranches_usd": round(reserved_tranches_usd, 2),
            "free_cash_after_reserves_usd": round(max(0.0, cash_val - reserved_tranches_usd), 2),
            "sectors": sectors_list,
            "positions_allocation": positions_alloc,
            "tranches_breakdown": list(tranches_buckets.values()),
        }

        return jsonify({
            "success": True,
            "account": account,
            "clock": clock,
            "positions": positions,
            "closed_positions": closed_positions,
            "recent_orders": recent_orders,
            "daily_audits": daily_audits,
            "signals": signals,
            "config": safe_cfg,
            "metrics": {
                "active_positions_count": len(positions),
                "total_invested_usd": round(total_invested, 2),
                "total_unrealized_pnl_usd": round(total_unrealized_pnl, 2),
                "total_realized_pnl_usd": round(total_realized_pnl, 2),
            },
            "stats": stats_payload,
            "diversification": diversification_payload,
            "shield": shield_state,
            "unlocked": session.get("alpaca_admin_unlocked", False),
        })
    except Exception as e:
        logger.error(f"Erreur api_dashboard_data : {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@alpaca_live_bp.route("/api/alpaca-live/unlock-settings", methods=["POST"])
def api_unlock_settings():
    """Déverrouille les réglages sécurisés via saisie du Code PIN."""
    ip = request.remote_addr or "127.0.0.1"
    is_locked, lock_msg = _is_ip_locked(ip)
    if is_locked:
        return jsonify({"success": False, "error": lock_msg}), 429

    data = request.get_json(silent=True) or {}
    pin = data.get("pin", "")

    if not _verify_pin(pin):
        _record_failed_attempt(ip)
        log_alpaca_live_audit("PIN_AUTH_FAILED", ip_address=ip)
        return jsonify({"success": False, "error": "Code PIN incorrect."}), 401

    _reset_attempts(ip)
    session["alpaca_admin_unlocked"] = True
    session["alpaca_admin_unlocked_at"] = time.time()
    log_alpaca_live_audit("PIN_AUTH_SUCCESS", ip_address=ip)

    return jsonify({"success": True, "message": "Accès Administrateur déverrouillé avec succès."})


@alpaca_live_bp.route("/api/alpaca-live/update-settings", methods=["POST"])
def api_update_settings():
    """Met à jour les paramètres de l'Agent 4 (Enveloppe, Max Allocation, Time-Stop, PIN)."""
    ip = request.remote_addr or "127.0.0.1"
    data = request.get_json(silent=True) or {}

    # Vérification que la session est déverrouillée ou qu'un PIN valide est fourni
    pin = data.get("pin", "")
    if not session.get("alpaca_admin_unlocked") and not _verify_pin(pin):
        return jsonify({"success": False, "error": "Authentification PIN requise pour modifier les paramètres."}), 401

    patch = {}
    if "capital_envelope_usd" in data:
        patch["capital_envelope_usd"] = float(data["capital_envelope_usd"])
    if "max_allocation_per_trade_pct" in data:
        patch["max_allocation_per_trade_pct"] = float(data["max_allocation_per_trade_pct"])
    if "r_max_risk_pct" in data:
        patch["r_max_risk_pct"] = float(data["r_max_risk_pct"])
    if "daily_circuit_breaker_pct" in data:
        patch["daily_circuit_breaker_pct"] = float(data["daily_circuit_breaker_pct"])
    if "time_stop_days" in data:
        patch["time_stop_days"] = int(data["time_stop_days"])
    if "require_human_validation_for_stops" in data:
        patch["require_human_validation_for_stops"] = bool(data["require_human_validation_for_stops"])
    if "defensive_mode_manual" in data:
        patch["defensive_mode_manual"] = bool(data["defensive_mode_manual"])
    if "defensive_mode_auto_macro" in data:
        patch["defensive_mode_auto_macro"] = bool(data["defensive_mode_auto_macro"])

    # Possibilité de définir / modifier le code PIN
    new_pin = data.get("new_pin", "").strip()
    if new_pin:
        if len(new_pin) < 4:
            return jsonify({"success": False, "error": "Le nouveau code PIN doit comporter au moins 4 caractères."}), 400
        patch["admin_pin_hash"] = hashlib.sha256(new_pin.encode()).hexdigest()

    if update_alpaca_live_config(patch):
        log_alpaca_live_audit("SETTINGS_UPDATED", ip_address=ip, details=patch)
        send_alpaca_telegram_message(f"⚙️ <b>[ALPACA LIVE] Paramètres administratifs mis à jour.</b> Enveloppe: {patch.get('capital_envelope_usd', 'Inchangée')} $")
        return jsonify({"success": True, "message": "Paramètres mis à jour avec succès."})

    return jsonify({"success": False, "error": "Erreur lors de la mise à jour."}), 500


@alpaca_live_bp.route("/api/alpaca-live/kill-switch", methods=["POST"])
def api_toggle_kill_switch():
    """Bascule d'urgence le Kill-Switch pour autoriser ou suspendre le trading réel."""
    ip = request.remote_addr or "127.0.0.1"
    data = request.get_json(silent=True) or {}
    pin = data.get("pin", "")

    if not session.get("alpaca_admin_unlocked") and not _verify_pin(pin):
        return jsonify({"success": False, "error": "Authentification PIN requise."}), 401

    cfg = get_alpaca_live_config()
    current_state = bool(cfg.get("trading_enabled", True))
    new_state = not current_state

    update_alpaca_live_config({"trading_enabled": new_state})
    action_str = "RÉACTIVÉ" if new_state else "ARRÊTÉ D'URGENCE (KILL-SWITCH ENCLENCHÉ)"
    log_alpaca_live_audit(f"KILL_SWITCH_{action_str}", ip_address=ip)

    emoji = "🟢" if new_state else "🛑"
    send_alpaca_telegram_message(f"{emoji} <b>[ALPACA LIVE - ALERTE]</b> Le trading réel a été <b>{action_str}</b> depuis l'interface.")

    return jsonify({"success": True, "trading_enabled": new_state, "message": f"Trading réel {action_str}."})


@alpaca_live_bp.route("/api/alpaca-live/defensive-mode", methods=["POST"])
def api_toggle_defensive_mode():
    """Active ou désactive manuellement le Mode Bouclier Défensif (gel nouveaux T1 & Stop-Loss sans TP, maintien TP & renforts T2/T3)."""
    ip = request.remote_addr or "127.0.0.1"
    data = request.get_json(silent=True) or {}
    pin = data.get("pin", "")

    if not session.get("alpaca_admin_unlocked") and not _verify_pin(pin):
        return jsonify({"success": False, "error": "Authentification PIN requise."}), 401

    cfg = get_alpaca_live_config()
    current_manual = bool(cfg.get("defensive_mode_manual", False))
    new_manual = not current_manual

    update_alpaca_live_config({"defensive_mode_manual": new_manual})
    action_str = "ACTIVÉ MANUELLEMENT" if new_manual else "DÉSACTIVÉ MANUELLEMENT"
    log_alpaca_live_audit(f"DEFENSIVE_SHIELD_{action_str}", ip_address=ip)

    send_alpaca_telegram_message(
        f"🛡️ <b>[ALPACA LIVE - MODE BOUCLIER DÉFENSIF]</b> Le mode Bouclier a été <b>{action_str}</b>.\n"
        f"• Nouveaux trades T1 & Stop-Loss sans TP : {'Bloqués' if new_manual else 'Selon régime Macro'}\n"
        f"• Prises de profits TP1/TP2/TP3 & Renforts T2/T3 : Actifs"
    )
    updated_cfg = get_alpaca_live_config()
    return jsonify({
        "success": True,
        "defensive_mode_manual": new_manual,
        "shield": evaluate_defensive_shield_state(updated_cfg),
        "message": f"Mode Bouclier Défensif {action_str}.",
    })


@alpaca_live_bp.route("/api/alpaca-live/approve-stop", methods=["POST"])
def api_approve_stop():
    """Valide ou prolonge un Stop en attente humaine."""
    data = request.get_json(silent=True) or {}
    proposal_id = data.get("proposal_id")
    action = data.get("action", "CLOSE")  # 'CLOSE' ou 'EXTEND'

    if not proposal_id:
        return jsonify({"success": False, "error": "proposal_id manquant"}), 400

    res = approve_pending_stop(proposal_id, action=action)
    if res.get("success"):
        return jsonify(res)
    return jsonify(res), 400


@alpaca_live_bp.route("/api/alpaca-live/approve-tranche", methods=["POST"])
def api_approve_tranche():
    """Valide ou reporte un achat de renfort T2/T3 en Mode Bouclier Défensif."""
    data = request.get_json(silent=True) or {}
    proposal_id = data.get("proposal_id")
    tranche_key = data.get("tranche_key", "t2")
    action = data.get("action", "BUY")

    if not proposal_id:
        return jsonify({"success": False, "error": "proposal_id manquant"}), 400

    res = approve_pending_tranche(proposal_id, tranche_key=tranche_key, action=action)
    if res.get("success"):
        return jsonify(res)
    return jsonify(res), 400


@alpaca_live_bp.route("/api/alpaca-live/run-audit", methods=["POST"])
def api_run_audit():
    """Déclenche immédiatement l'audit quotidien de réconciliation."""
    try:
        report = run_daily_reconciliation_audit()
        return jsonify({"success": True, "report": report})
    except Exception as e:
        logger.error(f"Erreur déclenchement audit : {e}")
        return jsonify({"success": False, "error": str(e)}), 500
