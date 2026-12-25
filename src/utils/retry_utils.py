import time
import functools
import logging
from typing import Callable, Any, Tuple, Type

logger = logging.getLogger("agent_trading.retry")

# Exceptions psycopg2 typiques pouvant être récupérées
RETRYABLE_EXCEPTIONS: Tuple[Type[Exception], ...] = ()
try:
    import psycopg2
    from psycopg2 import OperationalError, InterfaceError, DatabaseError
    RETRYABLE_EXCEPTIONS = (OperationalError, InterfaceError, DatabaseError, ConnectionError, TimeoutError)
except ImportError:
    RETRYABLE_EXCEPTIONS = (ConnectionError, TimeoutError, OSError)


def execute_with_retry(
    func: Callable[..., Any],
    *args,
    max_retries: int = 4,
    initial_delay: float = 1.0,
    backoff: float = 2.0,
    retryable_exceptions: Tuple[Type[Exception], ...] = RETRYABLE_EXCEPTIONS,
    op_name: str = None,
    **kwargs,
) -> Any:
    """
    Exécute une fonction avec un système de retry 3-4 fois avec délai incrémental.
    
    :param func: Fonction à exécuter
    :param max_retries: Nombre total de tentatives (ex: 4 = 1 tentative + 3 retries)
    :param initial_delay: Délai initial en secondes (ex: 1.0s)
    :param backoff: Facteur multiplicateur du délai (ex: 2.0 -> 1.0s, 2.0s, 4.0s)
    :param retryable_exceptions: Tuple des types d'exceptions éligibles au retry
    :param op_name: Nom de l'opération pour les logs
    """
    current_delay = initial_delay
    name = op_name or getattr(func, "__name__", "operation")
    last_exception = None

    for attempt in range(1, max_retries + 1):
        try:
            return func(*args, **kwargs)
        except retryable_exceptions as e:
            last_exception = e
            if attempt == max_retries:
                logger.error(
                    f"❌ [DB Retry Épuisé] {name} a échoué après {max_retries} tentatives : {e}",
                    exc_info=True,
                )
                raise
            
            logger.warning(
                f"⚠️ [DB Retry {attempt}/{max_retries}] Échec transitoire sur '{name}' : {e}. "
                f"Nouvel essai dans {current_delay:.1f}s..."
            )
            time.sleep(current_delay)
            current_delay *= backoff
        except Exception as e:
            # Pour les autres exceptions non prévues mais pouvant être liées à un échec DB inattendu
            err_str = str(e).lower()
            if any(term in err_str for term in ("closed", "connection", "terminat", "timeout", "broken pipe", "deadlock")):
                last_exception = e
                if attempt == max_retries:
                    logger.error(f"❌ [DB Retry Épuisé] {name} a échoué après {max_retries} tentatives : {e}")
                    raise
                logger.warning(
                    f"⚠️ [DB Retry {attempt}/{max_retries}] Erreur de communication '{name}' : {e}. "
                    f"Nouvel essai dans {current_delay:.1f}s..."
                )
                time.sleep(current_delay)
                current_delay *= backoff
            else:
                # Erreurs de logique métier immédiates (ex: syntaxe SQL ou TypeError)
                raise

    if last_exception:
        raise last_exception


def db_retry(
    max_retries: int = 4,
    initial_delay: float = 1.0,
    backoff: float = 2.0,
    retryable_exceptions: Tuple[Type[Exception], ...] = RETRYABLE_EXCEPTIONS,
):
    """
    Décorateur pour re-tenter automatiquement une opération de base de données.
    """
    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        def wrapper(*args, **kwargs) -> Any:
            return execute_with_retry(
                func,
                *args,
                max_retries=max_retries,
                initial_delay=initial_delay,
                backoff=backoff,
                retryable_exceptions=retryable_exceptions,
                op_name=func.__name__,
                **kwargs,
            )
        return wrapper
    return decorator
