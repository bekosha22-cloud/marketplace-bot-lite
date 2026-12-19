import unittest

from pricing import (
    PLAYEROK_WITHDRAWALS,
    calc_funpay,
    calc_playerok,
    estimate_playerok_promo_rub,
    max_cost_usd_for_playerok,
    recommend_funpay_price,
    recommend_playerok_price,
)


class TestPlayerokPricing(unittest.TestCase):
    def test_playerok_withdrawal_limits(self):
        card = PLAYEROK_WITHDRAWALS["foreign_card"]
        crypto = PLAYEROK_WITHDRAWALS["usdt_trc20"]
        for tariff, amount in [(card, 1149), (crypto, 499), (card, 100001), (crypto, 700001)]:
            with self.assertRaises(ValueError):
                tariff.fee(amount)
        self.assertEqual([card.fee(x) for x in (1150, 1500, 1875, 2000)], [150, 150, 150, 160])
        self.assertEqual(crypto.fee(500), 10)
        self.assertEqual(crypto.fee(2000), 40)

    def test_batch_fee_shared_by_orders(self):
        for batch, expected in [(1000, 1000 / 1150), (1500, 0.90), (2000, 0.92)]:
            fb = calc_playerok(0, 100, sale_fee_pct=0.2, withdraw_batch_rub=batch)
            self.assertAlmostEqual(fb.net_payout_rub, 80 * expected)

    def test_card_and_usdt_prices(self):
        for method, expected in [("foreign_card", 58.24), ("usdt_trc20", 85.08)]:
            args = dict(usdt_rub_rate=1, sale_fee_pct=0.20, withdraw_batch_rub=2000,
                        withdraw_method=method)
            self.assertAlmostEqual(calc_playerok(316.18, 559, **args).profit_rub, expected, places=2)
            price = recommend_playerok_price(316.18, target_profit_rub=50, **args)
            self.assertGreaterEqual(calc_playerok(316.18, price, **args).profit_rub, 49.99)
            cost = max_cost_usd_for_playerok(559, **args)
            self.assertAlmostEqual(calc_playerok(cost, 559, **args).roi_pct, 25, places=3)

    def test_promo_tiers_10_pct_category(self) -> None:
        self.assertEqual(estimate_playerok_promo_rub(90, 0.10), 19.0)
        self.assertEqual(estimate_playerok_promo_rub(499, 0.10), 19.0)
        self.assertEqual(estimate_playerok_promo_rub(500, 0.10), 25.0)
        self.assertEqual(estimate_playerok_promo_rub(999, 0.10), 25.0)
        self.assertEqual(estimate_playerok_promo_rub(1000, 0.10), 37.0)
        self.assertEqual(estimate_playerok_promo_rub(2499, 0.10), 37.0)
        self.assertEqual(estimate_playerok_promo_rub(2500, 0.10), 49.0)
        self.assertEqual(estimate_playerok_promo_rub(5000, 0.10), 75.0)
        self.assertEqual(estimate_playerok_promo_rub(10000, 0.10), 99.0)
        self.assertEqual(estimate_playerok_promo_rub(500, 0.10, use_premium=False), 0.0)

    def test_promo_tiers_20_pct_category(self) -> None:
        self.assertEqual(estimate_playerok_promo_rub(499, 0.20), 25.0)
        self.assertEqual(estimate_playerok_promo_rub(500, 0.20), 37.0)
        self.assertEqual(estimate_playerok_promo_rub(1000, 0.20), 49.0)
        self.assertEqual(estimate_playerok_promo_rub(2500, 0.20), 75.0)
        self.assertEqual(estimate_playerok_promo_rub(5000, 0.20), 99.0)
        self.assertEqual(estimate_playerok_promo_rub(10000, 0.20), 149.0)
        self.assertEqual(estimate_playerok_promo_rub(1000, 0.20, use_premium=False), 0.0)

    def test_calc_playerok_auto_and_explicit_promo(self) -> None:
        auto_fb = calc_playerok(5.0, 1000.0, usdt_rub_rate=87.0, withdraw_batch_rub=10000.0)
        self.assertEqual(auto_fb.promo_cost_rub, 37.0)
        expected_retention = 0.90 * 0.92
        self.assertAlmostEqual(auto_fb.net_payout_rub, 1000.0 * expected_retention, places=4)
        self.assertAlmostEqual(auto_fb.profit_rub, auto_fb.net_payout_rub - 435.0 - 37.0, places=4)

        manual_fb = calc_playerok(5.0, 1000.0, usdt_rub_rate=87.0, withdraw_batch_rub=10000.0, promo_fee_rub=25.0)
        self.assertEqual(manual_fb.promo_cost_rub, 25.0)
        self.assertAlmostEqual(manual_fb.profit_rub - auto_fb.profit_rub, 12.0, places=4)

    def test_recommend_playerok_price_with_cost_and_tier_crossing(self) -> None:
        # Around 500 RUB boundary (promo jumps 19 -> 25) and 1000 RUB boundary (25 -> 37)
        for cost_usd in (1.13, 3.8, 7.5):
            price = recommend_playerok_price(cost_usd, 25.0, usdt_rub_rate=87.0, withdraw_batch_rub=10000.0)
            fb = calc_playerok(cost_usd, price, usdt_rub_rate=87.0, withdraw_batch_rub=10000.0)
            self.assertGreaterEqual(fb.roi_pct, 24.99)

    def test_recommend_playerok_price_rechecks_premium_after_quantizing(self) -> None:
        for fee in (0.10, 0.20):
            for threshold in (500, 1000, 2500, 5000, 10000):
                for step in (0.01, 1.0):
                    with self.subTest(fee=fee, threshold=threshold, step=step):
                        args = dict(usdt_rub_rate=1.0, sale_fee_pct=fee)
                        target = calc_playerok(100, threshold - step / 4, **args).profit_rub
                        price = recommend_playerok_price(
                            100, target_profit_rub=target, price_step_rub=step, **args
                        )
                        self.assertGreater(price, threshold)
                        self.assertGreaterEqual(calc_playerok(100, price, **args).profit_rub, target)
                        previous = round(price - step, 2)
                        self.assertLess(calc_playerok(100, previous, **args).profit_rub, target)

    def test_recommend_playerok_price_rounds_up_without_premium(self) -> None:
        args = dict(usdt_rub_rate=1.0, sale_fee_pct=0.0, withdraw_pct=0.0, use_premium=False)
        self.assertEqual(recommend_playerok_price(100, target_profit_rub=0.004, **args), 100.01)
        self.assertEqual(
            recommend_playerok_price(100, target_profit_rub=0.004, price_step_rub=1, **args), 101
        )

    def test_recommend_funpay_price_uses_same_withdrawal_formula(self) -> None:
        for fixed_usdt, expected in ((None, 47), (1.0, 45)):
            with self.subTest(fixed_usdt=fixed_usdt):
                args = dict(usdt_rub_rate=50, withdraw_batch_rub=1000, withdraw_fixed_usdt=fixed_usdt)
                price = recommend_funpay_price(0.20, target_profit_rub=30, price_step_rub=1, **args)
                self.assertEqual(price, expected)
                self.assertGreaterEqual(calc_funpay(0.20, price, **args).profit_rub, 30)
                self.assertLess(calc_funpay(0.20, price - 1, **args).profit_rub, 30)

    def test_recommend_playerok_price_for_zero_cost_service(self) -> None:
        price = recommend_playerok_price(
            0.0,
            target_profit_rub=450.0,
            sale_fee_pct=0.20,
            usdt_rub_rate=87.0,
            withdraw_batch_rub=10000.0,
        )
        fb = calc_playerok(
            0.0,
            price,
            sale_fee_pct=0.20,
            usdt_rub_rate=87.0,
            withdraw_batch_rub=10000.0,
        )
        self.assertGreaterEqual(fb.profit_rub, 449.99)

    def test_max_cost_usd_for_playerok_roundtrip(self) -> None:
        max_usd = max_cost_usd_for_playerok(575.0, 25.0, usdt_rub_rate=87.0, withdraw_batch_rub=10000.0)
        self.assertGreater(max_usd, 0.0)
        fb = calc_playerok(max_usd, 575.0, usdt_rub_rate=87.0, withdraw_batch_rub=10000.0)
        self.assertAlmostEqual(fb.roi_pct, 25.0, places=1)


if __name__ == "__main__":
    unittest.main()
