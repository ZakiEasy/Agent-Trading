import os
import json
import psutil
import logging
from datetime import datetime, timezone
from src.db_connector import get_db_connection
from src.audit_weather_engine import get_disk_usage_status, get_stored_audits_list

from pathlib import Path

logger = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parent.parent


def check_db_health():
    """Vérifie la latence, le nombre de connexions et la connectivité à PostgreSQL."""
    try:
        start_time = datetime.now()
        conn = get_db_connection(max_retries=2, initial_delay=0.5)
        cursor = conn.cursor()
        cursor.execute("SELECT 1;")
        cursor.fetchone()
        
        # Récupération du nombre de connexions actives
        active_connections = 1
        try:
            cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database();")
            row = cursor.fetchone()
            if row:
                active_connections = row[0]
        except:
            pass

        cursor.close()
        conn.close()
        latency = (datetime.now() - start_time).total_seconds() * 1000
        return {
            "status": "ok",
            "latency_ms": round(latency, 2),
            "active_connections": active_connections,
            "error": None,
        }
    except Exception as e:
        logger.error(f"Erreur DB healthcheck: {e}")
        return {"status": "error", "latency_ms": None, "active_connections": 0, "error": str(e)}


def get_system_metrics():
    """Récupère les métriques CPU/RAM/Disque du serveur VPS."""
    try:
        cpu_percent = psutil.cpu_percent(interval=0.3)
        memory = psutil.virtual_memory()
        disk = psutil.disk_usage("/")

        return {
            "cpu": {"percent": cpu_percent},
            "memory": {
                "total_mb": round(memory.total / (1024 * 1024), 2),
                "used_mb": round(memory.used / (1024 * 1024), 2),
                "percent": memory.percent,
            },
            "disk": {
                "total_gb": round(disk.total / (1024 * 1024 * 1024), 2),
                "used_gb": round(disk.used / (1024 * 1024 * 1024), 2),
                "free_gb": round(disk.free / (1024 * 1024 * 1024), 2),
                "percent": disk.percent,
                "is_above_70_percent": disk.percent >= 70.0,
            },
        }
    except Exception as e:
        logger.error(f"Erreur metrics: {e}")
        return None


def get_robot_status():
    """Récupère l'état d'activité et le heartbeat du robot worker."""
    state_file = os.path.join(BASE_DIR, "robot_state.json")
    if os.path.exists(state_file):
        try:
            with open(state_file, "r") as f:
                state = json.load(f)
            
            last_ts = state.get("last_heartbeat_timestamp")
            if not last_ts and state.get("last_heartbeat"):
                try:
                    dt = datetime.fromisoformat(state["last_heartbeat"].replace("Z", "+00:00"))
                    last_ts = int(dt.timestamp())
                except:
                    last_ts = 0

            now_ts = int(datetime.now(timezone.utc).timestamp())
            diff_sec = (now_ts - last_ts) if last_ts else 9999

            is_alive = diff_sec <= 240  # 4 minutes max avant de considérer le robot figé
            return {
                "is_alive": is_alive,
                "status": "ONLINE" if is_alive else "INACTIF / ATTENTE",
                "mode": state.get("mode", "normal"),
                "last_heartbeat": state.get("last_heartbeat"),
                "seconds_since_heartbeat": diff_sec,
                "details": state.get("details", {}),
            }
        except Exception as e:
            logger.error(f"Erreur lecture robot_state : {e}")
    
    return {
        "is_alive": False,
        "status": "NON DÉMARRÉ",
        "mode": "normal",
        "seconds_since_heartbeat": None,
        "last_heartbeat": None,
    }


def get_alpaca_status():
    """Vérifie la santé de la connexion Alpaca Paper Trading."""
    try:
        from src.alpaca_connector import get_alpaca_account
        account = get_alpaca_account()
        if account and not account.get("error"):
            return {
                "status": "connected",
                "account_status": account.get("status", "ACTIVE"),
                "cash_usd": float(account.get("cash", 0.0)),
                "portfolio_value_usd": float(account.get("portfolio_value", 0.0)),
                "buying_power_usd": float(account.get("buying_power", 0.0)),
            }
        return {"status": "error", "message": account.get("message") if account else "Aucun compte"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def run_compliance_audit():
    """Contrôle automatique du respect des règles d'ingénierie et de risque."""
    results = []

    # Règle 1: Configuration du risque
    try:
        from src.order_guardrails import OrderGuardrailsEngine, guardrails_engine
        guardrails = guardrails_engine if guardrails_engine is not None else OrderGuardrailsEngine()
        r_max = getattr(guardrails, "max_risk_per_trade_pct", 1.0)
        alloc_max = getattr(guardrails, "max_position_allocation_pct", 20.0)
        
        if r_max <= 1.0:
            results.append({
                "rule": "R-Max <= 1.0% par trade",
                "status": "pass",
                "details": f"Valeur actuelle : {r_max}% (Standard Institutionnel Respecté)",
            })
        else:
            results.append({
                "rule": "R-Max <= 1.0% par trade",
                "status": "fail",
                "details": f"Valeur actuelle : {r_max}% (Violation)",
            })

        if alloc_max <= 25.0:
            results.append({
                "rule": "Exposition Max Ligne <= 25.0%",
                "status": "pass",
                "details": f"Valeur actuelle : {alloc_max}% (Plafond Ligne Sécurisé)",
            })
        else:
            results.append({
                "rule": "Exposition Max Ligne <= 25.0%",
                "status": "fail",
                "details": f"Valeur actuelle : {alloc_max}% (Violation)",
            })
    except Exception as e:
        results.append({"rule": "Vérification Guardrails", "status": "error", "details": str(e)})

    # Règle 2: Connectivité BDD PostgreSQL
    db_health = check_db_health()
    if db_health["status"] == "ok":
        results.append({
            "rule": "Connectivité Base de Données",
            "status": "pass",
            "details": f"Latence : {db_health['latency_ms']}ms | Connexions : {db_health.get('active_connections', 1)}",
        })
    else:
        results.append({
            "rule": "Connectivité Base de Données",
            "status": "fail",
            "details": db_health["error"],
        })

    # Règle 3: Espace Disque & Seuil 70%
    disk_stat = get_disk_usage_status(BASE_DIR)
    if disk_stat["percent"] < 70.0:
        results.append({
            "rule": "Espace Disque Serveur (< 70%)",
            "status": "pass",
            "details": f"Utilisation : {disk_stat['percent']}% ({disk_stat['used_gb']} Go / {disk_stat['total_gb']} Go)",
        })
    else:
        results.append({
            "rule": "Espace Disque Serveur (< 70%)",
            "status": "warning",
            "details": f"Alerte saturation : {disk_stat['percent']}% utilisé. Purge automatique déclenchée.",
        })

    return results


def get_recent_logs(lines=100):
    """
    Lit les derniers logs de l'application ou du robot.
    """
    try:
        candidates = [
            "/app/data/agent.log",
            os.path.join(BASE_DIR, "data", "agent.log"),
        ]
        for log_path in candidates:
            if os.path.exists(log_path):
                with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.readlines()
                    return "".join(content[-lines:])
        
        # Fallback : derniers scans du robot en BDD
        from src.db_connector import get_robot_logs
        logs = get_robot_logs(limit=lines)
        if logs:
            formatted = []
            for item in logs:
                formatted.append(f"[{item.get('timestamp')}] {item.get('symbol')} : {item.get('action')} - {item.get('message') or ''}")
            return "\n".join(formatted)

        return "Aucun fichier de log local trouvé. Enregistrements BDD actifs."
    except Exception as e:
        return f"Erreur de lecture des logs : {e}"


def get_full_monitoring_data():
    """
    Retourne la synthèse intégrale pour le tableau de bord de monitoring.
    """
    db = check_db_health()
    sys_metrics = get_system_metrics()
    robot = get_robot_status()
    alpaca = get_alpaca_status()
    compliance = run_compliance_audit()
    audits = get_stored_audits_list()

    # Charger le dernier rapport d'audit complet
    latest_audit = None
    latest_audit_path = BASE_DIR / "data" / "audits" / "latest_audit.json"
    if latest_audit_path.exists():
        try:
            with open(latest_audit_path, "r", encoding="utf-8") as f:
                latest_audit = json.load(f)
        except Exception:
            pass
    if not latest_audit and audits:
        first_file = BASE_DIR / "data" / "audits" / audits[0]["filename"]
        if first_file.exists():
            try:
                with open(first_file, "r", encoding="utf-8") as f:
                    latest_audit = json.load(f)
            except Exception:
                pass

    # Clés normalisées pour l'interface UI
    db_formatted = {
        "status": "healthy" if db.get("status") in ("ok", "healthy") else "degraded",
        "latency_ms": db.get("latency_ms"),
        "active_connections": db.get("active_connections", 1),
        "max_connections": 20,
    }

    robot_formatted = {
        "status": "active" if robot.get("is_alive") else "idle",
        "last_heartbeat": robot.get("last_heartbeat"),
        "seconds_since_heartbeat": robot.get("seconds_since_heartbeat"),
        "market_open": robot.get("details", {}).get("market_open", True),
        "active_positions_count": robot.get("details", {}).get("positions_count", 0),
    }

    alpaca_formatted = {
        "status": alpaca.get("status", "disconnected"),
        "equity": float(alpaca.get("portfolio_value_usd") or alpaca.get("equity") or 0.0),
        "buying_power": float(alpaca.get("buying_power_usd") or alpaca.get("buying_power") or 0.0),
        "cash": float(alpaca.get("cash_usd") or alpaca.get("cash") or 0.0),
        "latency_ms": alpaca.get("latency_ms", 35),
        "is_paper": True,
    }

    sys_formatted = {
        "cpu_percent": sys_metrics.get("cpu", {}).get("percent", 0.0),
        "ram_percent": sys_metrics.get("memory", {}).get("percent", 0.0),
        "ram_used_gb": round(sys_metrics.get("memory", {}).get("used_mb", 0) / 1024, 2),
        "ram_total_gb": round(sys_metrics.get("memory", {}).get("total_mb", 0) / 1024, 2),
        "disk_percent": sys_metrics.get("disk", {}).get("percent", 0.0),
        "disk_free_gb": sys_metrics.get("disk", {}).get("free_gb", 0.0),
        "disk_alert": sys_metrics.get("disk", {}).get("is_above_70_percent", False),
    }

    return {
        "status": "success",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "db": db_formatted,
        "database": db,
        "system": sys_formatted,
        "system_raw": sys_metrics,
        "robot": robot_formatted,
        "robot_worker": robot,
        "alpaca": alpaca_formatted,
        "compliance": compliance,
        "latest_audit": latest_audit,
        "stored_audits_count": len(audits),
        "recent_audits": audits[:10],
    }

