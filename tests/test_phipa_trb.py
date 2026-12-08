import copy
import json
from datetime import datetime
from os.path import dirname, join
from unittest.mock import MagicMock

import pytest
from city_scrapers_core.constants import BOARD, CANCELLED, PASSED, TENTATIVE
from city_scrapers_core.utils import file_response
from freezegun import freeze_time
from scrapy import Request, signals
from scrapy.http import TextResponse
from scrapy.settings import Settings
from scrapy.spidermiddlewares.httperror import HttpError
from twisted.python.failure import Failure

from city_scrapers.spiders.phipa_trb import PhipaTrbSpider

FILES_DIR = join(dirname(__file__), "files")
CALENDAR_URL = "https://www.googleapis.com/calendar/v3/calendars/taxreviewboard@gmail.com/events?key=test&singleEvents=true&orderBy=startTime&maxResults=2500&timeMin=2021-02-02T00:00:00Z&timeMax=2025-02-02T00:00:00Z"  # noqa
AGENDAS_URL = "https://www.phila.gov/documents/tax-review-board-agendas/"
VIDEO_URL = (
    "https://www.youtube.com/playlist?list=PL3PO7BmRkHlisZLB4SXeHH18313DuWSJd"  # noqa
)
SOURCE_URL = (
    "https://www.phila.gov/the-latest/all-events/?category=Tax%20Review%20Board"
)
ZOOM_TEXT = (
    "Melissa Andre is inviting you to a scheduled Zoom meeting.\n\n"
    "Join Zoom Meeting\n"
    "https://us02web.zoom.us/j/89958841767?pwd=I8RLkpb0hyCnULAaNbOBB1ZE03C8W5.1\n\n"
    "Meeting ID: 899 5884 1767\n"
)


def calendar_response(payload):
    return TextResponse(
        url=CALENDAR_URL, body=json.dumps(payload).encode(), encoding="utf-8"
    )


@pytest.fixture(scope="module")
def calendar_payload():
    with open(join(FILES_DIR, "phipa_trb.json"), encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(scope="module")
def agendas():
    response = file_response(join(FILES_DIR, "phipa_trb_agendas.html"), url=AGENDAS_URL)
    return PhipaTrbSpider()._agenda_index(response)


@pytest.fixture(scope="module")
def items(agendas):
    """Every hearing in the Dec 2023 - Feb 2024 calendar fixture, with the
    agendas from the live agenda page attached."""
    response = file_response(join(FILES_DIR, "phipa_trb.json"), url=CALENDAR_URL)
    with freeze_time("2024-02-02"):
        return list(PhipaTrbSpider().parse(response, agendas=agendas))


@pytest.fixture(scope="module")
def master_item(items):
    """A Master hearing that has passed. Agendas never cover these."""
    return next(m for m in items if m["start"] == datetime(2023, 12, 8, 9, 0))


@pytest.fixture(scope="module")
def board_item(items):
    """A full Board hearing that has passed, with its own agenda posted."""
    return next(m for m in items if m["start"] == datetime(2023, 12, 7, 14, 0))


@pytest.fixture(scope="module")
def upcoming_board_item(items):
    """A full Board hearing that hasn't happened yet, with its agenda posted."""
    return next(m for m in items if m["start"] == datetime(2024, 2, 27, 14, 0))


def current_item(base, summary, start, end, **overrides):
    """A calendar event shaped like the ones the board posts now: no
    location field, Zoom details only in the description."""
    item = copy.deepcopy(base)
    item.pop("location", None)
    item.update(
        summary=summary,
        description=ZOOM_TEXT,
        start={"dateTime": start, "timeZone": "America/New_York"},
        end={"dateTime": end, "timeZone": "America/New_York"},
    )
    item.update(overrides)
    return item


@pytest.fixture(scope="module")
def current_items(calendar_payload, agendas):
    """Hearings from Dec 2026 as the calendar lists them now. Dec 3 has a
    Departmental hearing in the morning and the L&I Board hearing in the
    afternoon, and the agenda page has "L&I – December 3, 2026"."""
    base = calendar_payload["items"][0]
    payload = {
        "items": [
            current_item(
                base,
                "Water Revenue Departmental Hearing",
                "2026-12-03T09:00:00-05:00",
                "2026-12-03T11:00:00-05:00",
            ),
            current_item(
                base,
                "L&I Board Hearing",
                "2026-12-03T14:00:00-05:00",
                "2026-12-03T16:00:00-05:00",
            ),
            current_item(
                base,
                "L&I Department Hearing ",
                "2026-12-07T09:00:00-05:00",
                "2026-12-07T11:00:00-05:00",
                description="<p>Join Zoom Meeting<br>"
                '<a href="https://us02web.zoom.us/j/111">'
                "https://us02web.zoom.us/j/111</a></p>",
            ),
            current_item(
                base,
                "Refuse Department Hearing",
                "2026-12-09T13:00:00-05:00",
                "2026-12-09T15:00:00-05:00",
                status="cancelled",
                description="",
            ),
        ]
    }
    with freeze_time("2026-12-05"):
        return list(PhipaTrbSpider().parse(calendar_response(payload), agendas=agendas))


def test_count(items):
    # 62 calendar events, minus the 2 code violation and camera hearings.
    assert len(items) == 60


def test_other_agency_hearings_skipped(items):
    """The fixture's "SPEED/RED LIGHT CAMERA HEARINGS" and "TOBACCO HEARINGS /
    CODE VIOLATION HEARINGS" are Office of Administrative Review hearings."""
    titles = {item["title"] for item in items}
    assert "SPEED/RED LIGHT CAMERA HEARINGS" not in titles
    assert "TOBACCO HEARINGS / CODE VIOLATION HEARINGS" not in titles


def test_other_agency_hearings_skipped_current_titles(calendar_payload, caplog):
    # The skip is logged at INFO, below caplog's default WARNING level.
    caplog.set_level("INFO")
    base = calendar_payload["items"][0]
    payload = {
        "items": [
            current_item(
                base,
                "CODE VIOLATION HEARINGS",
                "2025-12-02T09:00:00-05:00",
                "2025-12-02T11:00:00-05:00",
            ),
            current_item(
                base,
                "SPEED/RED LIGHT CAMERA HEARINGS",
                "2025-08-20T09:00:00-04:00",
                "2025-08-20T11:00:00-04:00",
            ),
            current_item(
                base,
                "L&I Board Hearing",
                "2026-12-03T14:00:00-05:00",
                "2026-12-03T16:00:00-05:00",
            ),
        ]
    }
    with freeze_time("2026-12-05"):
        meetings = list(PhipaTrbSpider().parse(calendar_response(payload)))
    assert [m["title"] for m in meetings] == ["L&I Board Hearing"]
    assert "Skipped 2 code violation and camera hearings" in caplog.text


def test_ids_unique(items):
    assert len({item["id"] for item in items}) == len(items)


def test_title(master_item, board_item):
    assert master_item["title"] == "WATER REVENUE MASTER HEARINGS"
    assert board_item["title"] == "FULL BOARD L&I HEARINGS"


def test_title_whitespace_trimmed(current_items):
    assert current_items[2]["title"] == "L&I Department Hearing"


def test_description(master_item):
    assert master_item["description"].startswith(
        "Melissa Andre is inviting you to a scheduled Zoom meeting.\n\n"
        "Join Zoom Meeting\n\n"
        "https://us02web.zoom.us/j/88320834881?pwd=WFA3eG9hUGVVMEhyZWluYlNZbElhUT09\n\n"
        "Meeting ID: 883 2083 4881\n\n"
        "Passcode: 040668\n\n"
    )
    assert "\n\n\n" not in master_item["description"]
    assert master_item["description"].endswith(
        "Find your local number: https://us02web.zoom.us/u/kcwcXK28Kw"
    )


def test_html_description_is_text(current_items):
    assert current_items[2]["description"] == (
        "Join Zoom Meeting\n\nhttps://us02web.zoom.us/j/111"
    )


def test_empty_description_says_how_to_attend(current_items):
    """The location is "Virtual", so an event without a description still
    gets a sentence on how to attend (manager note, 2026-03-17)."""
    assert current_items[3]["description"] == (
        "Hearings are held online. See the hearing agenda or "
        "https://www.phila.gov/departments/tax-review-board/ for how to attend."
    )


def test_classification(items):
    assert all(item["classification"] == BOARD for item in items)


def test_start(master_item, board_item):
    assert master_item["start"] == datetime(2023, 12, 8, 9, 0)
    assert board_item["start"] == datetime(2023, 12, 7, 14, 0)


def test_end(master_item, board_item):
    assert master_item["end"] == datetime(2023, 12, 8, 11, 0)
    assert board_item["end"] == datetime(2023, 12, 7, 16, 0)


def test_all_day_and_time_notes(master_item):
    assert master_item["all_day"] is False
    assert master_item["time_notes"] == ""


def test_id(master_item, board_item):
    # Same ids the spider published before this fix.
    assert master_item["id"] == "phipa_trb/202312080900/x/water_revenue_master_hearings"
    assert board_item["id"] == "phipa_trb/202312071400/x/full_board_l_i_hearings"


def test_status(master_item, upcoming_board_item):
    assert master_item["status"] == PASSED
    assert upcoming_board_item["status"] == TENTATIVE


def test_cancelled_status(current_items):
    assert current_items[3]["status"] == CANCELLED


def test_location(items):
    assert all(item["location"] == {"name": "Virtual", "address": ""} for item in items)


def test_source(items):
    assert all(item["source"] == SOURCE_URL for item in items)


def test_board_links(board_item, upcoming_board_item):
    assert board_item["links"] == [
        {
            "title": "Tax Review Board agenda: L&I – December 7, 2023",
            "href": "https://www.phila.gov/media/20231129165610/TRB-agenda-20231207-LI.pdf",  # noqa
        },
        {
            "title": "Zoom Link",
            "href": "https://us02web.zoom.us/j/88397207118?pwd=Nm9HVzRtczB2Vk12YkFFWitjbEhSUT09",  # noqa
        },
        {"title": "Video", "href": VIDEO_URL},
    ]
    assert upcoming_board_item["links"][0] == {
        "title": "Tax Review Board agenda: Water Department – February 27, 2024",
        "href": "https://www.phila.gov/media/20240130131907/TRB-agenda-20240227-water-dept.pdf",  # noqa
    }


def test_master_links(master_item):
    assert master_item["links"] == [
        {
            "title": "Zoom Link",
            "href": "https://us02web.zoom.us/j/88320834881?pwd=WFA3eG9hUGVVMEhyZWluYlNZbElhUT09",  # noqa
        },
        {"title": "Video", "href": VIDEO_URL},
    ]


def test_every_meeting_links_the_recordings(items):
    assert all(
        item["links"][-1] == {"title": "Video", "href": VIDEO_URL} for item in items
    )


def test_agendas_only_on_board_hearings(items):
    for item in items:
        has_agenda = any("agenda" in link["title"].lower() for link in item["links"])
        if "BOARD" not in item["title"]:
            assert not has_agenda, item["title"]


def test_board_hearing_without_agenda(items):
    """Jan 18, 2024 has a Board hearing but no agenda on the page."""
    item = next(m for m in items if m["start"] == datetime(2024, 1, 18, 14, 0))
    assert [link["title"] for link in item["links"]] == ["Zoom Link", "Video"]


def test_agenda_index(agendas):
    from datetime import date

    assert len(agendas) == 195
    assert agendas[date(2026, 12, 3)] == [
        {
            "title": "Tax Review Board agenda: L&I – December 3, 2026",
            "href": "https://www.phila.gov/media/20261130154152/trb-agenda-li-2026-12-03.pdf",  # noqa
        }
    ]


def test_event_without_location(current_items):
    """Current events have no "location" key, which used to raise
    KeyError: 'location'. The Zoom link now comes from the description."""
    assert len(current_items) == 4
    assert current_items[0]["links"] == [
        {
            "title": "Zoom Link",
            "href": "https://us02web.zoom.us/j/89958841767?pwd=I8RLkpb0hyCnULAaNbOBB1ZE03C8W5.1",  # noqa
        },
        {"title": "Video", "href": VIDEO_URL},
    ]
    assert current_items[2]["links"] == [
        {"title": "Zoom Link", "href": "https://us02web.zoom.us/j/111"},
        {"title": "Video", "href": VIDEO_URL},
    ]


def test_agenda_goes_to_board_not_departmental(current_items):
    departmental, board = current_items[0], current_items[1]
    assert all("agenda" not in link["title"] for link in departmental["links"])
    assert board["links"][0] == {
        "title": "Tax Review Board agenda: L&I – December 3, 2026",
        "href": "https://www.phila.gov/media/20261130154152/trb-agenda-li-2026-12-03.pdf",  # noqa
    }


def test_two_board_hearings_share_no_agenda(calendar_payload, agendas, caplog):
    """caplog is pytest's built-in fixture that captures log records, so the
    test can check the spider warned instead of guessing which hearing the
    agenda belongs to."""
    base = calendar_payload["items"][0]
    payload = {
        "items": [
            current_item(
                base,
                "L&I Board Hearing",
                "2026-12-03T14:00:00-05:00",
                "2026-12-03T16:00:00-05:00",
            ),
            current_item(
                base,
                "Water Revenue Board Hearing",
                "2026-12-03T16:00:00-05:00",
                "2026-12-03T17:00:00-05:00",
            ),
        ]
    }
    with freeze_time("2026-12-05"):
        meetings = list(
            PhipaTrbSpider().parse(calendar_response(payload), agendas=agendas)
        )
    assert all(
        [link["title"] for link in m["links"]] == ["Zoom Link", "Video"]
        for m in meetings
    )
    assert "2 Board hearings on 2026-12-03" in caplog.text


def test_departmental_title_with_board_is_not_a_board_hearing(
    calendar_payload, agendas, caplog
):
    """On Apr 21, 2026 the calendar has "TAX REVIEW BOARD WATER (PWD)
    DEPARTMENTAL HEARINGS" beside the Board hearing. Only the Board hearing
    counts, so the date's agenda still attaches and nothing is logged."""
    base = calendar_payload["items"][0]
    payload = {
        "items": [
            current_item(
                base,
                "TAX REVIEW BOARD WATER (PWD) DEPARTMENTAL HEARINGS",
                "2026-12-03T14:00:00-05:00",
                "2026-12-03T16:00:00-05:00",
            ),
            current_item(
                base,
                "L&I Board Hearing",
                "2026-12-03T14:00:00-05:00",
                "2026-12-03T16:00:00-05:00",
            ),
        ]
    }
    with freeze_time("2026-12-05"):
        departmental, board = PhipaTrbSpider().parse(
            calendar_response(payload), agendas=agendas
        )
    assert [link["title"] for link in departmental["links"]] == ["Zoom Link", "Video"]
    assert board["links"][0]["title"] == (
        "Tax Review Board agenda: L&I – December 3, 2026"
    )
    assert "Board hearings on" not in caplog.text


def test_duplicate_entries_keep_latest(calendar_payload):
    """The calendar sometimes lists one hearing twice (same title, time and
    Zoom link). Only the most recently updated copy is kept."""
    base = calendar_payload["items"][0]
    older = current_item(
        base,
        "WATER REVENUE DEPARTMENTAL HEARINGS",
        "2026-04-15T09:00:00-04:00",
        "2026-04-15T11:00:00-04:00",
        updated="2026-03-24T18:28:12.000Z",
        description="old copy",
    )
    newer = dict(older, updated="2026-04-15T13:06:29.000Z", description="new copy")
    for order in ([older, newer], [newer, older]):
        with freeze_time("2026-12-05"):
            meetings = list(PhipaTrbSpider().parse(calendar_response({"items": order})))
        assert len(meetings) == 1
        assert meetings[0]["description"] == "new copy"


def test_empty_calendar_logs(caplog):
    meetings = list(PhipaTrbSpider().parse(calendar_response({"items": []})))
    assert meetings == []
    assert "No calendar events found" in caplog.text


def test_api_error_logs(caplog):
    spider = PhipaTrbSpider()
    payload = {"error": {"code": 400, "message": "API key not valid."}}
    assert list(spider.parse(calendar_response(payload))) == []
    assert "Google Calendar API error" in caplog.text
    assert spider._failed_requests == 1


def spider_with_key():
    spider = PhipaTrbSpider()
    spider.settings = Settings(values={"GOOGLE_CLOUD_API_KEY": "test"})
    return spider


def test_missing_api_key_raises():
    spider = PhipaTrbSpider()
    spider.settings = Settings()
    with pytest.raises(ValueError):
        next(spider.start_requests())


def test_requests():
    """The agenda page is requested first; its callback requests the
    calendar from 3 years back to 1 year ahead."""
    spider = spider_with_key()
    agenda_request = next(spider.start_requests())
    assert agenda_request.url == AGENDAS_URL
    assert agenda_request.errback == spider._agendas_failed

    response = file_response(join(FILES_DIR, "phipa_trb_agendas.html"), url=AGENDAS_URL)
    with freeze_time("2026-12-07"):
        calendar_request = next(spider._parse_agendas(response))
    assert calendar_request.url == (
        "https://www.googleapis.com/calendar/v3/calendars/taxreviewboard@gmail.com/events?key=test&singleEvents=true&orderBy=startTime&maxResults=2500"  # noqa
        "&timeMin=2023-12-07T00:00:00Z&timeMax=2027-12-07T00:00:00Z"
    )
    assert calendar_request.callback == spider.parse
    assert len(calendar_request.cb_kwargs["agendas"]) == 195


def test_agenda_page_failure_still_requests_calendar():
    spider = spider_with_key()
    failure = MagicMock()
    with freeze_time("2026-12-07"):
        calendar_request = next(spider._agendas_failed(failure))
    assert calendar_request.callback == spider.parse
    assert calendar_request.cb_kwargs == {"agendas": {}}
    assert spider._failed_requests == 1


def closed_spider(failed_requests, meetings_parsed):
    spider = PhipaTrbSpider()
    spider.crawler = MagicMock()
    spider._failed_requests = failed_requests
    spider._meetings_parsed = meetings_parsed
    spider._on_spider_closed(spider, "finished")
    return spider


def error_signals(spider):
    return [
        call
        for call in spider.crawler.signals.send_catch_log.call_args_list
        if call.kwargs.get("signal") is signals.spider_error
    ]


def test_blocked_run_reports_one_error():
    spider = closed_spider(failed_requests=2, meetings_parsed=0)
    sent = error_signals(spider)
    assert len(sent) == 1
    assert "2 failed request(s), no meetings parsed" in str(
        sent[0].kwargs["failure"].value
    )
    spider.crawler.stats.inc_value.assert_called_once_with(
        "spider_exceptions/PhipaTrbSourceError", spider=spider
    )


def test_good_run_reports_no_error():
    spider = closed_spider(failed_requests=0, meetings_parsed=60)
    assert error_signals(spider) == []


def test_retries_blocked_requests():
    settings = PhipaTrbSpider.custom_settings
    assert 403 in settings["RETRY_HTTP_CODES"]
    assert 429 in settings["RETRY_HTTP_CODES"]
    assert settings["RETRY_TIMES"] == 3


def test_failed_request_warning_hides_api_key(caplog):
    """After retries run out, the warning names the URL without its key,
    and the status code."""
    request = Request(CALENDAR_URL)
    response = TextResponse(url=CALENDAR_URL, status=403, request=request)
    failure = Failure(HttpError(response))
    failure.request = request
    spider = PhipaTrbSpider()
    spider._request_failed(failure)
    assert spider._failed_requests == 1
    assert "(status 403): HttpError" in caplog.text
    assert "key=test" not in caplog.text
