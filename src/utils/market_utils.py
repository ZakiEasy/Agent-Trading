from datetime import datetime
import pytz

def is_market_open(symbol: str) -> bool:
    """
    Vérifie si le marché officiel est actuellement ouvert pour le symbole donné (Regular Trading Hours uniquement).
    Exclut rigoureusement les nuits, week-ends et horaires prolongés (pre-market et after-hours).
    """
    now_utc = datetime.now(pytz.utc)
    sym = str(symbol or "").upper().strip()

    # 1. Marchés Européens Continentaux (Euronext Paris, Amsterdam, Francfort/Xetra, Bruxelles, Madrid, Milan, Suisse)
    # Horaires réguliers : Lundi - Vendredi 09:00 - 17:30 CET (Heure de Paris)
    european_suffixes = ('.PA', '.AS', '.DE', '.BR', '.MC', '.MI', '.SW', '.NX')
    if any(sym.endswith(sfx) for sfx in european_suffixes):
        tz = pytz.timezone('Europe/Paris')
        now_local = now_utc.astimezone(tz)
        if now_local.weekday() >= 5:  # Samedi (5) ou Dimanche (6)
            return False
        open_time = now_local.replace(hour=9, minute=0, second=0, microsecond=0)
        close_time = now_local.replace(hour=17, minute=30, second=0, microsecond=0)
        return open_time <= now_local <= close_time

    # 2. Bourse de Londres (LSE)
    # Horaires réguliers : Lundi - Vendredi 08:00 - 16:30 GMT/BST (09:00 - 17:30 CET)
    elif sym.endswith('.L'):
        tz = pytz.timezone('Europe/London')
        now_local = now_utc.astimezone(tz)
        if now_local.weekday() >= 5:
            return False
        open_time = now_local.replace(hour=8, minute=0, second=0, microsecond=0)
        close_time = now_local.replace(hour=16, minute=30, second=0, microsecond=0)
        return open_time <= now_local <= close_time

    # 3. Bourse de Corée (KRX - ex: Samsung 005930.KS)
    # Horaires réguliers : 09:00 - 15:30 KST
    # Sécurité anti-trade de nuit : N'autoriser l'exécution que si l'heure de Paris est diurne (>= 08:00 CET)
    elif sym.endswith('.KS') or sym.endswith('.KQ'):
        tz = pytz.timezone('Asia/Seoul')
        now_local = now_utc.astimezone(tz)
        paris_tz = pytz.timezone('Europe/Paris')
        now_paris = now_utc.astimezone(paris_tz)
        if now_local.weekday() >= 5:
            return False
        # Interdire les trades au milieu de la nuit pour le compte
        if now_paris.time() < datetime.strptime("08:00", "%H:%M").time():
            return False
        open_time = now_local.replace(hour=9, minute=0, second=0, microsecond=0)
        close_time = now_local.replace(hour=15, minute=30, second=0, microsecond=0)
        return open_time <= now_local <= close_time

    # 4. Bourse de Tokyo (TSE)
    elif sym.endswith('.T'):
        tz = pytz.timezone('Asia/Tokyo')
        now_local = now_utc.astimezone(tz)
        paris_tz = pytz.timezone('Europe/Paris')
        now_paris = now_utc.astimezone(paris_tz)
        if now_local.weekday() >= 5 or now_paris.time() < datetime.strptime("08:00", "%H:%M").time():
            return False
        open_time = now_local.replace(hour=9, minute=0, second=0, microsecond=0)
        close_time = now_local.replace(hour=15, minute=0, second=0, microsecond=0)
        lunch_start = now_local.replace(hour=11, minute=30, second=0, microsecond=0)
        lunch_end = now_local.replace(hour=12, minute=30, second=0, microsecond=0)
        if open_time <= now_local <= close_time:
            if lunch_start <= now_local < lunch_end:
                return False
            return True
        return False

    # 5. Marchés Américains (NYSE, NASDAQ) par défaut
    # Regular Trading Hours STRICT : Lundi - Vendredi 09:30 - 16:00 EST/EDT (15:30 - 22:00 CET)
    # Les ordres d'entrée ne doivent JAMAIS être exécutés pendant le pre-market ou l'after-hours.
    else:
        tz = pytz.timezone('America/New_York')
        now_local = now_utc.astimezone(tz)
        if now_local.weekday() >= 5:
            return False
        open_time = now_local.replace(hour=9, minute=30, second=0, microsecond=0)
        close_time = now_local.replace(hour=16, minute=0, second=0, microsecond=0)
        return open_time <= now_local <= close_time


def is_extended_hours(symbol: str) -> bool:
    """
    Vérifie si on est en horaires prolongés (pre-market 04:00-09:30 ou after-hours 16:00-20:00 US).
    ATTENTION : Les ordres d'entrée de swing/paper trading NE DOIVENT PAS être déclenchés en horaires prolongés.
    """
    sym = str(symbol or "").upper().strip()
    if any(sym.endswith(sfx) for sfx in ('.PA', '.AS', '.DE', '.BR', '.MC', '.MI', '.SW', '.NX', '.L', '.KS', '.KQ', '.T')):
        return False

    now_utc = datetime.now(pytz.utc)
    tz = pytz.timezone('America/New_York')
    now_local = now_utc.astimezone(tz)

    if now_local.weekday() >= 5:
        return False

    pre_start = now_local.replace(hour=4, minute=0, second=0, microsecond=0)
    pre_end = now_local.replace(hour=9, minute=30, second=0, microsecond=0)
    after_start = now_local.replace(hour=16, minute=0, second=0, microsecond=0)
    after_end = now_local.replace(hour=20, minute=0, second=0, microsecond=0)

    return (pre_start <= now_local < pre_end) or (after_start < now_local <= after_end)
