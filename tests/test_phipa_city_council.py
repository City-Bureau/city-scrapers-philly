import logging
from datetime import datetime
from os.path import dirname, join
from unittest.mock import MagicMock

import pytest
from city_scrapers_core.constants import (
    CANCELLED,
    CITY_COUNCIL,
    COMMITTEE,
    PASSED,
    TENTATIVE,
)
from city_scrapers_core.items import Meeting
from city_scrapers_core.utils import file_response
from freezegun import freeze_time
from parsel import Selector
from scrapy import signals
from scrapy.http import HtmlResponse
from twisted.python.failure import Failure

from city_scrapers.spiders.phipa_city_council import (
    PhipaCityCouncilSourceError,
    PhipaCityCouncilSpider,
)

CALENDAR_URL = "https://phila.legistar.com/Calendar.aspx"
DETAIL_URL = "https://phila.legistar.com/MeetingDetail.aspx?ID={id}&GUID=G{id}&Options=info|&Search="  # noqa
DOC_URL = "https://phila.legistar.com/View.ashx?M={m}&ID={id}&GUID=G{id}"
CITY_HALL = {
    "name": "Room 400, City Hall",
    "address": "1400 John F Kennedy Blvd, Philadelphia, PA 19107",
}
FIXTURE = join(dirname(__file__), "files", "phipa_city_council.html")


def run(spider, response):
    """Run the spider's Legistar page callback, returning (meetings, requests)."""
    with freeze_time("2026-11-30"):
        results = list(spider._parse_legistar_events_page(response))
    meetings = [r for r in results if isinstance(r, Meeting)]
    requests = [r for r in results if not isinstance(r, Meeting)]
    return meetings, requests


@pytest.fixture(scope="module")
def spider():
    with freeze_time("2026-11-30"):
        return PhipaCityCouncilSpider()


@pytest.fixture(scope="module")
def parsed(spider):
    # The 2026 calendar view, as LegistarSpider requests it (first page).
    response = file_response(FIXTURE, url=CALENDAR_URL)
    return run(spider, response)


@pytest.fixture(scope="module")
def parsed_items(parsed):
    return {item["source"]: item for item in parsed[0]}


def by_id(parsed_items, legistar_id):
    return next(i for s, i in parsed_items.items() if f"ID={legistar_id}&" in s)


# Small calendar tables for location, cancellation and duplicate shapes that
# the 2026 page doesn't have. They reuse the fixture's real header row and
# the same cell markup as its data rows.
@pytest.fixture(scope="module")
def header_row():
    table = Selector(text=open(FIXTURE).read()).css("table.rgMasterTable")[0]
    return table.xpath(".//tr[th[starts-with(@class, 'rgHeader')]]").get()


def doc_cell(m, legistar_id, label):
    if not label:
        return '<td><font size="2"><a class="extraFileNotAvailableLink"><font>Not available</font></a></font></td>'  # noqa
    href = DOC_URL.format(m=m, id=legistar_id).replace("&", "&amp;")
    return f'<td><font size="2"><a href="{href}" target="_blank"><font>{label}</font></a></font></td>'  # noqa


def row(legistar_id, name, date, time, location, agenda="Agenda", minutes=None):
    ical = DOC_URL.format(m="IC", id=legistar_id).replace("&", "&amp;")
    detail = DETAIL_URL.format(id=legistar_id).replace("&", "&amp;")
    return (
        '<tr class="rgRow">'
        f'<td><font size="2"><a><font color="Black">{name}</font></a></font></td>'
        f'<td class="rgSorted"><font size="2">{date}</font></td>'
        f'<td><font size="2"><a href="{ical}"><img alt="Export to iCalendar"></a></font></td>'  # noqa
        f'<td><font size="2"><span><font>{time}</font></span></font></td>'
        f'<td><font size="2">{location}<br><em></em></font></td>'
        f'<td><font size="2"><a href="{detail}"><font>Meeting&nbsp;details</font></a></font></td>'  # noqa
        + doc_cell("E1", legistar_id, None)
        + doc_cell("A", legistar_id, agenda)
        + doc_cell("AADA", legistar_id, None)
        + doc_cell("PA", legistar_id, None)
        + doc_cell("M", legistar_id, minutes)
        + doc_cell("MADA", legistar_id, "Accessible Minutes" if minutes else None)
        + doc_cell("E2", legistar_id, None)
        + "</tr>"
    )


def snippet_response(header_row, *rows):
    body = (
        '<html><body><input name="__VIEWSTATE" value="x">'
        f'<table class="rgMasterTable"><thead>{header_row}</thead>'
        f'<tbody>{"".join(rows)}</tbody></table></body></html>'
    )
    return HtmlResponse(url=CALENDAR_URL, body=body.encode(), encoding="utf-8")


@pytest.fixture(scope="module")
def snippet_items(header_row):
    response = snippet_response(
        header_row,
        row(
            1001,
            "Committee on Finance",
            "6/5/2024",
            "10:00 AM",
            "Independence Visitor's Center, 599 Market Street, Philadelphia, PA, 19106",
        ),
        row(
            1002,
            "Committee on Public Safety",
            "5/1/2025",
            "6:00 PM",
            "4250 Wissahickon  Aveune, Sixth Man Center Philadelphia, PA 19129",
        ),
        row(
            1003,
            "Committee on Education",
            "3/2/2025",
            "10:00 AM",
            "The MET Philadelphia, 858 N. Broad Street",
        ),
        row(
            1004,
            "Committee of the Whole",
            "5/30/2024",
            "9:00 AM",
            "Room 400 THIS MEETING HAS BEEN CANCELED",
            agenda="CANCELLATIONWhole5-30-2024",
        ),
        row(1005, "CITY COUNCIL", "1/9/2025", "10:00 AM", "", minutes="Minutes"),
        # Two hearings at the same time with different agendas; the later
        # Legistar ID is listed first, as on the real calendar.
        row(1201, "Committee of the Whole", "11/26/2024", "10:00 AM", "Room 400"),
        row(1200, "Committee of the Whole", "11/26/2024", "10:00 AM", "Room 400"),
    )
    meetings, _ = run(PhipaCityCouncilSpider(), response)
    return {item["source"]: item for item in meetings}


# 2026 calendar fixture


def test_count(parsed):
    # Every one of the page's 100 rows is parsed. A plain LegistarSpider
    # parses 0 here because of the iCalendar header (" ").
    assert len(parsed[0]) == 100


def test_next_page_request_has_errback(parsed, spider):
    requests = parsed[1]
    assert len(requests) == 1
    assert requests[0].errback == spider._handle_error


def test_meeting(parsed_items):
    item = by_id(parsed_items, 1467952)
    assert item == {
        "title": "Committee on Legislative Oversight",
        "description": (
            "Meeting Details: "
            + DETAIL_URL.format(id=1467952).replace(
                "GUID=G1467952", "GUID=F13FBAAD-5D1D-41BD-88EB-4389F5A94936"
            )
            + "\nAccessible Agenda: https://phila.legistar.com/View.ashx?M=AADA&ID=1467952&GUID=F13FBAAD-5D1D-41BD-88EB-4389F5A94936"  # noqa
        ),
        "classification": COMMITTEE,
        "start": datetime(2026, 12, 15, 13, 0),
        "end": None,
        "all_day": False,
        "time_notes": "",
        "location": CITY_HALL,
        "links": [
            {
                "href": "https://phila.legistar.com/View.ashx?M=A&ID=1467952&GUID=F13FBAAD-5D1D-41BD-88EB-4389F5A94936",  # noqa
                "title": "Agenda",
            },
            {
                "href": "https://phila.legistar.com/View.ashx?M=PA&ID=1467952&GUID=F13FBAAD-5D1D-41BD-88EB-4389F5A94936",  # noqa
                "title": "Agenda Packet",
            },
        ],
        "source": "https://phila.legistar.com/MeetingDetail.aspx?ID=1467952&GUID=F13FBAAD-5D1D-41BD-88EB-4389F5A94936&Options=info|&Search=",  # noqa
        "status": TENTATIVE,
        "id": "phipa_city_council/202612151300/x/committee_on_legislative_oversight",
    }


def test_cancelled_meeting_without_time(parsed_items):
    # The ticket's crash: the time cell says "Canceled", so start is 00:00.
    item = by_id(parsed_items, 1461247)
    assert item["title"] == "Committee on Transportation and Public Utilities"
    assert item["start"] == datetime(2026, 11, 13, 0, 0)
    assert item["status"] == CANCELLED
    assert item["time_notes"] == (
        "Please check the meeting attachment for start time details."
    )
    assert item["location"] == CITY_HALL
    assert item["description"].startswith("THIS HEARING HAS BEEN CANCELLED\n")
    assert item["id"] == (
        "phipa_city_council/202611130000/x/"
        "committee_on_transportation_and_public_utilities"
    )


def test_status_counts(parsed):
    statuses = [item["status"] for item in parsed[0]]
    assert statuses.count(CANCELLED) == 3
    assert statuses.count(PASSED) == 80
    assert statuses.count(TENTATIVE) == 17


def test_rescheduled_meeting_is_not_cancelled(parsed_items):
    # "RESCHEDULED FROM" is written on the new meeting, which is active.
    item = by_id(parsed_items, 1467933)
    assert item["start"] == datetime(2026, 12, 1, 12, 0)
    assert item["status"] == TENTATIVE
    assert item["description"].startswith(
        "PLEASE NOTE THIS WAS RESCHEDULED FROM 11-30-2026 to 12-1-2026\n"
    )


def test_updated_start_time_note(parsed_items):
    # "Room 400 City Hall, UPDATED START TIME OF 9:00 AM"
    item = by_id(parsed_items, 1461246)
    assert item["start"] == datetime(2026, 11, 10, 9, 0)
    assert item["time_notes"] == "UPDATED START TIME OF 9:00 AM"
    assert item["location"] == CITY_HALL
    assert item["description"].startswith("Meeting Details: ")


def test_location_notes_go_to_description(parsed):
    notes = {item["description"].split("\n")[0] for item in parsed[0]}
    assert "BUDGET" in notes
    assert "RECESSED FROM 6-3-2026" in notes
    assert (
        "PLEASE USE THE AGENDA PDF to select an item for PUBLIC COMMENT, "
        "not the MEETING DETAILS." in notes
    )
    assert all(item["location"] == CITY_HALL for item in parsed[0])


def test_classification(parsed):
    classifications = [item["classification"] for item in parsed[0]]
    assert classifications.count(CITY_COUNCIL) == 18
    assert classifications.count(COMMITTEE) == 82
    for item in parsed[0]:
        if item["title"] == "CITY COUNCIL":
            assert item["classification"] == CITY_COUNCIL


def test_links_are_documents(parsed):
    for item in parsed[0]:
        for link in item["links"]:
            assert "M=IC" not in link["href"]  # the iCalendar file
            assert "M=AADA" not in link["href"]  # accessible copy, in description
            assert link["title"] in {"Agenda", "Agenda Packet", "Minutes"}


def test_ids_are_unique(parsed):
    assert len({item["id"] for item in parsed[0]}) == 100


def test_all_day(parsed):
    assert all(item["all_day"] is False for item in parsed[0])


# Snippet tables


def test_venue_first_location(snippet_items):
    item = snippet_items[DETAIL_URL.format(id=1001)]
    assert item["location"] == {
        "name": "Independence Visitor's Center",
        "address": "599 Market Street, Philadelphia, PA 19106",
    }
    assert item["description"].startswith("Meeting Details: ")


def test_street_first_location(snippet_items):
    # The source's "Aveune" typo is kept.
    item = snippet_items[DETAIL_URL.format(id=1002)]
    assert item["location"] == {
        "name": "Sixth Man Center",
        "address": "4250 Wissahickon Aveune, Philadelphia, PA 19129",
    }


def test_location_without_city(snippet_items):
    item = snippet_items[DETAIL_URL.format(id=1003)]
    assert item["location"] == {
        "name": "The MET Philadelphia",
        "address": "858 N. Broad Street, Philadelphia, PA",
    }


def test_cancelled_meeting_with_time(snippet_items):
    # A time is listed, but the location note and the agenda (a
    # cancellation notice) both say it's cancelled.
    item = snippet_items[DETAIL_URL.format(id=1004)]
    assert item["start"] == datetime(2024, 5, 30, 9, 0)
    assert item["status"] == CANCELLED
    assert item["location"] == CITY_HALL
    assert item["time_notes"] == ""
    assert item["links"] == [
        {"href": DOC_URL.format(m="A", id=1004), "title": "Cancellation Notice"}
    ]


def test_empty_location_and_minutes(snippet_items):
    item = snippet_items[DETAIL_URL.format(id=1005)]
    assert item["location"] == {"name": "TBD", "address": ""}
    assert item["time_notes"] == "Please check the meeting agenda for location details."
    assert item["classification"] == CITY_COUNCIL
    assert item["links"] == [
        {"href": DOC_URL.format(m="A", id=1005), "title": "Agenda"},
        {"href": DOC_URL.format(m="M", id=1005), "title": "Minutes"},
    ]
    assert item["description"] == (
        f"Meeting Details: {DETAIL_URL.format(id=1005)}\n"
        f"Accessible Minutes: {DOC_URL.format(m='MADA', id=1005)}"
    )


def test_duplicate_listings_are_deduplicated(snippet_items):
    # Only the older listing (lower Legistar ID) is kept, although the
    # newer one comes first in the table.
    first = snippet_items[DETAIL_URL.format(id=1200)]
    assert first["id"] == "phipa_city_council/202411261000/x/committee_of_the_whole"
    assert DETAIL_URL.format(id=1201) not in snippet_items
    assert len(snippet_items) == 6


def test_unparseable_rows(header_row, caplog):
    """caplog captures log records, so this checks that rows with a missing
    or impossible date are skipped with a warning, and a time cell that
    isn't a time falls back to 00:00 with a warning, instead of crashing."""
    response = snippet_response(
        header_row,
        row(2001, "Committee on Rules", "", "10:00 AM", "Room 400, City Hall"),
        row(2002, "Committee on Rules", "4/2/2025", "TBA", "Room 400, City Hall"),
        row(2003, "Committee on Rules", "4/31/2025", "10:00 AM", "Room 400"),
    )
    with caplog.at_level(logging.WARNING):
        meetings, _ = run(PhipaCityCouncilSpider(), response)
    assert len(meetings) == 1
    assert meetings[0]["start"] == datetime(2025, 4, 2, 0, 0)
    assert meetings[0]["time_notes"] == (
        "Please check the meeting attachment for start time details."
    )
    assert caplog.text.count("Skipping Legistar row without title or date") == 2
    assert "No meeting time in 'TBA' on 4/2/2025, using 00:00" in caplog.text


def test_cancelled_time_is_not_a_warning(header_row, caplog):
    """A "Canceled" time cell is expected, so it doesn't log a warning."""
    response = snippet_response(
        header_row,
        row(2004, "Committee on Rules", "4/3/2025", "Canceled", "Room 400"),
    )
    with caplog.at_level(logging.WARNING):
        meetings, _ = run(PhipaCityCouncilSpider(), response)
    assert meetings[0]["start"] == datetime(2025, 4, 3, 0, 0)
    assert meetings[0]["status"] == CANCELLED
    assert caplog.text == ""


# Lookback and error reporting


def test_lookback_is_two_years(spider):
    assert spider.since_year == 2024


def test_year_requests_have_errback(spider):
    response = file_response(FIXTURE, url=CALENDAR_URL)
    with freeze_time("2026-11-30"):
        requests = list(spider.parse(response))
    assert len(requests) == 4  # 2024, 2025, 2026 and Next Year
    assert all(r.errback == spider._handle_error for r in requests)


def test_start_request_has_errback(spider):
    requests = list(spider.start_requests())
    assert [r.url for r in requests] == [CALENDAR_URL]
    assert requests[0].errback == spider._handle_error


def test_failed_request_is_counted_and_logged(caplog):
    spider = PhipaCityCouncilSpider()
    with caplog.at_level(logging.WARNING):
        spider._handle_error(Failure(Exception("403 Forbidden")))
    assert spider._failed_requests == 1
    assert "Legistar request failed" in caplog.text


def reported_errors(spider):
    """The exceptions the spider sent through Scrapy's spider_error signal,
    which scrapy_sentry_errors forwards to Sentry in production."""
    return [
        c.kwargs["failure"].value
        for c in spider.crawler.signals.send_catch_log.call_args_list
        if c.kwargs.get("signal") is signals.spider_error
    ]


def closed_spider(failed_requests=0, meetings_parsed=0, reason="finished"):
    """A spider with a mock crawler, closed after a run with these counts."""
    spider = PhipaCityCouncilSpider()
    spider.crawler = MagicMock()
    spider._failed_requests = failed_requests
    spider._meetings_parsed = meetings_parsed
    spider._on_spider_closed(spider, reason)
    return spider


def test_blocked_run_reports_one_error():
    errors = reported_errors(closed_spider(failed_requests=3))
    assert len(errors) == 1
    assert isinstance(errors[0], PhipaCityCouncilSourceError)
    assert str(errors[0]) == (
        "phipa_city_council: 3 failed request(s); 0 meetings parsed "
        "(finish_reason=finished, meetings=0)"
    )


def test_good_run_reports_nothing():
    assert reported_errors(closed_spider(meetings_parsed=450)) == []


def test_parsed_meetings_are_counted():
    spider = PhipaCityCouncilSpider()
    run(spider, file_response(FIXTURE, url=CALENDAR_URL))
    assert spider._meetings_parsed == 100
