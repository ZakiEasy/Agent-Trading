"""
Connecteur Officiel Alpaca Paper Trading API (Version 2.0)
Spécifiquement conçu pour l'Agent 3 (Sniper & Scale USD) :
- Exécution directe d'ordres Paper Trading (Achat/Vente/Clôture)
- Gestion de l'enveloppe dédiée de 10 000 $
- Filtrage strict des actifs libellés en USD
- Suivi du statut du marché et des positions ouvertes sur Alpaca
"""

import time
import logging
from datetime import datetime
import pytz
import requests
from src.config import (
    ALPACA_API_KEY,
    ALPACA_SECRET_KEY,
    ALPACA_ENDPOINT,
    ALPACA_ENVELOPE_USD,
)

logger = logging.getLogger("agent_trading.alpaca")

# Cache mémoire pour minimiser la latence réseau
_ALPACA_CACHE = {
    "account": {"data": None, "ts": 0},
    "positions": {"data": None, "ts": 0},
    "clock": {"data": None, "ts": 0},
}
CACHE_TTL = 30  # secondes


def invalidate_alpaca_cache(keys=None):
    """Invalide le cache mémoire Alpaca (par défaut account et positions) après un ordre."""
    target_keys = keys if keys is not None else ("account", "positions")
    for k in target_keys:
        if k in _ALPACA_CACHE:
            _ALPACA_CACHE[k] = {"data": None, "ts": 0}


FORBIDDEN_KEYWORDS = ["transfers", "ach", "banking", "wire", "recipient_banks", "bank_relationships"]

def _assert_safe_endpoint(url: str):
    """
    Règle de sécurité absolue : Interdit formellement toute tentative d'appel d'API lié aux virements
    ou mouvements de fonds (crédit ou débit). L'agent est exclusivement restreint aux ordres de marché.
    """
    url_lower = str(url).lower()
    for kw in FORBIDDEN_KEYWORDS:
        if kw in url_lower:
            err = f"🚨 SÉCURITÉ CRITIQUE : Tentative d'opération bancaire/virement interdite détectée ({kw} dans {url}). Appel bloqué immédiatement !"
            logger.critical(err)
            raise PermissionError(err)

def get_alpaca_headers():
    """Génère les en-têtes d'authentification pour l'API REST Alpaca."""
    return {
        "APCA-API-KEY-ID": ALPACA_API_KEY,
        "APCA-API-SECRET-KEY": ALPACA_SECRET_KEY,
        "Content-Type": "application/json",
    }


def get_alpaca_account(force_refresh=False):
    """
    Récupère les informations du compte Alpaca Paper Trading.
    Renvoie le solde réel de liquidité, la valeur du portefeuille et le statut.
    """
    now = time.time()
    if not force_refresh and _ALPACA_CACHE["account"]["data"] and (now - _ALPACA_CACHE["account"]["ts"]) < CACHE_TTL:
        return _ALPACA_CACHE["account"]["data"]

    url = f"{ALPACA_ENDPOINT}/account"
    try:
        resp = requests.get(url, headers=get_alpaca_headers(), timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            account_info = {
                "id": data.get("id"),
                "account_number": data.get("account_number"),
                "status": data.get("status"),
                "currency": data.get("currency", "USD"),
                "cash": float(data.get("cash", 0.0)),
                "portfolio_value": float(data.get("portfolio_value", 0.0)),
                "buying_power": float(data.get("buying_power", 0.0)),
                "non_marginable_buying_power": (
                    float(data["non_marginable_buying_power"])
                    if data.get("non_marginable_buying_power") is not None
                    else float(data.get("cash", 0.0))
                ),
                "equity": float(data.get("equity", 0.0)),
                "trading_blocked": data.get("trading_blocked", False),
                "envelope_limit_usd": ALPACA_ENVELOPE_USD,
            }
            _ALPACA_CACHE["account"] = {"data": account_info, "ts": now}
            return account_info
        else:
            logger.error(f"❌ Erreur get_alpaca_account ({resp.status_code}): {resp.text}")
            return None
    except Exception as e:
        logger.error(f"❌ Exception get_alpaca_account: {e}")
        return None


def get_alpaca_clock(force_refresh=False):
    """Vérifie l'horloge et l'ouverture des marchés US sur Alpaca."""
    now = time.time()
    if not force_refresh and _ALPACA_CACHE["clock"]["data"] and (now - _ALPACA_CACHE["clock"]["ts"]) < CACHE_TTL:
        return _ALPACA_CACHE["clock"]["data"]

    url = f"{ALPACA_ENDPOINT}/clock"
    try:
        resp = requests.get(url, headers=get_alpaca_headers(), timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            _ALPACA_CACHE["clock"] = {"data": data, "ts": now}
            return data
        return None
    except Exception as e:
        logger.error(f"❌ Exception get_alpaca_clock: {e}")
        return None


def is_symbol_tradable_on_alpaca(symbol):
    """
    Vérifie si le symbole est négociable sur Alpaca (marchés US, devises en USD uniquement).
    Exclut immédiatement les suffixes européens (.PA, .DE, .AS, etc.).
    """
    sym = str(symbol).strip().upper()
    # Exclusion stricte des bourses non-américaines
    non_us_suffixes = [".PA", ".DE", ".AS", ".KS", ".L", ".MI", ".MC", ".BR", ".TO", ".AX"]
    for suf in non_us_suffixes:
        if sym.endswith(suf):
            return False, f"Symbole {sym} non éligible : réservé aux actions US en USD."

    url = f"{ALPACA_ENDPOINT}/assets/{sym}"
    try:
        resp = requests.get(url, headers=get_alpaca_headers(), timeout=10)
        if resp.status_code == 200:
            asset = resp.json()
            is_tradable = asset.get("tradable", False) and asset.get("status") == "active"
            if is_tradable:
                return True, "Actif éligible et négociable sur Alpaca"
            return False, f"Actif {sym} inactif ou non tradable sur Alpaca"
        elif resp.status_code == 404:
            return False, f"Actif {sym} introuvable sur le marché US Alpaca"
        else:
            return False, f"Erreur API Alpaca ({resp.status_code})"
    except Exception as e:
        logger.warning(f"⚠️ Vérification tradable {sym} impossible ({e}), fallback accepté.")
        return True, "Fallback"


def get_alpaca_positions(force_refresh=False):
    """Récupère la liste des positions ouvertes en direct sur le compte Alpaca."""
    now = time.time()
    if not force_refresh and _ALPACA_CACHE["positions"]["data"] and (now - _ALPACA_CACHE["positions"]["ts"]) < 10:
        return _ALPACA_CACHE["positions"]["data"]

    url = f"{ALPACA_ENDPOINT}/positions"
    try:
        resp = requests.get(url, headers=get_alpaca_headers(), timeout=10)
        if resp.status_code == 200:
            positions = resp.json()
            cleaned = []
            for p in positions:
                cleaned.append({
                    "symbol": p.get("symbol"),
                    "qty": float(p.get("qty", 0.0)),
                    "avg_entry_price": float(p.get("avg_entry_price", 0.0)),
                    "current_price": float(p.get("current_price", 0.0)),
                    "market_value": float(p.get("market_value", 0.0)),
                    "unrealized_pl": float(p.get("unrealized_pl", 0.0)),
                    "unrealized_plpc": float(p.get("unrealized_plpc", 0.0)),
                    "side": p.get("side", "long"),
                })
            _ALPACA_CACHE["positions"] = {"data": cleaned, "ts": now}
            return cleaned
        return []
    except Exception as e:
        logger.error(f"❌ Exception get_alpaca_positions: {e}")
        return []


def get_alpaca_position(symbol):
    """Récupère une position spécifique pour un symbole."""
    sym = str(symbol).strip().upper()
    url = f"{ALPACA_ENDPOINT}/positions/{sym}"
    try:
        resp = requests.get(url, headers=get_alpaca_headers(), timeout=10)
        if resp.status_code == 200:
            p = resp.json()
            return {
                "symbol": p.get("symbol"),
                "qty": float(p.get("qty", 0.0)),
                "avg_entry_price": float(p.get("avg_entry_price", 0.0)),
                "current_price": float(p.get("current_price", 0.0)),
                "market_value": float(p.get("market_value", 0.0)),
                "unrealized_pl": float(p.get("unrealized_pl", 0.0)),
                "unrealized_plpc": float(p.get("unrealized_plpc", 0.0)),
            }
        elif resp.status_code == 404:
            return None
        return None
    except Exception as e:
        logger.error(f"❌ Exception get_alpaca_position for {sym}: {e}")
        return None


def is_alpaca_extended_hours(clock=None):
    """
    Détermine si le marché US est actuellement en horaires élargis Alpaca :
    - Pre-Market : 04h00 -> 09h30 ET (10h00 -> 15h30 CET)
    - After-Hours : 16h00 -> 20h00 ET (22h00 -> 02h00 CET)
    Retourne False si le marché régulier est ouvert, le week-end ou la nuit.
    """
    if clock and clock.get("is_open"):
        return False

    tz_ny = pytz.timezone("America/New_York")
    now_ny = datetime.now(pytz.utc).astimezone(tz_ny)
    if now_ny.weekday() >= 5:
        return False

    pre_start = now_ny.replace(hour=4, minute=0, second=0, microsecond=0)
    pre_end = now_ny.replace(hour=9, minute=30, second=0, microsecond=0)
    after_start = now_ny.replace(hour=16, minute=0, second=0, microsecond=0)
    after_end = now_ny.replace(hour=20, minute=0, second=0, microsecond=0)

    return (pre_start <= now_ny < pre_end) or (after_start <= now_ny < after_end)


def place_alpaca_order(
    symbol,
    qty,
    side="buy",
    order_type="market",
    time_in_force="day",
    limit_price=None,
    extended_hours=False,
    fallback_price=None,
):
    """
    Passe un ordre d'achat ou de vente sur Alpaca.
    - En horaires réguliers : supporte les quantités fractionnées et ordres market/limit.
    - En horaires élargis (extended_hours=True) : impose un ordre LIMIT, time_in_force='day',
      et des quantités entières (exigence stricte de l'API Alpaca).
    """
    sym = str(symbol).strip().upper()
    raw_qty = round(float(qty), 4)

    if raw_qty <= 0:
        return {"success": False, "error": f"Quantité invalide ({raw_qty}) pour {sym}"}

    if extended_hours:
        # Alpaca interdit les actions fractionnées et les ordres market en horaires élargis
        qty_val = int(raw_qty)
        if qty_val <= 0:
            logger.info(f"⏳ [Alpaca Extended] Quantité fractionnée ({raw_qty}) < 1 action pour {sym} : en attente de l'ouverture régulière.")
            return {
                "success": False,
                "extended_hours_fractional_skip": True,
                "error": f"Quantité fractionnée ({raw_qty}) non négociable en horaires élargis (< 1 action).",
            }
        order_type = "limit"
        time_in_force = "day"

        if not limit_price:
            ref_price = float(fallback_price or 0.0)
            if ref_price <= 0:
                pos_info = get_alpaca_position(sym)
                if pos_info:
                    ref_price = float(pos_info.get("current_price") or 0.0)
            if ref_price <= 0:
                return {"success": False, "error": f"Prix de référence introuvable pour ordre limit horaires élargis ({sym})."}
            # Marge de liquidité de 0.5% pour exécution immédiate sans subir de mèche aberrante
            limit_price = round(ref_price * (0.995 if side.lower() == "sell" else 1.005), 2)
    else:
        qty_val = raw_qty

    payload = {
        "symbol": sym,
        "qty": str(qty_val),
        "side": side.lower(),
        "type": order_type.lower(),
        "time_in_force": time_in_force.lower(),
    }

    if extended_hours:
        payload["extended_hours"] = True

    if order_type.lower() == "limit" and limit_price:
        payload["limit_price"] = str(round(float(limit_price), 2))

    url = f"{ALPACA_ENDPOINT}/orders"
    try:
        ext_tag = " [EXTENDED HOURS]" if extended_hours else ""
        logger.info(f"📤 Émission ordre Alpaca{ext_tag} : {side.upper()} {qty_val} {sym} ({order_type}{' @ ' + str(payload.get('limit_price')) if payload.get('limit_price') else ''})...")
        resp = requests.post(url, headers=get_alpaca_headers(), json=payload, timeout=12)

        if resp.status_code in (200, 201):
            invalidate_alpaca_cache(("account", "positions"))
            data = resp.json()
            order_id = data.get("id")
            status = data.get("status")
            filled_qty = float(data.get("filled_qty") or 0.0)
            filled_price = float(data.get("filled_avg_price") or 0.0)
            logger.info(f"✅ Ordre Alpaca accepté : ID={order_id}, Status={status}, {side} {qty_val} {sym}")
            return {
                "success": True,
                "order_id": order_id,
                "status": status,
                "symbol": sym,
                "qty": qty_val,
                "filled_qty": filled_qty,
                "filled_avg_price": filled_price,
                "extended_hours": extended_hours,
                "raw": data,
            }
        else:
            err_msg = resp.text
            try:
                err_json = resp.json()
                err_msg = err_json.get("message", resp.text)
            except:
                pass
            logger.error(f"❌ Ordre Alpaca rejeté ({resp.status_code}) pour {sym}: {err_msg}")
            return {"success": False, "error": f"Alpaca API ({resp.status_code}): {err_msg}"}

    except Exception as e:
        logger.error(f"❌ Exception lors de l'émission d'ordre Alpaca pour {sym}: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


def close_alpaca_position(symbol, qty=None, extended_hours=False, fallback_price=None):
    """
    Clôture totalement ou partiellement une position sur Alpaca.
    - En horaires réguliers :
      - Si qty est spécifiée : ordre de vente au marché.
      - Si qty est None : DELETE /v2/positions/{symbol}.
    - En horaires élargis (extended_hours=True) :
      - DELETE /v2/positions et les fractions sont refusés par Alpaca.
      - Vend la partie entière disponible via un ordre LIMIT extended_hours=True.
    """
    sym = str(symbol).strip().upper()
    available = None

    # Vérification des titres disponibles sur Alpaca pour éviter les rejets 403
    try:
        all_pos = get_alpaca_positions(force_refresh=True)
        pos_dict = {p["symbol"]: float(p["qty"]) for p in (all_pos or [])}
        available = pos_dict.get(sym, 0.0)
        if available <= 0.0001:
            logger.info(f"ℹ️ [Alpaca] Position {sym} déjà soldée sur Alpaca (solde={available}). Ordre ignoré.")
            return {"success": True, "already_closed": True}
        if qty is not None and float(qty) > available:
            qty = available
    except Exception as e_chk:
        logger.warning(f"⚠️ Erreur pré-vérification solde Alpaca pour {sym}: {e_chk}")

    if extended_hours:
        target_qty = float(qty) if qty is not None else float(available or 0.0)
        whole_qty = int(target_qty)
        if whole_qty <= 0:
            logger.info(f"⏳ [Alpaca Extended] Reliquat fractionné ({target_qty}) pour {sym} : clôture reportée à l'ouverture régulière.")
            return {
                "success": False,
                "extended_hours_fractional_skip": True,
                "error": f"Reliquat fractionné ({target_qty}) non vendable en horaires élargis.",
            }
        res = place_alpaca_order(
            sym,
            qty=whole_qty,
            side="sell",
            order_type="limit",
            time_in_force="day",
            extended_hours=True,
            fallback_price=fallback_price,
        )
        if res.get("success") and available is not None and qty is None:
            rem_frac = round(available - whole_qty, 4)
            if rem_frac > 0.0001:
                res["partial_extended_close"] = True
                res["remaining_fractional"] = rem_frac
        return res

    # Si vente partielle en horaires réguliers
    if qty is not None:
        return place_alpaca_order(sym, qty=qty, side="sell", order_type="market")

    # Clôture totale au marché via endpoint dédié
    url = f"{ALPACA_ENDPOINT}/positions/{sym}"
    try:
        logger.info(f"📤 Clôture totale de position Alpaca pour {sym}...")
        resp = requests.delete(url, headers=get_alpaca_headers(), timeout=12)
        if resp.status_code in (200, 204):
            invalidate_alpaca_cache(("account", "positions"))
            order_data = {}
            try:
                if resp.text:
                    order_data = resp.json() or {}
            except Exception:
                order_data = {}
            logger.info(f"✅ Position Alpaca clôturée avec succès pour {sym} (order_id={order_data.get('id')})")
            return {
                "success": True,
                "message": f"Position {sym} clôturée",
                "order_id": order_data.get("id"),
                "status": order_data.get("status", "accepted"),
                "symbol": sym,
                "qty": float(order_data.get("qty") or available or 0.0),
                "filled_qty": float(order_data.get("filled_qty") or 0.0),
                "filled_avg_price": float(order_data.get("filled_avg_price") or 0.0),
                "raw": order_data,
            }
        elif resp.status_code == 404:
            logger.info(f"ℹ️ Position Alpaca déjà fermée pour {sym}")
            return {"success": True, "message": f"Position {sym} inexistante ou déjà fermée"}
        else:
            logger.error(f"❌ Erreur clôture position Alpaca {sym} ({resp.status_code}): {resp.text}")
            return {"success": False, "error": resp.text}
    except Exception as e:
        logger.error(f"❌ Exception close_alpaca_position {sym}: {e}")
        return {"success": False, "error": str(e)}


def cancel_alpaca_order(order_id):
    """Annule un ordre ouvert par son ID."""
    url = f"{ALPACA_ENDPOINT}/orders/{order_id}"
    try:
        resp = requests.delete(url, headers=get_alpaca_headers(), timeout=10)
        return resp.status_code in (200, 204)
    except Exception as e:
        logger.error(f"❌ Exception cancel_alpaca_order {order_id}: {e}")
        return False


def check_alpaca_connection():
    """Vérifie la bonne connectivité globale à Alpaca Paper Trading."""
    acc = get_alpaca_account(force_refresh=True)
    clock = get_alpaca_clock(force_refresh=True)
    if acc and acc.get("status") == "ACTIVE":
        return {
            "connected": True,
            "status": "Opérationnel",
            "account_number": acc.get("account_number"),
            "envelope_usd": ALPACA_ENVELOPE_USD,
            "buying_power": acc.get("buying_power"),
            "is_market_open": clock.get("is_open", False) if clock else False,
            "next_open": clock.get("next_open") if clock else None,
        }
    return {
        "connected": False,
        "status": "Déconnecté ou non configuré",
        "envelope_usd": ALPACA_ENVELOPE_USD,
    }


def get_alpaca_orders(status="all", limit=50):
    """
    Récupère la liste des ordres récents enregistrés sur Alpaca.
    status : 'open', 'closed', 'all'
    Utilisé par l'audit quotidien pour réconcilier avec la base locale.
    """
    url = f"{ALPACA_ENDPOINT}/orders?status={status}&limit={limit}&nested=true"
    _assert_safe_endpoint(url)
    try:
        resp = requests.get(url, headers=get_alpaca_headers(), timeout=12)
        if resp.status_code == 200:
            return resp.json()
        logger.error(f"❌ Erreur get_alpaca_orders ({resp.status_code}): {resp.text}")
        return []
    except Exception as e:
        logger.error(f"❌ Exception get_alpaca_orders: {e}")
        return []


def get_alpaca_activities(activity_types="FILL", date=None):
    """
    Récupère l'historique officiel des transactions et fills depuis Alpaca.
    Utilisé par le worker d'audit pour détecter tout slippage ou trade manuel.
    """
    url = f"{ALPACA_ENDPOINT}/account/activities"
    params = []
    if activity_types:
        params.append(f"activity_types={activity_types}")
    if date:
        params.append(f"date={date}")
    if params:
        url += "?" + "&".join(params)

    _assert_safe_endpoint(url)
    try:
        resp = requests.get(url, headers=get_alpaca_headers(), timeout=12)
        if resp.status_code == 200:
            return resp.json()
        logger.error(f"❌ Erreur get_alpaca_activities ({resp.status_code}): {resp.text}")
        return []
    except Exception as e:
        logger.error(f"❌ Exception get_alpaca_activities: {e}")
        return []
