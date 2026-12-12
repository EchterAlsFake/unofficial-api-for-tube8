"""Real Tube8 account reads. Set TUBE8_TEST_BRAVE=1 to use the local Brave session."""

import os
from http.cookiejar import CookieJar
from urllib.parse import urljoin, urlsplit

import pytest
from base_api import BaseCore, LoginFailed, make_iterator_config
from base_api.modules.config import RuntimeConfig
from selectolax.lexbor import LexborHTMLParser

from tube8_api import Amateur, Channel, Client, Pornstar, Video

pytestmark = pytest.mark.asyncio
SITE = "https://www.tube8.com"


@pytest.fixture(scope="module")
def cookies():
    if os.getenv("TUBE8_TEST_BRAVE") != "1":
        pytest.skip("Set TUBE8_TEST_BRAVE=1 with a signed-in Tube8 account in Brave.")
    import browser_cookie3

    jar = CookieJar()
    for cookie in browser_cookie3.brave(domain_name="tube8.com"):
        if cookie.domain.lstrip(".") in {"tube8.com", "www.tube8.com"} and not cookie.is_expired():
            jar.set_cookie(cookie)
    return jar


def live_core():
    config = RuntimeConfig()
    config.request_delay = 2
    return BaseCore(configuration=config)


async def read(stream):
    async with stream:
        return [item.unwrap() async for item in stream]


async def request(core, url, jar=None):
    assert url.startswith(SITE + "/")
    await core.enforce_delay()
    response = await core.session.get(url, cookies=jar, discard_cookies=True, allow_redirects=False)
    assert response.status_code == 200
    return response


async def dashboard(core, cookies, tab):
    home = LexborHTMLParser((await request(core, SITE + "/", cookies)).content)
    assert home.css_first('a[href="/logout/"]')
    link = home.css_first('a.userMenuItem[href*="tab=videos"][href*="favorited"]')
    path = urlsplit(link.attributes["href"]).path
    selection = "favorited" if tab == "videos" else "recent"
    url = f"{SITE}{path}{tab}-data/?f={selection}"
    data = (await request(core, url, cookies)).json()["data"]
    assert data["success"]
    return data


async def verify_public(client, videos):
    assert all(isinstance(v, Video) and v.core is client.core and v.title for v in videos)
    if videos:
        video = videos[0]
        video_id = video.video_id
        await video.load_sources("html")
        assert video.video_id == video_id and video.m3u8_base_url
        assert all(c.name != "il" for c in client.core.session.cookies.jar)


async def test_favorites(cookies):
    async with live_core() as core:
        client = Client(core)
        account = client.get_account(cookies)
        data = await dashboard(core, cookies, "videos")
        favorites = await read(account.get_favorites())
        assert [(v.video_id, v.url, v.title) for v in favorites] == [
            (str(row["id"]), urljoin(SITE, row["link"]), row["title"]) for row in data["data"]
        ]
        if data["pagination"]["totalPages"] == 1:
            assert not await read(account.get_favorite_videos(start_page=2))
        await verify_public(client, favorites)


async def test_history(cookies):
    async with live_core() as core:
        client = Client(core)
        account = client.get_account(cookies)
        doc = LexborHTMLParser((await request(core, SITE + "/watch-history/", cookies)).content)
        assert doc.css_first('a[href="/logout/"]')
        expected = [node.attributes["data-video-id"] for node in doc.css("#js_watch-history article")]
        history = await read(account.get_history())
        assert [v.video_id for v in history] == expected
        if not doc.css_first('a[href*="watch-history/"][href*="page=2"]'):
            assert not await read(account.get_history(start_page=2))
        await verify_public(client, history)


async def test_subscriptions(cookies):
    async with live_core() as core:
        account = Client(core).get_account(cookies)
        expected = []
        for kind in ("pornstars", "channels"):
            data = await dashboard(core, cookies, kind)
            urls = [urljoin(SITE, row["url"]) for row in data["data"]]
            expected.extend(urls)
            assert [c.url for c in await read(account.get_subscriptions(kind=kind))] == urls
            if data["pagination"]["totalPages"] == 1:
                assert not await read(account.get_subscriptions(kind=kind, start_page=2))

        creators = await read(account.get_subscriptions())
        assert [c.url for c in creators] == expected
        types = {"amateur": Amateur, "pornstar": Pornstar, "channel": Channel}
        checked = set()
        for creator in creators:
            kind = urlsplit(creator.url).path.split("/")[1]
            assert isinstance(creator, types[kind]) and creator.name and creator.core is core
            if kind in checked:
                continue
            checked.add(kind)
            doc = LexborHTMLParser((await request(core, creator.url)).content)
            ids = [n.attributes["data-video-id"] for n in doc.css(".full-row-thumbs article[data-video-id]")]
            videos = await read(creator.get_videos(iterator_config=make_iterator_config(load_specific_sources=())))
            assert [v.video_id for v in videos] == ids


async def test_session_lifecycle(cookies):
    async with live_core() as core:
        client = Client(core)
        account = client.get_account(cookies)
        await account.verify_session()
        jar = account.copy_session_cookies()
        assert jar and all(c.secure and c.name == "il" for c in jar)
        assert not any(c.name == "il" for c in core.session.cookies.jar)
        account.clear_session()
        with pytest.raises(LoginFailed):
            await account.verify_session()
        await client.get_account({c.name: c.value for c in jar}).verify_session()


async def test_anonymous_session():
    async with live_core() as core:
        account = Client(core).get_account({"il": "expired"})
        with pytest.raises(LoginFailed):
            await account.verify_session()
