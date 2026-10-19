import pytest
from src.paper_trading_engine import execute_paper_trade, get_paper_account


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
        return_value={"id": 2, "balance_eur": 10000.0, "balance_usd": 10000.0},
    )
    mock_conn = mocker.MagicMock()
    mock_cursor = mocker.MagicMock()
    # 4 active positions already open
    mock_cursor.fetchone.return_value = (4,)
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
    assert "Plafond de positions actives atteint" in result["message"]

