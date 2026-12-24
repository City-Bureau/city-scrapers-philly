from datetime import datetime
from os.path import dirname, join
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from city_scrapers_core.constants import PASSED, TENTATIVE
from city_scrapers_core.utils import file_response
from freezegun import freeze_time
from scrapy.http import HtmlResponse, Request, Response

from city_scrapers.spiders.phipa_city_commissioner import (
    PhipaCityCommissionerSourceError,
    PhipaCityCommissionerSpider,
)

FROZEN_TIME = "2026-12-08"
SOURCE = "https://vote.phila.gov/resources-data/commissioner-meetings/commissioner-meetings/"  # noqa
FILES = join(dirname(__file__), "files")
AGENDA_FILES = {
    "https://vote.phila.gov/media/Agenda_for_11_23_26.pdf": "phipa_city_commissioner_agenda.pdf",  # noqa
    "https://vote.phila.gov/media/Agenda_for_03_17_26.pdf": "phipa_city_commissioner_agenda_city_hall.pdf",  # noqa
}
TBD = {"name": "TBD", "address": ""}
VIDEO = {
    "href": "https://www.youtube.com/@philadelphiacitycommissioners/streams",
    "title": "YouTube Live Page",
}
TIME_NOTES_TBD = "Start time not available; please check the meeting agenda."
GOOD_AGENDA = "November 23, 2026 – 12:00 P.M.\nCity Hall\n1400 JFK Blvd.\n"


def _agenda(filename):
    with open(join(FILES, filename), "rb") as f:
        return f.read()


@pytest.fixture(scope="module")
def agenda_requests():
    listing = file_response(join(FILES, "phipa_city_commissioner.html"), url=SOURCE)
    with freeze_time(FROZEN_TIME):
        return list(PhipaCityCommissionerSpider().parse(listing))


@pytest.fixture(scope="module")
def parsed_items():
    listing = file_response(join(FILES, "phipa_city_commissioner.html"), url=SOURCE)
    spider = PhipaCityCommissionerSpider()
    items = []
    with freeze_time(FROZEN_TIME):
        for result in spider.parse(listing):
            if not isinstance(result, Request):
                items.append(result)
            elif result.url in AGENDA_FILES:
                agenda = Response(result.url, body=_agenda(AGENDA_FILES[result.url]))
                items.extend(spider._parse_agenda(agenda, **result.cb_kwargs))
            else:
                failure = SimpleNamespace(request=result, value="boom")
                items.extend(spider._agenda_failed(failure))
    return items


def _item(items, listed):
    return next(item for item in items if item["start"].date() == listed.date())


@pytest.fixture(scope="module")
def roosevelt_item(parsed_items):
    return _item(parsed_items, datetime(2026, 11, 23))


@pytest.fixture(scope="module")
def city_hall_item(parsed_items):
    return _item(parsed_items, datetime(2026, 3, 18))


@pytest.fixture(scope="module")
def failed_item(parsed_items):
    return _item(parsed_items, datetime(2026, 11, 17))


def test_count(parsed_items):
    assert len(parsed_items) == 45


def test_agenda_requests(agenda_requests):
    assert all(isinstance(r, Request) for r in agenda_requests)
    assert agenda_requests[0].url == (
        "https://vote.phila.gov/media/Agenda_for_11_23_26.pdf"
    )


def test_amended_agenda_preferred(agenda_requests):
    request = next(
        r
        for r in agenda_requests
        if r.cb_kwargs["meeting"]["start"].date() == datetime(2026, 10, 21).date()
    )
    assert request.url == "https://vote.phila.gov/media/Agenda_for_10_21_26_Amended.pdf"


def test_start(roosevelt_item, city_hall_item):
    assert roosevelt_item["start"] == datetime(2026, 11, 23, 12, 0)
    assert city_hall_item["start"] == datetime(2026, 3, 18, 11, 0)


def test_start_fallback(failed_item):
    assert failed_item["start"] == datetime(2026, 11, 17, 0, 0)


def test_time_notes(roosevelt_item, failed_item):
    assert roosevelt_item["time_notes"] == ""
    assert failed_item["time_notes"] == TIME_NOTES_TBD


def test_id(roosevelt_item, failed_item):
    assert (
        roosevelt_item["id"]
        == "phipa_city_commissioner/202611231100/x/city_commissioners_board_meetings"
    )
    assert (
        failed_item["id"]
        == "phipa_city_commissioner/202611171100/x/city_commissioners_board_meetings"
    )


@freeze_time(FROZEN_TIME)
def test_id_does_not_depend_on_agenda_time():
    spider = PhipaCityCommissionerSpider()
    agenda = _agenda_response(_agenda("phipa_city_commissioner_agenda.pdf"))
    (parsed,) = spider._parse_agenda(agenda, _meeting("11-23-26"))
    (unreadable,) = spider._parse_agenda(
        _agenda_response(b"not a pdf"), _meeting("11-23-26")
    )
    assert parsed["start"] != unreadable["start"]
    assert parsed["id"] == unreadable["id"]


def test_status(roosevelt_item, city_hall_item):
    assert roosevelt_item["status"] == PASSED
    assert city_hall_item["status"] == PASSED


def test_location(roosevelt_item, city_hall_item):
    assert roosevelt_item["location"] == {
        "name": "Philadelphia City Commissioners",
        "address": "11311 Roosevelt Blvd., Philadelphia, PA 19154",
    }
    assert city_hall_item["location"] == {
        "name": "City Hall, Room 653",
        "address": "1400 John F. Kennedy Blvd., Philadelphia, PA 19107",
    }


def test_location_fallback(failed_item):
    assert failed_item["location"] == TBD


@freeze_time(FROZEN_TIME)
def test_location_without_date_line():
    spider = PhipaCityCommissionerSpider()
    spider._pdf_text = lambda body: (
        "Public Meeting Agenda:\n"
        "City Hall, Room 653 1400\n"
        "John F. Kennedy Blvd.\n"
        "Philadelphia, PA 19107\n"
        "I. Call to Order\n"
    )
    (item,) = spider._parse_agenda(_agenda_response(b""), _meeting("11-23-26"))
    assert item["start"] == datetime(2026, 11, 23, 0, 0)
    assert item["location"] == {
        "name": "City Hall, Room 653",
        "address": "1400 John F. Kennedy Blvd., Philadelphia, PA 19107",
    }


def test_links(roosevelt_item, city_hall_item):
    assert roosevelt_item["links"] == [
        {
            "href": "https://vote.phila.gov/media/Agenda_for_11_23_26.pdf",
            "title": "Agenda",
        },
        VIDEO,
    ]
    assert city_hall_item["links"] == [
        {
            "href": "https://vote.phila.gov/media/Agenda_for_03_17_26.pdf",
            "title": "Agenda",
        },
        {
            "href": "https://vote.phila.gov/media/031826_MeetingTranscript.pdf",
            "title": "Transcript",
        },
        VIDEO,
    ]


def _listing(rows):
    return HtmlResponse(
        url=SOURCE,
        body=f"<table>{rows}</table>".encode("utf-8"),
        encoding="utf-8",
    )


def _meeting(listed):
    """A meeting as parse() builds it, for a listed date like "11-23-26"."""
    row = f"<tr><td>Date: {listed} <a href='/media/a.pdf'>Agenda</a></td></tr>"
    (request,) = PhipaCityCommissionerSpider().parse(_listing(row))
    return request.cb_kwargs["meeting"]


@freeze_time(FROZEN_TIME)
def test_no_agenda_link():
    (item,) = PhipaCityCommissionerSpider().parse(
        _listing("<tr><td>Date: 01-14-27</td></tr>")
    )
    assert item["start"] == datetime(2027, 1, 14, 0, 0)
    assert item["links"] == [VIDEO]
    assert item["location"] == TBD
    assert item["time_notes"] == TIME_NOTES_TBD
    assert item["status"] == TENTATIVE


def _spider_with_crawler():
    spider = PhipaCityCommissionerSpider()
    spider.crawler = MagicMock()
    return spider


def _reported(spider):
    calls = spider.crawler.signals.send_catch_log.call_args_list
    return [call.kwargs["failure"].value for call in calls]


def _agenda_response(body):
    return Response(url="https://vote.phila.gov/media/agenda.pdf", body=body)


@freeze_time(FROZEN_TIME)
def test_healthy_run_is_not_reported():
    spider = _spider_with_crawler()
    list(spider.parse(_listing("<tr><td>Date: 11-23-26</td></tr>")))
    agenda = _agenda_response(_agenda("phipa_city_commissioner_agenda.pdf"))
    list(spider._parse_agenda(agenda, _meeting("11-23-26")))
    spider._on_spider_closed(spider, "finished")
    assert _reported(spider) == []


def test_no_listing_dates_is_reported():
    spider = _spider_with_crawler()
    assert list(spider.parse(_listing("<tr><td>Upcoming meetings</td></tr>"))) == []
    spider._on_spider_closed(spider, "finished")
    errors = _reported(spider)
    assert len(errors) == 1
    assert isinstance(errors[0], PhipaCityCommissionerSourceError)
    assert str(errors[0]) == (
        "phipa_city_commissioner: no meeting dates found on the meetings page "
        "(finish_reason=finished)"
    )
    spider.crawler.stats.inc_value.assert_called_once_with(
        "spider_exceptions/PhipaCityCommissionerSourceError", spider=spider
    )


def test_failed_listing_request_is_reported():
    spider = _spider_with_crawler()
    spider._listing_failed(SimpleNamespace(request=Request(SOURCE), value="boom"))
    spider._on_spider_closed(spider, "finished")
    errors = _reported(spider)
    assert len(errors) == 1
    assert str(errors[0]) == (
        "phipa_city_commissioner: meetings page request failed "
        "(finish_reason=finished)"
    )


@freeze_time(FROZEN_TIME)
def test_rows_without_a_date_are_skipped():
    spider = _spider_with_crawler()
    items = list(
        spider.parse(
            _listing(
                "<tr><td></td></tr>"
                "<tr><td>Date: TBD <a href='/media/a.pdf'>Agenda</a></td></tr>"
                "<tr><td>Date: 01-14-27</td></tr>"
            )
        )
    )
    assert [item["start"] for item in items] == [datetime(2027, 1, 14, 0, 0)]
    spider._on_spider_closed(spider, "finished")
    assert _reported(spider) == []


@freeze_time(FROZEN_TIME)
def test_agenda_problems_are_only_logged(caplog):
    spider = _spider_with_crawler()
    unreadable = next(
        spider._parse_agenda(_agenda_response(b"not a pdf"), _meeting("11-23-26"))
    )
    spider._pdf_text = lambda body: "Public Meeting Agenda"
    no_time = next(spider._parse_agenda(_agenda_response(b""), _meeting("11-17-26")))
    spider._pdf_text = lambda body: "November 13, 2026 – 6:00 P.M.\nI. Call"
    no_location = next(
        spider._parse_agenda(_agenda_response(b""), _meeting("11-13-26"))
    )
    request = Request(
        "https://vote.phila.gov/media/a.pdf",
        cb_kwargs={"meeting": _meeting("11-11-26")},
    )
    failed = next(spider._agenda_failed(SimpleNamespace(request=request, value="x")))
    (no_link,) = spider.parse(_listing("<tr><td>Date: 01-14-27</td></tr>"))
    spider._on_spider_closed(spider, "finished")
    assert _reported(spider) == []

    for item in [unreadable, no_time, failed, no_link]:
        assert item["start"].time() == datetime.min.time()
        assert item["time_notes"] == TIME_NOTES_TBD
        assert item["location"] == TBD
    assert no_location["start"] == datetime(2026, 11, 13, 18, 0)
    assert no_location["time_notes"] == ""
    assert no_location["location"] == TBD

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(m.startswith("Could not read agenda") for m in warnings)
    assert any(m.startswith("No start time found in agenda") for m in warnings)
    assert any(m.startswith("No location found in agenda") for m in warnings)
    assert any(m.startswith("Could not fetch agenda") for m in warnings)
    assert any(m.startswith("No agenda link for meeting") for m in warnings)


def test_start_requests_uses_base_url():
    spider = PhipaCityCommissionerSpider()
    (request,) = spider.start_requests()
    assert request.url == SOURCE
    assert request.errback == spider._listing_failed


def _run_agendas(spider, *agendas):
    """Run (listed date, agenda text or None if unreadable) pairs."""
    with freeze_time(FROZEN_TIME):
        for listed, text in agendas:
            if text is None:
                spider.__dict__.pop("_pdf_text", None)
                body = b"not a pdf"
            else:
                spider._pdf_text = lambda body, text=text: text
                body = b""
            list(spider._parse_agenda(_agenda_response(body), _meeting(listed)))
    spider._listing_dates = len(agendas)


def test_no_agenda_with_start_time_is_reported():
    spider = _spider_with_crawler()
    _run_agendas(spider, ("11-23-26", None), ("11-17-26", "Public Meeting Agenda"))
    with freeze_time(FROZEN_TIME):
        request = Request(
            "https://vote.phila.gov/media/a.pdf",
            cb_kwargs={"meeting": _meeting("11-13-26")},
        )
        list(spider._agenda_failed(SimpleNamespace(request=request, value="x")))
    spider._on_spider_closed(spider, "finished")
    errors = _reported(spider)
    assert len(errors) == 1
    assert str(errors[0]) == (
        "phipa_city_commissioner: no start time found in any of the 3 agenda(s) "
        "(finish_reason=finished)"
    )


def test_newest_agendas_without_start_time_are_reported():
    spider = _spider_with_crawler()
    _run_agendas(
        spider,
        ("10-01-26", GOOD_AGENDA),
        ("10-08-26", GOOD_AGENDA),
        ("11-04-26", "New layout"),
        ("11-23-26", "New layout"),
        ("11-11-26", None),
    )
    spider._on_spider_closed(spider, "finished")
    errors = _reported(spider)
    assert len(errors) == 1
    assert str(errors[0]) == (
        "phipa_city_commissioner: no start time found in the newest 3 agendas "
        "(2026-11-23, 2026-11-11, 2026-11-04); the agenda layout may have "
        "changed (finish_reason=finished)"
    )


@pytest.mark.parametrize(
    "agendas",
    [
        [("11-04-26", GOOD_AGENDA), ("11-11-26", "New layout"), ("11-23-26", None)],
        [("11-04-26", GOOD_AGENDA), ("11-11-26", "Odd"), ("11-23-26", GOOD_AGENDA)],
        [("11-04-26", GOOD_AGENDA), ("11-23-26", "Odd")],
    ],
    ids=["newest_two_fail", "one_odd_agenda", "fewer_than_recent_agendas"],
)
def test_some_agendas_without_start_time_are_not_reported(agendas):
    spider = _spider_with_crawler()
    _run_agendas(spider, *agendas)
    spider._on_spider_closed(spider, "finished")
    assert _reported(spider) == []


def test_agenda_checks_skipped_when_run_did_not_finish():
    spider = _spider_with_crawler()
    _run_agendas(spider, ("11-23-26", None))
    spider._on_spider_closed(spider, "shutdown")
    assert _reported(spider) == []
