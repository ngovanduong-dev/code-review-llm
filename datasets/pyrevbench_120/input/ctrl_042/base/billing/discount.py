def apply_discount(price: float, pct: float) -> float:
    if pct < 0 or pct > 100:
        raise ValueError('bad pct')
    return price * (1.0 - pct / 100.0)
