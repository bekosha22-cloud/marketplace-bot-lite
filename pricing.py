"""Marketplace fee & margin calculator for FunPay and Playerok."""
from __future__ import annotations

from dataclasses import dataclass
from math import ceil


@dataclass(frozen=True)
class FeeBreakdown:
    marketplace: str
    cost_usd: float
    cost_rub: float
    sale_price_rub: float
    net_payout_rub: float
    promo_cost_rub: float
    profit_rub: float
    roi_pct: float


def _funpay_retention(rate: float, batch: float, pct: float, fixed_usdt: float | None) -> float:
    # The RUB payout channel charges a fixed 85 RUB. Preserve explicit USDT overrides.
    fixed_rub = 85.0 if fixed_usdt is None else fixed_usdt * rate
    return max(0.0, 1.0 - pct - fixed_rub / max(batch, 1.0))


def calc_funpay(
    cost_usd: float,
    seller_receive_rub: float,
    *,
    usdt_rub_rate: float = 85.0,
    withdraw_pct: float = 0.06,
    withdraw_fixed_usdt: float | None = None,
    withdraw_batch_rub: float = 1000.0,
) -> FeeBreakdown:
    cost_rub = cost_usd * usdt_rub_rate
    retention = _funpay_retention(usdt_rub_rate, withdraw_batch_rub, withdraw_pct, withdraw_fixed_usdt)
    net_payout_rub = seller_receive_rub * retention
    profit_rub = net_payout_rub - cost_rub
    roi_pct = (profit_rub / cost_rub * 100.0) if cost_rub > 0 else 0.0
    return FeeBreakdown(
        marketplace="funpay",
        cost_usd=cost_usd,
        cost_rub=cost_rub,
        sale_price_rub=seller_receive_rub,
        net_payout_rub=net_payout_rub,
        promo_cost_rub=0.0,
        profit_rub=profit_rub,
        roi_pct=roi_pct,
    )


def estimate_playerok_promo_rub(
    sale_price_rub: float,
    sale_fee_pct: float = 0.10,
    *,
    use_premium: bool = True,
) -> float:
    """Return Playerok Premium placement fee based on price tier and commission category."""
    if not use_premium:
        return 0.0
    if sale_fee_pct <= 0.10:
        if sale_price_rub < 500:
            return 19.0
        if sale_price_rub < 1000:
            return 25.0
        if sale_price_rub < 2500:
            return 37.0
        if sale_price_rub < 5000:
            return 49.0
        if sale_price_rub < 10000:
            return 75.0
        return 99.0
    if sale_price_rub < 500:
        return 25.0
    if sale_price_rub < 1000:
        return 37.0
    if sale_price_rub < 2500:
        return 49.0
    if sale_price_rub < 5000:
        return 75.0
    if sale_price_rub < 10000:
        return 99.0
    return 149.0


@dataclass(frozen=True)
class PlayerokWithdrawal:
    minimum: float
    maximum: float
    percent: float
    minimum_fee: float

    def fee(self, amount: float) -> float:
        if not self.minimum <= amount <= self.maximum:
            raise ValueError(f"Допустимый вывод от {self.minimum:g} до {self.maximum:g} ₽")
        return max(self.minimum_fee, amount * self.percent)


PLAYEROK_WITHDRAWALS = {
    "foreign_card": PlayerokWithdrawal(1150, 100000, 0.08, 150),
    "usdt_trc20": PlayerokWithdrawal(500, 700000, 0.02, 0),
}


def _playerok_retention(sale_fee, method, batch, pct, fixed_usdt, rate):
    if pct is None:
        tariff = PLAYEROK_WITHDRAWALS[method]
        # Model accumulation to the minimum, or equal payouts above the limit.
        batch = max(tariff.minimum, batch / max(1, ceil(batch / tariff.maximum)))
        pct = tariff.fee(batch) / batch
    fixed_share = fixed_usdt * rate / max(batch, 1.0)
    return (1.0 - sale_fee) * max(0.0, 1.0 - pct - fixed_share)


def calc_playerok(
    cost_usd: float,
    sale_price_rub: float,
    *,
    usdt_rub_rate: float = 87.0,
    sale_fee_pct: float = 0.10,
    withdraw_method: str = "foreign_card",
    withdraw_pct: float | None = None,
    withdraw_fixed_usdt: float = 0.0,
    withdraw_batch_rub: float = 10000.0,
    promo_fee_rub: float | None = None,
    use_premium: bool = True,
) -> FeeBreakdown:
    actual_promo = (
        estimate_playerok_promo_rub(sale_price_rub, sale_fee_pct, use_premium=use_premium)
        if promo_fee_rub is None
        else promo_fee_rub
    )
    cost_rub = cost_usd * usdt_rub_rate
    retention = _playerok_retention(sale_fee_pct, withdraw_method, withdraw_batch_rub,
                                     withdraw_pct, withdraw_fixed_usdt, usdt_rub_rate)
    net_payout_rub = sale_price_rub * retention
    profit_rub = net_payout_rub - cost_rub - actual_promo
    roi_pct = (profit_rub / cost_rub * 100.0) if cost_rub > 0 else 0.0
    return FeeBreakdown(
        marketplace="playerok",
        cost_usd=cost_usd,
        cost_rub=cost_rub,
        sale_price_rub=sale_price_rub,
        net_payout_rub=net_payout_rub,
        promo_cost_rub=actual_promo,
        profit_rub=profit_rub,
        roi_pct=roi_pct,
    )


def _round_price_up(amount: float, price_step_rub: float) -> float:
    if price_step_rub not in (0.01, 1.0):
        raise ValueError("Price step must be 0.01 or 1 RUB")
    scale = 100 if price_step_rub == 0.01 else 1
    return ceil(amount * scale) / scale


def recommend_playerok_price(
    cost_usd: float,
    target_roi_pct: float = 25.0,
    *,
    target_profit_rub: float | None = None,
    usdt_rub_rate: float = 87.0,
    sale_fee_pct: float = 0.10,
    withdraw_method: str = "foreign_card",
    withdraw_pct: float | None = None,
    withdraw_fixed_usdt: float = 0.0,
    withdraw_batch_rub: float = 10000.0,
    use_premium: bool = True,
    promo_fee_rub: float | None = None,
    min_price_rub: float = 90.0,
    price_step_rub: float = 0.01,
) -> float:
    """Recommend a price at the chosen precision after Playerok fees."""
    cost_rub = cost_usd * usdt_rub_rate
    needed_profit = target_profit_rub if target_profit_rub is not None else cost_rub * (target_roi_pct / 100.0)
    retention = max(0.01, _playerok_retention(sale_fee_pct, withdraw_method, withdraw_batch_rub,
                                               withdraw_pct, withdraw_fixed_usdt, usdt_rub_rate))
    promo = (
        promo_fee_rub
        if promo_fee_rub is not None
        else estimate_playerok_promo_rub(min_price_rub, sale_fee_pct, use_premium=use_premium)
    )
    # Quantize before checking Premium: the actual price can cross a fee tier.
    while True:
        required_price = max(min_price_rub, (cost_rub + needed_profit + promo) / retention)
        price = _round_price_up(required_price, price_step_rub)
        if promo_fee_rub is not None:
            return price
        new_promo = estimate_playerok_promo_rub(price, sale_fee_pct, use_premium=use_premium)
        if new_promo == promo:
            return price
        # The fee can only increase across the finite set of tiers.
        promo = new_promo


def max_cost_usd_for_playerok(
    sale_price_rub: float,
    target_roi_pct: float = 25.0,
    *,
    usdt_rub_rate: float = 87.0,
    sale_fee_pct: float = 0.10,
    withdraw_method: str = "foreign_card",
    withdraw_pct: float | None = None,
    withdraw_fixed_usdt: float = 0.0,
    withdraw_batch_rub: float = 10000.0,
    use_premium: bool = True,
    promo_fee_rub: float | None = None,
) -> float:
    """Return maximum wholesale cost in USD that still yields target_roi_pct at sale_price_rub."""
    if usdt_rub_rate <= 0:
        return 0.0
    actual_promo = (
        estimate_playerok_promo_rub(sale_price_rub, sale_fee_pct, use_premium=use_premium)
        if promo_fee_rub is None
        else promo_fee_rub
    )
    retention = _playerok_retention(sale_fee_pct, withdraw_method, withdraw_batch_rub,
                                     withdraw_pct, withdraw_fixed_usdt, usdt_rub_rate)
    available_rub = sale_price_rub * retention - actual_promo
    max_cost_rub = max(0.0, available_rub / (1.0 + target_roi_pct / 100.0))
    return round(max_cost_rub / usdt_rub_rate, 4)


def recommend_funpay_price(
    cost_usd: float,
    target_roi_pct: float = 25.0,
    *,
    target_profit_rub: float | None = None,
    usdt_rub_rate: float = 85.0,
    withdraw_pct: float = 0.06,
    withdraw_fixed_usdt: float | None = None,
    withdraw_batch_rub: float = 1000.0,
    price_step_rub: float = 0.01,
) -> float:
    cost_rub = cost_usd * usdt_rub_rate
    retention = _funpay_retention(usdt_rub_rate, withdraw_batch_rub, withdraw_pct, withdraw_fixed_usdt)
    needed_profit = target_profit_rub if target_profit_rub is not None else cost_rub * (target_roi_pct / 100.0)
    return _round_price_up((cost_rub + needed_profit) / max(0.01, retention), price_step_rub)
