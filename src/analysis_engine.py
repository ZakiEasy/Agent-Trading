import time
import logging
from src.sharia_screen import screen_ticker
from src.macro_regime import get_macro_barometer
from src.market_data import (
    fetch_market_data,
    analyze_technical_setup,
    qualify_price_drop,
    check_earnings_blackout,
    check_fundamental_quality,
    calculate_sector_relative_strength,
    get_company_name,
)
from src.risk_manager import calculate_trade_sizing, calculate_confluence_score
from src.config import CAPITAL_REFERENCE_DEFAULT

logger = logging.getLogger(__name__)

# Cache global des analyses pour fluidité et réduction des appels externes
analysis_cache = {}


def get_detailed_analysis(
    ticker_symbol, capital=CAPITAL_REFERENCE_DEFAULT, force_refresh=False
):
    """
    Exécute le protocole complet en 8 étapes pour un ticker spécifique selon les règles institutionnelles :
      1. Conformité Sharia (Normes AAOIFI — Ratios < 33% sur Cap Moyenne 24 mois)
      2. Contexte Macroéconomique Top-Down & Force Relative Sectorielle (ETF)
      3. Qualification de la Baisse (-3% à -8%) & Détection de Mispricing (Fenêtre Earnings > 10j ouvrés)
      4. Fondamentaux & Solidité (FCF, Marges, Cap > 2 Mrd, Volume > 1 M€/$)
      5. Analyse Technique & Flux (Supports, Tendance Daily/Hebdo, Mèches de Rejet, RSI 14 & Divergences)
      6. Plan de Trade Tactique Mean Reversion (Entrée, TP1/TP2 +1% à +2.5%, Stop sous support, Time Stop J+10 ouvrés)
      7. Dimensionnement R-Max & Risque Monétaire (Allocation ≤ 25%, Risque R ≤ 1%, Réserve Cash 25-30%)
      8. Verdict Final & Synthèse Décisionnelle
    """
    ticker_symbol = ticker_symbol.upper().strip()
    now_ts = time.time()
    cache_key = f"{ticker_symbol}_{capital}"

    if (
        not force_refresh
        and cache_key in analysis_cache
        and (now_ts - analysis_cache[cache_key]["ts"]) < 300
    ):
        return analysis_cache[cache_key]["data"]

    try:
        from src.institutional_engine import generate_8_step_protocol_analysis
        analysis = generate_8_step_protocol_analysis(ticker_symbol, capital_total=capital)
        analysis_cache[cache_key] = {"data": analysis, "ts": now_ts}
        return analysis
    except Exception as e:
        return {"error": str(e), "symbol": ticker_symbol}


# ==========================================
# AUTHENTICATION ROUTES (Google SSO)
# ==========================================


