#!/usr/bin/env python3
"""
Unit tests for Valence quantitative risk and simulation models.
"""

import subprocess
import sys
import unittest
from unittest.mock import patch
import numpy as np
from sim.portfolio_var import PortfolioRiskCalculator, MarketAssetConfig, Position
from sim.monte_carlo import MultiAssetSimulator, SimulationConfig
from sim.liquidation_dynamics import LiquidationAuctionSimulator, DutchAuctionParameters
from sim.clamm_simulator import ClammPosition, ClammPerformanceSimulator


class TestRiskModels(unittest.TestCase):

    def setUp(self):
        self.markets = {
            "BTC-PERP": MarketAssetConfig("BTC-PERP", annual_volatility=0.50, base_imr_bps=1000, base_mmr_bps=500),
            "ETH-PERP": MarketAssetConfig("ETH-PERP", annual_volatility=0.60, base_imr_bps=1000, base_mmr_bps=500)
        }
        self.correlations = {("BTC-PERP", "ETH-PERP"): 0.85}
        self.calculator = PortfolioRiskCalculator(self.markets, self.correlations)

    def test_pairwise_valid_correlations_must_form_a_psd_matrix(self):
        markets={k:MarketAssetConfig(k,1.,1000,500) for k in ("A","B","C")}
        risk=PortfolioRiskCalculator(markets,{("A","B"):.9,("A","C"):.9,("B","C"):-.9})
        with self.assertRaisesRegex(ValueError,"positive semidefinite"):
            risk.build_covariance_matrix(["A","B","C"])
        valid=PortfolioRiskCalculator(markets,{("A","B"):1.,("A","C"):1.,("B","C"):1.})
        np.testing.assert_allclose(valid.build_covariance_matrix(["A","B","C"]),np.ones((3,3)))

    def test_covariance_rejects_inconsistent_or_nonfinite_correlations(self):
        for corr in ({("BTC-PERP","ETH-PERP"):1.1},
                     {("BTC-PERP","ETH-PERP"):float("nan")},
                     {("BTC-PERP","ETH-PERP"):.5,("ETH-PERP","BTC-PERP"):.2}):
            with self.subTest(corr=corr), self.assertRaises(ValueError):
                PortfolioRiskCalculator(self.markets,corr).build_covariance_matrix(["BTC-PERP","ETH-PERP"])

    def test_hedged_portfolio_margin_reduction(self):
        positions = [
            Position("BTC-PERP", size=1.0, entry_price=60000.0, mark_price=60000.0),
            Position("ETH-PERP", size=-20.0, entry_price=3000.0, mark_price=3000.0),
        ]
        res = self.calculator.evaluate_margin(positions, collateral_usd=20000.0)
        self.assertTrue(res["is_solvent"])
        self.assertLess(res["net_mmr_usd"], res["gross_mmr_usd"])
        self.assertGreater(res["diversification_benefit_usd"], 0)

    def test_optimized_benchmark_does_not_pass_failed_margin_check(self):
        code = (
            "from sim import backtester; "
            "cls = backtester.PortfolioRiskCalculator; "
            "original = cls.evaluate_margin; "
            "cls.evaluate_margin = lambda self, *a, **k: "
            "dict(original(self, *a, **k), is_solvent=False); "
            "backtester.run_full_risk_benchmark()"
        )
        result = subprocess.run([sys.executable, "-O", "-c", code],
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("benchmark portfolio is insolvent", result.stderr)
        self.assertNotIn("ALL QUANTITATIVE SIMULATION CHECKS PASSED", result.stdout)

    def test_flat_portfolio_preserves_margin_report_fields(self):
        flat = self.calculator.evaluate_margin([], collateral_usd=20000.0)
        active = self.calculator.evaluate_margin(
            [Position("BTC-PERP", size=1.0, entry_price=60000.0, mark_price=60000.0)],
            collateral_usd=20000.0,
        )
        self.assertEqual(flat["diversification_benefit_usd"], 0.0)
        self.assertEqual(flat.keys(), active.keys())

    def test_parametric_var_positive(self):
        positions = [
            Position("BTC-PERP", size=1.0, entry_price=60000.0, mark_price=60000.0),
        ]
        var, cvar = self.calculator.compute_parametric_var(positions, confidence_level=0.99)
        self.assertGreater(var, 0)
        self.assertGreater(cvar, var)

    def test_default_simulation_configuration_is_not_shared(self):
        args = dict(asset_names=["A"], initial_prices={"A": 100.0},
                    annual_volatilities={"A": 0.0}, correlation_matrix=np.eye(1))
        first = MultiAssetSimulator(**args)
        second = MultiAssetSimulator(**args)
        original_steps = second.config.num_steps
        try:
            first.config.num_steps = 1
            self.assertEqual(second.config.num_steps, original_steps)
            self.assertEqual(MultiAssetSimulator(**args).config.num_steps, original_steps)
        finally:
            first.config.num_steps = original_steps

    def test_simulator_accepts_positive_semidefinite_perfect_correlation(self):
        args = dict(asset_names=["A", "B"], initial_prices={"A": 100., "B": 100.},
                    annual_volatilities={"A": .2, "B": .2},
                    config=SimulationConfig(num_paths=4, num_steps=2, jump_intensity=0.))
        simulator = MultiAssetSimulator(correlation_matrix=np.ones((2, 2)), **args)
        np.testing.assert_allclose(simulator.cholesky @ simulator.cholesky.T, np.ones((2, 2)), atol=1e-14)
        paths = simulator.generate_paths()
        np.testing.assert_allclose(paths[:, :, 0], paths[:, :, 1], atol=1e-12)

    def test_simulator_rejects_malformed_correlation_matrices(self):
        args = dict(asset_names=["A", "B"], initial_prices={"A": 100., "B": 100.},
                    annual_volatilities={"A": .2, "B": .2})
        for matrix in (np.array([[1., .8], [.1, 1.]]), np.diag([2., 1.]), np.eye(3),
                       np.array([[1., np.nan], [np.nan, 1.]]),
                       np.array([[1., 1.2], [1.2, 1.]])):
            with self.subTest(matrix=matrix), self.assertRaisesRegex(ValueError, "correlation"):
                MultiAssetSimulator(correlation_matrix=matrix, **args)

    def test_compound_jump_with_zero_one_and_multiple_events(self):
        simulator = MultiAssetSimulator(
            asset_names=["A", "B"],
            initial_prices={"A": 100.0, "B": 200.0},
            annual_volatilities={"A": 0.0, "B": 0.0},
            correlation_matrix=np.eye(2),
            config=SimulationConfig(num_paths=3, num_steps=1, jump_mean=-0.2, jump_std=0.1),
        )
        noise = np.array([[1.0, -0.5]] * 3)
        with patch("sim.monte_carlo.np.random.standard_normal", return_value=np.zeros((3, 2))), \
             patch("sim.monte_carlo.np.random.poisson", return_value=np.array([[0], [1], [3]])), \
             patch("sim.monte_carlo.np.random.normal", side_effect=lambda loc, scale, size: loc + scale * noise):
            result = simulator.generate_paths()

        expected_log_return = [
            [0.0, 0.0],
            [-0.1, -0.25],
            [-0.6 + np.sqrt(3) * 0.1, -0.6 - np.sqrt(3) * 0.05],
        ]
        np.testing.assert_allclose(np.log(result[:, 1, :] / result[:, 0, :]), expected_log_return)

    def test_dutch_auction_decay(self):
        params = DutchAuctionParameters(
            debt_to_cover_usd=5000.0,
            collateral_available_usd=6000.0,
            duration_seconds=300
        )
        sim = LiquidationAuctionSimulator(params)
        d0 = sim.get_discount_bps_at_time(0)
        d150 = sim.get_discount_bps_at_time(150)
        d300 = sim.get_discount_bps_at_time(300)

        self.assertEqual(d0, 200)
        self.assertEqual(d150, 600)
        self.assertEqual(d300, 1000)

    def test_clamm_capital_efficiency(self):
        pos = ClammPosition(
            lower_price=2800.0,
            upper_price=3200.0,
            current_price=3000.0,
            deposited_usd=10000.0
        )
        self.assertGreater(pos.capital_efficiency_multiplier, 1.0)


if __name__ == "__main__":
    unittest.main()
