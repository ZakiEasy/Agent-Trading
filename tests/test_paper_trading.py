import pytest
from src.paper_trading_engine import execute_paper_trade, get_paper_account


@pytest.fixture(autouse=True)
def enable_paper_agents_by_default(mocker):
    """Active les agents paper dans les tests métier (le garde-fou standby est testé séparément)."""
    mocker.patch("src.paper_trading_engine.ENABLE_AGENT_1_SNIPER_STRICT", True)
    mocker.patch("src.paper_trading_engine.ENABLE_AGENT_2_SNIPER_SCALE", True)
    mocker.patch("src.paper_trading_engine.ENABLE_AGENT_3_ALPACA_SCALE", True)


@pytest.fixture
def mock_db_connection(mocker):
    # Mock get_paper_account directly to simulate sufficient funds
    mocker.patch(
        "src.paper_trading_engine.get_paper_account",
        return_value={"id": 1, "balance_eur": 10000.0, "balance_usd": 10000.0},
    )
    # Mock the DB connection to prevent actual queries
    mock_conn = mocker.MagicMock()
    mock_cursor = mocker.MagicMock()
    mock_cursor.fetchall.return_value = []
    mock_cursor.fetchone.return_value = None
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    mocker.patch(
        "src.paper_trading_engine.get_db_connection",
        return_value=mocker.MagicMock(
            __enter__=mocker.MagicMock(return_value=mock_conn)
        ),
    )
    return mock_cursor


def test_execute_paper_trade_sniper_strict(mock_db_connection):
    proposal = {
        "symbol": "AAPL",
        "entry_price": 150.0,
        "quantity": 10,
        "nominal_invested": 1500.0,
        "currency": "USD",
        "stop_loss_price": 140.0,
        "tp1_price": 160.0,
        "tp2_price": 170.0,
        "strategy": "sniper_strict",
    }

    result = execute_paper_trade(proposal)
    assert result["status"] == "success"
    assert result["strategy"] == "sniper_strict"

    # Verify SQL calls: 1 select active, 1 insert position, 1 update account
    assert mock_db_connection.execute.call_count == 3


def test_execute_paper_trade_sniper_scale(mock_db_connection):
    proposal = {
        "symbol": "MC.PA",
        "entry_price": 600.0,
        "quantity": 2,
        "nominal_invested": 1200.0,
        "currency": "EUR",
        "stop_loss_price": 540.0,
        "tp1_price": 618.0,
        "tp2_price": 618.0,
        "strategy": "sniper_scale",
        "scale_plan": {
            "p_t1": 600.0,
            "b_t1": 1500.0,
            "p_t2": 570.0,
            "b_t2": 2100.0,
            "p_t3": 540.0,
            "b_t3": 2400.0,
            "macro_sl": 480.0,
            "tp_nominal": 618.0,
            "tp_lissage": 585.0,
        },
    }

    result = execute_paper_trade(proposal)
    assert result["status"] == "success"
    assert result["strategy"] == "sniper_scale"
    # 1 select active count, 1 insert position, 1 update account
    assert mock_db_connection.execute.call_count == 3


def test_execute_paper_trade_insufficient_funds_scale(mocker):
    # Mock account with 50 USD balance
    mocker.patch(
        "src.paper_trading_engine.get_paper_account",
        return_value={"id": 2, "balance_eur": 50.0, "balance_usd": 50.0},
    )
    mock_conn = mocker.MagicMock()
    mock_cursor = mocker.MagicMock()
    mock_cursor.fetchall.return_value = []
    mock_cursor.fetchone.return_value = None
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    mocker.patch(
        "src.paper_trading_engine.get_db_connection",
        return_value=mocker.MagicMock(
            __enter__=mocker.MagicMock(return_value=mock_conn)
        ),
    )

    proposal = {
        "symbol": "AAPL",
        "entry_price": 150.0,
        "currency": "USD",
        "strategy": "sniper_scale",
        "scale_plan": {
            "p_t1": 150.0,
            "b_t1": 1000.0,
        },
    }

    result = execute_paper_trade(proposal)
    assert result["status"] == "error"
    assert "Fonds USD insuffisants" in result["message"]


def test_execute_paper_trade_max_positions_limit_scale(mocker):
    mocker.patch(
        "src.paper_trading_engine.get_paper_account",
        return_value={"id": 2, "balance_eur": 10000.0, "balance_usd": 10000.0, "initial_usd": 10000.0, "initial_eur": 6000.0},
    )
    mock_conn = mocker.MagicMock()
    mock_cursor = mocker.MagicMock()
    # 4 active positions with total committed/reserved of 8000 USD (hitting 80% ceiling)
    mock_cursor.fetchall.return_value = [
        {
            "id": i,
            "symbol": f"SYM{i}",
            "status": "OPEN_T1",
            "nominal_invested": 500.0,
            "tranches_info": {
                "t2": {"cost": 700.0, "status": "PENDING"},
                "t3": {"cost": 800.0, "status": "PENDING"},
            },
        }
        for i in range(4)
    ]
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    mocker.patch(
        "src.paper_trading_engine.get_db_connection",
        return_value=mocker.MagicMock(
            __enter__=mocker.MagicMock(return_value=mock_conn)
        ),
    )

    proposal = {
        "symbol": "AAPL",
        "entry_price": 150.0,
        "currency": "USD",
        "strategy": "sniper_scale",
        "scale_plan": {
            "p_t1": 150.0,
            "b_t1": 500.0,
        },
    }

    result = execute_paper_trade(proposal)
    assert result["status"] == "error"
    assert "Plafond d'engagement USD atteint" in result["message"]


def test_execute_paper_trade_eur_does_not_block_usd(mocker):
    mocker.patch(
        "src.paper_trading_engine.get_paper_account",
        return_value={"id": 2, "balance_eur": 1200.0, "balance_usd": 10000.0, "initial_usd": 10000.0, "initial_eur": 6000.0},
    )
    mock_conn = mocker.MagicMock()
    mock_cursor = mocker.MagicMock()
    # When querying for USD positions, returns empty list
    mock_cursor.fetchall.return_value = []
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    mocker.patch(
        "src.paper_trading_engine.get_db_connection",
        return_value=mocker.MagicMock(
            __enter__=mocker.MagicMock(return_value=mock_conn)
        ),
    )

    proposal = {
        "symbol": "NVDA",
        "entry_price": 120.0,
        "currency": "USD",
        "strategy": "sniper_scale",
        "scale_plan": {
            "p_t1": 120.0,
            "b_t1": 500.0,
        },
    }

    result = execute_paper_trade(proposal)
    assert result["status"] == "success"
    assert result["strategy"] == "sniper_scale"


def test_execute_paper_trade_alpaca_scale_success(mocker):
    mocker.patch(
        "src.paper_trading_engine.get_paper_account",
        return_value={"id": 3, "strategy": "alpaca_scale", "balance_eur": 0.0, "balance_usd": 10000.0, "initial_usd": 10000.0},
    )
    mock_conn = mocker.MagicMock()
    mock_cursor = mocker.MagicMock()
    mock_cursor.fetchall.return_value = []
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    mocker.patch(
        "src.paper_trading_engine.get_db_connection",
        return_value=mocker.MagicMock(
            __enter__=mocker.MagicMock(return_value=mock_conn)
        ),
    )
    mocker.patch(
        "src.alpaca_connector.is_symbol_tradable_on_alpaca",
        return_value=(True, "OK"),
    )
    mocker.patch(
        "src.alpaca_connector.place_alpaca_order",
        return_value={"success": True, "order_id": "alpaca-test-123", "status": "accepted"},
    )

    proposal = {
        "symbol": "AAPL",
        "entry_price": 200.0,
        "currency": "USD",
        "strategy": "alpaca_scale",
        "scale_plan": {
            "p_t1": 200.0,
            "b_t1": 500.0,
            "p_t2": 190.0,
            "b_t2": 700.0,
            "p_t3": 180.0,
            "b_t3": 800.0,
            "macro_sl": 160.0,
            "tp_nominal": 210.0,
            "tp_lissage": 195.0,
        },
    }

    result = execute_paper_trade(proposal)
    assert result["status"] == "success"
    assert result["strategy"] == "alpaca_scale"
    assert result["alpaca_order_id"] == "alpaca-test-123"


def test_execute_paper_trade_alpaca_scale_rejects_non_usd(mocker):
    mocker.patch(
        "src.paper_trading_engine.get_paper_account",
        return_value={"id": 3, "strategy": "alpaca_scale", "balance_eur": 0.0, "balance_usd": 10000.0, "initial_usd": 10000.0},
    )

    proposal = {
        "symbol": "MC.PA",
        "entry_price": 600.0,
        "currency": "EUR",
        "strategy": "alpaca_scale",
        "scale_plan": {
            "p_t1": 600.0,
            "b_t1": 500.0,
        },
    }

    result = execute_paper_trade(proposal)
    assert result["status"] == "error"
    assert "actions en USD" in result["message"]


def test_execute_paper_trade_standby_guard(mocker):
    """Vérifie que les agents en mode STAND BY bloquent bien toute exécution sans bypass_standby."""
    mocker.patch("src.paper_trading_engine.ENABLE_AGENT_1_SNIPER_STRICT", False)
    mocker.patch("src.paper_trading_engine.ENABLE_AGENT_2_SNIPER_SCALE", False)
    mocker.patch("src.paper_trading_engine.ENABLE_AGENT_3_ALPACA_SCALE", False)

    for strat in ("sniper_strict", "sniper_scale", "alpaca_scale"):
        res = execute_paper_trade({"symbol": "AAPL", "currency": "USD", "strategy": strat})
        assert res["status"] == "standby"
        assert "STAND BY" in res["message"]

