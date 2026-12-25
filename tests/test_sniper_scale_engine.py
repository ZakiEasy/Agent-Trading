import unittest
import numpy as np
import pandas as pd
from datetime import datetime, timedelta

from src.sniper_scale_engine import evaluate_fundamental_grade, compute_sniper_scale_plan


class TestSniperScaleEngine(unittest.TestCase):
    def test_evaluate_fundamental_grade_aaa(self):
        sharia_data = {"status": "CONFORME", "compliant": True}
        fund_qual = {
            "market_cap": 2_500_000_000_000,
            "debt_to_market_cap": 8.0,
            "cash_to_market_cap": 12.0,
            "receivables_to_market_cap": 9.0,
            "is_fcf_positive": True,
            "free_cash_flow": 100_000_000_000,
            "operating_margin": 0.30,
        }
        res = evaluate_fundamental_grade(sharia_data, fund_qual, {})
        self.assertIn("AAA", res["grade"])
        self.assertEqual(res["max_scaling_level"], "MM200 Mensuelle")
        self.assertEqual(res["atr_multiplier"], 4.5)

    def test_evaluate_fundamental_grade_bbb(self):
        sharia_data = {"status": "CONFORME", "compliant": True}
        fund_qual = {
            "market_cap": 8_000_000_000,
            "debt_to_market_cap": 25.0,
            "cash_to_market_cap": 10.0,
            "receivables_to_market_cap": 15.0,
            "is_fcf_positive": True,
            "free_cash_flow": 50_000_000,
            "operating_margin": 0.08,
        }
        res = evaluate_fundamental_grade(sharia_data, fund_qual, {})
        self.assertIn("BBB", res["grade"])
        self.assertEqual(res["max_scaling_level"], "MM200 Hebdomadaire")
        self.assertEqual(res["atr_multiplier"], 2.5)

    def test_evaluate_fundamental_grade_non_eligible_debt(self):
        sharia_data = {"status": "CONFORME", "compliant": True}
        fund_qual = {
            "market_cap": 50_000_000_000,
            "debt_to_market_cap": 38.0,  # > 33%
            "cash_to_market_cap": 10.0,
            "receivables_to_market_cap": 10.0,
            "is_fcf_positive": True,
        }
        res = evaluate_fundamental_grade(sharia_data, fund_qual, {})
        self.assertEqual(res["grade"], "NON ÉLIGIBLE")
        self.assertEqual(res["atr_multiplier"], 0)

    def test_compute_sniper_scale_plan_tranches(self):
        # Create synthetic Daily and Weekly data
        dates_daily = [datetime(2025, 1, 1) + timedelta(days=i) for i in range(250)]
        prices = [100.0 + i * 0.1 for i in range(250)]
        df_daily = pd.DataFrame(
            {
                "Open": prices,
                "High": [p + 2.0 for p in prices],
                "Low": [p - 2.0 for p in prices],
                "Close": prices,
                "Volume": [1_000_000 for _ in prices],
            },
            index=pd.DatetimeIndex(dates_daily),
        )

        dates_weekly = [datetime(2023, 1, 1) + timedelta(weeks=i) for i in range(120)]
        weekly_prices = [90.0 + i * 0.25 for i in range(120)]
        df_weekly = pd.DataFrame(
            {
                "Open": weekly_prices,
                "High": [p + 4.0 for p in weekly_prices],
                "Low": [p - 4.0 for p in weekly_prices],
                "Close": weekly_prices,
                "Volume": [5_000_000 for _ in weekly_prices],
            },
            index=pd.DatetimeIndex(dates_weekly),
        )

        grade_info = {
            "grade": "AAA (Forteresse)",
            "atr_multiplier": 4.5,
            "max_scaling_level": "MM200 Mensuelle",
        }

        plan = compute_sniper_scale_plan(
            curr_price=120.0,
            df_daily=df_daily,
            df_weekly=df_weekly,
            grade_info=grade_info,
            total_capital=10000.0,
            currency="EUR",
        )

        # Tranche 1 (AAA -> 35% / 35% / 30%)
        self.assertEqual(plan["p_t1"], 120.0)
        self.assertEqual((plan["w1"], plan["w2"], plan["w3"]), (0.35, 0.35, 0.30))
        self.assertEqual(plan["b_t1"], 700.0)
        self.assertEqual(plan["b_t2"], 700.0)
        self.assertEqual(plan["b_t3"], 600.0)

        # Test BBB weights (40% / 35% / 25%)
        plan_bbb = compute_sniper_scale_plan(
            curr_price=120.0,
            df_daily=df_daily,
            df_weekly=df_weekly,
            grade_info={"grade": "BBB (Standard Qualitatif)", "atr_multiplier": 2.5},
            total_capital=10000.0,
            currency="EUR",
        )
        self.assertEqual((plan_bbb["w1"], plan_bbb["w2"], plan_bbb["w3"]), (0.40, 0.35, 0.25))
        self.assertEqual(plan_bbb["b_t1"], 800.0)
        self.assertEqual(plan_bbb["b_t2"], 700.0)
        self.assertEqual(plan_bbb["b_t3"], 500.0)

        # Tranche 2 < Tranche 1
        self.assertLess(plan["p_t2"], plan["p_t1"])

        # Tranche 3 < Tranche 2
        self.assertLess(plan["p_t3"], plan["p_t2"])

        # Stop-Loss Macro < Tranche 3
        self.assertLess(plan["macro_sl"], plan["p_t3"])

        # PRU cible estimé
        self.assertGreater(plan["pru_cible_estime"], plan["p_t3"])
        self.assertLess(plan["pru_cible_estime"], plan["p_t1"])

        # TP lissage (PRU + 3%)
        self.assertAlmostEqual(plan["tp_lissage"], round(plan["pru_cible_estime"] * 1.03, 2), places=2)

        # TP1 tactique (1.5% au-dessus de T1) et TP2 nominal
        self.assertGreater(plan["tp1"], plan["p_t1"])
        self.assertAlmostEqual(plan["tp1"], round(plan["p_t1"] * 1.015, 2), places=2)
        self.assertGreater(plan["tp2"], plan["p_t1"])


if __name__ == "__main__":
    unittest.main()
