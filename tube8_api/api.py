from __future__ import annotations

from base_api import (
    paginated_stream,
    PageInfo,
    validate_pagination,
    VideoUnavailable,
    ScrapeStream,
)
from urllib.parse import urlsplit
from base_api.modules.pagination import linked_page
from urllib.parse import urljoin
import re
from functools import partial
import json
import asyncio
import logging
import argparse

from tube8_api.modules import account as library, errors as provider_errors
from base_api import update_url_query
from base_api import profile_base_url
from base_api.modules.provider import fetch_content, download_errors, download_hls
from base_api.modules.logger import configure_app_logging, get_logger

from base_api.modules.static_functions import str_to_bool

from typing import AsyncGenerator, ClassVar, Any, Literal
from http.cookiejar import CookieJar
from dataclasses import dataclass
from curl_cffi import AsyncSession
from selectolax.lexbor import LexborHTMLParser
from base_api.modules.type_hints import DownloadReport
from base_api.modules.config import IteratorConfig, RuntimeConfig
from base_api import (
    BaseCore,
    BaseMedia,
    DownloadConfigHLS,
    ErrorAction,
    ErrorMode,
    Helper,
    MediaLoadError,
    MediaLoadErrors,
    RetryPolicy,
    ScrapeErrorContext,
    ScrapeResult,
    media_field,
    is_resource_gone,
    default_on_error,
    scrape_stream,
    build_m3u8_master,
    parse_duration,
    make_iterator_config as _base_make_iterator_config,
)

from tube8_api.modules.consts import HEADERS, COOKIES, extractor_search
from tube8_api.modules.errors import (NetworkError, NotFound, UnknownNetworkError, BotDetection, ProxyError,
                                      DownloadFailed)


logger = get_logger(__name__)


def make_iterator_config(
    load_specific_sources: tuple[str, ...] = ("html",),
    *,
    item_retry: RetryPolicy | None = RetryPolicy(max_attempts=3),
    page_retry: RetryPolicy | None = RetryPolicy(max_attempts=3),
    **kwargs: Any,
) -> IteratorConfig:
    return _base_make_iterator_config(
        load_specific_sources=load_specific_sources,
        item_retry=item_retry,
        page_retry=page_retry,
        **kwargs,
    )


_contains_resource_gone = is_resource_gone
on_error = default_on_error



async def get_html_content(core: BaseCore, url: str, *, owner=None) -> str:
    return await fetch_content(core, url, logger=logger, owner=owner,
                               error_types=provider_errors)



@dataclass(kw_only=True, slots=True)
class Video(BaseMedia):
    url: str
    core: BaseCore
    video_id: str | None = media_field("html")
    duration: str | int | None = media_field("html")
    thumbnail: str | None = media_field("html")
    embed_url: str | None = media_field("html")
    views: str | None = media_field("html")
    publish_date: str | None = media_field("html")
    publish_date_thumbnail: str | None = media_field("html")
    description: str | None = media_field("html")
    title: str | None = media_field("html")
    author_name: str | None = media_field("html")
    m3u8_url: str | None = media_field("html")
    m3u8_base_url: str | None = media_field("playback")
    media_definitions: list[dict] | None = media_field("html")

    # Optional
    preview_video_url: str | None = None
    performers: list[str] | None = None
    uploader_url: str | None = None
    uploader_id: str | None = None
    uploader_type: str | None = None
    rating_percent: str | None = None
    is_private: bool | None = None

    loader_methods: ClassVar[dict[str, str]] = {"html": "_load_html", "playback": "_load_playback"}
    LAYOUT_ANCHORS: ClassVar[tuple[str, ...]] = (
        "#pageWrapper",
        "#watch-container",
        "#videoContainer",
    )

    async def _load_html(self) -> dict[str, object]:
        html_content = await get_html_content(url=self.url, core=self.core, owner=self)
        return await asyncio.to_thread(self._extract_html, html_content)

    async def _load_playback(self) -> dict[str, object]:
        url = await self.get_field("m3u8_url")
        master = None
        if isinstance(url, str) and url:
            try:
                content = await get_html_content(core=self.core, url=url, owner=self)
                master = self.get_m3u8_base_url(content)
            except Exception:
                logger.warning("Failed to fetch or build master m3u8 for %s", self.url, exc_info=True)
        return {"m3u8_base_url": master}

    def _parse_player_config(self, html_content: str) -> dict:
        idx = html_content.find("playervars:")
        if idx != -1:
            brace_idx = html_content.find("{", idx)
            if brace_idx != -1:
                try:
                    obj, _ = json.JSONDecoder().raw_decode(html_content[brace_idx:])
                    if isinstance(obj, dict):
                        return obj
                except Exception as e:
                    logger.warning("Failed to decode playervars JSON for %s: %s", self.url, e, exc_info=True)

        idx = html_content.find("mainRoll:")
        if idx != -1:
            brace_idx = html_content.find("{", idx)
            if brace_idx != -1:
                try:
                    obj, _ = json.JSONDecoder().raw_decode(html_content[brace_idx:])
                    if isinstance(obj, dict):
                        return obj
                except Exception as e:
                    logger.warning("Failed to decode mainRoll JSON for %s: %s", self.url, e, exc_info=True)

        match = re.search(r'["\']?mediaDefinitions?["\']?\s*:\s*(\[)', html_content)
        if match:
            try:
                arr, _ = json.JSONDecoder().raw_decode(html_content[match.start(1):])
                if isinstance(arr, list):
                    return {"mediaDefinitions": arr}
            except Exception as e:
                logger.warning("Failed to decode mediaDefinitions for %s: %s", self.url, e, exc_info=True)

        return {}

    def _extract_html(self, html_content: str) -> dict:
        parser = LexborHTMLParser(html_content)

        # Verify layout anchors to detect page layout changes
        for anchor in self.LAYOUT_ANCHORS:
            if not parser.css_first(anchor):
                logger.warning(
                    "Layout anchor '%s' not found for %s. Page structure may have changed.",
                    anchor,
                    self.url,
                )

        config = self._parse_player_config(html_content)

        # Parse application/ld+json metadata if available
        video_obj: dict = {}
        image_obj: dict = {}
        ld_script = parser.css_first('script[type="application/ld+json"]')
        if ld_script:
            try:
                ld_data = json.loads(ld_script.text())
                graph = ld_data.get("@graph", [])
                if isinstance(graph, list):
                    for item in graph:
                        if isinstance(item, dict):
                            item_type = item.get("@type")
                            if item_type == "VideoObject":
                                video_obj = item
                            elif item_type == "ImageObject":
                                image_obj = item
            except Exception as e:
                logger.warning("Failed to parse application/ld+json for %s: %s", self.url, e, exc_info=True)

        # Video ID
        video_id = None
        watch_el = parser.css_first("#watch-container, div[data-video-id]")
        if watch_el:
            video_id = watch_el.attributes.get("data-video-id")
        if not video_id:
            video_id = config.get("viewkey")
        if not video_id and self.url:
            match = re.search(r'(?:porn-video|video)/(\d+)', self.url)
            if match:
                video_id = match.group(1)
        if not video_id:
            logger.warning("Could not extract video_id for %s", self.url)

        # Title
        title = config.get("video_title") or video_obj.get("name") or image_obj.get("name")
        if not title:
            title_el = parser.css_first("h1.videoTitle, h1.tm_videoTitle, h1")
            title = title_el.text(strip=True) if title_el else None
        if not title:
            m = re.search(r'video_title\s*:\s*[\'"]([^\'"]+)[\'"]', html_content)
            if m:
                title = m.group(1)
        if not title:
            logger.warning("Could not extract title for %s", self.url)

        # Duration
        raw_duration = config.get("video_duration") or config.get("duration") or video_obj.get("duration")
        if raw_duration is None:
            m = re.search(r'(?:video_duration|duration)\s*:\s*[\'"]?(\d+)[\'"]?', html_content)
            if m:
                raw_duration = m.group(1)
        duration = None
        if raw_duration is not None:
            duration = parse_duration(raw_duration)
        if duration is None:
            dur_el = parser.css_first("span.mgp_duration, .video-properties .video-duration span")
            if dur_el:
                duration = parse_duration(dur_el.text(strip=True))
        if duration is None:
            logger.warning("Could not extract duration for %s", self.url)

        # Thumbnail
        thumbnail = (
            config.get("image_url")
            or config.get("poster")
            or video_obj.get("thumbnailUrl")
            or image_obj.get("contentUrl")
            or image_obj.get("thumbnail")
        )
        if not thumbnail:
            m = re.search(r'(?:image_url|poster)\s*:\s*[\'"]([^\'"]+)[\'"]', html_content)
            if m:
                thumbnail = m.group(1)
        if not thumbnail:
            poster_el = parser.css_first("img.videoElementPoster, .mgp_videoPoster img, link[as='image']")
            if poster_el:
                thumbnail = poster_el.attributes.get("src") or poster_el.attributes.get("href")
        if not thumbnail:
            logger.warning("Could not extract thumbnail for %s", self.url)

        # Embed URL
        embed_url = video_obj.get("embedUrl")
        if not embed_url:
            embed_code = config.get("embedCode")
            if not embed_code:
                textarea = parser.css_first("textarea.embed-textarea")
                if textarea:
                    embed_code = textarea.text()
            if embed_code:
                match = re.search(r'src=[\'"]([^\'"]+)[\'"]', embed_code)
                if match:
                    src = match.group(1)
                    embed_url = src if src.startswith("http") else f"https://www.tube8.com{src}"
        if not embed_url and video_id:
            embed_url = f"https://www.tube8.com/embed/{video_id}/"
        if not embed_url:
            logger.warning("Could not extract embed_url for %s", self.url)

        # Views
        views = None
        view_el = parser.css_first(".feature-actionViews span.infoValue, span.tm_infoValue")
        if view_el:
            views = view_el.text(strip=True)
        elif video_obj.get("interactionCount") is not None:
            views = str(video_obj.get("interactionCount"))
        if not views:
            logger.warning("Could not extract views for %s", self.url)

        # Publish date
        publish_date = None
        date_el = parser.css_first("span.publishedDate")
        if date_el:
            publish_date = date_el.text(strip=True)
        elif video_obj.get("uploadDate"):
            publish_date = video_obj.get("uploadDate")
        if not publish_date:
            logger.warning("Could not extract publish_date for %s", self.url)

        publish_date_thumbnail = image_obj.get("datePublished") or publish_date

        # Description
        description = video_obj.get("description") or image_obj.get("description")
        if not description:
            meta_desc = parser.css_first("meta[name='description'], meta[property='og:description']")
            if meta_desc:
                description = meta_desc.attributes.get("content")

        # Author name
        author_name = image_obj.get("author") or video_obj.get("author")
        author_el = parser.css_first(
            ".video-uploaderInfoWrapper .submitByLink a, .submitByLink a, .va-info-text .submitByLink a"
        )
        if not author_name and author_el:
            author_name = author_el.text(strip=True)
        if not author_name:
            logger.warning("Could not extract author_name for %s", self.url)

        # Media definitions
        media_definitions = config.get("mediaDefinitions") or config.get("mediaDefinition") or []
        if not media_definitions:
            match = re.search(r'["\']?mediaDefinitions?["\']?\s*:\s*(\[)', html_content)
            if match:
                try:
                    arr, _ = json.JSONDecoder().raw_decode(html_content[match.start(1):])
                    if isinstance(arr, list):
                        media_definitions = arr
                except Exception as e:
                    logger.warning("Failed to decode mediaDefinitions for %s: %s", self.url, e, exc_info=True)
        if not media_definitions:
            logger.warning("No media definitions found for %s", self.url)

        # HLS m3u8 URL
        m3u8_url = None
        for media in media_definitions:
            if isinstance(media, dict) and media.get("format") == "hls":
                video_url = media.get("videoUrl")
                if video_url:
                    m3u8_url = video_url if str(video_url).startswith("http") else f"https://www.tube8.com{video_url}"
                    break
        if not m3u8_url:
            logger.warning("No HLS videoUrl found for %s", self.url)

        return {
            "video_id": video_id,
            "duration": duration,
            "thumbnail": thumbnail,
            "embed_url": embed_url,
            "views": views,
            "publish_date": publish_date,
            "publish_date_thumbnail": publish_date_thumbnail,
            "description": description,
            "title": title,
            "author_name": author_name,
            "m3u8_url": m3u8_url,
            "media_definitions": media_definitions,
        }

    @staticmethod
    def get_m3u8_base_url(stuff) -> str | None:
        """Convenience property to quickly get the main HLS adaptive stream path."""
        return build_m3u8_master(stuff)

    @download_errors(DownloadFailed)
    async def download(self, configuration: DownloadConfigHLS) -> bool | DownloadReport:
        return await download_hls(self, configuration)


@dataclass(kw_only=True, slots=True)
class UserHelper(BaseMedia):

    def __post_init__(self):
        profile_base_url(self.url, depth=2)

    url: str
    core: BaseCore
    name: str | None = media_field("html")

    loader_methods: ClassVar[dict[str, str]] = {"html": "_load_html"}
    LAYOUT_ANCHORS: ClassVar[tuple[str, ...]] = (
        "#pageWrapper",
        ".main-information",
    )

    async def _load_html(self) -> dict[str, object]:
        html_content = await get_html_content(core=self.core, url=self.url, owner=self)
        data = await asyncio.to_thread(self._extract_html, html_content)
        if not data.get("name"):
            raise ValueError(f"Profile identity not found at {self.url}")
        return data

    def _extract_html(self, html_content: str) -> dict:
        parser = LexborHTMLParser(html_content)

        # Verify layout anchors to detect page layout changes
        for anchor in self.LAYOUT_ANCHORS:
            if not parser.css_first(anchor):
                logger.warning(
                    "Layout anchor '%s' not found for %s. Page structure may have changed.",
                    anchor,
                    self.url,
                )

        # Extract name
        name = None
        name_el = parser.css_first("h1.name-title")
        if not name_el:
            name_el = parser.css_first(".name-wrapper h1, h1")
        if name_el:
            name = name_el.text(strip=True)

        if not name:
            meta_el = parser.css_first("meta[property='og:title'], meta[name='twitter:title']")
            if meta_el:
                content = meta_el.attributes.get("content")
                if content:
                    name = content.strip()

        if not name:
            logger.warning("Could not extract name for %s", self.url)

        return {
            "name": name,
        }

    def get_videos(
        self,
        pages: int | str = 1,
        iterator_config: IteratorConfig | None = None,
        *,
        start_page: int = 1,
    ) -> AsyncGenerator[ScrapeResult[Video], None]:
        validate_pagination(pages, start_page)
        url = self.resolved_url or self.url
        page_url = lambda page: update_url_query(url, page=page)
        return paginated_stream(
            core=self.core,
            constructor=Video,
            item_extractor=partial(extractor_search, base_url=url),
            iterator_config=iterator_config,
            page_url=page_url,
            pages=pages,
            start_page=start_page,
            page_info=lambda content, page, rows: _pagination_info(
                content, page, rows, page_url=page_url
            ),
        )


@dataclass(kw_only=True, slots=True)
class User(UserHelper):
    def get_videos(self, pages: int | str = 1, iterator_config=None, *, start_page=1):
        validate_pagination(pages, start_page)
        return ScrapeStream(_user_videos(self, pages, start_page, iterator_config))


@dataclass(kw_only=True, slots=True)
class Pornstar(UserHelper):
    pornstar_information: dict | None = media_field("html")

    LAYOUT_ANCHORS: ClassVar[tuple[str, ...]] = (
        "#pageWrapper",
        "#profileInfo",
        ".main-information",
    )

    def _extract_html(self, html_content: str) -> dict:
        data = UserHelper._extract_html(self, html_content)
        parser = LexborHTMLParser(html_content)

        info: dict[str, Any] = {}
        for item in parser.css(".info-stat"):
            lbl_el = item.css_first(".info-stat-label, p.info-stat-label")
            val_el = item.css_first(".info-stat-data, p.info-stat-data")
            if lbl_el and val_el:
                key = lbl_el.text(strip=True)
                val = val_el.text(strip=True)
                if key and val:
                    info[key] = val

        for wrapper in parser.css(".known-for-wrapper"):
            title_el = wrapper.css_first(".known-for-title")
            if title_el:
                title = title_el.text(strip=True).rstrip(":")
                tags = [t.text(strip=True) for t in wrapper.css(".known-for-text") if t.text(strip=True)]
                if title and tags:
                    info[title] = tags

        if not info:
            keys = [k.text(strip=True) for k in parser.css("p.info-stat-label") if k.text(strip=True)]
            values = [v.text(strip=True) for v in parser.css("p.info-stat-data") if v.text(strip=True)]
            for key, val in zip(keys, values):
                if key and val:
                    info[key] = val

        if not info:
            logger.warning("Could not extract pornstar_information for %s", self.url)
            data["pornstar_information"] = None
        else:
            data["pornstar_information"] = info

        return data


@dataclass(kw_only=True, slots=True)
class Amateur(UserHelper):
    LAYOUT_ANCHORS: ClassVar[tuple[str, ...]] = (
        "#pageWrapper",
        ".main-information",
    )


@dataclass(kw_only=True, slots=True)
class Channel(UserHelper):
    rank: str | None = media_field("html")
    views: str | None = media_field("html")
    videos_count: str | None = media_field("html")

    LAYOUT_ANCHORS: ClassVar[tuple[str, ...]] = (
        "#pageWrapper",
        ".main-information",
        ".main-stats-bar",
    )

    def _extract_html(self, html_content: str) -> dict:
        data = UserHelper._extract_html(self, html_content)
        parser = LexborHTMLParser(html_content)

        stats: dict[str, str] = {}
        for item in parser.css(".info-stat"):
            lbl_el = item.css_first(".info-stat-label, p.info-stat-label")
            val_el = item.css_first(".info-stat-data, p.info-stat-data")
            if lbl_el and val_el:
                key = lbl_el.text(strip=True).lower()
                val = val_el.text(strip=True)
                if key and val:
                    stats[key] = val

        if not stats:
            keys = [k.text(strip=True).lower() for k in parser.css("p.info-stat-label") if k.text(strip=True)]
            values = [v.text(strip=True) for v in parser.css("p.info-stat-data") if v.text(strip=True)]
            for key, val in zip(keys, values):
                if key and val:
                    stats[key] = val

        rank = stats.get("rank") or stats.get("rang") or stats.get("channel rank") or stats.get("model rank")
        if not rank:
            for k, v in stats.items():
                if "rank" in k:
                    rank = v
                    break

        views = stats.get("views") or stats.get("vues") or stats.get("aufrufe")
        if not views:
            for k, v in stats.items():
                if "view" in k:
                    views = v
                    break

        videos_count = stats.get("videos") or stats.get("vidéos") or stats.get("videos count") or stats.get("video count")
        if not videos_count:
            for k, v in stats.items():
                if "video" in k:
                    videos_count = v
                    break

        # Fallback to positional info-stat-data if labels were not matching
        all_data = [e.text(strip=True) for e in parser.css("p.info-stat-data") if e.text(strip=True)]
        if not rank and len(all_data) > 0:
            rank = all_data[0]
        if not views and len(all_data) > 1:
            views = all_data[1]

        if not rank:
            logger.warning("Could not extract rank for %s", self.url)
        if not views:
            logger.warning("Could not extract views for %s", self.url)
        if not videos_count:
            logger.warning("Could not extract videos_count for %s", self.url)

        data.update({
            "rank": rank,
            "views": views,
            "videos_count": videos_count,
        })
        return data


def _account_video(*, core: library.AccountReader, **fields) -> Video:
    return Video(core=core.core, **fields)


def _subscription(*, core: library.AccountReader, **fields) -> Pornstar | Amateur | Channel:
    section = urlsplit(fields["url"]).path.split("/")[1]
    model = {"amateur": Amateur, "pornstar": Pornstar, "channel": Channel}[section]
    return model(core=core.core, **fields)


class Account:
    """Read the connected member's Favorites, Subscriptions and History."""

    def __init__(self, core: BaseCore, cookies: library.SessionCookies):
        self._reader = library.AccountReader(core, cookies)

    async def verify_session(self) -> None:
        await self._reader.profile_path()

    def copy_session_cookies(self) -> CookieJar:
        return self._reader.copy_cookies()

    def clear_session(self) -> None:
        self._reader.clear_cookies()

    async def _dashboard(self, tabs, pages, iterator_config, start_page):
        path = await self._reader.profile_path()
        for tab in tabs:
            selection = "favorited" if tab == "videos" else "recent"
            base = f"{library.ORIGIN}{path}{tab}-data/?f={selection}"

            def page_url(page):
                # Tube8 redirects the explicit page=1 Favorites URL.
                return base if page == 1 else update_url_query(base, page=page)

            async with paginated_stream(
                core=self._reader,
                constructor=_account_video if tab == "videos" else _subscription,
                item_extractor=partial(library.dashboard_rows, tab=tab),
                page_info=library.dashboard_page, page_url=page_url, verify_first=True,
                pages=pages, start_page=start_page,
                iterator_config=iterator_config or make_iterator_config(load_specific_sources=()),
            ) as stream:
                async for result in stream:
                    yield result

    def get_favorites(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None, *, start_page: int = 1,
    ) -> ScrapeStream[Video]:
        validate_pagination(pages, start_page)
        return ScrapeStream(self._dashboard(("videos",), pages, iterator_config, start_page))

    get_favorite_videos = get_favorites

    def get_subscriptions(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None, *,
        start_page: int = 1, kind: Literal["all", "pornstars", "channels"] = "all",
    ) -> ScrapeStream[Pornstar | Amateur | Channel]:
        """Read performers (including amateurs), then channels. Page limits apply per tab."""
        validate_pagination(pages, start_page)
        if kind not in {"all", "pornstars", "channels"}:
            raise ValueError("kind must be 'all', 'pornstars' or 'channels'")
        tabs = ("pornstars", "channels") if kind == "all" else (kind,)
        return ScrapeStream(self._dashboard(tabs, pages, iterator_config, start_page))

    def get_history(
        self, pages: int | str = 1, iterator_config: IteratorConfig | None = None, *, start_page: int = 1,
    ) -> ScrapeStream[Video]:
        url = library.ORIGIN + "/watch-history/"

        def page_url(page):
            return url if page == 1 else update_url_query(url, page=page)

        return paginated_stream(
            core=self._reader, constructor=_account_video, item_extractor=library.history_rows,
            iterator_config=iterator_config or make_iterator_config(load_specific_sources=()),
            page_url=page_url, page_info=partial(linked_page, page_url=page_url),
            pages=pages, start_page=start_page, verify_first=True,
        )


class Client:
    def __init__(self, core: BaseCore | None = None):
        if core is None:
            core = BaseCore()
        self.core = core
        self.account: Account | None = None
        self.core.initialize_session()
        assert isinstance(self.core.session, AsyncSession)
        self.core.session.headers.update(HEADERS)
        self.core.session.cookies.update(COOKIES)

    def get_account(self, cookies: library.SessionCookies) -> Account:
        self.account = Account(self.core, cookies)
        return self.account

    async def get_video(self, url: str, load_html: bool = True, *, load_playback: bool = True) -> Video:
        """Return page metadata first when load_playback is false. Downloads resolve it lazily."""
        logger.info(f"Fetching video info for: {url}")
        video = Video(core=self.core, url=url)
        if load_html:
            await video.load_sources("html")
            if load_playback:
                await video.load_sources("playback")
        return video

    async def get_user(self, url: str, load_html: bool = True) -> User:
        user = User(core=self.core, url=url)
        if load_html:
            await user.load_sources("html")
        return user

    async def get_pornstar(self, url: str, load_html: bool = True) -> Pornstar:
        pornstar = Pornstar(core=self.core, url=url)
        if load_html:
            await pornstar.load_sources("html")
        return pornstar

    async def get_channel(self, url: str, load_html: bool = True) -> Channel:
        channel = Channel(core=self.core, url=url)
        if load_html:
            await channel.load_sources("html")
        return channel

    async def get_amateur(self, url: str, load_html: bool = True) -> Amateur:
        amateur = Amateur(core=self.core, url=url)
        if load_html:
            await amateur.load_sources("html")
        return amateur

    def search(
        self,
        query: str,
        pages: int | str = 1,
        iterator_config: IteratorConfig | None = None,
        *,
        start_page: int = 1,
    ) -> AsyncGenerator[ScrapeResult[Video], None]:
        validate_pagination(pages, start_page)
        logger.info(f"Searching for query: {query}, pages: {pages}")
        page_url = lambda page: update_url_query(
            "https://www.tube8.com/searches.html/", q=query, page=page
        )
        return paginated_stream(
            core=self.core,
            constructor=Video,
            item_extractor=extractor_search,
            iterator_config=iterator_config,
            page_url=page_url,
            pages=pages,
            start_page=start_page,
            page_info=lambda content, page, rows: _pagination_info(
                content, page, rows, page_url=page_url
            ),
        )


async def _user_videos(owner, pages, start_page, iterator_config):
    validate_pagination(pages, start_page)
    content = await get_html_content(core=owner.core, url=owner.url, owner=owner)
    setup = re.search(r'"?fetchUrls"?\s*:\s*\{(.*?)\}', content, re.S)
    match = (
        re.search(r'"?videos"?\s*:\s*("(?:[^"\\]|\\.)*")', setup[1]) if setup else None
    )
    if not match:
        raise ValueError("Profile did not expose its public video listing endpoint")
    endpoint = urljoin(getattr(content, "url", None) or owner.url, json.loads(match[1]))
    if (
        urlsplit(endpoint).hostname
        != urlsplit(getattr(content, "url", None) or owner.url).hostname
    ):
        raise ValueError("User listing endpoint changed host")
    if "/user/0/" in endpoint:
        raise NotFound("User profile does not exist")
    # The site's Vue dashboard sends this filter explicitly, including page one.
    page_url = lambda page: update_url_query(endpoint, f="all", page=page)

    def extract(text):
        payload = json.loads(text)
        block = payload.get("data")
        if not isinstance(block, dict) or not isinstance(block.get("data"), list):
            raise ValueError("Unrecognized user-video listing response")
        if block.get("success") is not True:
            raise VideoUnavailable("The site did not expose this user video collection")
        for row in block["data"]:
            if not isinstance(row, dict) or not row.get("link"):
                raise ValueError("User video entry omitted its link")
            yield {
                "url": urljoin(endpoint, row["link"]),
                "video_id": str(row["id"]),
                "title": row.get("title"),
            }

    def info(text, page, rows):
        pager = json.loads(text)["data"]["pagination"]
        return PageInfo(total_pages=int(pager["totalPages"]), terminal=not rows)

    stream = paginated_stream(
        core=owner.core,
        constructor=Video,
        page_url=page_url,
        item_extractor=extract,
        page_info=info,
        pages=pages,
        start_page=start_page,
        iterator_config=iterator_config,
        verify_first=True,
    )
    async with stream:
        async for result in stream:
            yield result


def _pagination_info(content, page, rows, *, page_url):
    return linked_page(content, page, rows, page_url=page_url)


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Tube8 API Command Line Interface")
    parser.add_argument("--download", metavar="URL", type=str, help="URL to download from")
    parser.add_argument("--quality", metavar="best|half|worst", type=str, default="best", help="The video quality (best, half, worst)")
    parser.add_argument("--file", metavar="FILE", type=str, help="(Optional) Specify a file with URLs (separated with new lines)")
    parser.add_argument("--output", metavar="DIR", type=str, required=True, help="The output path (with filename or directory)")
    parser.add_argument("--no-title", metavar="True,False", type=str, nargs="?", const="True", default="False",
                        help="Whether to apply video title automatically to output path or not")
    return parser


async def run_main(args_list: list[str] | None = None):
    parser = create_parser()
    args = parser.parse_args(args_list)
    no_title = str_to_bool(args.no_title) if isinstance(args.no_title, str) else bool(args.no_title)
    config = DownloadConfigHLS(quality=args.quality, path=args.output, no_title=no_title)

    urls: list[str] = []
    if args.download:
        urls.append(args.download)
    if args.file:
        with open(args.file, "r") as f:
            urls.extend([line.strip() for line in f if line.strip()])

    if not urls:
        parser.print_help()
        return

    async with BaseCore(RuntimeConfig()) as core:
        client = Client(core=core)
        for url in urls:
            print(f"Fetching video information for: {url}")
            try:
                video = await client.get_video(url, load_html=True)
                title = getattr(video, "title", None) or url
                print(f"Starting download for: {title}")
                result = await video.download(configuration=config)
                if result is False or getattr(result, "status", None) == "failed":
                    raise DownloadFailed("Download did not complete")
                print(f"Download complete: {title}")
            except Exception as e:
                logger.exception("CLI failed while processing %s", url)
                print(f"Error downloading {url}: {e}")


def main():
    configure_app_logging(level=logging.INFO)
    try:
        asyncio.run(run_main())
    except KeyboardInterrupt:
        print("\nOperation cancelled by user.")


if __name__ == "__main__":
    main()

