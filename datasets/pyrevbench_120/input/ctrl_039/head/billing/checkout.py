from billing.rates import apply_fee

def total_cents(amount: int) -> int:
    return apply_fee(amount / 100.0)
