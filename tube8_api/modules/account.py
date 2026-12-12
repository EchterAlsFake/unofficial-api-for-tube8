"""Read the Tube8 dashboard and watch history with a request-local session."""

import json
import re
from collections.abc import Mapping
from copy import copy
from http.cookiejar import CookieJar
from urllib.parse import parse_qs, urljoin, urlsplit

from base_api import BaseCore, LoginFailed, PageInfo
from base_api.modules.errors import HTTPStatusError, RateLimitError
from base_api.modules.static_functions import parse_retry_after
from base_api.modules.urls import FetchedText
from curl_cffi.requests import Cookies
from selectolax.lexbor import LexborHTMLParser

from tube8_api.modules.consts import extractor_search

ORIGIN = "https://www.tube8.com"
SessionCookies = CookieJar | Mapping[str, str]
_LIBRARY = re.compile(
    r"/|/watch-history/(?:\?page=[1-9][0-9]*)?|"
    r"/user/[0-9]+/(?:videos-data/\?f=favorited|(?:pornstars|channels)-data/\?f=recent)"
    r"(?:&page=[1-9][0-9]*)?"
)


class AccountReader:
    """Keep the login cookie out of the core's public session and page cache."""

    def __init__(self, core: BaseCore, cookies: SessionCookies):
        self.core = core
        self.configuration = core.configuration
        self._cookies = Cookies()
        if isinstance(cookies, CookieJar):
            for cookie in cookies:
                if (cookie.name == "il" and cookie.value and not cookie.is_expired()
                        and cookie.domain.lstrip(".").lower() in {"tube8.com", "www.tube8.com"}):
                    scoped = copy(cookie)
                    scoped.secure = True
                    self._cookies.jar.set_cookie(scoped)
        elif isinstance(cookies, Mapping) and cookies.get("il"):
            self._cookies.set("il", cookies["il"], domain="www.tube8.com", secure=True)
        if not self._cookies:
            raise LoginFailed("Supply cookies from a signed-in Tube8 session.")

    def copy_cookies(self) -> CookieJar:
        jar = CookieJar()
        for cookie in self._cookies.jar:
            jar.set_cookie(copy(cookie))
        return jar

    def clear_cookies(self) -> None:
        self._cookies.clear()

    async def fetch_text(self, url: str, *, method: str = "GET") -> str:
        if method != "GET" or not url.startswith(ORIGIN) or not _LIBRARY.fullmatch(url[len(ORIGIN):]):
            raise ValueError("Expected a read-only Tube8 account page.")
        if not self._cookies:
            raise LoginFailed("The Tube8 session was cleared.")
        self.core.initialize_session()
        await self.core.enforce_delay()
        session = self.core.session
        assert session is not None
        response = await session.request(
            "GET", url, cookies=self._cookies, discard_cookies=True, allow_redirects=False
        )
        if response.status_code == 429:
            raise RateLimitError("Tube8 temporarily limited account requests.", url,
                                 retry_after=parse_retry_after(self.core.logger, response))
        if response.status_code in {401, 403} or 300 <= response.status_code < 400:
            raise LoginFailed("Tube8 rejected this session. Sign in again.")
        if response.status_code >= 400:
            raise HTTPStatusError("Could not open the Tube8 list.", response.status_code, url)
        return FetchedText(response.text, url=response.url)

    async def profile_path(self) -> str:
        parser = signed_in_page(await self.fetch_text(ORIGIN + "/"))
        link = parser.css_first("a.userMenuItem.js_subscription[href]")
        path = urlsplit(link.attributes["href"]).path if link else ""
        if not re.fullmatch(r"/user/[0-9]+/", path):
            raise ValueError("Missing Tube8 dashboard link.")
        return path


def signed_in_page(content: str) -> LexborHTMLParser:
    parser = LexborHTMLParser(content)
    if not parser.css_first("a#user-logout[href]"):
        raise LoginFailed("Tube8 did not recognize the signed-in session.")
    return parser


def _item_url(href: str, pattern: str) -> str:
    parts = urlsplit(urljoin(ORIGIN, href))
    if (parts.scheme != "https" or parts.netloc != "www.tube8.com"
            or not re.fullmatch(pattern, parts.path)):
        raise ValueError("Unexpected Tube8 library link.")
    return ORIGIN + parts.path


def video_url(href: str, video_id: str) -> str:
    if not video_id.isdecimal():
        raise ValueError("Missing Tube8 video ID.")
    return _item_url(href, rf"/(?:porn-video|video)/{video_id}/?")


def history_rows(content: str):
    parser = signed_in_page(content)
    listing = parser.css_first("#js_watch-history")
    if listing is None:
        if parser.css_first(".noWatchHistory-wrapper"):
            return
        raise ValueError("Missing Tube8 watch history.")
    for row in extractor_search(listing.html):
        row["url"] = video_url(row["url"], row["video_id"])
        yield row


def dashboard(content: str) -> dict:
    try:
        block = json.loads(content)["data"]
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError("Invalid Tube8 dashboard response.") from error
    if not isinstance(block, dict) or block.get("success") is not True or not isinstance(block.get("data"), list):
        raise ValueError("Tube8 did not return a dashboard list.")
    return block


def dashboard_page(content, page, rows):
    pager = dashboard(content)["pagination"]
    current = parse_qs(urlsplit(pager["currentPage"]).query).get("page", ["1"])
    return PageInfo(current_page=int(current[0]), total_pages=int(pager["totalPages"]))


def dashboard_rows(content: str, *, tab: str):
    for row in dashboard(content)["data"]:
        if tab == "videos":
            video_id = str(row["id"])
            yield {
                "url": video_url(row["link"], video_id),
                "video_id": video_id,
                "title": row["title"],
                "duration": row.get("duration"),
                "thumbnail": row.get("thumbPC"),
                "views": str(row["views"]) if row.get("views") is not None else None,
                "author_name": row.get("uploaderName"),
                "uploader_url": urljoin(ORIGIN, row["uploaderUrl"]) if row.get("uploaderUrl") else None,
                "is_private": row.get("isPrivate"),
            }
        elif tab == "channels":
            yield {"url": _item_url(row["url"], r"/channel/[^/]+/?"), "name": row["channelName"]}
        else:
            yield {"url": _item_url(row["url"], r"/(?:pornstar|amateur)/[^/]+/?"), "name": row["name"]}
