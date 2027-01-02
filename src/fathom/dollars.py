"""The argument type of every option that takes a dollar amount.

``float`` accepts ``nan`` and ``inf``, and neither limits anything: a comparison with ``nan``
is never true, and no spend reaches an infinity. A limit that cannot be reached is refused here,
where the value enters, so no caller has to check it again.
"""

from __future__ import annotations

import argparse
import math


def cents(usd: float) -> int:
    """Whole cents, so a comparison or a sum of dollars never rests on float noise."""
    return round(usd * 100)


def dollars(text: str) -> float:
    """``text`` as a finite amount of zero or more; anything else is a usage error."""
    try:
        amount = float(text)
    except ValueError:
        amount = math.nan
    if not math.isfinite(amount) or amount < 0:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a dollar amount: give a finite number, zero or more"
        )
    return amount
