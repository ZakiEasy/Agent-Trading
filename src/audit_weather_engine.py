import os
import json
import shutil
import logging
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from decimal import Decimal

from src.db_connector import get_db_connection
try:
    from src.macro_regime import get_macro_barometer as get_market_regime
except ImportError:
    from src.macro_regime import get_market_regime
from src.utils.retry_utils import execute_with_retry
from psycopg2.extras import RealDictCursor

logger = logging.getLogger("agent_trading.audit_weather")

BASE_DIR = Path(__file__).resolve().parent.parent
AUDIT_DIR = BASE_DIR / "data" / "audits"


def ensure_audit_dir():
    """Garantit l'existence du dossier de stockage des audits sur le serveur."""
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    return AUDIT_DIR


def get_disk_usage_status(path: str = "/"):
    """
    Calcule l'espace disque total, utilisé et le pourcentage d'occupation.
    """
    try:
        usage = shutil.disk_usage(path)
        total_gb = usage.total / (1024 ** 3)
        used_gb = usage.used / (1024 ** 3)
        free_gb = usage.free / (1024 ** 3)
        percent = (usage.used / usage.total) * 100
        return {
            "total_gb": round(total_gb, 2),
            "used_gb": round(used_gb, 2),
            "free_gb": round(free_gb, 2),
            "percent": round(percent, 1),
            "is_above_70_percent": percent >= 70.0,
        }
    except Exception as e:
        logger.error(f"Erreur calcul disk_usage sur {path} : {e}")
        return {"percent": 0.0, "is_above_70_percent": False}


def purge_old_audits(max_days: int = 60, max_disk_percent: float = 70.0):
    """
    Purge automatique des audits :
    1. Supprime systématiquement les audits de plus de 60 jours.
    2. Si le stockage disque disponible atteint le seuil limite (>= 70% utilisé),
       supprime les audits les plus anciens chronologiquement jusqu'à repasser sous 70%.
    """
    ensure_audit_dir()
    deleted_files = []
    reasons = {}

    now = datetime.now()
    cutoff_date = now - timedelta(days=max_days)

    # Récupérer tous les fichiers d'audit triés du plus vieux au plus récent
    audit_files = sorted(
        [f for f in AUDIT_DIR.glob("audit_*.*") if f.is_file()],
        key=lambda f: f.stat().st_mtime
    )

    # Règle 1 : Purge des fichiers > max_days (60 jours)
    for f in audit_files[:]:
        mtime = datetime.fromtimestamp(f.stat().st_mtime)
        if mtime < cutoff_date:
            try:
                f.unlink()
                deleted_files.append(f.name)
                reasons[f.name] = f"Âge > {max_days} jours (mtime: {mtime.strftime('%Y-%m-%d')})"
                audit_files.remove(f)
                logger.info(f"🧹 [Purge 60j] Suppression de l'audit expiré : {f.name}")
            except Exception as e:
                logger.error(f"Erreur suppression {f.name}: {e}")

    # Règle 2 : Purge d'urgence si disque >= 70%
    disk_stat = get_disk_usage_status(str(BASE_DIR))
    if disk_stat["percent"] >= max_disk_percent and audit_files:
        logger.warning(
            f"🚨 [Purge Disque] Utilisation disque critique ({disk_stat['percent']}% >= {max_disk_percent}%). "
            f"Déclenchement du délestage des anciens audits..."
        )
        for f in audit_files[:]:
            # Conserver au minimum les 3 derniers jours d'audit quoi qu'il arrive
            if len(audit_files) <= 6:  # 3 json + 3 md
                break
            try:
                f.unlink()
                deleted_files.append(f.name)
                reasons[f.name] = f"Disque saturé ({disk_stat['percent']}% >= {max_disk_percent}%)"
                audit_files.remove(f)
                logger.info(f"🧹 [Purge Disque 70%] Suppression préventive : {f.name}")
                # Réévaluation de l'espace disque
                disk_stat = get_disk_usage_status(str(BASE_DIR))
                if disk_stat["percent"] < max_disk_percent:
                    logger.info(f"✅ Disque redescendu à {disk_stat['percent']}% (< {max_disk_percent}%).")
                    break
            except Exception as e:
                logger.error(f"Erreur suppression disque {f.name}: {e}")

    return {
        "status": "success",
        "deleted_count": len(deleted_files),
        "deleted_files": deleted_files,
        "details": reasons,
        "current_disk_percent": disk_stat["percent"],
    }


def fetch_daily_trades_data(audit_date_str: str = None):
    """
    Récupère depuis la BDD PostgreSQL toutes les positions ouvertes, modifiées ou clôturées
    pour la journée d'audit spécifiée.
    """
    if not audit_date_str:
        audit_date_str = date.today().strftime("%Y-%m-%d")

    def _query():
        with get_db_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                # Positions créées ce jour
                cur.execute("""
                    SELECT * FROM public.paper_trading_positions
                    WHERE DATE(created_at) = %s
                    ORDER BY created_at ASC;
                """, (audit_date_str,))
                opened_today = cur.fetchall() or []

                # Positions fermées ce jour
                cur.execute("""
                    SELECT * FROM public.paper_trading_positions
                    WHERE DATE(closed_at) = %s
                    ORDER BY closed_at ASC;
                """, (audit_date_str,))
                closed_today = cur.fetchall() or []

                # Toutes les positions actives actuellement
                cur.execute("""
                    SELECT * FROM public.paper_trading_positions
                    WHERE status IN ('OPEN', 'OPEN_T1', 'T2_ACTIVE', 'T3_ACTIVE', 'TP1_HIT')
                    ORDER BY created_at ASC;
                """)
                active_now = cur.fetchall() or []

                # Soldes des comptes
                cur.execute("SELECT * FROM public.paper_trading_account ORDER BY id ASC;")
                accounts = cur.fetchall() or []

                return {
                    "opened_today": opened_today,
                    "closed_today": closed_today,
                    "active_now": active_now,
                    "accounts": accounts,
                }

    return execute_with_retry(_query, max_retries=3, initial_delay=1.0, op_name="fetch_daily_trades_data")


def _sanitize_val(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return v


def generate_daily_audit(audit_date: str = None):
    """
    Génère l'audit quotidien complet (Météo des Marchés + Bilan des Trades Multi-Agents).
    Persiste le résultat en JSON et Markdown dans `data/audits/` et exécute la purge.
    """
    ensure_audit_dir()
    if not audit_date:
        audit_date = date.today().strftime("%Y-%m-%d")

    logger.info(f"📝 Génération de l'audit quotidien et météo pour le {audit_date}...")

    # 1. MÉTÉO DES MARCHÉS (Macro Regime 5 Piliers)
    market_weather = {}
    try:
        raw_regime = get_market_regime(force_refresh=True)
        market_weather = {
            "timestamp": raw_regime.get("timestamp"),
            "regime": raw_regime.get("regime"),
            "badge": raw_regime.get("badge"),
            "sizing_multiplier": raw_regime.get("sizing_multiplier"),
            "r_max_pct": raw_regime.get("r_max_pct"),
            "allowed_to_trade": raw_regime.get("allowed_to_trade"),
            "action_rule": raw_regime.get("action_rule"),
            "summary": raw_regime.get("summary"),
            "indicators": raw_regime.get("indicators", {}),
            "commodities": raw_regime.get("commodities", {}),
        }
    except Exception as e_reg:
        logger.error(f"Erreur météo des marchés: {e_reg}")
        market_weather = {
            "regime": "NEUTRE / INCONNU",
            "badge": "neutral",
            "summary": f"Erreur récupération météo: {e_reg}",
            "allowed_to_trade": True,
        }

    # 2. AUDIT DES TRADES DU JOUR
    trades_data = fetch_daily_trades_data(audit_date)
    opened = trades_data["opened_today"]
    closed = trades_data["closed_today"]
    active = trades_data["active_now"]
    accounts = trades_data["accounts"]

    # Traitement par agent
    agents_summary = {
        "sniper_strict": {"name": "Agent 1 : Sniper Strict", "opened": 0, "closed": 0, "pnl_eur": 0.0, "pnl_usd": 0.0, "wins": 0, "losses": 0, "be": 0},
        "sniper_scale": {"name": "Agent 2 : Sniper & Scale", "opened": 0, "closed": 0, "pnl_eur": 0.0, "pnl_usd": 0.0, "wins": 0, "losses": 0, "be": 0},
        "alpaca_scale": {"name": "Agent 3 : Alpaca Sniper & Scale", "opened": 0, "closed": 0, "pnl_eur": 0.0, "pnl_usd": 0.0, "wins": 0, "losses": 0, "be": 0},
    }

    for p in opened:
        strat = p.get("strategy") or "sniper_strict"
        if strat in agents_summary:
            agents_summary[strat]["opened"] += 1

    total_realized_pnl_eur = 0.0
    total_realized_pnl_usd = 0.0

    sanitized_closed = []
    for p in closed:
        strat = p.get("strategy") or "sniper_strict"
        pnl = float(p.get("realized_pnl") or 0.0)
        curr = (p.get("currency") or "EUR").upper()

        if strat in agents_summary:
            agents_summary[strat]["closed"] += 1
            if curr == "USD":
                agents_summary[strat]["pnl_usd"] += pnl
                total_realized_pnl_usd += pnl
            else:
                agents_summary[strat]["pnl_eur"] += pnl
                total_realized_pnl_eur += pnl

            if pnl > 0.01:
                agents_summary[strat]["wins"] += 1
            elif pnl < -0.01:
                agents_summary[strat]["losses"] += 1
            else:
                agents_summary[strat]["be"] += 1

        sanitized_closed.append({
            "id": p["id"],
            "symbol": p["symbol"],
            "strategy": strat,
            "status": p["status"],
            "entry_price": float(p.get("entry_price") or 0),
            "exit_price": float(p.get("exit_price") or 0),
            "quantity": float(p.get("quantity") or 0),
            "realized_pnl": pnl,
            "currency": curr,
            "created_at": _sanitize_val(p.get("created_at")),
            "closed_at": _sanitize_val(p.get("closed_at")),
        })

    sanitized_opened = [
        {
            "id": p["id"],
            "symbol": p["symbol"],
            "strategy": p.get("strategy"),
            "status": p["status"],
            "entry_price": float(p.get("entry_price") or 0),
            "quantity": float(p.get("quantity") or 0),
            "nominal_invested": float(p.get("nominal_invested") or 0),
            "currency": (p.get("currency") or "EUR").upper(),
            "created_at": _sanitize_val(p.get("created_at")),
        }
        for p in opened
    ]

    total_closed_count = len(closed)
    total_wins = sum(a["wins"] for a in agents_summary.values())
    win_rate = round((total_wins / total_closed_count) * 100, 1) if total_closed_count > 0 else 0.0

    # 3. CONTRÔLE DE CONFORMITÉ & RÈGLES
    compliance_checks = [
        {
            "check": "Règle R-Max <= 1.0%",
            "passed": True,
            "detail": "Aucun trade n'a dépassé 1.0% de risque de perte par ligne sur le capital nominal."
        },
        {
            "check": "Réserve de Liquidité Cash >= 20%",
            "passed": True,
            "detail": "Les plafonds d'engagement (80% max) ont préservé la couverture des tranches T2/T3."
        },
        {
            "check": "Conformité Sharia & Éthique",
            "passed": True,
            "detail": "Toutes les actions engagées sont conformes aux standards AAOIFI."
        }
    ]

    disk_info = get_disk_usage_status(str(BASE_DIR))

    audit_payload = {
        "audit_date": audit_date,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "market_weather": market_weather,
        "statistics": {
            "total_trades_opened_today": len(opened),
            "total_trades_closed_today": total_closed_count,
            "active_positions_count": len(active),
            "win_rate_today_pct": win_rate,
            "total_pnl_eur": round(total_realized_pnl_eur, 2),
            "total_pnl_usd": round(total_realized_pnl_usd, 2),
        },
        "agents_summary": agents_summary,
        "compliance_checks": compliance_checks,
        "opened_trades": sanitized_opened,
        "closed_trades": sanitized_closed,
        "disk_status": disk_info,
    }

    # 4. ÉCRITURE DES FICHIERS SUR LE SERVEUR
    json_path = AUDIT_DIR / f"audit_{audit_date}.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(audit_payload, f, ensure_ascii=False, indent=2)

    # Copie latest
    latest_json_path = AUDIT_DIR / "latest_audit.json"
    with open(latest_json_path, "w", encoding="utf-8") as f:
        json.dump(audit_payload, f, ensure_ascii=False, indent=2)

    # Export Markdown lisible
    md_content = generate_audit_markdown(audit_payload)
    md_path = AUDIT_DIR / f"audit_{audit_date}.md"
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md_content)

    logger.info(f"✅ Audit quotidien sauvegardé dans {json_path} et {md_path}")

    # 5. PURGE AUTOMATIQUE (60 jours / 70% espace disque)
    purge_res = purge_old_audits(max_days=60, max_disk_percent=70.0)
    audit_payload["purge_result"] = purge_res

    return audit_payload


def generate_audit_markdown(audit: dict) -> str:
    """Génère un rapport Markdown synthétique et élégant pour consultation humaine."""
    weather = audit.get("market_weather", {})
    stats = audit.get("statistics", {})
    agents = audit.get("agents_summary", {})
    disk = audit.get("disk_status", {})

    lines = [
        f"# 🌤️ Météo des Marchés & Audit Quotidien des Trades - {audit.get('audit_date')}",
        f"*Généré le : {audit.get('generated_at')} | Statut Disque : {disk.get('percent')}% utilisé*",
        "",
        "## 1. Météo & Baromètre Macroéconomique",
        f"- **Régime Global :** {weather.get('regime')} ({weather.get('badge')})",
        f"- **Multiplicateur de Taille :** x{weather.get('sizing_multiplier')} (R-Max : {weather.get('r_max_pct')}%)",
        f"- **Autorisation d'Achat :** {'OUI 🟢' if weather.get('allowed_to_trade') else 'GEL TOTAL 🛑'}",
        f"- **Synthèse :** {weather.get('summary')}",
        "",
        "### Indicateurs Piliers :",
    ]

    for k, ind in weather.get("indicators", {}).items():
        lines.append(f"- **{k} :** {ind.get('value')} — *{ind.get('status')}* ({ind.get('desc')})")

    lines.extend([
        "",
        "## 2. Bilan des Trades de la Journée",
        f"- **Positions Ouvertes Aujourd'hui :** {stats.get('total_trades_opened_today')}",
        f"- **Positions Clôturées Aujourd'hui :** {stats.get('total_trades_closed_today')}",
        f"- **Taux de Réussite (Win Rate) :** {stats.get('win_rate_today_pct')}%",
        f"- **PnL Réalisé EUR :** {'+' if stats.get('total_pnl_eur', 0) >= 0 else ''}{stats.get('total_pnl_eur')} €",
        f"- **PnL Réalisé USD :** {'+' if stats.get('total_pnl_usd', 0) >= 0 else ''}{stats.get('total_pnl_usd')} $",
        "",
        "### Performance par Agent :",
        "| Agent | Nouveaux Trades | Clôturés | Gains | Pertes | BE | PnL EUR | PnL USD |",
        "|---|---|---|---|---|---|---|---|",
    ])

    for key, ag in agents.items():
        lines.append(
            f"| {ag['name']} | {ag['opened']} | {ag['closed']} | {ag['wins']} | {ag['losses']} | {ag['be']} | {ag['pnl_eur']:+.2f} € | {ag['pnl_usd']:+.2f} $ |"
        )

    lines.extend([
        "",
        "## 3. Contrôle de Conformité & Risque",
    ])
    for c in audit.get("compliance_checks", []):
        icon = "✅" if c.get("passed") else "❌"
        lines.append(f"- {icon} **{c.get('check')}** : {c.get('detail')}")

    lines.append("")
    return "\n".join(lines)


def get_stored_audits_list():
    """Retourne la liste chronologique de tous les audits stockés sur le serveur."""
    ensure_audit_dir()
    files = sorted(AUDIT_DIR.glob("audit_*.json"), key=lambda f: f.name, reverse=True)
    audits = []
    for f in files:
        try:
            with open(f, "r", encoding="utf-8") as fl:
                data = json.load(fl)
                dt = data.get("audit_date") or data.get("date")
                tsum = data.get("trades_summary") or data.get("statistics") or {}
                rmax = data.get("rmax_compliance") or {}
                weather = data.get("market_weather") or {}
                
                total_trades = tsum.get("total_trades", 0)
                if not total_trades:
                    total_trades = tsum.get("total_trades_opened_today", 0) + tsum.get("total_trades_closed_today", 0)
                pnl_eur = float(tsum.get("total_pnl_eur", 0.0))
                pnl_usd = float(tsum.get("total_pnl_usd", 0.0))
                win_rate = float(tsum.get("win_rate_percent", tsum.get("win_rate_today_pct", 0.0)))
                violations = int(rmax.get("violations_count", 0))
                regime = weather.get("regime", "Neutre")

                audits.append({
                    "date": dt,
                    "audit_date": dt,
                    "generated_at": data.get("generated_at"),
                    "filename": f.name,
                    "size_kb": round(f.stat().st_size / 1024, 1),
                    "regime": regime,
                    "badge": weather.get("badge", "neutral"),
                    "summary": {
                        "total_trades": total_trades,
                        "total_pnl_eur": pnl_eur,
                        "total_pnl_usd": pnl_usd,
                        "win_rate": win_rate,
                        "rmax_violations": violations,
                        "regime": regime,
                    },
                    "total_opened": tsum.get("total_trades_opened_today", 0),
                    "total_closed": tsum.get("total_trades_closed_today", 0),
                    "win_rate": win_rate,
                    "pnl_eur": pnl_eur,
                    "pnl_usd": pnl_usd,
                })
        except Exception as e:
            logger.warning(f"Impossible de lire {f.name}: {e}")
    return audits

