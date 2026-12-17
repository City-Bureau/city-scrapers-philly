import importlib
import json
from datetime import date, datetime
from os.path import dirname, join
from urllib.parse import unquote_plus

import pytest
from city_scrapers_core.constants import BOARD, PASSED, TENTATIVE
from city_scrapers_core.utils import file_response
from freezegun import freeze_time
from scrapy import Request, signals
from scrapy.http import TextResponse
from scrapy.utils.project import get_project_settings
from scrapy.utils.test import get_crawler
from twisted.python.failure import Failure

import city_scrapers.settings.base as base_settings
from city_scrapers.spiders.phipa_zoning_boa import PhipaZoningBoaSpider

FILES_DIR = join(dirname(__file__), "files")
FREEZE_DATE = "2026-12-16"
DOCS_BASE = "https://redevelopmentauthority.quickbase.com/up/bsp2by6kc/g"

# Live API responses saved on 2026-12-16
FIXTURES = {
    "phl.carto.com": "phipa_zoning_boa_appeals.json",
    "quickbase.com": "phipa_zoning_boa_documents.json",
    "googleapis.com": "phipa_zoning_boa_youtube.json",
}


def _fixture_response(request):
    # Only the first playlist page was saved
    if "pageToken=" in request.url:
        return _json_response(request, {"items": []})
    name = next(f for host, f in FIXTURES.items() if host in request.url)
    return file_response(join(FILES_DIR, name), url=request.url)


def _json_response(request, data):
    return TextResponse(
        url=request.url, body=json.dumps(data).encode(), encoding="utf-8"
    )


def _spider(api_key="test-key"):
    crawler = get_crawler(PhipaZoningBoaSpider, {"YOUTUBE_API_KEY": api_key})
    return PhipaZoningBoaSpider.from_crawler(crawler)


def _crawl(spider, respond=_fixture_response):
    """Run requests through the spider; `respond` returns a response or Failure."""
    requests, meetings = [], []
    pending = list(spider.start_requests())
    while pending:
        request = pending.pop(0)
        requests.append(request)
        result = respond(request)
        if isinstance(result, Failure):
            result.request = request
            outputs = request.errback(result)
        else:
            outputs = request.callback(result, **request.cb_kwargs)
        for output in outputs or []:
            (pending if isinstance(output, Request) else meetings).append(output)
    return requests, meetings


def _errors(spider):
    errors = []

    # Signal receivers are weak references, so keep a named one alive
    def on_error(failure, **kwargs):
        errors.append(failure.value)

    spider.crawler.signals.connect(on_error, signal=signals.spider_error)
    spider._on_error = on_error
    return errors


def _find(meetings, start):
    start = datetime.strptime(start, "%Y-%m-%d %H:%M")
    found = [m for m in meetings if m["start"] == start]
    assert len(found) == 1, f"{len(found)} meetings at {start}"
    return found[0]


def _video_links(meeting):
    return [link for link in meeting["links"] if "youtube.com" in link["href"]]


@pytest.fixture(scope="module")
def crawl():
    with freeze_time(FREEZE_DATE):
        spider = _spider()
        errors = _errors(spider)
        requests, meetings = _crawl(spider)
        spider._on_spider_closed(spider, "finished")
    return spider, requests, meetings, errors


@pytest.fixture(scope="module")
def meetings(crawl):
    return crawl[2]


@pytest.fixture(scope="module")
def item(meetings):
    # The 3:30 PM session on 10/28/2026 (includes appeal ZP-2026-003682)
    return _find(meetings, "2026-10-28 15:30")


def test_requests(crawl):
    hosts = [r.url.split("/")[2] for r in crawl[1]]
    assert hosts == [
        "phl.carto.com",
        "redevelopmentauthority.quickbase.com",
        "www.googleapis.com",
        "www.googleapis.com",
    ]
    assert "scheduleddate >= '2024-12-15'" in unquote_plus(crawl[1][0].url)
    assert "'43'.OAF.'2024-12-15'" in unquote_plus(crawl[1][1].url)
    youtube = crawl[1][2]
    assert youtube.headers["X-Goog-Api-Key"] == b"test-key"
    assert "test-key" not in youtube.url


def test_youtube_api_key_read_from_environment(monkeypatch):
    monkeypatch.setenv("SCRAPY_SETTINGS_MODULE", "city_scrapers.settings.base")
    monkeypatch.setenv("YOUTUBE_API_KEY", "env-key")
    try:
        # Settings read the environment on import
        importlib.reload(base_settings)
        assert get_project_settings().get("YOUTUBE_API_KEY") == "env-key"
    finally:
        monkeypatch.undo()
        importlib.reload(base_settings)


def test_no_problems(crawl):
    spider, _, _, errors = crawl
    assert spider._problems == []
    assert errors == []


def test_count(meetings):
    assert len(meetings) == 75


def test_one_meeting_per_session(meetings, item):
    starts = [m["start"] for m in meetings]
    assert len(starts) == len(set(starts))
    sessions_on_day = [m for m in meetings if m["start"].date() == item["start"].date()]
    assert [m["start"].strftime("%H:%M") for m in sessions_on_day] == [
        "09:30",
        "14:00",
        "15:30",
    ]


def test_title(item):
    assert item["title"] == "Zoning Board of Adjustment Hearing"


def test_description(item):
    assert item["description"] == (
        "Appeals scheduled for this session:\n"
        "ZP-2026-003490 - 7488 OXFORD AVE - MI-2026-003118\n"
        "ZP-2026-003682 - 6029 TORRESDALE AVE - MI-2026-003073\n\n"
        + PhipaZoningBoaSpider.participation_info
    )


def test_start(meetings, item):
    assert meetings[0]["start"] == datetime(2026, 10, 21, 9, 30)
    assert item["start"] == datetime(2026, 10, 28, 15, 30)


def test_end(item):
    assert item["end"] is None


def test_time_notes(item):
    assert item["time_notes"] == ""


def test_id(item):
    assert (
        item["id"]
        == "phipa_zoning_boa/202610281530/x/zoning_board_of_adjustment_hearing"
    )


def test_status(meetings, item):
    assert item["status"] == PASSED
    assert meetings[-1]["status"] == TENTATIVE


def test_location(item):
    assert item["location"] == {
        "name": "Zoning Board of Adjustment, Room 18-002",
        "address": "1515 Arch Street, 18th Floor, Philadelphia, PA 19102",
    }


def test_source(item):
    assert item["source"] == (
        "https://li.phila.gov/zba-appeals-calendar"
        "?from=10-28-2026&to=10-29-2026&region=all"
    )


def test_links(item):
    assert item["links"] == [
        {
            "title": "ZP-2026-003490 - Letter of Opposition - 7488 Oxford Ave..pdf",
            "href": f"{DOCS_BASE}/rg3y/eu/vb",
        },
        {
            "title": "ZP-2026-003682 - Letter of Opposition - "
            "Brianna's Cabaret hearing.pdf",
            "href": f"{DOCS_BASE}/rha8/eu/vb",
        },
        {
            "title": "ZP-2026-003682 - Exhibits - "
            "6029 Torresdale - ZBA Binder 10-14-2026.pdf",
            "href": f"{DOCS_BASE}/rhhv/eu/vb",
        },
        {
            "title": "ZP-2026-003682 - Photos - Posting Photos 10-19-2026.pdf",
            "href": f"{DOCS_BASE}/rhjw/eu/vb",
        },
        {
            "title": "Video",
            "href": "https://www.youtube.com/watch?v=fpPaONzMbFM",
        },
    ]


def test_document_link_total(meetings):
    docs = [link for m in meetings for link in m["links"] if DOCS_BASE in link["href"]]
    assert len(docs) == 1316


def test_every_session_of_a_day_gets_the_days_video(meetings):
    for start in ("2026-11-04 09:30", "2026-11-04 14:00", "2026-11-04 15:30"):
        assert _video_links(_find(meetings, start)) == [
            {"title": "Video", "href": "https://www.youtube.com/watch?v=--rVCqUI6bQ"}
        ]


def test_video_days(crawl):
    video_days = sorted(crawl[0]._video_map)
    assert video_days[-3:] == [date(2026, 10, 28), date(2026, 11, 4), date(2026, 12, 2)]


def test_past_meeting_without_video(meetings):
    # No recording was posted for 10/21/2026
    assert _video_links(_find(meetings, "2026-10-21 09:30")) == []


def test_classification(item):
    assert item["classification"] == BOARD


def test_all_day(meetings):
    assert all(m["all_day"] is False for m in meetings)


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Zoning Board of Adjustment (12/02/2026)", date(2026, 12, 2)),
        ("Zoning Board of Adjustment Hearing (09/30/2026)", date(2026, 9, 30)),
        ("ZBA Hearings (09/16/2026)", date(2026, 9, 16)),
        ("ZBA (07/29/26)", date(2026, 7, 29)),
        ("ZBA (02/4/2026)", date(2026, 2, 4)),
        ("ZBA 3/18/2026", date(2026, 3, 18)),
        ("ZBA Hearing", None),
        ("ZBA (13/45/2026)", None),
    ],
)
def test_parse_video_date(title, expected):
    assert _spider()._parse_video_date(title) == expected


def _video(title, video_id, published):
    return {
        "snippet": {
            "title": title,
            "publishedAt": published,
            "resourceId": {"videoId": video_id},
        }
    }


def _youtube_responder(pages):
    """Serve fixtures for Carto/Quickbase and the given YouTube pages in order."""
    pages = list(pages)

    def respond(request):
        if "googleapis.com" in request.url:
            return _json_response(request, pages.pop(0))
        return _fixture_response(request)

    return respond


def test_split_recording_gets_two_parts():
    page = {
        "items": [
            _video("ZBA (10/28/2026)", "second", "2026-10-29T20:00:00Z"),
            _video("ZBA (10/28/26)", "first", "2026-10-29T17:00:00Z"),
        ]
    }
    with freeze_time(FREEZE_DATE):
        _, meetings = _crawl(_spider(), _youtube_responder([page]))
    assert _video_links(_find(meetings, "2026-10-28 09:30")) == [
        {"title": "Video (Part 1)", "href": "https://www.youtube.com/watch?v=first"},
        {"title": "Video (Part 2)", "href": "https://www.youtube.com/watch?v=second"},
    ]


def test_pages_until_cutoff():
    first = {
        "nextPageToken": "NEXT",
        # A wrong year in the title must not stop paging early
        "items": [_video("ZBA (11/4/2020)", "typo", "2026-11-05T17:00:00Z")],
    }
    second = {
        "nextPageToken": "MORE",
        "items": [_video("ZBA (10/28/2026)", "oct28", "2026-10-29T17:00:00Z")],
    }
    third = {
        "nextPageToken": "OLDER",
        "items": [_video("ZBA (12/4/2024)", "dec4", "2024-12-05T17:00:00Z")],
    }
    with freeze_time(FREEZE_DATE):
        spider = _spider()
        requests, _ = _crawl(spider, _youtube_responder([first, second, third]))
    youtube = [r for r in requests if "googleapis.com" in r.url]
    # Stops after the page with a video added before the cutoff
    assert len(youtube) == 3
    assert "pageToken=NEXT" in youtube[1].url
    assert "pageToken=MORE" in youtube[2].url
    assert sorted(spider._video_map) == [date(2026, 10, 28), date(2026, 11, 4)]


@pytest.mark.parametrize(
    "title_date, added, expected",
    [
        (date(2026, 7, 29), date(2026, 8, 3), date(2026, 7, 29)),
        (date(2025, 1, 14), date(2026, 1, 16), date(2026, 1, 14)),
        (date(2027, 3, 4), date(2026, 3, 5), date(2026, 3, 4)),
        (date(2026, 12, 30), date(2026, 1, 5), date(2025, 12, 30)),
        (date(2020, 6, 1), date(2026, 11, 5), date(2020, 6, 1)),
        (date(2025, 10, 1), date(2026, 11, 15), date(2025, 10, 1)),
    ],
)
def test_fix_title_year(title_date, added, expected):
    assert _spider()._fix_title_year(title_date, added, "title") == expected


def test_untitled_videos_skipped():
    page = {
        "items": [
            _video("Private video", "private", "2026-10-29T17:00:00Z"),
            _video("ZBA Hearing", "nodate", "2026-10-29T17:00:00Z"),
            _video("ZBA (10/28/2026)", "oct28", "2026-10-29T17:00:00Z"),
        ]
    }
    with freeze_time(FREEZE_DATE):
        spider = _spider()
        errors = _errors(spider)
        _, meetings = _crawl(spider, _youtube_responder([page]))
        spider._on_spider_closed(spider, "finished")
    assert _video_links(_find(meetings, "2026-10-28 09:30")) == [
        {"title": "Video", "href": "https://www.youtube.com/watch?v=oct28"}
    ]
    assert errors == []


def _run_with_errors(respond, api_key="test-key"):
    with freeze_time(FREEZE_DATE):
        spider = _spider(api_key)
        errors = _errors(spider)
        requests, meetings = _crawl(spider, respond)
        spider._on_spider_closed(spider, "finished")
    return requests, meetings, errors


def _fail_host(host):
    def respond(request):
        if host in request.url:
            return Failure(ConnectionRefusedError(f"{host} is down"))
        return _fixture_response(request)

    return respond


def test_appeals_request_failure_reported():
    requests, meetings, errors = _run_with_errors(_fail_host("carto"))
    assert len(requests) == 1 and meetings == []
    assert len(errors) == 1
    message = str(errors[0])
    assert "request to https://phl.carto.com" in message
    assert "0 meetings parsed" in message
    assert "failed_requests=1" in message


def test_documents_request_failure_reported():
    _, meetings, errors = _run_with_errors(_fail_host("quickbase"))
    # Meetings and videos are still yielded, without documents
    assert len(meetings) == 75
    assert not any(DOCS_BASE in link["href"] for m in meetings for link in m["links"])
    assert _video_links(_find(meetings, "2026-10-28 15:30")) != []
    assert len(errors) == 1
    assert "request to https://redevelopmentauthority.quickbase.com" in str(errors[0])


def test_youtube_request_failure_reported():
    _, meetings, errors = _run_with_errors(_fail_host("googleapis"))
    assert len(meetings) == 75
    assert _video_links(_find(meetings, "2026-10-28 15:30")) == []
    assert len(errors) == 1
    message = str(errors[0])
    assert "request to https://www.googleapis.com" in message
    # The API key is not included in the reported URL
    assert "test-key" not in message


def test_missing_api_key_reported():
    requests, meetings, errors = _run_with_errors(_fixture_response, api_key=None)
    assert not any("googleapis.com" in r.url for r in requests)
    assert len(meetings) == 75
    assert len(errors) == 1
    assert "YOUTUBE_API_KEY not set" in str(errors[0])


@pytest.mark.parametrize(
    "host,body,problem",
    [
        ("carto", "<html>Bad gateway</html>", "could not read appeals"),
        (
            "quickbase",
            '{"error": "Invalid field"}',
            "could not read accepted documents",
        ),
        ("googleapis", "not json", "could not read YouTube API response"),
    ],
)
def test_unreadable_responses_reported(host, body, problem):
    def respond(request):
        if host in request.url:
            return TextResponse(url=request.url, body=body.encode(), encoding="utf-8")
        return _fixture_response(request)

    _, _, errors = _run_with_errors(respond)
    assert len(errors) == 1
    assert problem in str(errors[0])


def test_no_dated_videos_reported():
    page = {"items": [_video("ZBA Hearing", "nodate", "2026-10-29T17:00:00Z")]}
    _, meetings, errors = _run_with_errors(_youtube_responder([page]))
    assert len(meetings) == 75
    assert len(errors) == 1
    assert "no dated videos found in the YouTube playlist" in str(errors[0])
