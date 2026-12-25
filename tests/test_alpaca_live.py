"""
Tests Unitaires pour l'Agent 4 (Alpaca Live Trading Réel) :
- Vérification du blocage strict des virements et opérations bancaires
- Vérification du recalcul dynamique du PRU et des TP lors du déploiement T2/T3
- Vérification de la réinitialisation du Time-Stop J+20
- Vérification du mode de validation humaine pour les stops
- Vérification de la protection par Code PIN Administrateur
"""

import unittest
from unittest.mock import patch, MagicMock
from datetime import datetime, timezone, timedelta

from src.alpaca_connector import (
    _assert_safe_endpoint,
    FORBIDDEN_KEYWORDS,
    _ALPACA_CACHE,
    place_alpaca_order,
)
from src.alpaca_live_engine import (
    ANTI_MARGIN_SLIPPAGE_BUFFER,
    calculate_line_budget,
    evaluate_defensive_shield_state,
    open_live_trade,
    monitor_and_update_live_positions,
    approve_pending_stop,
)
from src.blueprints.alpaca_live_bp import _verify_pin


class TestAlpacaLiveSecurityAndEngine(unittest.TestCase):

    def test_forbidden_transfers_blocked(self):
        """Vérifie qu'aucun appel de virement/transfert ne peut être exécuté."""
        for kw in FORBIDDEN_KEYWORDS:
            with self.assertRaises(PermissionError):
                _assert_safe_endpoint(f"https://api.alpaca.markets/v2/{kw}")
                _assert_safe_endpoint(f"https://api.alpaca.markets/v2/{kw}/action")

    def test_safe_endpoint_allowed(self):
        """Vérifie que les endpoints de trading normaux passent sans exception."""
        safe_urls = [
            "https://api.alpaca.markets/v2/account",
            "https://api.alpaca.markets/v2/positions",
            "https://api.alpaca.markets/v2/orders",
            "https://api.alpaca.markets/v2/clock",
            "https://api.alpaca.markets/v2/assets/AAPL",
        ]
        for u in safe_urls:
            try:
                _assert_safe_endpoint(u)
            except PermissionError:
                self.fail(f"L'URL sécurisée {u} a été bloquée par erreur !")

    @patch("src.alpaca_live_engine.get_alpaca_live_positions", return_value=[])
    @patch("src.alpaca_live_engine.get_alpaca_live_config")
    @patch("src.alpaca_live_engine.get_alpaca_account")
    def test_calculate_line_budget_respects_envelope_and_cash(self, mock_acc, mock_cfg, _mock_pos):
        """Vérifie que le budget de la ligne respecte l'enveloppe max et le cash disponible."""
        mock_cfg.return_value = {
            "capital_envelope_usd": 1000.0,
            "max_allocation_per_trade_pct": 20.0,
        }
        # Cash dispo = 500 $ (< enveloppe 1000 $)
        mock_acc.return_value = {"cash": 500.0}
        b = calculate_line_budget("AAPL", 150.0)
        # 20% de 500 = 100 $
        self.assertEqual(b, 100.0)

        # Cash dispo = 5000 $ (> enveloppe 1000 $) -> l'enveloppe plafonne
        mock_acc.return_value = {"cash": 5000.0}
        b2 = calculate_line_budget("AAPL", 150.0)
        # 20% de 1000 = 200 $
        self.assertEqual(b2, 200.0)

    @patch("src.alpaca_live_engine.get_alpaca_live_config")
    @patch("src.alpaca_live_engine.get_alpaca_live_positions")
    @patch("src.alpaca_live_engine.save_or_update_alpaca_live_position")
    @patch("src.alpaca_live_engine.send_alpaca_telegram_message")
    def test_human_validation_mode_for_stops(self, mock_tg, mock_save, mock_get_pos, mock_cfg):
        """Vérifie qu'un Stop-Loss ou Time-Stop passe en PENDING_STOP_APPROVAL si la validation humaine est activée."""
        mock_cfg.return_value = {
            "time_stop_days": 20,
            "require_human_validation_for_stops": True,
        }

        # Position dont le cours a franchi le Stop-Loss
        fake_pos = {
            "proposal_id": "TEST_PROPOSAL_1",
            "symbol": "NVDA",
            "status": "OPEN_T1",
            "quantity": 10.0,
            "entry_price": 100.0,
            "stop_loss_price": 90.0, # Stop à 90
            "tp1_price": 105.0,
            "tp2_price": 110.0,
            "nominal_invested": 1000.0,
            "last_tranche_at": datetime.now(timezone.utc),
            "tranches_info": {},
        }
        mock_get_pos.return_value = [fake_pos]

        # Cours actuel à 85 $ (inférieur au Stop de 90 $)
        res = monitor_and_update_live_positions(current_prices={"NVDA": 85.0})

        # La position doit être passée en PENDING_STOP_APPROVAL (pas fermée automatiquement !)
        self.assertEqual(fake_pos["status"], "PENDING_STOP_APPROVAL")
        mock_save.assert_called()
        mock_tg.assert_called()

    @patch("src.alpaca_live_engine.get_alpaca_live_config")
    @patch("src.alpaca_live_engine.get_alpaca_live_positions")
    @patch("src.alpaca_live_engine.save_or_update_alpaca_live_position")
    @patch("src.alpaca_live_engine.send_alpaca_telegram_message")
    def test_time_stop_20_days_triggers_approval(self, mock_tg, mock_save, mock_get_pos, mock_cfg):
        """Vérifie qu'une position détenue depuis 21 jours déclenche la demande d'approbation Time-Stop."""
        mock_cfg.return_value = {
            "time_stop_days": 20,
            "require_human_validation_for_stops": True,
        }

        # last_tranche_at il y a 22 jours
        dt_old = datetime.now(timezone.utc) - timedelta(days=22)
        fake_pos = {
            "proposal_id": "TEST_PROPOSAL_TIME",
            "symbol": "MSFT",
            "status": "OPEN_T1",
            "quantity": 5.0,
            "entry_price": 300.0,
            "stop_loss_price": 270.0,
            "tp1_price": 310.0,
            "tp2_price": 320.0,
            "nominal_invested": 1500.0,
            "last_tranche_at": dt_old,
            "tranches_info": {},
        }
        mock_get_pos.return_value = [fake_pos]

        res = monitor_and_update_live_positions(current_prices={"MSFT": 295.0})
        self.assertEqual(fake_pos["status"], "PENDING_STOP_APPROVAL")

    @patch("src.blueprints.alpaca_live_bp.get_alpaca_live_config")
    def test_admin_pin_verification(self, mock_cfg):
        """Vérifie la validation du code PIN administrateur."""
        import hashlib
        pin = "2468"
        h = hashlib.sha256(pin.encode()).hexdigest()
        mock_cfg.return_value = {"admin_pin_hash": h}

        self.assertTrue(_verify_pin("2468"))
        self.assertFalse(_verify_pin("0000"))
        self.assertFalse(_verify_pin(""))

    @patch("src.alpaca_live_engine.get_alpaca_live_positions")
    @patch("src.alpaca_live_engine.get_alpaca_live_config")
    @patch("src.alpaca_live_engine.get_alpaca_account")
    def test_calculate_line_budget_deducts_reserved_tranches_and_slippage(
        self, mock_acc, mock_cfg, mock_pos
    ):
        """Vérifie la déduction des réserves T2/T3, du buffer anti-slippage et le rejet si cash <= 0."""
        mock_cfg.return_value = {
            "capital_envelope_usd": 1000.0,
            "max_allocation_per_trade_pct": 20.0,
        }
        mock_pos.return_value = [
            {
                "proposal_id": "P1",
                "symbol": "AAPL",
                "status": "OPEN_T1",
                "tranches_info": {
                    "t2": {"executed": False, "nominal": 70.0},
                    "t3": {"executed": False, "nominal": 60.0},
                },
            }
        ]
        # Cash = 200 $, réserves T2+T3 = 130 $ -> cash libre = 70 $ -> avec buffer 1.5% = 68.97 $
        mock_acc.return_value = {"cash": 200.0, "portfolio_value": 1000.0}
        budget = calculate_line_budget("MSFT", 400.0)
        expected = round(70.0 / (1.0 + ANTI_MARGIN_SLIPPAGE_BUFFER), 2)
        self.assertEqual(budget, expected)
        mock_acc.assert_called_with(force_refresh=True)

        # Cash négatif -> 0.0
        mock_acc.return_value = {"cash": -25.0, "portfolio_value": 1000.0}
        self.assertEqual(calculate_line_budget("MSFT", 400.0), 0.0)

        # non_marginable_buying_power inférieur au cash -> plafonne le budget
        mock_pos.return_value = []
        mock_acc.return_value = {
            "cash": 500.0,
            "non_marginable_buying_power": 50.0,
            "portfolio_value": 1000.0,
        }
        self.assertEqual(
            calculate_line_budget("MSFT", 400.0),
            round(50.0 / (1.0 + ANTI_MARGIN_SLIPPAGE_BUFFER), 2),
        )

    @patch("src.alpaca_live_engine.place_alpaca_order")
    @patch("src.alpaca_live_engine.log_alpaca_live_audit")
    @patch("src.alpaca_live_engine.send_alpaca_telegram_message")
    @patch("src.alpaca_live_engine.save_or_update_alpaca_live_position")
    @patch("src.alpaca_live_engine.evaluate_defensive_shield_state")
    @patch("src.alpaca_live_engine.get_alpaca_clock")
    @patch("src.alpaca_live_engine.get_alpaca_account")
    @patch("src.alpaca_live_engine.get_alpaca_live_positions")
    @patch("src.alpaca_live_engine.get_alpaca_live_config")
    def test_t2_buy_blocked_when_cash_insufficient(
        self,
        mock_cfg,
        mock_pos,
        mock_acc,
        mock_clock,
        mock_shield,
        mock_save,
        mock_tg,
        mock_audit,
        mock_place,
    ):
        """Vérifie qu'un renfort T2 est bloqué (sans appel broker) si le cash réel est insuffisant."""
        mock_cfg.return_value = {"time_stop_days": 20, "require_human_validation_for_stops": True}
        mock_clock.return_value = {"is_open": True}
        mock_shield.return_value = {"active": False}
        mock_acc.return_value = {"cash": 100.0}

        fake_pos = {
            "proposal_id": "P_T2_BLOCK",
            "symbol": "NVDA",
            "status": "OPEN_T1",
            "quantity": 1.0,
            "entry_price": 100.0,
            "stop_loss_price": 80.0,
            "tp1_price": 105.0,
            "tp2_price": 110.0,
            "nominal_invested": 100.0,
            "last_tranche_at": datetime.now(timezone.utc),
            "tranches_info": {
                "t2": {"executed": False, "target_price": 95.0, "qty": 2.0, "nominal": 190.0},
                "t3": {"executed": False, "target_price": 90.0, "qty": 2.0, "nominal": 180.0},
            },
        }
        mock_pos.return_value = [fake_pos]

        res = monitor_and_update_live_positions(current_prices={"NVDA": 94.0})
        mock_place.assert_not_called()
        self.assertEqual(fake_pos["status"], "OPEN_T1")
        self.assertTrue(any(u["action"] == "T2_BLOCKED_INSUFFICIENT_CASH" for u in res["updates"]))
        mock_audit.assert_called_once()
        mock_tg.assert_called_once()

        # Un second cycle ne doit pas spammer Telegram tant que le blocage persiste
        monitor_and_update_live_positions(current_prices={"NVDA": 94.0})
        mock_tg.assert_called_once()

    @patch("src.alpaca_live_engine.place_alpaca_order")
    @patch("src.alpaca_live_engine.log_alpaca_live_audit")
    @patch("src.alpaca_live_engine.send_alpaca_telegram_message")
    @patch("src.alpaca_live_engine.save_or_update_alpaca_live_position")
    @patch("src.alpaca_live_engine.evaluate_defensive_shield_state")
    @patch("src.alpaca_live_engine.get_alpaca_clock")
    @patch("src.alpaca_live_engine.get_alpaca_account")
    @patch("src.alpaca_live_engine.get_alpaca_live_positions")
    @patch("src.alpaca_live_engine.get_alpaca_live_config")
    def test_t3_buy_blocked_when_cash_insufficient(
        self,
        mock_cfg,
        mock_pos,
        mock_acc,
        mock_clock,
        mock_shield,
        mock_save,
        mock_tg,
        mock_audit,
        mock_place,
    ):
        """Vérifie qu'un renfort T3 est bloqué (sans appel broker) si le cash réel est insuffisant."""
        mock_cfg.return_value = {"time_stop_days": 20, "require_human_validation_for_stops": True}
        mock_clock.return_value = {"is_open": True}
        mock_shield.return_value = {"active": False}
        mock_acc.return_value = {"cash": 10.0}

        fake_pos = {
            "proposal_id": "P_T3_BLOCK",
            "symbol": "AAPL",
            "status": "T2_ACTIVE",
            "quantity": 2.0,
            "entry_price": 100.0,
            "stop_loss_price": 80.0,
            "tp1_price": 105.0,
            "tp2_price": 110.0,
            "nominal_invested": 200.0,
            "last_tranche_at": datetime.now(timezone.utc),
            "tranches_info": {
                "t2": {"executed": True, "target_price": 95.0, "qty": 1.0, "nominal": 95.0},
                "t3": {"executed": False, "target_price": 90.0, "qty": 1.0, "nominal": 90.0},
            },
        }
        mock_pos.return_value = [fake_pos]

        res = monitor_and_update_live_positions(current_prices={"AAPL": 89.0})
        mock_place.assert_not_called()
        self.assertEqual(fake_pos["status"], "T2_ACTIVE")
        self.assertTrue(any(u["action"] == "T3_BLOCKED_INSUFFICIENT_CASH" for u in res["updates"]))

    @patch("src.alpaca_connector.requests.post")
    def test_place_order_invalidates_account_and_positions_cache(self, mock_post):
        """Vérifie que place_alpaca_order invalide le cache account/positions après succès."""
        _ALPACA_CACHE["account"] = {"data": {"cash": 500.0}, "ts": 9999999999}
        _ALPACA_CACHE["positions"] = {"data": [{"symbol": "AAPL"}], "ts": 9999999999}

        fake_resp = MagicMock()
        fake_resp.status_code = 201
        fake_resp.json.return_value = {
            "id": "ord-123",
            "status": "accepted",
            "filled_qty": "1",
            "filled_avg_price": "100.0",
        }
        mock_post.return_value = fake_resp

        res = place_alpaca_order("AAPL", qty=1, side="buy", order_type="market")
        self.assertTrue(res["success"])
        self.assertIsNone(_ALPACA_CACHE["account"]["data"])
        self.assertIsNone(_ALPACA_CACHE["positions"]["data"])

    @patch("src.alpaca_live_engine.get_macro_barometer")
    def test_defensive_shield_manual_and_auto_macro(self, mock_baro):
        """Vérifie le déclenchement manuel et auto-macro du Mode Bouclier Défensif."""
        # 1) Marché normal, manuel inactif -> Bouclier inactif
        mock_baro.return_value = {
            "regime": "RISK-ON",
            "allowed_to_trade": True,
            "indicators": {"VIX": {"status": "FAVORABLE"}},
            "raw": {"VIX": {"value": 15.2}},
        }
        st_off = evaluate_defensive_shield_state(
            {"defensive_mode_manual": False, "defensive_mode_auto_macro": True}
        )
        self.assertFalse(st_off["active"])

        # 2) Déclenchement manuel -> actif même en RISK-ON
        st_man = evaluate_defensive_shield_state(
            {"defensive_mode_manual": True, "defensive_mode_auto_macro": False}
        )
        self.assertTrue(st_man["active"])
        self.assertTrue(st_man["manual_active"])

        # 3) Déclenchement auto-macro en RISK-OFF -> actif
        mock_baro.return_value = {
            "regime": "RISK-OFF",
            "allowed_to_trade": False,
            "indicators": {"VIX": {"status": "RISK-OFF"}},
            "raw": {"VIX": {"value": 28.5}},
        }
        st_auto = evaluate_defensive_shield_state(
            {"defensive_mode_manual": False, "defensive_mode_auto_macro": True}
        )
        self.assertTrue(st_auto["active"])
        self.assertTrue(st_auto["macro_triggered"])

    @patch("src.alpaca_live_engine.place_alpaca_order")
    @patch("src.alpaca_live_engine.evaluate_defensive_shield_state")
    @patch("src.alpaca_live_engine.is_live_trading_allowed", return_value=(True, "OK"))
    def test_open_live_trade_blocked_by_defensive_shield(self, _mock_allow, mock_shield, mock_place):
        """Vérifie qu'aucun nouveau trade T1 n'est ouvert quand le Bouclier Défensif est actif."""
        mock_shield.return_value = {"active": True, "reason": "Auto-Macro (RISK-OFF)"}
        res = open_live_trade({"symbol": "AAPL", "entry_price": 200.0})
        self.assertFalse(res["success"])
        self.assertIn("Bouclier Défensif", res["reason"])
        mock_place.assert_not_called()

    @patch("src.alpaca_live_engine.place_alpaca_order")
    @patch("src.alpaca_live_engine.log_alpaca_live_audit")
    @patch("src.alpaca_live_engine.get_alpaca_account", return_value={"cash": 20.0})
    @patch("src.alpaca_live_engine.calculate_line_budget", return_value=200.0)
    @patch("src.alpaca_live_engine.get_alpaca_live_position_by_symbol", return_value=None)
    @patch("src.alpaca_live_engine.is_symbol_tradable_on_alpaca", return_value=(True, "OK"))
    @patch("src.alpaca_live_engine.evaluate_defensive_shield_state", return_value={"active": False})
    @patch("src.alpaca_live_engine.is_live_trading_allowed", return_value=(True, "OK"))
    def test_open_live_trade_t1_blocked_by_anti_margin(
        self,
        _mock_allow,
        _mock_shield,
        _mock_trad,
        _mock_existing,
        _mock_budget,
        _mock_acc,
        mock_audit,
        mock_place,
    ):
        """Vérifie que open_live_trade bloque T1 (et loggue ANTI_MARGIN_BLOCK_T1) si le cash réel est insuffisant."""
        res = open_live_trade({"symbol": "AAPL", "entry_price": 100.0, "grade": "BBB"})
        self.assertFalse(res["success"])
        self.assertIn("Cash insuffisant", res["reason"])
        mock_place.assert_not_called()
        mock_audit.assert_called_once()
        self.assertEqual(mock_audit.call_args[0][0], "ANTI_MARGIN_BLOCK_T1")


if __name__ == "__main__":
    unittest.main()
