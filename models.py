"""Database models shared by the generator and the web app.

Importing this module has no side effects: nothing connects to the database
until make_engine() is called.

The database is a cache of the post .json files written by ytct
(youtube-community-tab). It can always be rebuilt from them with
``python generate.py --rebuild``.
"""
import json
import logging
from datetime import datetime
from typing import List, Optional

from sqlalchemy import (
    BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, SmallInteger, String, Text,
    create_engine, event,
)
from sqlalchemy.dialects import mysql
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, foreign, mapped_column, relationship, remote

log = logging.getLogger(__name__)

# Bump when the tables change; the generator then asks for --rebuild.
SCHEMA_VERSION = 1

TABLE_PREFIX = "ctd_"

# YouTube ids are case-sensitive: compare them as bytes on MySQL/MariaDB
# (the default *_ci collations would treat "Ugx" and "UGX" as the same key).
IdString = String(64).with_variant(mysql.VARCHAR(64, charset="ascii", collation="ascii_bin"), "mysql", "mariadb")
# TEXT is 64 KB on MySQL, which a long post in a multi-byte script can exceed
LongText = Text().with_variant(mysql.MEDIUMTEXT(), "mysql", "mariadb")

MYSQL_TABLE_ARGS = {
    "mysql_engine": "InnoDB",
    "mysql_charset": "utf8mb4",
    "mysql_collate": "utf8mb4_unicode_ci",
}

# style flags of a text block
STYLE_BOLD = 1
STYLE_ITALIC = 2
STYLE_STRIKE = 4

# kinds of files attached to a post
KIND_JSON = "JSON"
KIND_IMAGE = "IMAGE"
KIND_THUMBNAIL = "THUMBNAIL"  # video thumbnail (<post id>_thumb.<ext>)
KIND_FILE = "FILE"


class Base(DeclarativeBase):
    pass


class Post(Base):
    __tablename__ = TABLE_PREFIX + "posts"

    post_id: Mapped[str] = mapped_column(IdString, primary_key=True)
    channel_id: Mapped[str] = mapped_column(IdString, nullable=False)
    channel_name: Mapped[Optional[str]] = mapped_column(Text)
    profile_pic_url: Mapped[Optional[str]] = mapped_column(Text)

    # all times are naive UTC
    published_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    published_exact: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    published_text: Mapped[Optional[str]] = mapped_column(String(100))  # "3 months ago" as YouTube showed it
    downloaded_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    likes_count: Mapped[Optional[int]] = mapped_column(Integer)
    comment_count: Mapped[Optional[int]] = mapped_column(Integer)
    is_members_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    original_post_id: Mapped[Optional[str]] = mapped_column(IdString)
    original_post_deleted_message: Mapped[Optional[str]] = mapped_column(Text)
    # small JSON object for poll / quiz / video / playlist attachments
    extra: Mapped[Optional[str]] = mapped_column(LongText)

    # where the post came from, used to skip unchanged files
    source_path: Mapped[str] = mapped_column(Text, nullable=False)
    source_mtime: Mapped[int] = mapped_column(BigInteger, nullable=False)  # ns
    source_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_signature: Mapped[str] = mapped_column(String(40), nullable=False)

    __table_args__ = (
        Index("ix_ctd_posts_channel_published", "channel_id", "published_at", "post_id"),
        Index("ix_ctd_posts_published", "published_at", "post_id"),
        Index("ix_ctd_posts_original", "original_post_id"),
        # members-only feeds and the channel page's "has members posts" check; the generator adds it to
        # existing databases, so it needs no SCHEMA_VERSION bump
        Index("ix_ctd_posts_members", "is_members_only", "channel_id", "published_at", "post_id"),
        MYSQL_TABLE_ARGS,
    )

    blocks: Mapped[List["PostBlock"]] = relationship(
        order_by="PostBlock.block_index", lazy="selectin", viewonly=True)
    files: Mapped[List["PostFile"]] = relationship(
        order_by="PostFile.file_index", lazy="selectin", viewonly=True)
    original: Mapped[Optional["Post"]] = relationship(
        primaryjoin=lambda: foreign(Post.original_post_id) == remote(Post.post_id),
        lazy="selectin", viewonly=True, uselist=False)

    _extra_cache = None

    @property
    def extra_data(self) -> dict:
        if self._extra_cache is None:
            try:
                self._extra_cache = json.loads(self.extra) if self.extra else {}
            except ValueError:
                self._extra_cache = {}
        return self._extra_cache

    def files_of(self, *kinds):
        return [f for f in self.files if f.kind in kinds]


class PostBlock(Base):
    """One run of a post's text (plain text, or a link)."""
    __tablename__ = TABLE_PREFIX + "post_blocks"

    post_id: Mapped[str] = mapped_column(IdString, ForeignKey(Post.post_id, ondelete="CASCADE"), primary_key=True)
    block_index: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    text: Mapped[Optional[str]] = mapped_column(LongText)
    url: Mapped[Optional[str]] = mapped_column(Text)
    style: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)

    __table_args__ = (MYSQL_TABLE_ARGS,)


class PostFile(Base):
    """A file saved next to the post (its .json, images, thumbnail, extra files).
    `path` is relative to the archive root, with forward slashes."""
    __tablename__ = TABLE_PREFIX + "post_files"

    post_id: Mapped[str] = mapped_column(IdString, ForeignKey(Post.post_id, ondelete="CASCADE"), primary_key=True)
    file_index: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[Optional[int]] = mapped_column(BigInteger)

    __table_args__ = (MYSQL_TABLE_ARGS,)

    @property
    def name(self):
        return self.path.rsplit("/", 1)[-1]


class Channel(Base):
    """Summary per channel, recomputed by the generator after each change."""
    __tablename__ = TABLE_PREFIX + "channels"

    channel_id: Mapped[str] = mapped_column(IdString, primary_key=True)
    channel_name: Mapped[Optional[str]] = mapped_column(Text)
    profile_pic_url: Mapped[Optional[str]] = mapped_column(Text)
    post_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latest_post_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    # False for channels that are only in the archive because another channel reposted them
    listed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    __table_args__ = (
        Index("ix_ctd_channels_listed_latest", "listed", "latest_post_at"),
        MYSQL_TABLE_ARGS,
    )


class Meta(Base):
    __tablename__ = TABLE_PREFIX + "meta"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Optional[str]] = mapped_column(Text)

    __table_args__ = (MYSQL_TABLE_ARGS,)


# meta keys
META_SCHEMA_VERSION = "schema_version"
META_DATA_VERSION = "data_version"  # Unix time in ns of the last change, as a string
META_RUN_LOCK = "run_lock"  # "<start ns> <host>:<pid>" while a generator run is writing

# tables of the previous version of this project (no longer used)
LEGACY_TABLES = ("post_content_blocks", "post_attachments", "community_posts")


def normalize_database_url(url: str) -> str:
    """Use PyMySQL for MySQL/MariaDB URLs written for other drivers."""
    if not url:
        raise ValueError("No database URL: set DATABASE_URL (and DATABASE_ADMIN_URL for the generator)")
    parsed = make_url(url)
    if parsed.get_backend_name() in ("mysql", "mariadb") and parsed.get_driver_name() != "pymysql":
        log.info("Using the PyMySQL driver instead of '%s' for the database URL", parsed.get_driver_name())
        parsed = parsed.set(drivername=f"{parsed.get_backend_name()}+pymysql")
        if "charset" not in parsed.query:
            parsed = parsed.update_query_dict({"charset": "utf8mb4"})
    return parsed.render_as_string(hide_password=False)


def make_engine(url: str, **kwargs):
    url = normalize_database_url(url)
    backend = make_url(url).get_backend_name()
    options = {"pool_pre_ping": True}
    if backend == "sqlite":
        options["connect_args"] = {"timeout": 30}
    else:
        options["pool_recycle"] = 280  # below the usual server wait_timeout
    options.update(kwargs)
    engine = create_engine(url, **options)
    if backend == "sqlite":
        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _record):
            cursor = dbapi_connection.cursor()
            # readers don't block the generator and vice versa
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()
    return engine
