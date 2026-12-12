from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models.base import ChannelType, SourceType, TimestampMixin, enum_column
from app.models.epg import EpgSource


class Source(Base, TimestampMixin):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    type: Mapped[SourceType] = mapped_column(enum_column(SourceType))

    # Xtream API fields
    base_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # M3U fields
    m3u_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    m3u_uses_userpass: Mapped[bool] = mapped_column(Boolean, default=False)

    prefix: Mapped[str] = mapped_column(String(50), default="")
    suffix: Mapped[str] = mapped_column(String(50), default="")
    color: Mapped[str] = mapped_column(String(20), default="#4dabf7")

    ignore_vod: Mapped[bool] = mapped_column(Boolean, default=False)
    ignore_series: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_sync_on_start: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_enable_new_groups: Mapped[bool] = mapped_column(Boolean, default=True)
    auto_clear_removed_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider_uses_tokens: Mapped[bool] = mapped_column(Boolean, default=False)
    use_api_for_series: Mapped[bool] = mapped_column(Boolean, default=False)

    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    panel_group: Mapped[str | None] = mapped_column(String(100), nullable=True)
    """Lets the admin tell two Source rows apart from their base_url and say they're actually the
    same upstream Xtream panel anyway - e.g. a provider that hands out a direct domain plus a
    CDN-proxied alt-domain (to dodge ISP blocking) for the identical backend/catalog. xc_server.py's
    same-panel check (used to decide whether an XcUser.source_override_id is safe to apply to a
    given channel - its stream/episode ids are only valid within one panel's catalog) normally
    compares base_url's scheme+host+port, which would wrongly treat such a pair as unrelated
    panels and silently drop the override. Two sources sharing a non-empty panel_group (case/
    whitespace aside) are treated as the same panel regardless of base_url. Left empty (the
    default), nothing changes from the plain base_url comparison."""

    epg_source_id: Mapped[int | None] = mapped_column(
        ForeignKey("epg_sources.id", ondelete="SET NULL"), nullable=True, index=True
    )
    """Which EpgSource this source's channels should be matched against - chosen when the source
    is added (the provider's own advertised EPG, a freshly-created EpgSource, an existing one, or
    left unset for manual per-channel mapping) and editable afterward. None means "no automatic
    EPG matching for channels from this source" - the admin maps them one at a time instead (see
    epg_mapper.py / the per-channel and bulk EPG endpoints in playlists.py). When set, a new
    channel created from this source - at initial import (playlists.py's
    _import_source_channels_into) or later via the New Channel Manager (sync_engine.py) - is
    auto-matched against this EpgSource's channels the same way a manual "auto-map" action would,
    so the admin's choice here actually takes effect rather than just being a label."""

    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    last_sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    categories: Mapped[list["SourceCategory"]] = relationship(
        back_populates="source", cascade="all, delete-orphan"
    )
    epg_source: Mapped["EpgSource | None"] = relationship()


class SourceCategory(Base, TimestampMixin):
    __tablename__ = "source_categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    external_id: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(255))
    channel_type: Mapped[ChannelType] = mapped_column(enum_column(ChannelType))
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    """Position in the provider's own category list, refreshed on every sync - lets an import
    preserve the provider's category order instead of whatever order they happened to sync in."""
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    source: Mapped["Source"] = relationship(back_populates="categories")
    channels: Mapped[list["SourceChannel"]] = relationship(
        back_populates="category", cascade="all, delete-orphan"
    )


class SourceChannel(Base, TimestampMixin):
    __tablename__ = "source_channels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_category_id: Mapped[int] = mapped_column(
        ForeignKey("source_categories.id", ondelete="CASCADE"), index=True
    )
    external_stream_id: Mapped[str] = mapped_column(String(255), index=True)
    name: Mapped[str] = mapped_column(String(500))
    stream_type: Mapped[ChannelType] = mapped_column(enum_column(ChannelType))
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    """Position in the provider's own channel list within this category (0-based), refreshed on
    every sync - same idea as SourceCategory.sort_order, one level down. Lets an import into a
    playlist preserve the provider's own channel order instead of whatever order rows happened
    to sync in (or, previously, no order at all - every imported channel landed on the same
    default sort_order)."""
    tvg_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    logo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    container_extension: Mapped[str | None] = mapped_column(String(20), nullable=True)
    stream_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    """Fully-formed playable URL as returned by provider, used for pass-through redirects."""
    tv_archive: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    """(1.0.23) The provider keeps catch-up for this live channel (Xtream `tv_archive`)."""
    tv_archive_duration: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    """(1.0.23) Days of catch-up the provider keeps (Xtream `tv_archive_duration`)."""
    provider_release: Mapped[str | None] = mapped_column(String(10), nullable=True)
    """(1.0.24) A film's release date as the provider lists it, "YYYY-MM-DD" (or "YYYY")."""
    provider_tmdb_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """(1.0.24) The provider's TMDB id for a film, when its list carries one."""
    provider_rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    """(1.0.24) The provider's rating for a film (0-10)."""

    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    category: Mapped["SourceCategory"] = relationship(back_populates="channels")
