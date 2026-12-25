"""
Tests de non-régression pour OrderGuardrailsEngine (src/order_guardrails.py) :
- Kill-Switch et Circuit Breaker (3 erreurs consécutives)
- Toggle Marché US vs Europe (EUR/USD)
- Filtre Sharia obligatoire
- Plafond d'enveloppe, allocation max par ligne (20 %), risque R-Max (1 %), R:R (>= 1.2)
- Réserve de liquidités minimale de 25 %
- Anti-doublon et idempotence d'entrée
- Autorisation des ordres de sortie (TP1/SL/Time-Stop)
"""

import unittest
from unittest.mock import patch

from src.order_guardrails import OrderGuardrailsEngine


def _make_engine(ceiling_eur=10000.0, ceiling_usd=10000.0, us_enabled=True):
    with patch.object(OrderGuardrailsEngine, "load_persisted_settings", return_value=None), \
         patch.object(OrderGuardrailsEngine, "save_persisted_settings", return_value=None):
        eng = OrderGuardrailsEngine()
        eng.allocated_automate_capital_ceiling_eur = ceiling_eur
        eng.allocated_automate_capital_ceiling_usd = ceiling_usd
        eng.us_trading_enabled = us_enabled
        eng.max_risk_per_trade_pct = 1.0
        eng.max_position_allocation_pct = 20.0
        eng.active_automate_positions = {}
        eng.submitted_entry_hashes = set()
        eng.recent_order_timestamps = []
        return eng


class TestOrderGuardrails(unittest.TestCase):

    @patch("src.order_guardrails.screen_ticker", return_value={"status": "CONFORME", "compliant": True})
    def test_valid_trade_plan_passes_all_guardrails(self, _mock_sharia):
        eng = _make_engine(ceiling_eur=10000.0)
        # Nominal = 1500€ (15% <= 20%), Risque = 5€ * 15 = 75€ (0.75% <= 1%), R:R = 1.8 >= 1.2
        ok, msg, plan = eng.validate_trade_plan(
            symbol="MC.PA",
            entry_price=100.0,
            stop_loss_price=95.0,
            tp1_price=107.0,
            tp2_price=111.0,
            quantity=15.0,
        )
        self.assertTrue(ok, msg)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["currency"], "EUR")
        self.assertTrue(plan["sharia_compliant"])
        self.assertGreaterEqual(plan["risk_reward_ratio"], 1.2)

    @patch("src.order_guardrails.screen_ticker", return_value={"status": "CONFORME", "compliant": True})
    def test_kill_switch_blocks_and_reset_unblocks(self, _mock_sharia):
        eng = _make_engine(ceiling_eur=10000.0)
        eng.trigger_kill_switch("Test urgence")
        ok, msg, plan = eng.validate_trade_plan("MC.PA", 100.0, 95.0, 107.0, 111.0, 15.0)
        self.assertFalse(ok)
        self.assertIn("Kill-Switch", msg)
        self.assertIsNone(plan)

        eng.reset_kill_switch()
        ok2, _, _ = eng.validate_trade_plan("MC.PA", 100.0, 95.0, 107.0, 111.0, 15.0)
        self.assertTrue(ok2)

    def test_circuit_breaker_triggers_after_three_errors(self):
        eng = _make_engine(ceiling_eur=10000.0)
        eng.register_order_error("err1")
        eng.register_order_error("err2")
        self.assertFalse(eng.is_kill_switch_active)
        eng.register_order_error("err3")
        self.assertTrue(eng.is_kill_switch_active)
        ok, msg, _ = eng.validate_trade_plan("MC.PA", 100.0, 95.0, 107.0, 111.0, 15.0)
        self.assertFalse(ok)
        self.assertIn("Kill-Switch", msg)

    @patch("src.order_guardrails.screen_ticker", return_value={"status": "CONFORME", "compliant": True})
    def test_us_market_toggle_blocks_usd_allows_eur(self, _mock_sharia):
        eng = _make_engine(ceiling_eur=10000.0, ceiling_usd=10000.0, us_enabled=False)
        ok_us, msg_us, _ = eng.validate_trade_plan("AAPL", 100.0, 95.0, 107.0, 111.0, 15.0)
        self.assertFalse(ok_us)
        self.assertIn("Marché US désactivé", msg_us)

        ok_eu, _, _ = eng.validate_trade_plan("MC.PA", 100.0, 95.0, 107.0, 111.0, 15.0)
        self.assertTrue(ok_eu)

    @patch("src.order_guardrails.screen_ticker", return_value={"status": "NON_CONFORME", "compliant": False, "reason": "Secteur bancaire"})
    def test_sharia_non_compliant_rejected(self, _mock_sharia):
        eng = _make_engine(ceiling_usd=10000.0)
        ok, msg, _ = eng.validate_trade_plan("JPM", 100.0, 95.0, 107.0, 111.0, 15.0)
        self.assertFalse(ok)
        self.assertIn("Rejet Sharia", msg)

    @patch("src.order_guardrails.screen_ticker", return_value={"status": "CONFORME", "compliant": True})
    def test_rmax_exceeded_rejected(self, _mock_sharia):
        eng = _make_engine(ceiling_eur=10000.0)
        # Risque = (100 - 85) * 15 = 225€ = 2.25% > 1.0% R-Max
        ok, msg, _ = eng.validate_trade_plan("MC.PA", 100.0, 85.0, 120.0, 130.0, 15.0)
        self.assertFalse(ok)
        self.assertIn("R-Max dépassé", msg)

    @patch("src.order_guardrails.screen_ticker", return_value={"status": "CONFORME", "compliant": True})
    def test_max_line_allocation_exceeded_rejected(self, _mock_sharia):
        eng = _make_engine(ceiling_eur=10000.0)
        # Nominal = 2500€ = 25% > 20% max line allocation
        ok, msg, _ = eng.validate_trade_plan("MC.PA", 100.0, 97.0, 105.0, 108.0, 25.0)
        self.assertFalse(ok)
        self.assertIn("Ligne excessive", msg)

    @patch("src.order_guardrails.screen_ticker", return_value={"status": "CONFORME", "compliant": True})
    def test_cash_reserve_25pct_protected(self, _mock_sharia):
        eng = _make_engine(ceiling_eur=10000.0)
        # 6500€ déjà déployés -> reste 3500€. Un trade de 1500€ laisserait 2000€ < 2500€ (25%)
        eng.active_automate_positions = {
            "OR.PA": {"nominal_invested": 6500.0, "currency": "EUR"}
        }
        ok, msg, _ = eng.validate_trade_plan("MC.PA", 100.0, 95.0, 107.0, 111.0, 15.0)
        self.assertFalse(ok)
        self.assertIn("Rejet Trésorerie", msg)

    @patch("src.order_guardrails.screen_ticker", return_value={"status": "CONFORME", "compliant": True})
    def test_rr_ratio_below_minimum_rejected(self, _mock_sharia):
        eng = _make_engine(ceiling_eur=10000.0)
        # Risque = 5€, gain moyen = 2€ -> R:R = 0.4 < 1.2
        ok, msg, _ = eng.validate_trade_plan("MC.PA", 100.0, 95.0, 101.0, 103.0, 15.0)
        self.assertFalse(ok)
        self.assertIn("Rejet R:R", msg)

    @patch("src.order_guardrails.screen_ticker", return_value={"status": "CONFORME", "compliant": True})
    def test_duplicate_symbol_and_idempotency_blocked(self, _mock_sharia):
        eng = _make_engine(ceiling_eur=10000.0)
        ok, _, plan = eng.validate_trade_plan("MC.PA", 100.0, 95.0, 107.0, 111.0, 15.0)
        self.assertTrue(ok)
        eng.register_entry_order_submitted("MC.PA", plan["idempotency_hash"], 1500.0, currency="EUR")

        # 1) Doublon sur symbole actif
        ok_dup, msg_dup, _ = eng.validate_trade_plan("MC.PA", 100.0, 95.0, 107.0, 111.0, 15.0)
        self.assertFalse(ok_dup)
        self.assertIn("Doublon bloqué", msg_dup)

        # 2) Après clôture, l'idempotence horaire bloque toujours la même entrée
        eng.register_position_closed("MC.PA")
        eng.recent_order_timestamps = []
        ok_idem, msg_idem, _ = eng.validate_trade_plan("MC.PA", 100.0, 95.0, 107.0, 111.0, 15.0)
        self.assertFalse(ok_idem)
        self.assertIn("déjà émis", msg_idem)

    def test_exit_actions_authorized_even_when_us_disabled(self):
        eng = _make_engine(ceiling_usd=10000.0, us_enabled=False)
        for action in ("TP1_SELL", "STEP_STOP_BE_REPLACE", "TP2_SELL", "STOP_LOSS_CLOSE", "TIME_STOP_CLOSE"):
            ok, _, info = eng.validate_trade_plan(
                "AAPL", 100.0, 95.0, 107.0, 111.0, 10.0, action_type=action
            )
            self.assertTrue(ok)
            self.assertEqual(info["action_type"], action)


if __name__ == "__main__":
    unittest.main()
