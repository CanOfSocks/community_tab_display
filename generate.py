"""Load the post archive written by ytct (youtube-community-tab) into the database.

Runs are incremental: a post is only read again when its .json file or the
set of files saved next to it changed. See README.md for the options.
"""
import argparse
import hashlib
import json
import logging
import os
import re
import socket
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from dotenv import load_dotenv
from sqlalchemy import delete, inspect, insert, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

import models
from models import Channel, Meta, Post, PostBlock, PostFile

log = logging.getLogger("generate")

POST_TABLE = Post.__table__
BLOCK_TABLE = PostBlock.__table__
FILE_TABLE = PostFile.__table__
CHANNEL_TABLE = Channel.__table__
META_TABLE = Meta.__table__

# community post ids: "Ugkx" + 32 or "Ugw"/"Ugx"/"Ugy"/"Ugz" + 23 characters
POST_ID_REGEX = re.compile(r"^Ug[A-Za-z0-9_-]{20,40}$")
IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "gif", "webp", "avif", "bmp", "heic", "jfif"}
# files that are still being written (ytct, browsers, download tools)
PARTIAL_SUFFIXES = (".tmp", ".partial", ".part", ".crdownload", ".ytdl")
# "<id>.png", "<id>_3.png", "<id>_thumb.jpg": names ytct gives files; anything else was added by hand
YTCT_FILE_REGEX = re.compile(r"^(?:_(\d+)|_thumb)?\.[^.]+$")
NATURAL_SPLIT = re.compile(r"(\d+)")

YOUTUBE = "https://www.youtube.com"
RELATIVE_TIME_REGEX = re.compile(r"(\d+)\s+(second|minute|hour|day|week|month|year)s?\b", re.IGNORECASE)
TIME_UNITS = {
    "second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 7 * 86400,
    "month": 30.4375 * 86400, "year": 365.25 * 86400,
}
SHORTHAND = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}


# ---------------------------------------------------------------- scanning

@dataclass
class SourceFile:
    name: str
    rel_path: str  # relative to the archive root, forward slashes
    size: int
    kind: str = models.KIND_FILE


@dataclass
class PostSource:
    post_id: str
    json_path: str  # absolute
    rel_path: str
    mtime: int  # ns
    size: int
    files: List[SourceFile] = field(default_factory=list)
    signature: str = ""


def natural_key(text):
    return [int(part) if part.isdigit() else part.lower() for part in NATURAL_SPLIT.split(text)]


def is_partial_or_junk(name: str) -> bool:
    lower = name.lower()
    if lower.endswith(PARTIAL_SUFFIXES):
        return True
    # error pages saved under the response's Content-Type, e.g. "<id>.html; charset=utf-8"
    extension = lower.rsplit(".", 1)[-1] if "." in lower else ""
    return ";" in extension or "=" in extension


def classify(post_id: str, name: str) -> str:
    rest = name[len(post_id):]
    extension = rest.rsplit(".", 1)[-1].lower() if "." in rest else ""
    if rest == ".json":
        return models.KIND_JSON
    if extension in IMAGE_EXTENSIONS:
        if rest.lower().startswith("_thumb."):
            return models.KIND_THUMBNAIL
        return models.KIND_IMAGE
    return models.KIND_FILE


def file_sort_key(post_id: str, source_file: SourceFile):
    rest = source_file.name[len(post_id):]
    kind_order = {models.KIND_JSON: 0, models.KIND_IMAGE: 1, models.KIND_THUMBNAIL: 2, models.KIND_FILE: 3}
    # ytct's own files first, in number order (_2 before _10), then files added by hand
    return kind_order[source_file.kind], 0 if YTCT_FILE_REGEX.match(rest) else 1, natural_key(rest)


def scan_directory(directory: str, errors: List[str]):
    """Yield (directory, [DirEntry files]) for every folder under directory."""
    stack = [directory]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                entries = list(iterator)
        except OSError as e:
            log.error("Cannot list %s: %s", current, e)
            errors.append(current)
            continue
        files = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if not entry.name.startswith("."):
                        stack.append(entry.path)
                elif entry.is_file():
                    files.append(entry)
            except OSError as e:
                log.warning("Skipping %s: %s", entry.path, e)
        yield current, files


def relative(path: str, root: str) -> str:
    return os.path.relpath(path, root).replace(os.sep, "/")


def collect_sources(root: str, errors: List[str]) -> Dict[str, PostSource]:
    """Find every post .json under root and the files that belong to it.
    One directory listing per folder; os.scandir gives size and mtime without extra calls on Windows."""
    copies: Dict[str, List[PostSource]] = {}
    for directory, entries in scan_directory(root, errors):
        posts_here: Dict[str, PostSource] = {}
        for entry in entries:
            if entry.name.endswith(".json") and POST_ID_REGEX.match(entry.name[:-5]):
                try:
                    stat = entry.stat()
                except OSError as e:
                    log.warning("Skipping %s: %s", entry.path, e)
                    continue
                post_id = entry.name[:-5]
                posts_here[post_id] = PostSource(
                    post_id=post_id, json_path=entry.path, rel_path=relative(entry.path, root),
                    mtime=stat.st_mtime_ns, size=stat.st_size)
        if not posts_here:
            continue
        # match files to posts by id prefix, longest id first; the prefix match also finds files added by hand
        lengths = sorted({len(post_id) for post_id in posts_here}, reverse=True)
        for entry in entries:
            name = entry.name
            if is_partial_or_junk(name):
                continue
            for length in lengths:
                source = posts_here.get(name[:length])
                if source is not None:
                    break
            else:
                continue
            try:
                size = entry.stat().st_size
            except OSError:
                continue
            source.files.append(SourceFile(name=name, rel_path=relative(entry.path, root), size=size,
                                           kind=classify(source.post_id, name)))
        for post_id, source in posts_here.items():
            copies.setdefault(post_id, []).append(source)

    sources: Dict[str, PostSource] = {}
    duplicates = 0
    for post_id, found in copies.items():
        # the same post saved in more than one folder (a repost's original, or a channel archived twice):
        # the newest .json wins, and files missing next to it are taken from the other copies
        found.sort(key=lambda s: (s.mtime, s.rel_path), reverse=True)
        source = found[0]
        if len(found) > 1:
            duplicates += 1
            names = {f.name for f in source.files}
            for other in found[1:]:
                for f in other.files:
                    if f.kind != models.KIND_JSON and f.name not in names:
                        names.add(f.name)
                        source.files.append(f)
        source.files.sort(key=lambda f: file_sort_key(post_id, f))
        fingerprint = "\n".join([source.rel_path] + [f"{f.rel_path}\t{f.size}" for f in source.files])
        source.signature = hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()
        sources[post_id] = source
    if duplicates:
        log.info("%d posts are saved in more than one folder; the newest .json is used, with the files of all copies",
                 duplicates)
    return sources


# ---------------------------------------------------------------- parsing

def get(obj, *keys, default=None):
    for key in keys:
        if isinstance(obj, dict):
            obj = obj.get(key)
        elif isinstance(obj, list) and isinstance(key, int) and -len(obj) <= key < len(obj):
            obj = obj[key]
        else:
            return default
        if obj is None:
            return default
    return obj


def text_of(obj) -> Optional[str]:
    """Text of a YouTube text object ({"simpleText": ...} or {"runs": [...]})."""
    if isinstance(obj, str):
        return obj
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("simpleText"), str):
        return obj["simpleText"]
    runs = obj.get("runs")
    if isinstance(runs, list):
        return "".join(run.get("text", "") for run in runs if isinstance(run, dict)) or None
    return None


def parse_count(value) -> Optional[int]:
    """"1,234" / "5.9K" / "1.2M" / 42 -> int; None when there is no number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).replace(",", "").replace(" ", " ").strip().upper()
    match = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([KMB])?", text)
    if not match:
        return None
    number = float(match.group(1))
    if match.group(2):
        number *= SHORTHAND[match.group(2)]
    return int(round(number))


def absolute_url(url: Optional[str]) -> Optional[str]:
    if not url or not isinstance(url, str):
        return None
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/"):
        url = YOUTUBE + url
    parsed = urllib.parse.urlsplit(url)
    # YouTube wraps external links: https://www.youtube.com/redirect?q=<target>&...
    if parsed.path == "/redirect" and parsed.netloc.endswith("youtube.com"):
        target = urllib.parse.parse_qs(parsed.query).get("q")
        if target and target[0].startswith(("http://", "https://")):
            return target[0]
    return url


def http_url(url: Optional[str]) -> Optional[str]:
    """absolute_url, keeping only http(s) links (pages never link to javascript:, data:... URLs)."""
    url = absolute_url(url)
    return url if url and url.lower().startswith(("http://", "https://")) else None


def run_url(run: dict) -> Optional[str]:
    url = get(run, "urlEndpoint", "url") or get(run, "browseEndpoint", "url") \
        or get(run, "navigationEndpoint", "urlEndpoint", "url") \
        or get(run, "navigationEndpoint", "commandMetadata", "webCommandMetadata", "url")
    if not url and get(run, "navigationEndpoint", "watchEndpoint", "videoId"):
        url = "/watch?v=" + run["navigationEndpoint"]["watchEndpoint"]["videoId"]
    return http_url(url)


def author_picture(author) -> Optional[str]:
    thumbnails = get(author, "authorThumbnail", "thumbnails") or get(author, "thumbnail", "thumbnails")
    url = get(thumbnails, -1, "url") if isinstance(thumbnails, list) else None
    if not url:
        return None
    url = absolute_url(url)
    # ask for the full size picture
    return re.sub(r"=s\d+[^/]*$", "=s0", url)


def to_utc_naive(value: float) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(float(value), timezone.utc).replace(tzinfo=None, microsecond=0)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def parse_iso(value) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)


def relative_age(text: Optional[str]) -> Optional[timedelta]:
    """"3 months ago (edited)" -> 3 months. YouTube rounds down, so this is the newest possible age."""
    if not text:
        return None
    match = RELATIVE_TIME_REGEX.search(text)
    if not match:
        return None
    return timedelta(seconds=int(match.group(1)) * TIME_UNITS[match.group(2).lower()])


def publish_time(data: dict, file_mtime_ns: int) -> Tuple[datetime, bool, Optional[str], Optional[datetime]]:
    """(published_at, exact, published_text, downloaded_at), best source first."""
    published = data.get("_published") if isinstance(data.get("_published"), dict) else {}
    text = published.get("lastPublishedString")
    text = text[:100] if isinstance(text, str) else None
    downloaded_at = to_utc_naive(published.get("lastUpdatedTimestamp")) if published.get("lastUpdatedTimestamp") else None

    exact = None
    if published.get("publishedTimestamp") is not None:
        exact = to_utc_naive(published["publishedTimestamp"])
    if exact is None:
        exact = parse_iso(published.get("publishedDate"))
    if exact is not None:
        return exact, True, text, downloaded_at

    base = downloaded_at or to_utc_naive(file_mtime_ns / 1e9)
    age = relative_age(text)
    if age is not None:
        return base - age, False, text, downloaded_at
    return base, False, text, downloaded_at


def parse_attachment(attachment) -> Optional[dict]:
    """The parts of polls, quizzes, videos and playlists the pages show."""
    if not isinstance(attachment, dict):
        return None
    if "pollRenderer" in attachment:
        poll = attachment["pollRenderer"]
        return {
            "type": "poll",
            "choices": [text_of(get(choice, "text")) or "" for choice in poll.get("choices") or []],
            "total": text_of(poll.get("totalVotes")),
        }
    if "quizRenderer" in attachment:
        quiz = attachment["quizRenderer"]
        total = text_of(quiz.get("totalVotes"))
        choices = []
        for choice in quiz.get("choices") or []:
            choices.append({
                "text": text_of(get(choice, "text")) or "",
                "correct": bool(choice.get("isCorrect")),
                "explanation": text_of(get(choice, "explanation")),
            })
            total = total or text_of(get(choice, "selectServiceEndpoint", "performCommentActionEndpoint",
                                         "clientActions", 0, "updateBackstagePollAction", "totalVotes"))
        return {"type": "quiz", "choices": choices, "total": total}
    if "videoRenderer" in attachment:
        video = attachment["videoRenderer"]
        video_id = video.get("videoId")
        url = http_url(get(video, "watchEndpoint", "url")) or (f"{YOUTUBE}/watch?v={video_id}" if video_id else None)
        return {
            "type": "video",
            "video_id": video_id,
            "url": url,
            "title": text_of(video.get("title")),
            "channel": text_of(video.get("ownerText")) or text_of(video.get("longBylineText")),
            "length": text_of(video.get("lengthText")),
        }
    if "playlistRenderer" in attachment:
        playlist = attachment["playlistRenderer"]
        playlist_id = playlist.get("playlistId")
        return {
            "type": "playlist",
            "playlist_id": playlist_id,
            "url": f"{YOUTUBE}/playlist?list={playlist_id}" if playlist_id else None,
            "title": text_of(playlist.get("title")),
            "video_count": playlist.get("videoCount"),
        }
    return None


def parse_post(source: PostSource) -> Tuple[dict, List[dict], List[dict]]:
    """Read a post .json and return the rows for ctd_posts, ctd_post_blocks, ctd_post_files."""
    with open(source.json_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("not a post (the JSON is not an object)")
    post_id = data.get("post_id")
    if not post_id:
        raise ValueError("no post_id in the JSON")
    if post_id != source.post_id:
        raise ValueError(f"post_id {post_id} does not match the file name")

    author = data.get("author") if isinstance(data.get("author"), dict) else {}
    channel_id = data.get("channel_id") or get(author, "authorEndpoint", "browseId")
    if not channel_id:
        raise ValueError("no channel_id in the JSON")

    published_at, exact, published_text, downloaded_at = publish_time(data, source.mtime)

    likes = data.get("like_count")
    if not isinstance(likes, int) or isinstance(likes, bool):
        likes = parse_count(text_of(data.get("vote_count")))

    original = data.get("original_post") if isinstance(data.get("original_post"), dict) else None
    deleted_message = data.get("original_post_deleted_message")

    extra = parse_attachment(data.get("backstage_attachment"))

    post_row = {
        "post_id": post_id,
        "channel_id": channel_id,
        "channel_name": text_of(author.get("authorText")),
        "profile_pic_url": author_picture(author),
        "published_at": published_at,
        "published_exact": exact,
        "published_text": published_text,
        "downloaded_at": downloaded_at,
        "likes_count": likes,
        "comment_count": parse_count(text_of(data.get("comment_count"))),
        "is_members_only": bool(data.get("sponsor_only_badge")),
        "original_post_id": original.get("post_id") if original else None,
        "original_post_deleted_message": deleted_message if isinstance(deleted_message, str) else None,
        "extra": json.dumps(extra, ensure_ascii=False) if extra else None,
        "source_path": source.rel_path,
        "source_mtime": source.mtime,
        "source_size": source.size,
        "source_signature": source.signature,
    }

    block_rows = []
    for index, run in enumerate(get(data, "content_text", "runs") or []):
        if not isinstance(run, dict):
            continue
        style = (models.STYLE_BOLD if run.get("bold") else 0) | (models.STYLE_ITALIC if run.get("italics") else 0) \
            | (models.STYLE_STRIKE if run.get("strikethrough") else 0)
        block_rows.append({"post_id": post_id, "block_index": index, "text": run.get("text", ""),
                           "url": run_url(run), "style": style})

    file_rows = [{"post_id": post_id, "file_index": index, "kind": f.kind, "path": f.rel_path, "size": f.size}
                 for index, f in enumerate(source.files)]
    return post_row, block_rows, file_rows


# ---------------------------------------------------------------- database

def check_schema(engine, rebuild: bool) -> bool:
    """Create the tables; returns True if the database is empty (first build)."""
    if rebuild:
        log.info("Dropping and recreating the %s* tables", models.TABLE_PREFIX)
        # ctd_meta stays: it holds this run's lock, which must not disappear while the tables are rebuilt
        models.Base.metadata.drop_all(engine, tables=[t for t in models.Base.metadata.sorted_tables
                                                      if t is not META_TABLE])
        with engine.begin() as conn:
            conn.execute(delete(META_TABLE).where(META_TABLE.c.key == models.META_SCHEMA_VERSION))
    models.Base.metadata.create_all(engine)
    # indexes added to a model after its table was created (create_all skips existing tables)
    for table in models.Base.metadata.sorted_tables:
        for index in table.indexes:
            index.create(engine, checkfirst=True)
    with engine.begin() as conn:
        version = conn.execute(select(META_TABLE.c.value).where(META_TABLE.c.key == models.META_SCHEMA_VERSION)).scalar()
        if version is None:
            conn.execute(insert(META_TABLE).values(key=models.META_SCHEMA_VERSION, value=str(models.SCHEMA_VERSION)))
        elif int(version) != models.SCHEMA_VERSION:
            raise SystemExit(f"The database tables are from schema version {version}, this version needs "
                             f"{models.SCHEMA_VERSION}. Run again with --rebuild to rebuild them from the archive.")
        empty = conn.execute(select(POST_TABLE.c.post_id).limit(1)).first() is None
    if empty:
        legacy = [name for name in models.LEGACY_TABLES if inspect(engine).has_table(name)]
        if legacy:
            log.info("The tables of the previous version (%s) are no longer used. Drop them once you're happy with "
                     "the new ones: DROP TABLE %s;", ", ".join(legacy), ", ".join(legacy))
    return empty


def load_known(engine) -> Dict[str, Tuple[int, int, str]]:
    with engine.connect() as conn:
        rows = conn.execute(select(POST_TABLE.c.post_id, POST_TABLE.c.source_mtime,
                                   POST_TABLE.c.source_size, POST_TABLE.c.source_signature))
        return {row.post_id: (row.source_mtime, row.source_size, row.source_signature) for row in rows}


def write_batch(engine, parsed: List[Tuple[dict, List[dict], List[dict]]]):
    ids = [post_row["post_id"] for post_row, _, _ in parsed]
    blocks = [row for _, block_rows, _ in parsed for row in block_rows]
    files = [row for _, _, file_rows in parsed for row in file_rows]
    with engine.begin() as conn:
        # replace: children first, so it works with or without enforced foreign keys
        conn.execute(delete(BLOCK_TABLE).where(BLOCK_TABLE.c.post_id.in_(ids)))
        conn.execute(delete(FILE_TABLE).where(FILE_TABLE.c.post_id.in_(ids)))
        conn.execute(delete(POST_TABLE).where(POST_TABLE.c.post_id.in_(ids)))
        conn.execute(insert(POST_TABLE), [post_row for post_row, _, _ in parsed])
        if blocks:
            conn.execute(insert(BLOCK_TABLE), blocks)
        if files:
            conn.execute(insert(FILE_TABLE), files)


def prune(engine, post_ids: List[str], batch_size: int):
    for start in range(0, len(post_ids), batch_size):
        ids = post_ids[start:start + batch_size]
        with engine.begin() as conn:
            conn.execute(delete(BLOCK_TABLE).where(BLOCK_TABLE.c.post_id.in_(ids)))
            conn.execute(delete(FILE_TABLE).where(FILE_TABLE.c.post_id.in_(ids)))
            conn.execute(delete(POST_TABLE).where(POST_TABLE.c.post_id.in_(ids)))


def rebuild_channels(engine):
    """Recompute ctd_channels from the posts, and fill in missing profile pictures."""
    with engine.connect() as conn:
        rows = conn.execute(select(POST_TABLE.c.post_id, POST_TABLE.c.channel_id, POST_TABLE.c.channel_name,
                                   POST_TABLE.c.profile_pic_url, POST_TABLE.c.published_at,
                                   POST_TABLE.c.original_post_id).order_by(POST_TABLE.c.published_at)).all()
    channel_of = {row.post_id: row.channel_id for row in rows}
    # posts that are only here because another channel reposted them
    reposted_by_others = {row.original_post_id for row in rows
                          if row.original_post_id and channel_of.get(row.original_post_id, row.channel_id) != row.channel_id}
    channels: Dict[str, dict] = {}
    for row in rows:  # oldest first, so the newest name and picture win
        channel = channels.setdefault(row.channel_id, {
            "channel_id": row.channel_id, "channel_name": None, "profile_pic_url": None,
            "post_count": 0, "latest_post_at": None, "listed": False})
        channel["post_count"] += 1
        channel["latest_post_at"] = row.published_at
        if row.channel_name:
            channel["channel_name"] = row.channel_name
        if row.profile_pic_url:
            channel["profile_pic_url"] = row.profile_pic_url
        if row.post_id not in reposted_by_others:
            channel["listed"] = True
    with engine.begin() as conn:
        conn.execute(delete(CHANNEL_TABLE))
        if channels:
            conn.execute(insert(CHANNEL_TABLE), list(channels.values()))
        # reposts saved by older ytct versions have no author picture: use the channel's
        for channel in channels.values():
            if channel["profile_pic_url"]:
                conn.execute(update(POST_TABLE)
                             .where(POST_TABLE.c.channel_id == channel["channel_id"], POST_TABLE.c.profile_pic_url.is_(None))
                             .values(profile_pic_url=channel["profile_pic_url"]))
    hidden = sum(1 for channel in channels.values() if not channel["listed"])
    log.info("%d channels (%d only appear as reposted posts and are not listed on the home page)", len(channels), hidden)


def set_data_version(engine):
    """Unix time in ns; always at least a second past the previous value, so the web app's Last-Modified
    (whole seconds) changes with every run, even two runs within the same second."""
    with engine.begin() as conn:
        previous = conn.execute(select(META_TABLE.c.value).where(META_TABLE.c.key == models.META_DATA_VERSION)).scalar()
        try:
            previous = int(previous)
            if previous < 10 ** 12:  # stored in seconds by earlier versions
                previous *= 1_000_000_000
        except (TypeError, ValueError):
            previous = 0
        value = str(max(time.time_ns(), previous + 1_000_000_000))
        if conn.execute(update(META_TABLE).where(META_TABLE.c.key == models.META_DATA_VERSION).values(value=value)).rowcount == 0:
            conn.execute(insert(META_TABLE).values(key=models.META_DATA_VERSION, value=value))


LOCK_STALE_SECONDS = 6 * 3600


def acquire_lock(engine, break_lock=False) -> Optional[str]:
    """Only one run writes at a time (also across machines sharing the database). Returns the lock value, or None
    when another run holds it. A lock older than LOCK_STALE_SECONDS is from a run that died, and is taken over."""
    value = f"{time.time_ns()} {socket.gethostname()}:{os.getpid()}"
    for _ in range(2):
        try:
            with engine.begin() as conn:
                conn.execute(insert(META_TABLE).values(key=models.META_RUN_LOCK, value=value))
            return value
        except IntegrityError:
            pass
        with engine.begin() as conn:
            held = conn.execute(select(META_TABLE.c.value).where(META_TABLE.c.key == models.META_RUN_LOCK)).scalar()
            if held is None:
                continue  # released in the meantime
            try:
                age = (time.time_ns() - int(held.split(" ", 1)[0])) / 1e9
            except ValueError:
                age = float("inf")
            if not break_lock and age < LOCK_STALE_SECONDS:
                log.error("Another run is writing to the database (%s, started %.0f s ago). If it is no longer running, "
                          "run again with --break-lock.", held.split(" ", 1)[-1], age)
                return None
            log.warning("Taking over the lock of %s (started %.0f s ago)", held.split(" ", 1)[-1], age)
            # only replace the exact lock seen, in case another run is doing the same
            if conn.execute(update(META_TABLE).where(META_TABLE.c.key == models.META_RUN_LOCK, META_TABLE.c.value == held)
                            .values(value=value)).rowcount == 1:
                return value
    return None


def release_lock(engine, value: str):
    try:
        with engine.begin() as conn:
            conn.execute(delete(META_TABLE).where(META_TABLE.c.key == models.META_RUN_LOCK, META_TABLE.c.value == value))
    except SQLAlchemyError as e:
        log.warning("Could not release the run lock: %s", e)


# ---------------------------------------------------------------- main

def load_config(path: Optional[str]) -> dict:
    if path:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    if os.path.isfile("config.json"):
        with open("config.json", "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def safe_parse(source: PostSource):
    try:
        return source, parse_post(source), None
    except Exception as e:  # one bad file must not stop the run
        return source, None, e


def run(post_root: str, database_url: str, full=False, do_prune=False, rebuild=False, batch_size=500, workers=8,
        break_lock=False) -> int:
    if not os.path.isdir(post_root):
        log.error("The archive folder %s does not exist (is the drive mounted?)", post_root)
        return 2
    engine = models.make_engine(database_url)
    try:
        models.Base.metadata.create_all(engine)  # the lock lives in ctd_meta
        lock = acquire_lock(engine, break_lock)
        if lock is None:
            return 3
        try:
            if rebuild:
                check_schema(engine, rebuild=True)  # keeps ctd_meta and so the lock
            return _run_locked(engine, post_root, full, do_prune, rebuild, batch_size, workers)
        finally:
            if lock:
                release_lock(engine, lock)
    except SQLAlchemyError as e:
        log.error("Database error, stopping: %s", e)
        return 1
    finally:
        engine.dispose()


def _run_locked(engine, post_root, full, do_prune, rebuild, batch_size, workers) -> int:
    started = time.monotonic()
    first_build = check_schema(engine, rebuild=False)
    full = full or rebuild or first_build

    errors: List[str] = []
    sources = collect_sources(post_root, errors)
    known = load_known(engine)
    known_ids = set(known)
    log.info("Found %d posts in %s (%.1f s)", len(sources), post_root, time.monotonic() - started)

    todo = [source for post_id, source in sources.items()
            if full or known.get(post_id) != (source.mtime, source.size, source.signature)]
    todo.sort(key=lambda s: s.rel_path)
    stats = {"new": 0, "updated": 0, "failed": 0, "pruned": 0}

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for start in range(0, len(todo), batch_size):
            batch = todo[start:start + batch_size]
            parsed = []
            for source, result, error in pool.map(safe_parse, batch):
                if error is not None:
                    stats["failed"] += 1
                    log.error("%s: %s", source.rel_path, error)
                else:
                    parsed.append(result)
            if parsed:
                try:
                    write_batch(engine, parsed)
                except SQLAlchemyError as e:
                    # the transaction was rolled back: these posts keep their old version and are retried next run
                    stats["failed"] += len(parsed)
                    log.error("Could not write %d posts (%s ... %s): %s", len(parsed), parsed[0][0]["source_path"],
                              parsed[-1][0]["source_path"], e)
                    continue
                for post_row, _, _ in parsed:
                    stats["new" if post_row["post_id"] not in known_ids else "updated"] += 1
            log.info("Processed %d/%d changed posts", min(start + batch_size, len(todo)), len(todo))

    if do_prune:
        gone = sorted(known_ids - set(sources))
        if errors:
            log.warning("Not pruning: %d folders could not be read", len(errors))
        elif not sources and gone:
            log.warning("Not pruning: no posts were found, but the database has %d", len(gone))
        elif gone:
            prune(engine, gone, batch_size)
            stats["pruned"] = len(gone)
            log.info("Removed %d posts whose .json no longer exists", len(gone))

    changed = stats["new"] + stats["updated"] + stats["pruned"]
    if changed or full:
        rebuild_channels(engine)
        set_data_version(engine)

    unchanged = len(sources) - len(todo)
    log.info("Done in %.1f s: %d new, %d updated, %d unchanged, %d failed, %d pruned",
             time.monotonic() - started, stats["new"], stats["updated"], unchanged, stats["failed"], stats["pruned"])
    return 1 if stats["failed"] or errors else 0


def main(argv=None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Load the ytct post archive into the community tab display database.")
    parser.add_argument("config", nargs="?", default=None,
                        help="config file with post_root (default: config.json in the current folder, if present)")
    parser.add_argument("--post-root", help="archive folder (overrides POST_ROOT and the config file)")
    parser.add_argument("--database-url", help="database URL (default: DATABASE_ADMIN_URL, then DATABASE_URL)")
    parser.add_argument("--full", action="store_true", help="read every post again, even unchanged ones")
    parser.add_argument("--prune", action="store_true", help="remove posts whose .json file no longer exists")
    parser.add_argument("--rebuild", action="store_true", help="drop and recreate the tables, then load everything")
    parser.add_argument("--skip-existing", action="store_true",
                        help="kept for compatibility; unchanged posts are always skipped now")
    parser.add_argument("--break-lock", action="store_true",
                        help="run even if the database says another run is in progress (after a crash)")
    parser.add_argument("--batch-size", type=int, default=500, help="posts per database transaction (default 500)")
    parser.add_argument("--workers", type=int, default=8, help="threads reading .json files (default 8)")
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument("-v", "--verbose", action="store_true")
    verbosity.add_argument("-q", "--quiet", action="store_true", help="only print warnings and errors")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING if args.quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    if args.verbose:
        logging.getLogger("sqlalchemy.engine").setLevel(logging.INFO)

    config = load_config(args.config)
    post_root = args.post_root or os.getenv("POST_ROOT") or config.get("post_root")
    if not post_root:
        parser.error("no archive folder: give --post-root, set POST_ROOT, or put post_root in config.json")
    if config.get("web_root"):
        log.info("config.json: web_root is no longer used (file paths are stored relative to post_root, "
                 "the web app decides where files are served)")
    database_url = args.database_url or os.getenv("DATABASE_ADMIN_URL") or os.getenv("DATABASE_URL")
    if not database_url:
        parser.error("no database: set DATABASE_ADMIN_URL or DATABASE_URL, or give --database-url")
    if args.batch_size < 1:
        parser.error("--batch-size must be at least 1")

    return run(post_root=os.path.abspath(post_root), database_url=database_url, full=args.full,
               do_prune=args.prune, rebuild=args.rebuild, batch_size=args.batch_size, workers=args.workers,
               break_lock=args.break_lock)


if __name__ == "__main__":
    sys.exit(main())
