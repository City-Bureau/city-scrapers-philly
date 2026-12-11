import re
from collections import defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from city_scrapers_core.constants import BOARD, CANCELLED
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import CityScrapersSpider
from dateutil.relativedelta import relativedelta
from scrapy import Request, signals
from twisted.python.failure import Failure
from w3lib.url import add_or_replace_parameter


class PhipaTrbSourceError(Exception):
    """Raised once per run when the calendar or agenda page could not be
    fetched, or when a finished run parsed no meetings."""


class PhipaTrbSpider(CityScrapersSpider):
    name = "phipa_trb"
    agency = "Philadelphia Tax Review Board"
    timezone = "America/New_York"
    tzinfo = ZoneInfo("America/New_York")
    custom_settings = {
        "ROBOTSTXT_OBEY": False,
        "FEED_EXPORT_ENCODING": "utf-8",
        # Scrapy's default retry codes plus 403, which blocks return.
        "RETRY_HTTP_CODES": [500, 502, 503, 504, 522, 524, 408, 429, 403],
        "RETRY_TIMES": 3,
    }

    calendar_url = "https://www.googleapis.com/calendar/v3/calendars/taxreviewboard@gmail.com/events?key={api_key}&singleEvents=true&orderBy=startTime&maxResults=2500&timeMin={time_min}&timeMax={time_max}"  # noqa
    agendas_url = "https://www.phila.gov/documents/tax-review-board-agendas/"
    source_url = "https://www.phila.gov/the-latest/all-events/?category=Tax%20Review%20Board"  # noqa

    # Hearings have been held online since the pandemic: every agenda is
    # titled "Tax Review Board Virtual Public Session" and the calendar
    # entries only carry Zoom details.
    location = {"name": "Virtual", "address": ""}
    no_description_text = (
        "Hearings are held online. See the hearing agenda or "
        "https://www.phila.gov/departments/tax-review-board/ for how to attend."
    )

    lookback = relativedelta(years=3)
    lookahead = relativedelta(years=1)

    # e.g. "Tax Review Board agenda: L&I – December 3, 2026"
    AGENDA_DATE_RE = re.compile(
        r"(January|February|March|April|May|June|July|August|September|October|"
        r"November|December)\s+(\d{1,2}),?\s+(\d{4})(?!\d)",
        re.IGNORECASE,
    )
    # Agendas cover the Board's public session, never the Departmental or
    # Master hearings held the same day, even when their title names the
    # board ("TAX REVIEW BOARD WATER (PWD) DEPARTMENTAL HEARINGS").
    NO_AGENDA_TITLE_RE = re.compile(r"\b(departmental|master)\b", re.IGNORECASE)
    BOARD_TITLE_RE = re.compile(r"\bboard\b", re.IGNORECASE)
    # Case types named in agenda and hearing titles, used to pick the hearing
    # an agenda belongs to when a date has several: "Tax Review Board agenda:
    # Water Revenue/Water Department – December 10, 2026" matches "Water
    # Revenue/ Water Department Hearings".
    CASE_TYPE_RES = {
        "l&i": re.compile(r"\bl\s*&\s*i\b", re.IGNORECASE),
        "real estate": re.compile(r"\breal\s+estate\b", re.IGNORECASE),
        "oopa": re.compile(r"\boopa\b", re.IGNORECASE),
        "refuse": re.compile(r"\brefuse\b", re.IGNORECASE),
        "streets": re.compile(r"\bstreets\b", re.IGNORECASE),
        "water revenue": re.compile(r"\b(water\s+revenue|wrb)\b", re.IGNORECASE),
        "water department": re.compile(
            r"\b(water\s+dep(artmen)?t\b|water\s+\(pwd\)|pwd\b)", re.IGNORECASE
        ),
    }
    # The board's calendar also holds the Office of Administrative Review's
    # code violation and red light/speed camera appeal hearings. They aren't
    # Tax Review Board meetings, so they are skipped.
    OTHER_AGENCY_TITLE_RE = re.compile(
        r"\b(code violations?|red light|speed camera)\b", re.IGNORECASE
    )
    ZOOM_ID_RE = re.compile(r"zoom\.us/j/(\d+)")
    WEB_URL_RE = re.compile(r"https?://")
    URL_RE = re.compile(r"https?://\S+")
    # A reposted event's title can end in "(Updated)" or similar.
    UPDATED_TITLE_RE = re.compile(r"\s*\((updated|revised|amended)\)", re.IGNORECASE)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._failed_requests = 0
        self._meetings_parsed = 0

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    def start_requests(self):
        # The Google Calendar API rejects requests with no key, so fail fast
        # instead of letting the request 400 downstream.
        if not self.settings.get("GOOGLE_CLOUD_API_KEY"):
            raise ValueError("No GOOGLE_CLOUD_API_KEY provided")
        # The agenda page is fetched first so parse() can turn the calendar
        # response straight into meetings with their agendas attached.
        yield Request(
            self.agendas_url,
            callback=self._parse_agendas,
            errback=self._agendas_failed,
        )

    def _calendar_request(self, agendas):
        now = datetime.now(timezone.utc)
        url = self.calendar_url.format(
            api_key=self.settings.get("GOOGLE_CLOUD_API_KEY"),
            time_min=(now - self.lookback).strftime("%Y-%m-%dT%H:%M:%SZ"),
            time_max=(now + self.lookahead).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        return Request(
            url,
            callback=self.parse,
            errback=self._request_failed,
            cb_kwargs={"agendas": agendas},
        )

    def _parse_agendas(self, response):
        yield self._calendar_request(self._agenda_index(response))

    def _agendas_failed(self, failure):
        """A blocked agenda page must not cost the run its meetings: count the
        failure and still request the calendar, just without agendas."""
        self._request_failed(failure)
        yield self._calendar_request({})

    def _agenda_index(self, response):
        """Map each agenda's date to its links, e.g.
        {date(2026, 12, 3): [{"title": "Tax Review Board agenda: L&I – ...",
        "href": "https://www.phila.gov/media/.../trb-agenda-li-2026-12-03.pdf"}]}
        """
        agendas = defaultdict(list)
        rows = response.css("tr.clickable-row")
        if not rows:
            self.logger.warning("No agenda rows found on %s", response.url)
        for row in rows:
            href = row.attrib.get("data-href") or row.css("a::attr(href)").get()
            title = " ".join(" ".join(row.css("span.title::text").getall()).split())
            if not href or not title:
                self.logger.warning("Skipping agenda row without a title or link")
                continue
            agenda_date = self._parse_agenda_date(title)
            if agenda_date is None:
                continue
            agendas[agenda_date].append(
                {"title": title, "href": response.urljoin(href)}
            )
        return dict(agendas)

    def _parse_agenda_date(self, title):
        match = self.AGENDA_DATE_RE.search(title)
        if not match:
            self.logger.warning("Could not find a date in agenda title %r", title)
            return None
        try:
            return datetime.strptime(" ".join(match.groups()), "%B %d %Y").date()
        except ValueError as exc:
            self.logger.warning("Could not parse agenda date %r: %s", title, exc)
            return None

    def parse(self, response, agendas=None, items=None):
        """Parse the Google Calendar API response into meetings. When the
        calendar has more events than one page holds, the next page is
        requested with the events read so far, and meetings are only yielded
        after the last page. A page that fails then yields nothing, so the
        run keeps the previous feed instead of publishing the missing
        upcoming hearings as cancelled."""
        data = response.json()
        if "error" in data:
            self._failed_requests += 1
            self.logger.error("Google Calendar API error: %s", data["error"])
            return
        items = (items or []) + [
            item for item in data.get("items", []) if "start" in item
        ]
        page_token = data.get("nextPageToken")
        if page_token:
            yield Request(
                add_or_replace_parameter(response.url, "pageToken", page_token),
                callback=self.parse,
                errback=self._request_failed,
                cb_kwargs={"agendas": agendas, "items": items},
            )
            return
        if not items:
            self.logger.warning("No calendar events found at %s", response.url)
            return
        board_items = [
            item
            for item in items
            if not self.OTHER_AGENCY_TITLE_RE.search(item.get("summary") or "")
        ]
        if len(board_items) < len(items):
            self.logger.info(
                "Skipped %d code violation and camera hearings, which are not "
                "Tax Review Board meetings",
                len(items) - len(board_items),
            )
        items = board_items

        meetings = self._dedupe(
            (
                meeting,
                (
                    bool(self.UPDATED_TITLE_RE.search(item.get("summary") or "")),
                    item.get("updated") or "",
                ),
                self._zoom_id(item),
            )
            for item in items
            for meeting in [self._parse_item(item)]
            if meeting
        )
        self._attach_agendas(meetings, agendas or {})
        for meeting in meetings:
            self._meetings_parsed += 1
            yield meeting

    def _parse_item(self, item):
        start = self._parse_datetime(item["start"])
        if start is None:
            return None
        meeting = Meeting(
            title=self._parse_title(item),
            description=self._parse_description(item),
            classification=BOARD,
            start=start,
            end=self._parse_datetime(item.get("end") or {}),
            all_day="date" in item["start"],
            time_notes="",
            location=self.location,
            # Only agendas are attached (see _attach_agendas). Zoom links stay
            # in the description.
            links=[],
            source=self.source_url,
        )
        meeting["status"] = self._parse_status(item, meeting)
        meeting["id"] = self._get_id(meeting)
        return meeting

    def _dedupe(self, entries):
        """The calendar sometimes holds one hearing twice: with the same title
        and start, or at the same start in the same Zoom meeting under a
        reworded title ("REAL ESTATE DEPARTMENTAL HEARINGS" and "... (Updated)").
        Keep the entry whose title marks it as the update ("(Updated)"), or
        else the most recently updated one, so the output never depends on the
        API's order. Entries are (meeting, (marked, updated), zoom_id) tuples."""
        entries = list(entries)
        newest_first = sorted(
            range(len(entries)), key=lambda i: entries[i][1], reverse=True
        )
        seen, kept = set(), set()
        for index in newest_first:
            meeting, _, zoom_id = entries[index]
            keys = {meeting["id"]}
            if zoom_id:
                keys.add((meeting["start"], zoom_id))
            if keys & seen:
                continue
            seen |= keys
            kept.add(index)
        return [entries[i][0] for i in range(len(entries)) if i in kept]

    def _attach_agendas(self, meetings, agendas):
        """Give each agenda to a hearing held on its date. Departmental and
        Master hearings never take one. With one hearing left on the date, it
        takes the agenda; with several, the one whose title best matches the
        agenda's case types does. When none matches clearly, the agenda is left
        off and a warning names it."""
        by_date = defaultdict(list)
        for meeting in meetings:
            if not self.NO_AGENDA_TITLE_RE.search(meeting["title"]):
                by_date[meeting["start"].date()].append(meeting)
        for agenda_date, links in agendas.items():
            candidates = by_date.get(agenda_date, [])
            if not candidates:
                continue
            for link in links:
                meeting = self._match_agenda(link["title"], candidates)
                if meeting is None:
                    self.logger.warning(
                        "No clear hearing for agenda %r among %d on %s; "
                        "not attaching it",
                        link["title"],
                        len(candidates),
                        agenda_date,
                    )
                    continue
                meeting["links"] = [link] + meeting["links"]

    def _match_agenda(self, agenda_title, candidates):
        """Return the one candidate that best matches the agenda's title, or
        None on a tie. A shared case type ("L&I", "Water Revenue") counts most;
        "board" in the hearing's title breaks the rest. When the agenda names a
        case type, a hearing that shares none can't win on "board" alone: a
        Water Revenue agenda never goes to "L&I Board Hearing"."""
        if len(candidates) == 1:
            return candidates[0]
        agenda_types = self._case_types(agenda_title)

        def score(meeting):
            shared = len(agenda_types & self._case_types(meeting["title"]))
            if agenda_types and not shared:
                return 0
            return shared * 2 + bool(self.BOARD_TITLE_RE.search(meeting["title"]))

        scores = sorted((score(m), i) for i, m in enumerate(candidates))
        best, index = scores[-1]
        if best == 0 or scores[-2][0] == best:
            return None
        return candidates[index]

    def _case_types(self, title):
        return {
            name for name, regex in self.CASE_TYPE_RES.items() if regex.search(title)
        }

    def _parse_title(self, item):
        title = self.UPDATED_TITLE_RE.sub("", item.get("summary") or "")
        return " ".join(title.split())

    def _parse_description(self, item):
        """Descriptions are plain text or HTML. Each line becomes its own
        paragraph, separated by one empty line. The location field (a Zoom
        link) is added when the description doesn't already include it, so no
        way to join is lost. An event with neither gets a sentence on how to
        attend, since the location is "Virtual"."""
        description = item.get("description") or ""
        text = description
        if "<" in description:
            soup = BeautifulSoup(description, "html.parser")
            # get_text() keeps only a link's label, so "Join Zoom Meeting"
            # would lose its URL. Write the URL after a label that has none.
            for anchor in soup.find_all("a", href=self.WEB_URL_RE):
                label = anchor.get_text()
                if not self.WEB_URL_RE.search(label):
                    anchor.replace_with(f"{label} ({anchor['href']})")
            text = soup.get_text(separator="\n")
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        location = " ".join((item.get("location") or "").split())
        if location and self._adds_to(location, text):
            lines.append(f"Location: {location}")
        return "\n\n".join(lines) or self.no_description_text

    def _adds_to(self, location, text):
        """Whether the location field holds something the description lacks.
        Each URL is compared whole, since the location's copy may carry the
        passcode ("?pwd=...") that the description's copy lacks. Text around
        the URLs ("Meeting ID: ...") doesn't count, as the description repeats
        it in its own layout."""
        urls = self.URL_RE.findall(location)
        if urls:
            return any(url not in text for url in urls)
        return location not in text

    def _parse_datetime(self, datetime_dict):
        """Parse a Google Calendar date or dateTime into a naive datetime in
        the agency's timezone."""
        try:
            if "date" in datetime_dict:
                return datetime.strptime(datetime_dict["date"], "%Y-%m-%d")
            if "dateTime" in datetime_dict:
                return (
                    datetime.fromisoformat(datetime_dict["dateTime"])
                    .astimezone(self.tzinfo)
                    .replace(tzinfo=None)
                )
        except ValueError as exc:
            self.logger.warning("Could not parse date %r: %s", datetime_dict, exc)
            return None
        if datetime_dict:
            self.logger.warning("Calendar date has no date fields: %r", datetime_dict)
        return None

    def _parse_status(self, item, meeting):
        if item.get("status") == "cancelled":
            return CANCELLED
        return self._get_status(meeting)

    def _zoom_id(self, item):
        """The Zoom meeting number, e.g. "86210241751", from the description
        or, failing that, the location field."""
        for text in (item.get("description"), item.get("location")):
            match = self.ZOOM_ID_RE.search(text or "")
            if match:
                return match.group(1)
        return None

    def _request_failed(self, failure):
        """Called after Scrapy's retries are used up."""
        self._failed_requests += 1
        response = getattr(failure.value, "response", None)
        status = response.status if response is not None else "no response"
        url = failure.request.url if getattr(failure, "request", None) else ""
        # Only the error type: the calendar URL and some error messages
        # carry the API key.
        self.logger.warning(
            "Failed to fetch %s (status %s): %s",
            url.split("?key=")[0],
            status,
            type(failure.value).__name__,
        )

    def _on_spider_closed(self, spider, reason):
        problems = []
        if self._failed_requests:
            problems.append(f"{self._failed_requests} failed request(s)")
        if reason == "finished" and self._meetings_parsed == 0:
            problems.append("no meetings parsed")
        if not problems:
            return
        self._report_error(
            PhipaTrbSourceError(
                f"{self.name}: {', '.join(problems)} "
                f"(reason={reason}, meetings={self._meetings_parsed})"
            )
        )

    def _report_error(self, exc):
        """Send one error to Sentry: an ERROR log, a spider_exceptions stat,
        and the spider_error signal that scrapy_sentry_errors forwards."""
        self.logger.error(str(exc))
        self.crawler.stats.inc_value(
            f"spider_exceptions/{type(exc).__name__}", spider=self
        )
        self.crawler.signals.send_catch_log(
            signal=signals.spider_error,
            failure=Failure(exc),
            response=None,
            spider=self,
        )
