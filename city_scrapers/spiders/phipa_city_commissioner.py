import logging
import re
from datetime import datetime, time
from io import BytesIO

import scrapy
from city_scrapers_core.constants import BOARD
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import CityScrapersSpider
from dateutil.parser import parse as dateutil_parse
from pypdf import PdfReader
from scrapy import signals
from twisted.python.failure import Failure

# Silence pypdf's per-object warnings about the agendas' broken xref tables
logging.getLogger("pypdf").setLevel(logging.ERROR)


class PhipaCityCommissionerSourceError(Exception):
    """The meetings page or agendas could not be parsed."""


class PhipaCityCommissionerSpider(CityScrapersSpider):
    """
    Dates come from the meetings page; start time and location from each
    meeting's agenda PDF. Agenda problems are logged as warnings and the
    meeting falls back to midnight and a TBD location.

    Sentry gets one error per run if the meetings page fails or lists no
    dates, no agenda gives a start time, or the newest `recent_agendas`
    agendas all give none (a likely agenda layout change).
    """

    name = "phipa_city_commissioner"
    agency = "Philadelphia City Commissioners"
    timezone = "America/New_York"
    base_url = "https://vote.phila.gov/resources-data/commissioner-meetings/commissioner-meetings/"  # noqa
    videos_url = "https://www.youtube.com/@philadelphiacitycommissioners/streams"
    recent_agendas = 3
    # Fixed time in meeting IDs, so a missing agenda time doesn't change them
    id_time = time(11, 0)

    location_tbd = {"name": "TBD", "address": ""}
    time_notes_tbd = "Start time not available; please check the meeting agenda."

    # e.g. "Date: 11-23-26"
    date_re = re.compile(r"(\d{1,2})-(\d{1,2})-(\d{2,4})")
    # e.g. "November 23, 2026 – 12:00 P.M."
    agenda_datetime_re = re.compile(
        r"(?P<date>[A-Z][a-z]+\.? \d{1,2},? \d{4})\s*[–—-]\s*"
        r"(?P<time>\d{1,2}(?::\d{2})?\s*[AaPp]\.?\s*[Mm]\.?)"
    )
    # e.g. "City Hall, Room 653 1400 John F. Kennedy Blvd. Philadelphia, PA 19107"
    location_re = re.compile(
        r"^(?P<name>.*?)\s*(?P<street>\b\d+\s+[A-Za-z].*?),?\s+"
        r"(?P<city>[A-Za-z]+,\s*[A-Z]{2}\s*\d{5})"
    )
    # e.g. "I. Call to Order"
    first_item_re = re.compile(r"^\s*I\.\s", re.MULTILINE)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._failed_listing_requests = 0
        self._listing_dates = 0
        self._agenda_results = []

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    def start_requests(self):
        yield scrapy.Request(
            self.base_url, callback=self.parse, errback=self._listing_failed
        )

    def parse(self, response):
        """Request each dated row's agenda, or yield the meeting if it has none."""
        for item in response.css("table tr td"):
            date_text = " ".join(item.css("::text").getall())
            match = self.date_re.search(date_text)
            if not match:
                continue
            self._listing_dates += 1
            meeting = Meeting(
                title="City Commissioners Board Meetings",
                description="",
                classification=BOARD,
                start=self._parse_start(match),
                end=None,
                all_day=False,
                time_notes=self.time_notes_tbd,
                location=dict(self.location_tbd),
                links=self._parse_links(item, response),
                source=response.url,
            )
            agenda_url = self._parse_agenda_url(meeting["links"])
            if agenda_url:
                yield scrapy.Request(
                    agenda_url,
                    callback=self._parse_agenda,
                    errback=self._agenda_failed,
                    dont_filter=True,
                    cb_kwargs={"meeting": meeting},
                )
            else:
                self.logger.warning(
                    "No agenda link for meeting on %s", meeting["start"].date()
                )
                yield self._finalize(meeting)

    def _parse_agenda(self, response, meeting):
        """Fill in start time and location from the agenda PDF."""
        try:
            text = self._pdf_text(response.body)
        except Exception as e:
            self.logger.warning("Could not read agenda %s: %s", response.url, e)
            self._record_agenda(meeting, has_time=False)
            yield self._finalize(meeting)
            return

        match = self.agenda_datetime_re.search(text)
        start = self._parse_agenda_start(meeting["start"], match) if match else None
        if start:
            meeting["start"] = start
            meeting["time_notes"] = ""
        else:
            self.logger.warning("No start time found in agenda %s", response.url)
        self._record_agenda(meeting, has_time=bool(start))

        location = self._parse_agenda_location(text)
        if location:
            meeting["location"] = location
        else:
            self.logger.warning("No location found in agenda %s", response.url)
        yield self._finalize(meeting)

    def _agenda_failed(self, failure):
        self.logger.warning(
            "Could not fetch agenda %s: %r", failure.request.url, failure.value
        )
        meeting = failure.request.cb_kwargs["meeting"]
        self._record_agenda(meeting, has_time=False)
        yield self._finalize(meeting)

    def _listing_failed(self, failure):
        self._failed_listing_requests += 1
        self.logger.warning(
            "Could not fetch meetings page %s: %r",
            getattr(failure.request, "url", ""),
            failure.value,
        )

    def _record_agenda(self, meeting, has_time):
        self._agenda_results.append((meeting["start"].date(), has_time))

    def _finalize(self, meeting):
        meeting["status"] = self._get_status(meeting)
        listed = datetime.combine(meeting["start"].date(), self.id_time)
        meeting["id"] = self._get_id({**meeting, "start": listed})
        return meeting

    def _on_spider_closed(self, spider, reason):
        """Send one error to Sentry if the run looks broken."""
        problems = []
        if self._failed_listing_requests:
            problems.append("meetings page request failed")
        elif reason == "finished" and self._listing_dates == 0:
            problems.append("no meeting dates found on the meetings page")
        elif reason == "finished":
            problems.extend(self._agenda_problems())

        if problems:
            self._report_error(
                PhipaCityCommissionerSourceError(
                    f"{self.name}: {'; '.join(problems)} (finish_reason={reason})"
                )
            )

    def _agenda_problems(self):
        """No agenda gave a start time, or the newest ones all gave none."""
        results = self._agenda_results
        if not results:
            return []
        if not any(has_time for _, has_time in results):
            return [f"no start time found in any of the {len(results)} agenda(s)"]
        newest = sorted(results, reverse=True)[: self.recent_agendas]
        if len(newest) == self.recent_agendas and not any(ok for _, ok in newest):
            dates = ", ".join(str(date) for date, _ in newest)
            return [
                f"no start time found in the newest {len(newest)} agendas "
                f"({dates}); the agenda layout may have changed"
            ]
        return []

    def _report_error(self, exc):
        """Send exc to Sentry via the spider_error signal.

        Logged as a warning, since ERROR logs would also reach Sentry.
        """
        self.logger.warning(str(exc))
        self.crawler.stats.inc_value(
            f"spider_exceptions/{exc.__class__.__name__}", spider=self
        )
        self.crawler.signals.send_catch_log(
            signal=signals.spider_error,
            failure=Failure(exc),
            response=None,
            spider=self,
        )

    def _pdf_text(self, body):
        """Text of the agenda's first page."""
        return PdfReader(BytesIO(body)).pages[0].extract_text() or ""

    def _parse_agenda_start(self, start, match):
        """Listed date with the agenda's start time."""
        time_str = re.sub(r"[\s.]", "", match.group("time")).upper()
        try:
            start_time = dateutil_parse(time_str).time()
        except (ValueError, OverflowError):
            self.logger.warning("Could not parse agenda time %r", match.group("time"))
            return None
        try:
            agenda_date = dateutil_parse(match.group("date")).date()
            if agenda_date != start.date():
                self.logger.warning(
                    "Agenda date %s does not match listed date %s",
                    agenda_date,
                    start.date(),
                )
        except (ValueError, OverflowError):
            pass
        return datetime.combine(start.date(), start_time)

    def _parse_agenda_location(self, text):
        """Name and address in the three lines above the first agenda item."""
        end = self.first_item_re.search(text)
        header = text[: end.start() if end else None]
        lines = [line.strip() for line in header.splitlines() if line.strip()]
        match = self.location_re.search(" ".join(lines[-3:]))
        if not match:
            return None
        name = match.group("name").strip(" ,")
        address = f"{match.group('street').strip(' ,')}, {match.group('city')}"
        return {"name": name or address, "address": address}

    def _parse_start(self, match):
        """Listed date at midnight."""
        month, day, year = (int(g) for g in match.groups())
        if year < 100:
            year += 2000
        return datetime(year, month, day)

    def _parse_links(self, item, response):
        """All documents in the row."""
        links = []
        for a in item.css("a[href]"):
            title = " ".join(" ".join(a.css("::text").getall()).split())
            links.append(
                {
                    "href": response.urljoin(a.attrib["href"]),
                    "title": title or "Agenda",
                }
            )
        return links + [{"href": self.videos_url, "title": "YouTube Live Page"}]

    def _parse_agenda_url(self, links):
        """Agenda URL, preferring an amended one."""
        agendas = [link for link in links if "agenda" in link["title"].lower()]
        amended = [link for link in agendas if "amended" in link["title"].lower()]
        return (amended or agendas or [{}])[0].get("href")
