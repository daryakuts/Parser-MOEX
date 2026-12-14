from datetime import date
from unittest.mock import Mock

import pytest

import parser
from parser import DayLoadError, LoadedDay, import_day, load_day


def _page(*rows_xml: str, total: int | None = None, page_size: int | None = None,
          history: bool = True) -> bytes:
    cursor = ""
    if total is not None and page_size is not None:
        cursor = (
            "<data id='history.cursor'><rows>"
            f"<row TOTAL='{total}' PAGESIZE='{page_size}'/>"
            "</rows></data>"
        )
    history_xml = ""
    if history:
        history_xml = "<data id='history'><rows>" + "".join(rows_xml) + "</rows></data>"
    return f"<document>{history_xml}{cursor}</document>".encode()


def _row(secid="SBER", tradedate="2023-01-03", numtrades="10",
         volume="100", value="5000", shortname="Сбер", boardid="TQBR") -> str:
    return (
        f"<row BOARDID='{boardid}' SECID='{secid}' TRADEDATE='{tradedate}' "
        f"NUMTRADES='{numtrades}' VOLUME='{volume}' VALUE='{value}' "
        f"SHORTNAME='{shortname}'/>"
    )


def _fake_fetch(pages: dict[int, bytes]):
    def fake(day: date, offset: int) -> bytes:
        return pages[offset]
    return fake


def test_two_good_pages_single_save(monkeypatch):
    day = date(2023, 1, 3)
    pages = {
        0: _page(_row("SBER"), total=2, page_size=1),
        1: _page(_row("GAZP"), total=None, page_size=None),
    }
    monkeypatch.setattr(parser, "fetch_page", _fake_fetch(pages))
    save = Mock(return_value=2)

    loaded, saved = import_day(day, load_day, save)

    assert loaded.source_count == 2
    assert saved == 2
    assert save.call_count == 1
    assert len(save.call_args[0][0]) == 2
    ids = {r.exchange_product_id for r in save.call_args[0][0]}
    assert ids == {"SBER", "GAZP"}


def test_broken_second_page_no_partial_write(monkeypatch):
    day = date(2023, 1, 3)
    pages = {
        0: _page(_row("SBER"), total=2, page_size=1),
        1: b"<document><data",  # битая вторая страница
    }
    monkeypatch.setattr(parser, "fetch_page", _fake_fetch(pages))
    save = Mock()

    with pytest.raises(DayLoadError) as exc_info:
        import_day(day, load_day, save)

    assert exc_info.value.day == day
    assert exc_info.value.offset == 1
    save.assert_not_called()


def test_missing_cursor_raises_day_error(monkeypatch):
    day = date(2023, 1, 3)
    pages = {0: _page(_row("SBER"), total=None, page_size=None)}
    monkeypatch.setattr(parser, "fetch_page", _fake_fetch(pages))

    with pytest.raises(DayLoadError) as exc_info:
        load_day(day)

    assert exc_info.value.day == day
    assert exc_info.value.offset == 0
    assert "history.cursor" in str(exc_info.value)


def test_zero_total_with_broken_history_raises(monkeypatch):
    day = date(2023, 1, 3)
    pages = {0: _page(total=0, page_size=1, history=False)}
    monkeypatch.setattr(parser, "fetch_page", _fake_fetch(pages))

    with pytest.raises(DayLoadError) as exc_info:
        load_day(day)

    assert exc_info.value.day == day
    assert "history" in str(exc_info.value)


def test_zero_total_no_trades(monkeypatch):
    day = date(2023, 1, 3)
    pages = {0: _page(_row("SBER"), total=0, page_size=1)}  # TOTAL=0, history есть
    monkeypatch.setattr(parser, "fetch_page", _fake_fetch(pages))
    save = Mock()

    loaded, saved = import_day(day, load_day, save)

    assert loaded.source_count == 0
    assert loaded.rows == ()
    assert saved == 0
    save.assert_not_called()


def test_raw_count_mismatch_raises_before_filters(monkeypatch):
    day = date(2023, 1, 3)
    pages = {
        0: _page(_row("SBER"), total=3, page_size=1),
        1: _page(_row("GAZP"), total=None, page_size=None),
        2: _page(total=None, page_size=None),  # пустая history: исходных 2, TOTAL=3
    }
    monkeypatch.setattr(parser, "fetch_page", _fake_fetch(pages))

    with pytest.raises(DayLoadError) as exc_info:
        load_day(day)

    assert exc_info.value.day == day
    assert "получено строк 2, а TOTAL=3" in str(exc_info.value)


def test_fractional_numtrades_is_data_error(monkeypatch):
    day = date(2023, 1, 3)
    pages = {0: _page(_row(numtrades="3.9"), total=1, page_size=100)}
    monkeypatch.setattr(parser, "fetch_page", _fake_fetch(pages))

    with pytest.raises(DayLoadError):
        load_day(day)


def test_zero_numtrades_skipped(monkeypatch):
    day = date(2023, 1, 3)
    pages = {0: _page(_row(numtrades="0"), total=1, page_size=100)}
    monkeypatch.setattr(parser, "fetch_page", _fake_fetch(pages))
    save = Mock()

    loaded, saved = import_day(day, load_day, save)

    assert loaded.source_count == 1
    assert loaded.rows == ()
    assert saved == 0
    save.assert_not_called()


def test_empty_value_raises_before_db(monkeypatch):
    day = date(2023, 1, 3)
    pages = {0: _page(_row(value=""), total=1, page_size=100)}
    monkeypatch.setattr(parser, "fetch_page", _fake_fetch(pages))
    save = Mock()

    with pytest.raises(DayLoadError):
        import_day(day, load_day, save)

    save.assert_not_called()


def test_missing_secid_raises_day_error(monkeypatch):
    day = date(2023, 1, 3)
    pages = {0: _page(_row(secid=""), total=1, page_size=100)}
    monkeypatch.setattr(parser, "fetch_page", _fake_fetch(pages))

    with pytest.raises(DayLoadError) as exc_info:
        load_day(day)

    assert "SECID" in str(exc_info.value)