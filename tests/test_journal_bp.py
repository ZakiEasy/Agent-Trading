import pytest
from app import app
from src.portfolio_tracker import calculate_trading_performance_stats

def test_calculate_trading_performance_stats_t212():
    mock_trades = [
        {
            "id": "T212_1",
            "symbol": "AAPL",
            "name": "Apple",
            "account": "Trading 212",
            "broker": "Trading 212",
            "pnl_amount": 50.0,
            "currency": "USD",
        },
        {
            "id": "T212_2",
            "symbol": "MC.PA",
            "name": "LVMH",
            "account": "Trading 212",
            "broker": "Trading 212",
            "pnl_amount": -10.0,
            "currency": "EUR",
        },
        {
            "id": "XTB_1",
            "symbol": "AIR.PA",
            "name": "Airbus",
            "account": "PEA",
            "broker": "XTB",
            "pnl_amount": 25.0,
            "currency": "EUR",
        },
    ]

    stats = calculate_trading_performance_stats(mock_trades)
    assert stats["total_trades"] == 3
    assert stats["winning_trades"] == 2
    assert stats["losing_trades"] == 1
    assert "Trading 212" in stats["by_account"]
    t212_stats = stats["by_account"]["Trading 212"]
    assert t212_stats["trades"] == 2
    assert t212_stats["wins"] == 1
    assert t212_stats["losses"] == 1
    assert t212_stats["pnl_usd"] == 50.0
    assert t212_stats["pnl_eur"] == -10.0


def test_journal_history_endpoint(monkeypatch):
    # Mock sync to avoid external network calls during unit tests
    monkeypatch.setattr("src.blueprints.journal_bp.sync_trading212_history_to_journal", lambda **kwargs: [])
    monkeypatch.setattr("src.blueprints.journal_bp.get_db_trade_journal", lambda: [
        {
            "id": "T212_1",
            "symbol": "AAPL",
            "name": "Apple",
            "account": "Trading 212",
            "broker": "Trading 212",
            "pnl_amount": 15.0,
            "currency": "USD",
        }
    ])

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user"] = {"email": "test@zatrad.fr"}
        res = client.get("/api/journal/history")
        assert res.status_code == 200
        data = res.get_json()
        assert data["success"] is True
        assert data["total"] == 1
        assert len(data["trades"]) == 1
        assert data["trades"][0]["account"] == "Trading 212"
        assert "stats" in data
        assert "Trading 212" in data["stats"]["by_account"]
