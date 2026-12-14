from __future__ import annotations

import argparse
import logging
import os
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

import requests

from db_writer import init_db, save_to_db
from models import TradingResult

DATA_START_DEFAULT = date(2023, 1, 1)

PAGE_FETCH_RETRIES = 3
PAGE_FETCH_BACKOFF = 1.0
PAGE_FETCH_TIMEOUT = 30

ISS_URL = (
    "https://iss.moex.com/iss/history/engines/stock/markets/shares/"
    "boards/TQBR/securities.xml"
)
BOARD_ID = "TQBR"

logger = logging.getLogger(__name__)


class DayLoadError(RuntimeError):
    def __init__(self, day: date, offset: int, reason: str):
        self.day = day
        self.offset = offset
        super().__init__(reason)


@dataclass(frozen=True)
class LoadedDay:
    source_count: int
    rows: tuple[TradingResult, ...]


def fetch_page(day: date, offset: int) -> bytes:
    """Скачивает одну страницу ISS за день. Принимает день и смещение страницы,
    Возвращает bytes. После 3 неудачных попыток — requests.RequestException"""
    params = {"date": day.isoformat(), "start": offset, "iss.meta": "off"}
    for attempt in range(1, PAGE_FETCH_RETRIES + 1):
        try:
            response = requests.get(ISS_URL, params=params, timeout=PAGE_FETCH_TIMEOUT)
            if response.status_code != 200:
                raise requests.RequestException(f"HTTP {response.status_code}")
            return response.content
        except requests.RequestException as e:
            if attempt < PAGE_FETCH_RETRIES:
                delay = PAGE_FETCH_BACKOFF * attempt
                logger.warning(
                    "Повтор %s/%s для day=%s offset=%s через %.1fс: %s",
                    attempt, PAGE_FETCH_RETRIES, day, offset, delay, e,
                )
                time.sleep(delay)
    raise requests.RequestException("не удалось скачать страницу после %s попыток" % PAGE_FETCH_RETRIES)


def parse_page(xml_bytes: bytes) -> tuple[list[TradingResult], int, tuple[int, int] | None]:
    """Разбирает страницу XML. Принимает байты XML страницы. Возвращает (строки TradingResult, число исходных
    строк до фильтров, курсор (TOTAL, PAGESIZE) или None)."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise ValueError(f"битый XML: {e}") from e

    history = None
    for data in root.findall("data"):
        if data.get("id") == "history":
            history = data
            break
    if history is None:
        raise ValueError("нет блока history")

    cursor = None
    for data in root.findall("data"):
        if data.get("id") == "history.cursor":
            row = data.find("rows/row")
            if row is not None:
                try:
                    total = int(row.get("TOTAL"))
                    page_size = int(row.get("PAGESIZE"))
                except (TypeError, ValueError) as e:
                    raise ValueError(f"некорректный cursor: {e}") from e
                if total < 0 or page_size <= 0:
                    raise ValueError(f"TOTAL={total}, PAGESIZE={page_size}")
                cursor = (total, page_size)

    raw_count = 0
    rows: list[TradingResult] = []
    for row in history.findall("rows/row"):
        raw_count += 1
        result = _parse_row(row.attrib)
        if result is not None:
            rows.append(result)
    return rows, raw_count, cursor


def _parse_row(a: dict[str, str]) -> TradingResult | None:
    """Принимает атрибуты строки history. Возвращает TradingResult, None.
    День и смещение добавляет load_day."""
    if a.get("BOARDID") != BOARD_ID:
        return None

    count = _to_int(a.get("NUMTRADES"))
    if count is None:
        raise ValueError(f"NUMTRADES некорректен: {a.get('NUMTRADES')!r}")
    if count <= 0:
        return None

    secid = _to_str(a.get("SECID"))
    if not secid:
        raise ValueError(f"пустой SECID при NUMTRADES={count}")

    tradedate = a.get("TRADEDATE")
    if not tradedate:
        raise ValueError(f"пустая TRADEDATE у SECID={secid}")
    try:
        d = date.fromisoformat(tradedate)
    except ValueError as e:
        raise ValueError(f"TRADEDATE={tradedate!r} у SECID={secid}") from e

    volume = _to_decimal(a.get("VOLUME"))
    total = _to_decimal(a.get("VALUE"))
    if volume is None or total is None:
        raise ValueError(f"VOLUME/VALUE не число у SECID={secid}")

    return TradingResult(
        exchange_product_id=secid,
        exchange_product_name=_to_str(a.get("SHORTNAME")),
        board_id=BOARD_ID,
        volume=volume,
        total=total,
        count=count,
        date=d,
    )


def _to_int(value: object) -> int | None:

    if value is None or value == "":
        return None
    text = str(value).replace("\xa0", "").replace(" ", "").replace(",", ".")
    if text in {"", "-", "."}:
        return None
    try:
        d = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"не целое число: {value!r}") from None
    if d != int(d):
        raise ValueError(f"не целое число: {value!r}")
    return int(d)


def _to_decimal(value: object) -> Decimal | None:

    if value is None or value == "":
        return None
    text = str(value).replace("\xa0", "").replace(" ", "").replace(",", ".")
    if text in {"", "-"}:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _to_str(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def load_day(day: date) -> LoadedDay:
    """Принимает день. Читает первую страницу, проверяет наличие history
    и курсора, запрашивает смещения, сверяет суммарное
    число исходных строк с TOTAL до фильтров и возвращает LoadedDay. Ошибки - DayLoadError."""
    try:
        first = fetch_page(day, 0)
        rows, raw_count, cursor = parse_page(first)
    except (ValueError, requests.RequestException) as e:
        raise DayLoadError(day, 0, str(e)) from e

    if cursor is None:
        raise DayLoadError(day, 0, "нет блока history.cursor")
    total, page_size = cursor

    if total == 0:
        return LoadedDay(source_count=0, rows=())

    all_rows = list(rows)
    all_raw = raw_count
    offset = page_size
    while offset < total:
        try:
            page_bytes = fetch_page(day, offset)
            page_rows, page_raw, _ = parse_page(page_bytes)
        except (ValueError, requests.RequestException) as e:
            raise DayLoadError(day, offset, str(e)) from e
        all_raw += page_raw
        all_rows.extend(page_rows)
        offset += page_size

    if all_raw != total:
        raise DayLoadError(day, 0, f"получено строк {all_raw}, а TOTAL={total}")

    return LoadedDay(source_count=all_raw, rows=tuple(all_rows))


def import_day(
    day: date,
    load_day_fn: Callable[[date], LoadedDay],
    save_rows: Callable[[Sequence[TradingResult]], int],
) -> tuple[LoadedDay, int]:

    loaded = load_day_fn(day)
    saved = save_rows(loaded.rows) if loaded.rows else 0
    return loaded, saved


class Parser:
    def __init__(self, data_start: date, data_end: date) -> None:
        self.data_start = data_start
        self.data_end = data_end

    def date_range(self, start: date, end: date) -> Iterator[date]:
        d = start
        while d <= end:
            yield d
            d += timedelta(days=1)

    def run(self) -> int:
        days = list(self.date_range(self.data_start, self.data_end))
        failed_days: list[date] = []
        total_saved = 0
        no_trades_days = 0

        logger.info("Диапазон: %s → %s (дней: %s)", self.data_start, self.data_end, len(days))

        for i, day in enumerate(days):
            try:
                loaded, saved = import_day(day, load_day, save_to_db)
            except DayLoadError as exc:
                logger.error("day=%s offset=%s: %s", exc.day, exc.offset, exc)
                failed_days.append(day)
                continue
            except Exception as exc:
                logger.error("day=%s: неожиданная ошибка: %s", day, exc)
                failed_days.append(day)
                continue

            if loaded.source_count == 0:
                no_trades_days += 1
                logger.info("[%s/%s] %s: торгов не было", i + 1, len(days), day)
            elif not loaded.rows:
                logger.info(
                    "[%s/%s] %s: все строки отфильтрованы (исходных %s)",
                    i + 1, len(days), day, loaded.source_count,
                )
            else:
                logger.info(
                    "[%s/%s] %s: %s строк (всего %s)",
                    i + 1, len(days), day, saved, total_saved + saved,
                )
                total_saved += saved

        logger.info("=" * 60)
        logger.info("Всего сохранено/обновлено строк: %s", total_saved)
        logger.info("Дней без торгов (TOTAL=0): %s", no_trades_days)

        if failed_days:
            logger.error("Не удалось загрузить дней: %s", len(failed_days))
            for d in failed_days:
                logger.error("  %s", d)

        return 1 if failed_days else 0


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Загрузка истории торгов MOEX (TQBR)")
    p.add_argument("--start", type=str, default=DATA_START_DEFAULT.isoformat(),
                   help="начальная дата YYYY-MM-DD (по умолчанию 2023-01-01)")
    p.add_argument("--end", type=str, required=True,
                   help="конечная дата YYYY-MM-DD")
    args = p.parse_args()

    try:
        args.start = date.fromisoformat(args.start)
        args.end = date.fromisoformat(args.end)
    except ValueError:
        raise SystemExit("Даты должны быть в формате YYYY-MM-DD")

    if args.start > args.end:
        raise SystemExit("--start не может быть позже --end")
    if args.end >= date.today():
        raise SystemExit("--end должен быть завершённым днём")
    return args


def main() -> int:
    bundle = os.path.join(os.path.dirname(os.path.abspath(__file__)), "moex-ca.pem")
    if os.path.isfile(bundle):
        os.environ.setdefault("REQUESTS_CA_BUNDLE", bundle)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = parse_args()
    init_db()
    return Parser(args.start, args.end).run()


if __name__ == "__main__":
    raise SystemExit(main())