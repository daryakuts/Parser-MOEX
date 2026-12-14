from dataclasses import dataclass
from datetime import date
from decimal import Decimal


@dataclass(frozen=True)
class TradingResult:
    exchange_product_id: str
    exchange_product_name: str
    board_id: str
    volume: Decimal
    total: Decimal
    count: int
    date: date
