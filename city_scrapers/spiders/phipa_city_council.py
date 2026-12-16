import re
from datetime import datetime
from zoneinfo import ZoneInfo

import scrapy
from city_scrapers_core.constants import (
    CANCELLED,
    CITY_COUNCIL,
    COMMITTEE,
    PASSED,
    TENTATIVE,
)
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import LegistarSpider
from scrapy import signals
from twisted.python.failure import Failure

# Matches a City Hall location ("Room 400, City Hall", "Room 400",
# "Room 400 City Hall,") and captures any note the clerk typed after it,
# e.g. "THIS HEARING HAS BEEN CANCELLED" or "BUDGET".
CITY_HALL_RE = re.compile(
    r"^Room\s+400\b(?:,?\s*City\s+Hall\b)?[\s,.:-]*(?P<note>.*)$", re.IGNORECASE
)
# Matches an off-site "<Venue>, <street number> <rest of address>" location.
VENUE_FIRST_RE = re.compile(r"^(?P<name>[^,\d][^,]*?),\s*(?P<address>\d+\s.+)$")
# Matches an off-site "<street>, <Venue> Philadelphia, PA <ZIP>" location.
STREET_FIRST_RE = re.compile(
    r"^(?P<street>\d+\s[^,]+),\s*(?P<name>.+?)\s+(?P<city>Philadelphia,\s*PA\b.*)$",
    re.IGNORECASE,
)
# Matches the "PA, 19106" form so it can be written "PA 19106".
STATE_ZIP_RE = re.compile(r"\bPA,\s*(\d{5})\b")
# Matches a cancellation in the time cell ("Canceled"), the location note
# ("THIS MEETING HAS BEEN CANCELLED") or the agenda label
# ("CANCELLATIONWhole5-30-2024"). "Rescheduled" is left out on purpose:
# this site writes "RESCHEDULED FROM <date>" on the new, active meeting.
CANCEL_RE = re.compile(r"cancel|postpone", re.IGNORECASE)
# Matches a location note about the start time ("UPDATED START TIME OF 9:00 AM").
TIME_NOTE_RE = re.compile(r"\bstart\s+time\b", re.IGNORECASE)
# Matches the time format legistar_start() reads ("10:00 AM"). Anything else
# in the time cell means the meeting starts at 00:00.
TIME_RE = re.compile(r"^\d{1,2}:\d{2} [AP]M$", re.IGNORECASE)
# Matches the Legistar meeting ID in a MeetingDetail.aspx URL.
LEGISTAR_ID_RE = re.compile(r"[?&]ID=(\d+)")

CITY_HALL = {
    "name": "Room 400, City Hall",
    "address": "1400 John F Kennedy Blvd, Philadelphia, PA 19107",
}
NO_TIME_NOTE = "Please check the meeting attachment for start time details."
NO_LOCATION_NOTE = "Please check the meeting agenda for location details."
# Document columns that go in `links`, with the title each link gets.
DOCUMENT_COLUMNS = {
    "Agenda": "Agenda",
    "Agenda Packet": "Agenda Packet",
    "Minutes": "Minutes",
    "Transcripts": "Transcript",
    "Exhibits": "Exhibits",
    "Video": "Video",
}
# Non-document pages that go in `description` as "<label>: <url>" lines.
DESCRIPTION_LINK_COLUMNS = [
    "Meeting Details",
    "Accessible Agenda",
    "Accessible Minutes",
]


class PhipaCityCouncilSourceError(Exception):
    """Raised once per run when Legistar requests failed or no meetings
    were parsed, so the problem reaches Sentry instead of finishing quietly."""


class PhipaCityCouncilSpider(LegistarSpider):
    name = "phipa_city_council"
    agency = "Philadelphia City Council"
    timezone = "America/New_York"
    tzinfo = ZoneInfo(timezone)
    # LegistarSpider posts the year filter back to this page, and
    # legistar_source() falls back to it.
    start_urls = ["https://phila.legistar.com/Calendar.aspx"]
    custom_settings = {"FEED_EXPORT_ENCODING": "utf-8"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Scrape 2 years back (from January 1 of that year) plus all future
        # meetings. LegistarSpider requests one calendar view per year from
        # since_year through the current year.
        self.since_year = datetime.now(self.tzinfo).year - 2
        self._failed_requests = 0
        self._meetings_parsed = 0
        self._seen_ids = set()

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    def start_requests(self):
        for url in self.start_urls:
            yield scrapy.Request(url, callback=self.parse, errback=self._handle_error)

    def parse(self, response):
        """Request each year's calendar view (LegistarSpider), adding an
        errback so a failed year is counted and reported."""
        for request in super().parse(response):
            yield request.replace(errback=self._handle_error)

    def _parse_next_page(self, response):
        for request in super()._parse_next_page(response):
            yield request.replace(errback=self._handle_error)

    def _parse_legistar_events(self, response):
        """Philadelphia's iCalendar column header is a button with the value
        " ", but LegistarSpider only recognizes "" or "ics". Without the
        iCalendar key it drops every row, so the header is blanked first."""
        for button in response.css(
            "table.rgMasterTable th[class^='rgHeader'] input[value=' ']"
        ):
            button.root.set("value", "")
        events = super()._parse_legistar_events(response)
        rows = response.css(
            "table.rgMasterTable tr.rgRow, table.rgMasterTable tr.rgAltRow"
        )
        if rows and not events:
            self.logger.warning(
                "%d calendar rows but 0 events parsed from %s", len(rows), response.url
            )
        return events

    def parse_legistar(self, events):
        meetings = []
        for event in events:
            # Legistar headers can contain non-breaking spaces ("Agenda Packet").
            event = {" ".join(key.split()): value for key, value in event.items()}
            meeting = self._parse_meeting(event)
            if meeting:
                meetings.append(meeting)

        # The source lists a few old hearings twice at the same time with
        # different agendas. Downstream treats two meetings with the same
        # title and start as duplicates, so only the first listing (lowest
        # Legistar ID, so the result doesn't depend on row order) is kept.
        for meeting in sorted(meetings, key=lambda m: int(self._legistar_id(m) or 0)):
            meeting["id"] = self._get_id(meeting)
            if meeting["id"] in self._seen_ids:
                self.logger.info(
                    "Skipping duplicate listing %s (%s)",
                    meeting["id"],
                    meeting["source"],
                )
                continue
            self._seen_ids.add(meeting["id"])
            self._meetings_parsed += 1
            yield meeting

    def _parse_meeting(self, event):
        title = self._parse_title(event)
        time_text = self._text(event.get("Meeting Time"))
        # LegistarSpider uses the date at 00:00 when the time cell isn't a
        # time, e.g. "Canceled". It raises on an unreadable date, so that row
        # is skipped with a warning instead of stopping the page.
        try:
            start = self.legistar_start(event)
        except ValueError:
            start = None
        if not title or start is None:
            self.logger.warning(
                "Skipping Legistar row without title or date: %s", event
            )
            return None
        if not TIME_RE.match(time_text) and not CANCEL_RE.search(time_text):
            self.logger.warning(
                "No meeting time in %r on %s, using 00:00",
                time_text,
                event.get("Meeting Date"),
            )

        location, notes = self._parse_location(event)
        meeting = Meeting(
            title=title,
            description=self._parse_description(event, notes),
            classification=self._parse_classification(title),
            start=start,
            end=None,
            all_day=False,
            time_notes=self._parse_time_notes(time_text, notes, location),
            location=location,
            links=self._parse_links(event),
            source=self.legistar_source(event),
        )
        agenda_label = self._text(event.get("Agenda"))
        meeting["status"] = self._get_status(
            meeting, text=" ".join([time_text, *notes, agenda_label])
        )
        return meeting

    def _parse_title(self, event):
        return self._text(event.get("Name"))

    def _parse_time_notes(self, time_text, notes, location):
        time_notes = [note for note in notes if TIME_NOTE_RE.search(note)]
        # No time listed (e.g. "Canceled"), so the start is 00:00.
        if not TIME_RE.match(time_text):
            time_notes.append(NO_TIME_NOTE)
        if location["name"] == "TBD":
            time_notes.append(NO_LOCATION_NOTE)
        return " ".join(time_notes)

    def _parse_location(self, event):
        """Return the location and any notes typed into the location cell."""
        text = " ".join(self._text(event.get("Meeting Location")).split())
        if not text:
            return {"name": "TBD", "address": ""}, []

        city_hall = CITY_HALL_RE.match(text)
        if city_hall:
            note = city_hall.group("note").strip()
            return dict(CITY_HALL), [note] if note else []

        venue_first = VENUE_FIRST_RE.match(text)
        if venue_first:
            return {
                "name": venue_first.group("name").strip(),
                "address": self._clean_address(venue_first.group("address")),
            }, []

        street_first = STREET_FIRST_RE.match(text)
        if street_first:
            address = f"{street_first.group('street')}, {street_first.group('city')}"
            return {
                "name": street_first.group("name").strip(),
                "address": self._clean_address(address),
            }, []

        self.logger.warning("Unrecognized meeting location %r", text)
        return {"name": text, "address": ""}, []

    def _clean_address(self, address):
        address = STATE_ZIP_RE.sub(r"PA \1", address.strip())
        if "philadelphia" not in address.lower():
            address = f"{address}, Philadelphia, PA"
        return address

    def _parse_description(self, event, notes):
        """Location-cell notes, then the non-document links (meeting details
        page and the accessible HTML versions of the agenda and minutes)."""
        lines = [note for note in notes if not TIME_NOTE_RE.search(note)]
        for column in DESCRIPTION_LINK_COLUMNS:
            value = event.get(column)
            if isinstance(value, dict) and value.get("url"):
                lines.append(f"{column}: {value['url']}")
        return "\n".join(lines)

    def _parse_classification(self, title):
        if "committee" in title.lower():
            return COMMITTEE
        return CITY_COUNCIL

    def _parse_links(self, event):
        """Meeting documents (PDFs). A cancellation notice posted in the
        agenda column is titled as one."""
        links = []
        for column, title in DOCUMENT_COLUMNS.items():
            value = event.get(column)
            if not (isinstance(value, dict) and value.get("url")):
                continue
            if column == "Agenda" and CANCEL_RE.search(value.get("label", "")):
                title = "Cancellation Notice"
            links.append({"href": value["url"], "title": title})
        return links

    def _legistar_id(self, meeting):
        match = LEGISTAR_ID_RE.search(meeting["source"])
        return match.group(1) if match else None

    def _get_status(self, item, text=""):
        """Check only the title and the given text, not the description,
        and compare start against the current time in Philadelphia. Core's
        check also treats "rescheduled" as cancelled, which would cancel the
        new meeting that says "RESCHEDULED FROM 11-30-2026 to 12-1-2026"."""
        if CANCEL_RE.search(f"{item['title']} {text}"):
            return CANCELLED
        if item["start"] < datetime.now(self.tzinfo).replace(tzinfo=None):
            return PASSED
        return TENTATIVE

    def _text(self, value):
        """Text of a Legistar cell, which is a str or a {"label", "url"} dict."""
        if isinstance(value, dict):
            value = value.get("label", "")
        return " ".join((value or "").split())

    def _handle_error(self, failure):
        """A failed calendar request means missing meetings. It is counted
        and reported once when the spider closes."""
        self._failed_requests += 1
        self.logger.warning("Legistar request failed: %r", failure.value)

    def _on_spider_closed(self, spider, reason):
        """Report one error per run if requests failed or no meetings were
        found, so a blocked run doesn't finish as a quiet success with 0
        meetings. Follows City-Bureau/city-scrapers-colgo#39."""
        problems = []
        if self._failed_requests:
            problems.append(f"{self._failed_requests} failed request(s)")
        if reason == "finished" and self._meetings_parsed == 0:
            problems.append("0 meetings parsed")
        if not problems:
            return
        self._report_error(
            PhipaCityCouncilSourceError(
                f"{self.name}: {'; '.join(problems)} "
                f"(finish_reason={reason}, meetings={self._meetings_parsed})"
            )
        )

    def _report_error(self, exc):
        """Report an error outside a callback the way Scrapy reports callback
        errors: ERROR log, spider_exceptions stat, and the spider_error signal
        that scrapy_sentry_errors forwards to Sentry."""
        self.logger.error(str(exc))
        self.crawler.stats.inc_value(
            f"spider_exceptions/{exc.__class__.__name__}", spider=self
        )
        self.crawler.signals.send_catch_log(
            signal=signals.spider_error,
            failure=Failure(exc),
            response=None,
            spider=self,
        )
