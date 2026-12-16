import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

import pytz
from city_scrapers_core.constants import BOARD
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import CityScrapersSpider
from dateutil.relativedelta import relativedelta
from scrapy import Request, signals
from twisted.python.failure import Failure
from w3lib.url import add_or_replace_parameters


class PhipaZoningBoaError(Exception):
    """The ZBA sources could not be read as expected."""


class PhipaZoningBoaSpider(CityScrapersSpider):
    """One meeting per ZBA hearing session, from the City's appeals data, with
    accepted documents from Quickbase and hearing videos from YouTube."""

    name = "phipa_zoning_boa"
    agency = "Zoning Board of Adjustment"
    timezone = "America/New_York"
    title = "Zoning Board of Adjustment Hearing"
    location = {
        "name": "Zoning Board of Adjustment, Room 18-002",
        "address": "1515 Arch Street, 18th Floor, Philadelphia, PA 19102",
    }

    participation_info = (
        "If you want to attend a ZBA hearing and comment on a case, check the ZBA "
        "calendar to see when the case will be heard. You can participate in "
        "person, online, by phone, or in writing.\n\n"
        "You must register your appearance if you want to become an interested "
        "party to a case. Being an interested party entitles you to receive "
        "notification of any decision or additional hearings. It also allows you "
        "to request a reconsideration and rehearing after the Board makes a final "
        "decision on a case.\n\n"
        "In person\n"
        "ZBA hearings are open to in-person attendance by anyone. Hearings are "
        "held at 1515 Arch Street on the 18th floor in Room 18-002.\n\n"
        "Online\n"
        "You can join a ZBA hearing online with a computer, tablet, or smartphone "
        "by registering for the ZBA hearing Zoom webinar. If you identify a "
        "specific appeal or property in your registration, the registration will "
        "serve as your \u201cNotice of Appearance,\u201d and you will become an "
        "interested party to the case.\n"
        "After you join the meeting, listen for instructions from the board or "
        "staff.\n\n"
        "For more additional information, read here\n"
        "https://www.phila.gov/services/zoning-planning-development/"
        "participate-in-a-zoning-board-of-adjustment-hearing/"
    )

    years_back = 2
    # Recordings are added to the playlist within days of the hearing
    max_video_lag = timedelta(days=30)

    appeals_api_url = "https://phl.carto.com/api/v2/sql"
    calendar_url = "https://li.phila.gov/zba-appeals-calendar"
    quickbase_base = "https://redevelopmentauthority.quickbase.com"
    # "Public Submissions" table of the ZBA Case Document Submission app
    submissions_url = f"{quickbase_base}/db/bsp2by6kc"

    youtube_playlist_id = "PL3PO7BmRkHljf4YeWY-WlyExjlx08joav"
    youtube_api_url = "https://www.googleapis.com/youtube/v3/playlistItems"

    # Quickbase field IDs in the Public Submissions table
    fid_record_id = 3
    fid_mi_number = 38
    fid_hearing_date = 43
    fid_approved = 131  # "ZBA Attorney Review - All documents approved"
    # (type of document, document file) pairs for the 10 document slots
    doc_fields = [
        (17, 18),
        (19, 20),
        (21, 22),
        (45, 46),
        (48, 49),
        (51, 52),
        (80, 81),
        (84, 85),
        (88, 89),
        (92, 93),
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._problems = []
        self._failed_requests = 0
        self._appeals = []
        self._docs_by_mi = {}
        self._video_map = {}
        self._videos_seen = 0
        self._meetings_parsed = 0
        now = datetime.now(pytz.timezone(self.timezone))
        self.cutoff_date = (now - relativedelta(years=self.years_back)).date()

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    def start_requests(self):
        sql = (
            "SELECT appealnumber, meetingnumber, address, scheduleddate "
            "FROM appeals "
            "WHERE applicationtype IN ('Zoning Board of Adjustment', 'RB_ZBA') "
            f"AND scheduleddate >= '{self.cutoff_date:%Y-%m-%d}' "
            "ORDER BY scheduleddate, appealnumber"
        )
        yield Request(
            f"{self.appeals_api_url}?{urlencode({'q': sql})}",
            callback=self.parse,
            errback=self._request_failed,
        )

    def parse(self, response):
        try:
            self._appeals = json.loads(response.text)["rows"]
        except (ValueError, KeyError, TypeError) as e:
            self._add_problem(f"could not read appeals from {response.url}: {e!r}")
            return
        yield Request(
            self._submissions_query_url(self.cutoff_date),
            callback=self.parse_documents,
            errback=self._documents_failed,
            dont_filter=True,
        )

    def parse_documents(self, response):
        try:
            submissions = json.loads(response.text)["data"]
            self._docs_by_mi = self._parse_documents_by_mi(submissions)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            self._add_problem(
                f"could not read accepted documents from {response.url}: {e!r}"
            )
            self._docs_by_mi = {}
        yield from self._request_youtube_videos()

    def _documents_failed(self, failure):
        self._request_failed(failure)
        yield from self._request_youtube_videos()

    def _submissions_query_url(self, start_date):
        clist = [self.fid_record_id, self.fid_mi_number, self.fid_hearing_date]
        for type_fid, file_fid in self.doc_fields:
            clist.extend([type_fid, file_fid])
        query = (
            f"{{'{self.fid_hearing_date}'.OAF.'{start_date:%Y-%m-%d}'}}"
            f"AND{{'{self.fid_approved}'.EX.'1'}}"
        )
        params = {
            "a": "JBI_Query_V1",
            "query": query,
            "clist": ".".join(str(fid) for fid in clist),
            "slist": str(self.fid_record_id),
        }
        return f"{self.submissions_url}?{urlencode(params)}"

    def _request_youtube_videos(self, page_token=None):
        api_key = self.settings.get("YOUTUBE_API_KEY")
        if not api_key:
            self._add_problem("YOUTUBE_API_KEY not set, skipping video links")
            yield from self._parse_meetings()
            return

        params = {
            "part": "snippet",
            "playlistId": self.youtube_playlist_id,
            "maxResults": "50",
            "fields": "nextPageToken,items(snippet(title,publishedAt,"
            "resourceId/videoId))",
        }
        if page_token:
            params["pageToken"] = page_token
        yield Request(
            add_or_replace_parameters(self.youtube_api_url, params),
            # Keeps the key out of logged URLs
            headers={"X-Goog-Api-Key": api_key},
            callback=self._parse_youtube_videos,
            errback=self._youtube_failed,
            dont_filter=True,
        )

    def _youtube_failed(self, failure):
        self._request_failed(failure)
        yield from self._parse_meetings()

    def _parse_youtube_videos(self, response):
        try:
            data = json.loads(response.text)
            items = data.get("items", [])
        except (ValueError, AttributeError) as e:
            self._add_problem(f"could not read YouTube API response: {e!r}")
            yield from self._parse_meetings()
            return

        reached_cutoff = False
        for item in items:
            snippet = item.get("snippet", {})
            title = snippet.get("title", "")
            video_id = snippet.get("resourceId", {}).get("videoId")
            if not video_id or title in ("Private video", "Deleted video"):
                continue
            # Stop paging by date added, as title dates can have typos
            added = self._parse_published_date(snippet.get("publishedAt"))
            if added and added < self.cutoff_date:
                reached_cutoff = True
            video_date = self._parse_video_date(title)
            if not video_date:
                self.logger.warning(f"No date found in YouTube video title {title!r}")
                continue
            if added:
                video_date = self._fix_title_year(video_date, added, title)
            self._videos_seen += 1
            if video_date < self.cutoff_date:
                continue
            self._video_map.setdefault(video_date, []).append(
                (snippet.get("publishedAt") or "", video_id)
            )

        next_token = data.get("nextPageToken")
        if next_token and not reached_cutoff:
            yield from self._request_youtube_videos(next_token)
            return
        if not self._videos_seen:
            self._add_problem("no dated videos found in the YouTube playlist")
        yield from self._parse_meetings()

    def _parse_published_date(self, value):
        if not value:
            return None
        try:
            return datetime.strptime(value[:10], "%Y-%m-%d").date()
        except ValueError:
            return None

    def _parse_video_date(self, title):
        for month, day, year in re.findall(
            r"\b(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})\b", title
        ):
            year = int(year)
            if year < 100:
                year += 2000
            try:
                return date(year, int(month), int(day))
            except ValueError:
                continue
        return None

    def _fix_title_year(self, video_date, added, title):
        """Use the year the video was added when the title's year is a typo."""
        if timedelta(0) <= added - video_date <= self.max_video_lag:
            return video_date
        for year in (added.year, added.year - 1):
            try:
                fixed = video_date.replace(year=year)
            except ValueError:
                continue
            if timedelta(0) <= added - fixed <= self.max_video_lag:
                self.logger.info(f"Using {fixed} for YouTube video title {title!r}")
                return fixed
        return video_date

    def _video_links(self, day):
        videos = sorted(self._video_map.get(day, []))
        links = []
        for i, (_, video_id) in enumerate(videos, start=1):
            title = "Video" if len(videos) == 1 else f"Video (Part {i})"
            links.append(
                {"title": title, "href": f"https://www.youtube.com/watch?v={video_id}"}
            )
        return links

    def _parse_meetings(self):
        sessions = defaultdict(list)
        for appeal in self._appeals:
            start = self._parse_start(appeal.get("scheduleddate"))
            if start:
                sessions[start].append(appeal)
            else:
                self.logger.warning(f"Skipping appeal without a valid date: {appeal}")

        for start in sorted(sessions):
            session_appeals = sessions[start]
            meeting = Meeting(
                title=self.title,
                description=self._parse_description(session_appeals),
                classification=BOARD,
                start=start,
                end=None,
                all_day=False,
                time_notes="",
                location=self.location,
                links=self._parse_links(session_appeals)
                + self._video_links(start.date()),
                source=self._parse_source(start),
            )
            meeting["status"] = self._get_status(meeting, text=self.title)
            meeting["id"] = self._get_id(meeting)
            self._meetings_parsed += 1
            yield meeting

    def _parse_start(self, value):
        """Convert the UTC scheduled date to naive local time."""
        if not value:
            return None
        try:
            dt_utc = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError):
            return None
        return (
            dt_utc.replace(tzinfo=pytz.utc)
            .astimezone(pytz.timezone(self.timezone))
            .replace(tzinfo=None)
        )

    def _parse_description(self, appeals):
        lines = ["Appeals scheduled for this session:"]
        for appeal in appeals:
            parts = [
                appeal.get("appealnumber"),
                appeal.get("address"),
                appeal.get("meetingnumber"),
            ]
            lines.append(" - ".join(p.strip() for p in parts if p and p.strip()))
        return "\n".join(lines) + "\n\n" + self.participation_info

    def _field_value(self, record, fid):
        value = record.get(str(fid), {}).get("value")
        if isinstance(value, dict) and "inputValue" in value:
            return value["inputValue"]
        return value

    def _parse_documents_by_mi(self, submissions):
        """Map meeting ID -> list of (document type, file name, URL)."""
        docs_by_mi = defaultdict(list)
        for record in submissions:
            mi_number = (self._field_value(record, self.fid_mi_number) or "").strip()
            if not mi_number:
                continue
            for type_fid, file_fid in self.doc_fields:
                file_value = self._field_value(record, file_fid)
                if not isinstance(file_value, dict) or not file_value.get("url"):
                    continue
                versions = file_value.get("versions") or []
                file_name = versions[-1].get("fileName") if versions else ""
                doc_type = (self._field_value(record, type_fid) or "").strip()
                docs_by_mi[mi_number.upper()].append(
                    (doc_type, file_name or "Document", file_value["url"])
                )
        return docs_by_mi

    def _parse_links(self, appeals):
        links = []
        seen = set()
        for appeal in appeals:
            mi_number = (appeal.get("meetingnumber") or "").strip().upper()
            label = appeal.get("appealnumber") or mi_number
            for doc_type, file_name, url in self._docs_by_mi.get(mi_number, []):
                href = f"{self.quickbase_base}{url}"
                if href in seen:
                    continue
                seen.add(href)
                title_parts = [label, doc_type, file_name]
                links.append(
                    {
                        "title": " - ".join(p for p in title_parts if p),
                        "href": href,
                    }
                )
        return links

    def _parse_source(self, start):
        # The calendar's end date is exclusive
        next_day = start + timedelta(days=1)
        params = {
            "from": f"{start.month}-{start.day}-{start.year}",
            "to": f"{next_day.month}-{next_day.day}-{next_day.year}",
            "region": "all",
        }
        return f"{self.calendar_url}?{urlencode(params)}"

    def _request_failed(self, failure):
        self._failed_requests += 1
        request = getattr(failure, "request", None)
        url = request.url if request else self.appeals_api_url
        self._add_problem(f"request to {url} failed: {failure.value!r}")

    def _add_problem(self, problem):
        self.logger.warning(problem)
        self._problems.append(problem)

    def _on_spider_closed(self, spider, reason):
        problems = list(self._problems)
        if reason == "finished" and self._meetings_parsed == 0:
            problems.append("0 meetings parsed")
        if not problems:
            return
        self._report_error(
            PhipaZoningBoaError(
                f"{self.name}: {'; '.join(problems)} (finish_reason={reason}, "
                f"failed_requests={self._failed_requests}, "
                f"appeals={len(self._appeals)}, "
                f"appeals_with_documents={len(self._docs_by_mi)}, "
                f"video_days={len(self._video_map)}, "
                f"meetings={self._meetings_parsed})"
            )
        )

    def _report_error(self, exc):
        self.logger.error(str(exc))
        self.crawler.stats.inc_value(f"spider_exceptions/{exc.__class__.__name__}")
        self.crawler.signals.send_catch_log(
            signal=signals.spider_error,
            failure=Failure(exc),
            response=None,
            spider=self,
        )
