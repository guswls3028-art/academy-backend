"""Read-only Solapi cash API. Never expose raw responses or payment details."""
from decimal import Decimal

import requests

from academy.adapters.messaging.solapi_template_client import SOLAPI_BASE, _create_auth_header


def read_alert_balance(key: str, secret: str) -> tuple[Decimal, int | None]:
    response = requests.get(
        f"{SOLAPI_BASE}/cash/v1/balance",
        headers={"Authorization": _create_auth_header(key, secret)},
        timeout=10, allow_redirects=False,
    )
    if response.status_code != 200:
        raise RuntimeError("Solapi balance request failed")
    data = response.json(parse_float=Decimal)
    if not isinstance(data, dict):
        raise ValueError("Invalid balance response")
    balance = Decimal(str(data.get("balance")))
    if not balance.is_finite():
        raise ValueError("Invalid balance")
    active, floor, target = (data.get(k) for k in ("autoRecharge", "minimumCash", "rechargeTo"))
    if (type(active) is int and active >= 1 and type(floor) is int and type(target) is int
            and 200 <= floor < target <= 10_000_000 and target >= 10_000):
        return balance, floor
    return balance, None
