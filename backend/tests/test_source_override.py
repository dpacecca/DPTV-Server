"""A per-login panel line (1.0.10): an XC login's source override sends its streams to the panel
with that login's own credentials, for channels from that panel only."""

from datetime import datetime, timezone

import httpx
import pytest

from app.api.routes.xc_server import _sources_share_panel, same_panel, with_line
from app.main import app
from app.models.base import ChannelType, SourceType
from app.models.playlist import Playlist, PlaylistCategory, PlaylistChannel
from app.models.source import Source, SourceCategory, SourceChannel
from app.models.xc_user import XcUser, XcUserPlaylist

SHARED = {"username": "damian", "password": "pw-d"}
OWN = {"username": "emidio", "password": "pw-e"}
NOW = datetime.now(timezone.utc)


@pytest.fixture
async def client():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def seeded(db):
    panel = Source(
        name="Panel", type=SourceType.XTREAM, base_url="http://panel.example:8080", username="server", password="srv",
        panel_group="aether",
    )
    other = Source(name="Other", type=SourceType.XTREAM, base_url="http://other.example", username="o", password="op")
    line = Source(name="Emidio line", type=SourceType.XTREAM, base_url="HTTP://Panel.example:8080/", username="emidio-line", password="el")
    # (CDN-proxied alt-domain for the same backend) Same panel as `panel`, different hostname -
    # same_panel's base_url comparison alone can't tell, so this relies on panel_group matching.
    alt_line = Source(
        name="Damian alt-domain line", type=SourceType.XTREAM, base_url="http://cf.panel.example:8080",
        username="damian-line", password="dl", panel_group="aether",
    )
    db.add_all([panel, other, line, alt_line])
    await db.flush()
    cat = SourceCategory(source_id=panel.id, external_id="1", name="Sport", channel_type=ChannelType.LIVE)
    other_cat = SourceCategory(source_id=other.id, external_id="1", name="News", channel_type=ChannelType.LIVE)
    db.add_all([cat, other_cat])
    await db.flush()
    sky = SourceChannel(
        source_category_id=cat.id, external_stream_id="337150", name="Sky Sport 2", stream_type=ChannelType.LIVE,
        stream_url="http://panel.example:8080/live/server/srv/337150.ts", first_seen_at=NOW, last_seen_at=NOW,
    )
    news = SourceChannel(
        source_category_id=other_cat.id, external_stream_id="9", name="News", stream_type=ChannelType.LIVE,
        stream_url="http://other.example/live/o/op/9.ts", first_seen_at=NOW, last_seen_at=NOW,
    )
    db.add_all([sky, news])
    await db.flush()
    pl = Playlist(name="Main")
    db.add(pl)
    await db.flush()
    pcat = PlaylistCategory(playlist_id=pl.id, name="Live", channel_type=ChannelType.LIVE, sort_order=0)
    db.add(pcat)
    await db.flush()
    pc_sky = PlaylistChannel(playlist_category_id=pcat.id, source_channel_id=sky.id, name="Sky Sport 2")
    pc_news = PlaylistChannel(playlist_category_id=pcat.id, source_channel_id=news.id, name="News")
    # (1.0.22) Channels pinned to a fixed address, as an M3U import leaves the ones it couldn't match.
    pc_fixed = PlaylistChannel(playlist_category_id=pcat.id, name="Fixed", manual_stream_url="http://panel.example:8080/live/server/srv/4242.m3u8")
    pc_bare = PlaylistChannel(playlist_category_id=pcat.id, name="Bare", manual_stream_url="http://panel.example:8080/server/srv/4343")
    pc_odd = PlaylistChannel(playlist_category_id=pcat.id, name="Odd", manual_stream_url="http://panel.example:8080/play/abc.m3u8")
    pc_away = PlaylistChannel(playlist_category_id=pcat.id, name="Away", manual_stream_url="http://other.example/live/o/op/77.ts")
    db.add_all([pc_sky, pc_news, pc_fixed, pc_bare, pc_odd, pc_away])
    shared = XcUser(username="damian", password="pw-d")
    own = XcUser(username="emidio", password="pw-e", source_override_id=line.id)
    across = XcUser(username="alex", password="pw-a", source_override_id=alt_line.id)
    db.add_all([shared, own, across])
    await db.flush()
    db.add_all([
        XcUserPlaylist(xc_user_id=shared.id, playlist_id=pl.id),
        XcUserPlaylist(xc_user_id=own.id, playlist_id=pl.id),
        XcUserPlaylist(xc_user_id=across.id, playlist_id=pl.id),
    ])
    await db.commit()
    return {"sky": pc_sky.id, "news": pc_news.id, "fixed": pc_fixed.id, "bare": pc_bare.id, "odd": pc_odd.id, "away": pc_away.id}


async def _target(client, creds, channel_id, ext="ts"):
    r = await client.get(f"/live/{creds['username']}/{creds['password']}/{channel_id}.{ext}")
    assert r.status_code == 302
    return r.headers["location"]


async def test_without_an_override_the_shared_line_is_used(client, seeded):
    assert await _target(client, SHARED, seeded["sky"]) == "http://panel.example:8080/live/server/srv/337150.ts"


async def test_the_override_sends_this_login_to_its_own_line(client, seeded):
    # The line's address as typed ("HTTP://Panel.example:8080/"), with its own login.
    target = await _target(client, OWN, seeded["sky"], "m3u8")
    assert target.lower() == "http://panel.example:8080/live/emidio-line/el/337150.m3u8"


async def test_a_channel_from_another_panel_keeps_its_own_source(client, seeded):
    assert await _target(client, OWN, seeded["news"]) == "http://other.example/live/o/op/9.ts"


def test_same_panel_compares_scheme_host_and_port():
    assert same_panel("http://Panel.example:8080/", "http://panel.example:8080")
    assert same_panel("http://panel.example", "http://panel.example:80")
    assert not same_panel("http://panel.example:8080", "http://panel.example:8081")
    assert not same_panel("http://panel.example", "http://other.example")
    assert not same_panel(None, "http://panel.example")


async def test_a_fixed_address_on_the_overrides_panel_plays_on_this_logins_line(client, seeded):
    assert (await _target(client, OWN, seeded["fixed"])).lower() == "http://panel.example:8080/live/emidio-line/el/4242.m3u8"
    assert (await _target(client, OWN, seeded["bare"])).lower() == "http://panel.example:8080/emidio-line/el/4343"


async def test_a_fixed_address_keeps_its_login_without_an_override(client, seeded):
    assert await _target(client, SHARED, seeded["fixed"]) == "http://panel.example:8080/live/server/srv/4242.m3u8"


async def test_a_fixed_address_on_another_panel_is_left_alone(client, seeded):
    assert await _target(client, OWN, seeded["away"]) == "http://other.example/live/o/op/77.ts"


async def test_a_fixed_address_that_cant_take_the_line_is_refused_not_played_on_another(client, seeded):
    r = await client.get(f"/live/{OWN['username']}/{OWN['password']}/{seeded['odd']}.ts")
    assert r.status_code == 404


ACROSS = {"username": "alex", "password": "pw-a"}


async def test_an_override_on_a_differently_hosted_same_panel_applies_via_panel_group(client, seeded):
    # Without panel_group this would fall through to the channel's own (shared) line instead -
    # exactly the bug this exists to fix: a hostname-only same_panel check can't tell a CDN-proxied
    # alt-domain from an unrelated provider, so it silently drops the override and everyone ends up
    # on the same underlying line.
    target = await _target(client, ACROSS, seeded["sky"], "m3u8")
    assert target.lower() == "http://cf.panel.example:8080/live/damian-line/dl/337150.m3u8"


def test_sources_share_panel_prefers_matching_panel_group_over_base_url():
    class FakeSource:
        def __init__(self, base_url, panel_group=None):
            self.base_url = base_url
            self.panel_group = panel_group

    same_group = FakeSource("http://cf.panel.example", "aether")
    other_group = FakeSource("http://cf.panel.example", "other")
    no_group = FakeSource("http://cf.panel.example")
    panel = FakeSource("http://panel.example", "aether")

    assert _sources_share_panel(panel, same_group)
    assert not _sources_share_panel(panel, other_group)
    assert not _sources_share_panel(panel, no_group)
    assert not _sources_share_panel(panel, None)
    assert not _sources_share_panel(None, same_group)
    # Falls back to same_panel's base_url comparison when panel_group doesn't decide it.
    assert _sources_share_panel(FakeSource("http://panel.example:80"), FakeSource("http://panel.example"))


def test_with_line_swaps_only_the_login():
    assert with_line("http://p:80/movie/a/b/9.mkv?x=1", "http://p:80/", "u", "w") == "http://p:80/movie/u/w/9.mkv?x=1"
    assert with_line("http://p/a/b/9", "http://p", "u", "w") == "http://p/u/w/9"
    assert with_line("http://p/hls/9.m3u8", "http://p", "u", "w") is None
    assert with_line("http://p/live//b/9.ts", "http://p", "u", "w") is None
