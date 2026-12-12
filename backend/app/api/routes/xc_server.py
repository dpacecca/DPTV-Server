import json
import logging
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette.responses import RedirectResponse

from app.api.deps import DbSession
from app.config import get_settings
from app.models.base import ChannelType
from app.models.epg import EpgProgram
from app.models.playlist import Playlist, PlaylistCategory, PlaylistChannel
from app.models.source import Source
from app.models.xc_user import XcUser, XcUserPlaylist
from app.services.channel_logo import resolve_channel_logo
from app.services.epg_writer import build_xmltv, compose_program_text, xmltv_channel_id
from app.services import profile_store
from app.services.m3u_writer import build_m3u
from app.services.sync_status import Rev, compute_sync_status, last_modified_for, unix
from app.services.version import get_current_version
from app.services.xtream_client import XtreamClient, _live_url, _series_episode_url, _vod_url

router = APIRouter(tags=["xc-server"])
log = logging.getLogger(__name__)
settings = get_settings()


async def _authenticate(db: AsyncSession, username: str | None, password: str | None) -> XcUser:
    if not username or not password:
        raise HTTPException(401, "Missing credentials")
    result = await db.execute(select(XcUser).where(XcUser.username == username, XcUser.password == password))
    user = result.scalar_one_or_none()
    if user is None or not user.enabled:
        raise HTTPException(401, "Invalid credentials")
    if user.expiry_date and user.expiry_date < datetime.now(timezone.utc):
        raise HTTPException(401, "Account expired")
    return user


async def _enabled_playlists(db: AsyncSession, user: XcUser) -> list[Playlist]:
    result = await db.execute(
        select(Playlist)
        .join(XcUserPlaylist, XcUserPlaylist.playlist_id == Playlist.id)
        .where(
            XcUserPlaylist.xc_user_id == user.id,
            XcUserPlaylist.enabled.is_(True),
            Playlist.enabled.is_(True),
            Playlist.xc_enabled.is_(True),
            # (1.0.15) A backup playlist's channels reach players as versions, not as a playlist.
            Playlist.backup_for_id.is_(None),
        )
        .options(
            selectinload(Playlist.categories)
            .selectinload(PlaylistCategory.channels)
            .selectinload(PlaylistChannel.source_channel),
            selectinload(Playlist.categories).selectinload(PlaylistCategory.channels).selectinload(PlaylistChannel.epg_channel),
        )
    )
    return list(result.unique().scalars().all())


def _user_info(user: XcUser) -> dict:
    return {
        "username": user.username,
        "password": user.password,
        "auth": 1,
        "status": "Active" if user.enabled else "Disabled",
        "exp_date": str(int(user.expiry_date.timestamp())) if user.expiry_date else None,
        "is_trial": "0",
        "active_cons": "0",
        "max_connections": str(user.max_connections),
        "allowed_output_formats": ["ts", "m3u8"],
    }


def _server_info() -> dict:
    from urllib.parse import urlparse

    parsed = urlparse(settings.public_base_url)
    return {
        "url": parsed.hostname or "localhost",
        "port": str(parsed.port or 80),
        "https_port": str(parsed.port or 443),
        "server_protocol": parsed.scheme or "http",
        "timezone": "UTC",
        "timestamp_now": int(datetime.now(timezone.utc).timestamp()),
        "time_now": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        # DPTV's own field (other players ignore it): where this login's recordings are made. Only for a
        # signed-in player - _server_info is never sent without user_info - and only when set.
        # Read fresh, so a change saved in Settings applies without a restart.
        **({"dptv_recorder_url": rec} if (rec := get_settings().recorder_url.strip().rstrip("/")) else {}),
        # (1.0.21) The same recorder on the home network, tried first by DPTV-Player.
        **({"dptv_recorder_local_url": loc} if (loc := get_settings().recorder_local_url.strip().rstrip("/")) else {}),
    }


def _live_stream_json(cat: PlaylistCategory, pc: PlaylistChannel) -> dict:
    return {
        "num": pc.number or pc.id,
        "name": pc.name,
        "stream_type": "live",
        "stream_id": pc.id,
        "stream_icon": resolve_channel_logo(pc) or "",
        "epg_channel_id": xmltv_channel_id(pc),
        "category_id": str(cat.id),
        "custom_sid": "",
        # (1.0.23) The provider's catch-up, played through /timeshift/ below.
        **_archive_json(pc),
        "direct_source": "",
    }


def _archive_json(pc: PlaylistChannel) -> dict:
    sc = pc.source_channel
    kept = bool(sc is not None and not pc.manual_stream_url and sc.tv_archive)
    return {"tv_archive": 1 if kept else 0, "tv_archive_duration": sc.tv_archive_duration if kept else 0}


def _vod_stream_json(cat: PlaylistCategory, pc: PlaylistChannel) -> dict:
    ext = pc.source_channel.container_extension if pc.source_channel else "mp4"
    return {
        "num": pc.id,
        "name": pc.name,
        "stream_type": "movie",
        "stream_id": pc.id,
        "stream_icon": resolve_channel_logo(pc) or "",
        "category_id": str(cat.id),
        "container_extension": ext,
    }


def _series_json(cat: PlaylistCategory, pc: PlaylistChannel) -> dict:
    return {
        "num": pc.id,
        "series_id": pc.id,
        "name": pc.name,
        "cover": resolve_channel_logo(pc) or "",
        "category_id": str(cat.id),
    }


# --- Conditional-request support -----------------------------------------------------------------
#
# get.php, xmltv.php and the player_api.php list actions carry an ETag built from the user's
# sync-status revision(s) (services/sync_status.py) plus Last-Modified and Cache-Control: no-cache,
# and answer a matching If-None-Match / If-Modified-Since with 304 before building the body.
# Clients that send neither header get exactly the same body as before.

_LIST_ACTION_KINDS = {
    "get_live_categories": "live",
    "get_live_streams": "live",
    "get_vod_categories": "vod",
    "get_vod_streams": "vod",
    "get_series_categories": "series",
    "get_series": "series",
}


def _validator_headers(user: XcUser, key: str, rev: Rev) -> dict[str, str]:
    last_modified = last_modified_for(user.id, key, rev)
    return {
        "ETag": f'"{rev.rev}"',
        "Last-Modified": format_datetime(last_modified, usegmt=True),
        "Cache-Control": "no-cache",
    }


def _is_not_modified(request: Request, headers: dict[str, str]) -> bool:
    if_none_match = request.headers.get("if-none-match")
    if if_none_match is not None:
        # RFC 9110 13.1.2/13.2.2: If-None-Match wins over If-Modified-Since; weak comparison
        # (a proxy like nginx with gzip on may hand our ETag back as W/"...").
        etag = headers["ETag"]
        tags = [t.strip() for t in if_none_match.split(",")]
        return any(t == "*" or t.removeprefix("W/") == etag for t in tags)
    if_modified_since = request.headers.get("if-modified-since")
    if if_modified_since:
        try:
            since = parsedate_to_datetime(if_modified_since)
        except (TypeError, ValueError):
            return False
        if since is None:
            return False
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        return parsedate_to_datetime(headers["Last-Modified"]) <= since
    return False


def _not_modified_response(headers: dict[str, str]) -> Response:
    return Response(status_code=304, headers=headers)


def _head_response(headers: dict[str, str], media_type: str) -> Response:
    response = Response(status_code=200, headers=headers, media_type=media_type)
    # The real length isn't known without building the body, which is exactly what HEAD avoids.
    del response.headers["content-length"]
    return response


def _sync_status_json(status) -> dict:
    out: dict = {"server": "DPTV-Server", "version": get_current_version()}
    for kind in ("live", "vod", "series", "epg"):
        rev = status.revs[kind]
        out[kind] = {"rev": rev.rev, "updated_at": unix(rev.updated_at)}
    out["last_source_sync_at"] = unix(status.last_source_sync_at)
    out["last_epg_refresh_at"] = unix(status.last_epg_refresh_at)
    return out


@router.get("/player_api.php")
async def player_api(
    request: Request,
    response: Response,
    db: DbSession,
    username: str | None = None,
    password: str | None = None,
    action: str | None = None,
    category_id: str | None = None,
    stream_id: int | None = None,
    series_id: int | None = None,
):
    user = await _authenticate(db, username, password)

    if not action:
        # No validators here: server_info.timestamp_now changes every second, so a 304 would
        # hand a client a stale clock.
        return {"user_info": _user_info(user), "server_info": _server_info()}

    if action == "dptv_sync_status":
        response.headers["Cache-Control"] = "no-cache"
        out = _sync_status_json(await compute_sync_status(db, user))
        # The shared player profile (1.0.9): a TV that sees a new revision pulls and merges it.
        stored = await profile_store.read(db, user)
        out["profile"] = {"rev": str(stored.revision), "updated_at": unix(stored.updated_at)}
        return out

    if action == "dptv_profile":
        stored = await profile_store.read(db, user)
        # The data is the player's own JSON, stored as sent: spliced in, not parsed and dumped again.
        body = (
            '{"revision":' + str(stored.revision)
            + ',"updated_at":' + json.dumps(unix(stored.updated_at))
            + ',"device":' + json.dumps(stored.device)
            + ',"data":' + (stored.data or "null") + "}"
        )
        return Response(content=body, media_type="application/json", headers={"Cache-Control": "no-store"})

    if action == "get_series_info":
        return await _proxy_series_info(db, series_id, user)

    if action in ("get_short_epg", "get_simple_data_table"):
        return await _short_epg(db, stream_id)

    if action == "dptv_smart_categories":
        # (1.0.24) Movie categories: Trending this week, New releases, genres and decades.
        from app.services.movie_info import build_categories

        response.headers["Cache-Control"] = "no-store"
        return await build_categories(db, await _enabled_playlists(db, user))

    if action == "dptv_versions":
        response.headers["Cache-Control"] = "no-store"
        return await _versions_json(db, stream_id)

    kind = _LIST_ACTION_KINDS.get(action)
    if kind is None:
        raise HTTPException(400, f"Unsupported action: {action}")

    status = await compute_sync_status(db, user)
    validators = _validator_headers(user, kind, status.revs[kind])
    if _is_not_modified(request, validators):
        return _not_modified_response(validators)
    response.headers.update(validators)

    playlists = await _enabled_playlists(db, user)
    all_categories: list[PlaylistCategory] = [c for pl in playlists for c in pl.categories]

    if action == "get_live_categories":
        return [
            {"category_id": str(c.id), "category_name": c.name, "parent_id": 0}
            for c in all_categories
            if c.channel_type == ChannelType.LIVE
        ]
    if action == "get_vod_categories":
        return [
            {"category_id": str(c.id), "category_name": c.name, "parent_id": 0}
            for c in all_categories
            if c.channel_type == ChannelType.VOD
        ]
    if action == "get_series_categories":
        return [
            {"category_id": str(c.id), "category_name": c.name, "parent_id": 0}
            for c in all_categories
            if c.channel_type == ChannelType.SERIES
        ]

    if action == "get_live_streams":
        out = []
        for c in all_categories:
            if c.channel_type != ChannelType.LIVE:
                continue
            if category_id and str(c.id) != category_id:
                continue
            out.extend(_live_stream_json(c, pc) for pc in c.channels if pc.enabled)
        return out

    if action == "get_vod_streams":
        out = []
        for c in all_categories:
            if c.channel_type != ChannelType.VOD:
                continue
            if category_id and str(c.id) != category_id:
                continue
            out.extend(_vod_stream_json(c, pc) for pc in c.channels if pc.enabled)
        return out

    if action == "get_series":
        out = []
        for c in all_categories:
            if c.channel_type != ChannelType.SERIES:
                continue
            if category_id and str(c.id) != category_id:
                continue
            out.extend(_series_json(c, pc) for pc in c.channels if pc.enabled)
        return out

    raise HTTPException(400, f"Unsupported action: {action}")  # unreachable: kind was matched above


class ProfilePut(BaseModel):
    base_revision: int
    """The revision this profile was merged from (0 when the server had none)."""
    data: dict
    device: str | None = None


@router.post("/player_api.php")
async def player_api_post(
    payload: ProfilePut,
    db: DbSession,
    username: str | None = None,
    password: str | None = None,
    action: str | None = None,
):
    """Writes for DPTV-Player (1.0.9); every other action stays GET-only. A write based on an old
    revision is refused with 409 and the current revision, so the player merges that and retries."""
    user = await _authenticate(db, username, password)
    if action != "dptv_profile_put":
        raise HTTPException(400, f"Unsupported action: {action}")
    try:
        stored = await profile_store.write(db, user, payload.base_revision, payload.data, payload.device)
    except profile_store.StaleRevision as stale:
        raise HTTPException(409, {"error": "stale", "revision": stale.current})
    except ValueError:
        raise HTTPException(413, "Profile too large")
    return {"revision": stored.revision, "updated_at": unix(stored.updated_at)}


async def _versions_json(db: AsyncSession, stream_id: int | None) -> list[dict]:
    """(1.0.15) The versions of a live channel, best first, with the server's last check of each: a
    player lists them to swap by hand and skips the failed ones when it swaps by itself. Each plays
    as an ordinary live stream id. Empty when the channel has no backups."""
    from app.models.playlist import ChannelVersion

    if not stream_id:
        return []
    main = await db.get(PlaylistChannel, stream_id)
    if main is None:
        return []
    rows = (
        await db.execute(
            select(ChannelVersion)
            .where(ChannelVersion.main_channel_id == main.id, ChannelVersion.excluded.is_(False))
            .options(selectinload(ChannelVersion.candidate).selectinload(PlaylistChannel.source_channel))
        )
    ).scalars().all()
    active = main.active_version_id or main.id
    # (1.0.16) One entry per stream: versions on the same stream address are one.
    from app.services.channel_versions import same_stream_groups

    groups = same_stream_groups(list(rows))
    folded = {r.candidate_channel_id for others in groups.values() for r in others}
    if active in folded:
        folded.discard(active)
        lead = next(k for k, others in groups.items() if any(r.candidate_channel_id == active for r in others))
        folded.add(lead)
    rows = [r for r in rows if r.candidate_channel_id not in folded]
    if len(rows) < 2:
        return []

    def item(r) -> dict:
        return {
            "stream_id": r.candidate_channel_id,
            "name": r.candidate.name,
            "height": r.height,
            "fps": r.fps,
            "ok": r.ok,
            "reason": r.reason,
            "checked_at": int(r.checked_at.timestamp()) if r.checked_at else None,
            "active": r.candidate_channel_id == active,
            "main": r.candidate_channel_id == main.id,
        }

    # The one playing first; then the ones that passed, best picture first; then unchecked; failed last.
    def order(r) -> tuple:
        state = 0 if r.candidate_channel_id == active else 1 if r.ok else 2 if r.ok is None else 3
        return (state, -(r.height or 0), -(r.fps or 0))

    return [item(r) for r in sorted(rows, key=order) if r.candidate.enabled]


async def _short_epg(db: AsyncSession, stream_id: int | None, limit: int = 4) -> dict:
    if stream_id is None:
        return {"epg_listings": []}
    pc = await db.get(PlaylistChannel, stream_id, options=[selectinload(PlaylistChannel.epg_channel)])
    if pc is None or not pc.epg_channel_id:
        return {"epg_listings": []}
    now = datetime.now(timezone.utc)
    result = await db.execute(
        select(EpgProgram)
        .where(EpgProgram.epg_channel_id == pc.epg_channel_id, EpgProgram.stop > now)
        .order_by(EpgProgram.start)
        .limit(limit)
    )
    listings = []
    for prog in result.scalars().all():
        title, description = compose_program_text(prog, channel_hint=pc.name)
        listings.append(
            {
                "id": str(prog.id),
                "epg_id": str(pc.epg_channel_id),
                "title": title,
                "description": description or "",
                "start": prog.start.strftime("%Y-%m-%d %H:%M:%S"),
                "end": prog.stop.strftime("%Y-%m-%d %H:%M:%S"),
                "now_playing": 1 if prog.start <= now <= prog.stop else 0,
            }
        )
    return {"epg_listings": listings}


async def _proxy_series_info(db: AsyncSession, series_id: int | None, user: XcUser) -> dict:
    if series_id is None:
        raise HTTPException(400, "series_id is required")
    pc = await db.get(PlaylistChannel, series_id, options=[selectinload(PlaylistChannel.source_channel)])
    if pc is None or pc.source_channel is None:
        return {"episodes": {}}
    sc = pc.source_channel
    # A source override (see XcUser.source_override_id) applies here too, same as live/VOD in
    # _resolve_and_redirect - fetch this user's episode list from their own account on the
    # override source rather than whichever source the channel is actually tied to, assuming
    # (same as live/VOD) the series' external_stream_id is valid there too. The resulting
    # composite "{source.id}_{episode_id}" id already carries whichever source was used here
    # through to series_episode_stream below, so nothing else needs to change for that part.
    # (1.0.10) Only for a series from the override's own panel: one from another provider keeps its source.
    source = await _channel_source(db, sc)
    override = await db.get(Source, user.source_override_id) if user.source_override_id else None
    if override is not None and source is not None and _sources_share_panel(override, source):
        source = override
    if source is None:
        return {"episodes": {}}

    client = XtreamClient(source)
    data = await client.fetch_series_info(sc.external_stream_id)
    return series_info_answer(data, client.series_episodes(data), source.id)


def series_info_answer(data: dict, episodes: list, source_id: int) -> dict:
    """(1.0.20) The get_series_info answer players get: the provider's info and seasons, and each
    episode under its own season (it used to put every episode under season 1) with its number,
    details and our own stream id and passthrough address."""
    by_season: dict[int, list[dict]] = {}
    for ep in episodes:
        extra = ep.extra or {}
        season = extra.get("season") if isinstance(extra.get("season"), int) else 1
        out = {
            "id": f"{source_id}_{ep.external_stream_id}",
            "episode_num": extra.get("episode_num"),
            "title": ep.name,
            "container_extension": ep.container_extension,
            "season": season,
            "info": extra.get("info") if isinstance(extra.get("info"), dict) else {},
            "custom_sid": extra.get("custom_sid") or "",
            "added": extra.get("added") or "",
            "direct_source": (
                f"{settings.public_base_url.rstrip('/')}/series/passthrough/"
                f"{source_id}_{ep.external_stream_id}.{ep.container_extension}"
            ),
        }
        by_season.setdefault(season, []).append(out)

    def episode_order(e: dict) -> tuple:
        try:
            return (0, int(str(e["episode_num"])))
        except (TypeError, ValueError):
            return (1, 0)

    episodes_by_season = {str(s): sorted(eps, key=episode_order) for s, eps in sorted(by_season.items())}
    answer: dict = {"episodes": episodes_by_season}
    if isinstance(data.get("info"), dict):
        answer["info"] = data["info"]
    if isinstance(data.get("seasons"), list):
        answer["seasons"] = data["seasons"]
    return answer


@router.api_route("/get.php", methods=["GET", "HEAD"])
async def get_m3u(request: Request, db: DbSession, username: str | None = None, password: str | None = None):
    user = await _authenticate(db, username, password)
    status = await compute_sync_status(db, user)
    validators = _validator_headers(user, "m3u", status.combined(("live", "vod", "series")))
    if _is_not_modified(request, validators):
        return _not_modified_response(validators)
    if request.method == "HEAD":
        return _head_response(validators, "application/x-mpegurl")
    playlists = await _enabled_playlists(db, user)
    lines = ["#EXTM3U"]
    for pl in playlists:
        body = await build_m3u(db, pl, user)
        lines.extend(body.splitlines()[1:])
    return Response(content="\n".join(lines) + "\n", media_type="application/x-mpegurl", headers=validators)


@router.api_route("/xmltv.php", methods=["GET", "HEAD"])
async def get_xmltv(request: Request, db: DbSession, username: str | None = None, password: str | None = None):
    user = await _authenticate(db, username, password)
    status = await compute_sync_status(db, user)
    validators = _validator_headers(user, "epg", status.revs["epg"])
    if _is_not_modified(request, validators):
        return _not_modified_response(validators)
    if request.method == "HEAD":
        return _head_response(validators, "application/xml")
    playlists = await _enabled_playlists(db, user)
    parts = []
    for pl in playlists:
        xml = await build_xmltv(db, pl)
        text = xml.decode("utf-8")
        inner = text.split("<tv", 1)[1].split(">", 1)[1].rsplit("</tv>", 1)[0]
        parts.append(inner)
    combined = f'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="DPTV-Server">{"".join(parts)}</tv>\n'
    return Response(content=combined, media_type="application/xml", headers=validators)


def same_panel(a: str | None, b: str | None) -> bool:
    """Whether two base URLs are the same Xtream panel: scheme, host and port, case aside (1.0.10)."""
    if not a or not b:
        return False
    pa, pb = urlsplit(a.strip()), urlsplit(b.strip())

    def port(p) -> int | None:
        try:
            return p.port or {"http": 80, "https": 443}.get(p.scheme.lower())
        except ValueError:
            return None

    return (pa.hostname or "").lower() == (pb.hostname or "").lower() != "" and port(pa) == port(pb)


def with_line(url: str, base_url: str, username: str, password: str) -> str | None:
    """(1.0.22) An Xtream stream address put on another login of the same panel: the login in
    ".../live|movie|series/{user}/{pass}/{id}.{ext}" or ".../{user}/{pass}/{id}" swapped for this
    one, on the line's own address. None when the address is not one of those shapes."""
    parts = urlsplit(url.strip())
    segs = parts.path.split("/")[1:]
    if len(segs) == 4 and segs[0].lower() in ("live", "movie", "series") and all(segs):
        rest = [segs[0], username, password, segs[3]]
    elif len(segs) == 3 and all(segs):
        rest = [username, password, segs[2]]
    else:
        return None
    out = f"{base_url.strip().rstrip('/')}/{'/'.join(rest)}"
    return f"{out}?{parts.query}" if parts.query else out


def _sources_share_panel(a: Source | None, b: Source | None) -> bool:
    """Whether two Source rows should be treated as the same upstream panel for override
    purposes - an XcUser's source_override_id is only safe to apply to a channel when its
    stream/episode ids are valid on the override too, which same_panel()'s base_url comparison
    alone can't tell for a provider that hands out more than one hostname for the identical
    backend (e.g. a direct domain plus a CDN-proxied alt-domain to dodge ISP blocking) - an admin
    who knows that's the case can set the same panel_group on both sources to say so explicitly,
    checked here first; otherwise this falls back to same_panel's base_url comparison."""
    if a is None or b is None:
        return False
    if a.panel_group and b.panel_group and a.panel_group.strip().lower() == b.panel_group.strip().lower():
        return True
    return same_panel(a.base_url, b.base_url)


async def _channel_source(db: AsyncSession, sc) -> Source | None:
    """The Source a SourceChannel came from (source_channel -> source_category -> source)."""
    from app.models.source import SourceCategory

    category = await db.get(SourceCategory, sc.source_category_id)
    return await db.get(Source, category.source_id) if category else None


async def _resolve_and_redirect(
    db: AsyncSession, username: str, password: str, channel_id: int, ext: str, channel_type: ChannelType
) -> RedirectResponse:
    user = await _authenticate(db, username, password)
    pc = await db.get(PlaylistChannel, channel_id, options=[selectinload(PlaylistChannel.source_channel)])
    if pc is None or not pc.enabled:
        raise HTTPException(404, "Stream not found")
    from app.services.channel_versions import note_stream

    note_stream()
    # (1.0.15) A channel with versions plays from the one chosen by the check (or pinned).
    if channel_type == ChannelType.LIVE and pc.active_version_id and pc.active_version_id != pc.id:
        version = await db.get(PlaylistChannel, pc.active_version_id, options=[selectinload(PlaylistChannel.source_channel)])
        if version is not None and version.enabled:
            pc = version
    target = pc.manual_stream_url
    override_line = await db.get(Source, user.source_override_id) if user.source_override_id else None
    if target and override_line is not None and same_panel(override_line.base_url, target):
        # (1.0.22) A channel pinned to a fixed address (an M3U entry that matched no source channel,
        # or one added by URL) carries the login it was saved with. On the override's own panel that
        # is the wrong line for this user, so it plays on theirs; an address that can't be moved is
        # refused rather than played on someone else's line.
        target = with_line(target, override_line.base_url, override_line.username, override_line.password)
        if target is None:
            log.warning("channel %s: fixed stream address on the override's panel can't take this login's line", pc.id)
            raise HTTPException(404, "Stream not found")
    if not target and pc.source_channel:
        # A manual_stream_url is an admin-pinned absolute URL with no source of its own, so a
        # per-user source override never applies to it - only to a channel actually tied to a
        # SourceChannel. See XcUser.source_override_id's docstring for why this exists: one
        # playlist, multiple accounts on the same upstream panel.
        override = override_line
        # (1.0.10) Only for a channel from the override's own panel (its login is no good on
        # another provider's): a playlist mixing providers keeps the others' channels working.
        if override is not None:
            channel_source = await _channel_source(db, pc.source_channel)
            if channel_source is None or not _sources_share_panel(override, channel_source):
                override = None
        if override:
            builder = _live_url if channel_type == ChannelType.LIVE else _vod_url
            target = builder(override.base_url, override.username, override.password, pc.source_channel.external_stream_id, ext)
        else:
            target = pc.source_channel.stream_url
    if not target:
        raise HTTPException(404, "Stream not found")
    return RedirectResponse(target, status_code=302)


@router.get("/live/{username}/{password}/{channel_id}.{ext}")
async def live_stream(username: str, password: str, channel_id: int, ext: str, db: DbSession):
    return await _resolve_and_redirect(db, username, password, channel_id, ext, ChannelType.LIVE)


async def _resolve_timeshift(
    db: AsyncSession, username: str, password: str, channel_id: int, minutes: str, start: str, ext: str
) -> RedirectResponse:
    """(1.0.23) A past programme from the provider's catch-up, on this login's line (its source
    override when the channel is on that panel), with the start moved into the panel's time zone."""
    from app.services import catchup

    user = await _authenticate(db, username, password)
    pc = await db.get(PlaylistChannel, channel_id, options=[selectinload(PlaylistChannel.source_channel)])
    if pc is None or not pc.enabled or pc.source_channel is None or pc.manual_stream_url:
        raise HTTPException(404, "Stream not found")
    sc = pc.source_channel
    begins = catchup.parse_start(start)
    try:
        length = int(minutes)
    except ValueError:
        length = 0
    if begins is None or length <= 0:
        raise HTTPException(400, "Invalid catch-up request")
    source = await _channel_source(db, sc)
    override = await db.get(Source, user.source_override_id) if user.source_override_id else None
    if override is not None and source is not None and _sources_share_panel(override, source):
        source = override
    if source is None or not source.username:
        raise HTTPException(404, "Stream not found")
    target = catchup.timeshift_url(
        source.base_url, source.username, source.password, length, begins, sc.external_stream_id,
        ext or "ts", await catchup.provider_zone(source),
    )
    return RedirectResponse(target, status_code=302)


@router.get("/timeshift/{username}/{password}/{minutes}/{start}/{channel_id}.{ext}")
async def timeshift_stream(username: str, password: str, minutes: str, start: str, channel_id: int, ext: str, db: DbSession):
    return await _resolve_timeshift(db, username, password, channel_id, minutes, start, ext)


@router.get("/streaming/timeshift.php")
async def timeshift_php(
    db: DbSession, username: str | None = None, password: str | None = None, stream: int | None = None,
    start: str = "", duration: str = "",
):
    if stream is None:
        raise HTTPException(400, "stream is required")
    return await _resolve_timeshift(db, username or "", password or "", stream, duration, start, "ts")


@router.get("/movie/{username}/{password}/{channel_id}.{ext}")
async def vod_stream(username: str, password: str, channel_id: int, ext: str, db: DbSession):
    return await _resolve_and_redirect(db, username, password, channel_id, ext, ChannelType.VOD)


@router.get("/series/passthrough/{composite_id}.{ext}")
async def series_episode_stream(composite_id: str, ext: str, db: DbSession):
    try:
        source_id_str, episode_id = composite_id.split("_", 1)
        source_id = int(source_id_str)
    except ValueError as exc:
        raise HTTPException(400, "Invalid episode reference") from exc
    source = await db.get(Source, source_id)
    if source is None:
        raise HTTPException(404, "Source not found")
    url = _series_episode_url(source.base_url, source.username, source.password, episode_id, ext)
    return RedirectResponse(url, status_code=302)
