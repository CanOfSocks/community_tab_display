"""Web app that shows the community post archive built by generate.py.

Configuration is read from environment variables (or a .env file); see README.md.
"""
import email.utils
import hashlib
import logging
import math
import mimetypes
import os
import re
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from functools import wraps

from dotenv import load_dotenv
from flask import Flask, Response, abort, make_response, render_template, request, send_from_directory, url_for
from markupsafe import Markup, escape
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import scoped_session, sessionmaker
from werkzeug.middleware.proxy_fix import ProxyFix

import models
from models import Channel, Meta, Post

load_dotenv()

log = logging.getLogger("community_tab_display")


def env_int(name, default):
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def env_bool(name, default):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


app = Flask(__name__)
app.json.ensure_ascii = False

# ---------------------------------------------------------------- configuration
FILES_DIR = os.path.abspath(os.getenv("FILES_DIR") or os.path.join(app.root_path, "files"))
FILES_BASE_URL = (os.getenv("FILES_BASE_URL") or "").rstrip("/")
POSTS_PER_PAGE = max(1, env_int("POSTS_PER_PAGE", 20))
MAX_POSTS_PER_PAGE = max(POSTS_PER_PAGE, env_int("MAX_POSTS_PER_PAGE", 50))
RSS_ITEMS = max(1, env_int("RSS_ITEMS", 50))
PAGE_CACHE_CONTROL = os.getenv("PAGE_CACHE_CONTROL", "public, max-age=60, stale-while-revalidate=300")
DATA_VERSION_TTL = max(0, env_int("DATA_VERSION_TTL", 5))  # seconds a worker reuses the data version
IMAGE_MAX_AGE = env_int("IMAGE_MAX_AGE", 31536000)
FILE_MAX_AGE = env_int("FILE_MAX_AGE", 3600)
TRUSTED_PROXIES = env_int("TRUSTED_PROXIES", 0)

if TRUSTED_PROXIES > 0:
    # X-Forwarded-For/-Proto/-Host/-Port/-Prefix from the reverse proxy: correct external URLs and sub-path support
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=TRUSTED_PROXIES, x_proto=TRUSTED_PROXIES, x_host=TRUSTED_PROXIES,
                            x_port=TRUSTED_PROXIES, x_prefix=TRUSTED_PROXIES)

if env_bool("COMPRESS", True):
    from flask_compress import Compress
    app.config["COMPRESS_MIN_SIZE"] = env_int("COMPRESS_MIN_SIZE", 500)
    app.config["COMPRESS_MIMETYPES"] = ["text/html", "text/css", "text/javascript", "application/javascript",
                                        "application/json", "application/rss+xml", "application/xml", "text/xml",
                                        "image/svg+xml"]
    Compress(app)

engine = models.make_engine(os.getenv("DATABASE_URL"))
Session = scoped_session(sessionmaker(bind=engine, expire_on_commit=False))


@app.teardown_appcontext
def remove_session(_exception=None):
    Session.remove()


# ---------------------------------------------------------------- caching helpers

def _file_hash(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()[:10]
    except OSError:
        return "0"


ASSET_VERSIONS = {name: _file_hash(os.path.join(app.static_folder, name))
                  for name in ("style.css", "script.js")}
# changes whenever the code, templates or assets change, so cached pages are re-rendered after an upgrade
APP_VERSION = hashlib.sha1("|".join(
    [_file_hash(__file__)] + [_file_hash(os.path.join(app.template_folder, t)) for t in sorted(os.listdir(app.template_folder))]
    + sorted(ASSET_VERSIONS.values())).encode()).hexdigest()[:10]

_data_version = {"value": None, "checked": float("-inf")}
_data_version_lock = threading.Lock()


def data_version():
    """Unix time of the last generator run that changed something (cached for DATA_VERSION_TTL seconds)."""
    now = time.monotonic()
    if now - _data_version["checked"] < DATA_VERSION_TTL:
        return _data_version["value"]
    with _data_version_lock:
        if now - _data_version["checked"] < DATA_VERSION_TTL:
            return _data_version["value"]
        try:
            meta = Session.get(Meta, models.META_DATA_VERSION)
            value = int(meta.value) if meta and meta.value else None
        except (SQLAlchemyError, ValueError):
            Session.rollback()
            value = None
        _data_version.update(value=value, checked=time.monotonic())
        return value


def conditional(view):
    """Answer with 304 before querying or rendering when the client (or proxy) already has this page.
    The validators change when the generator changes the data or the app is upgraded."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        version = data_version()
        if version is None:  # no data yet: don't cache the "run generate.py" page
            return view(*args, **kwargs)
        etag = hashlib.sha1(f"{APP_VERSION}|{version}|{request.full_path}".encode()).hexdigest()[:24]
        last_modified = datetime.fromtimestamp(version, timezone.utc)
        not_modified = request.if_none_match.contains_weak(etag) if request.if_none_match else (
            request.if_modified_since is not None and request.if_modified_since >= last_modified)
        if not_modified:
            response = Response(status=304)
        else:
            response = make_response(view(*args, **kwargs))
            if response.status_code != 200:
                return response
        response.set_etag(etag, weak=True)  # weak: the same for the compressed and uncompressed body
        response.last_modified = last_modified
        response.headers["Cache-Control"] = PAGE_CACHE_CONTROL
        return response
    return wrapper


@app.after_request
def common_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    if request.endpoint == "static":
        if request.args.get("v"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "public, max-age=3600"
    return response


# ---------------------------------------------------------------- template helpers

@app.template_global()
def asset_url(name):
    return url_for("static", filename=name, v=ASSET_VERSIONS.get(name))


@app.template_global()
def file_url(path, download=False, external=False):
    """URL of an archived file; served by this app at /files unless FILES_BASE_URL points elsewhere."""
    if FILES_BASE_URL:
        url = f"{FILES_BASE_URL}/{urllib.parse.quote(path, safe='/')}"
        if download:
            url += "?download=true"
        if external and url.startswith("/"):
            url = request.host_url.rstrip("/") + url
        return url
    if download:
        return url_for("serve_file", filename=path, download="true", _external=external)
    return url_for("serve_file", filename=path, _external=external)


def utc(dt):
    return dt.replace(tzinfo=timezone.utc) if dt is not None else None


@app.template_filter("iso")
def iso_filter(dt):
    return utc(dt).isoformat() if dt else ""


@app.template_filter("rfc822")
def rfc822_filter(dt):
    return email.utils.format_datetime(utc(dt) or datetime.now(timezone.utc))


@app.template_global()
def post_date(post):
    """(text shown without JavaScript, tooltip)"""
    if post.published_exact:
        return post.published_at.strftime("%Y-%m-%d %H:%M UTC"), "Published " + post.published_at.strftime("%Y-%m-%d %H:%M:%S UTC")
    tooltip = "Estimated"
    if post.published_text:
        tooltip += f" from “{post.published_text}”"
        if post.downloaded_at:
            tooltip += " on " + post.downloaded_at.strftime("%Y-%m-%d")
    return "≈ " + post.published_at.strftime("%Y-%m-%d"), tooltip


@app.template_filter("filesize")
def filesize_filter(size):
    if size is None:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def safe_url(url):
    if url and url.lower().startswith(("https://", "http://")):
        return url
    return None


@app.template_global()
def render_text(post):
    """The post's text runs as inline HTML (shown with white-space: pre-wrap)."""
    parts = []
    for block in post.blocks:
        html = escape(block.text or "")
        if block.style & models.STYLE_BOLD:
            html = Markup("<b>%s</b>") % html
        if block.style & models.STYLE_ITALIC:
            html = Markup("<i>%s</i>") % html
        if block.style & models.STYLE_STRIKE:
            html = Markup("<s>%s</s>") % html
        url = safe_url(block.url)
        if url:
            html = Markup('<a href="%s" target="_blank" rel="noopener noreferrer" class="link-block">%s</a>') % (url, html)
        parts.append(html)
    return Markup("").join(parts)


@app.template_global()
def avatar_url(url, size):
    """The archive keeps the full-size picture URL (=s0); pages ask YouTube for one at 2x the shown size."""
    if not url:
        return ""
    return re.sub(r"=s0$", f"=s{size * 2}", url)


@app.template_global()
def youtube_url(kind, value):
    return f"https://www.youtube.com/{kind}/{urllib.parse.quote(value, safe='')}"


# ---------------------------------------------------------------- views

def channel_or_404(channel_id):
    channel = Session.get(Channel, channel_id)
    if channel is None:
        abort(404)
    return channel


@app.route("/")
@conditional
def index():
    channels = Session.scalars(
        select(Channel).where(Channel.listed.is_(True)).order_by(Channel.latest_post_at.desc(), Channel.channel_id)
    ).all()
    if not channels and data_version() is None:
        return render_template("empty.html"), 503
    return render_template("index.html", channels=channels)


@app.route("/channel/<channel_id>")
@conditional
def channel_page(channel_id):
    channel = channel_or_404(channel_id)
    page = request.args.get("page", 1, type=int)
    limit = min(max(request.args.get("limit", POSTS_PER_PAGE, type=int), 1), MAX_POSTS_PER_PAGE)
    pages = max(1, math.ceil(channel.post_count / limit))
    if page < 1 or page > pages:
        abort(404)
    posts = Session.scalars(
        select(Post).where(Post.channel_id == channel_id)
        .order_by(Post.published_at.desc(), Post.post_id.desc())
        .offset((page - 1) * limit).limit(limit)
    ).all()
    # keep a non-default page size in the pagination links
    link_args = {"limit": limit} if limit != POSTS_PER_PAGE else {}
    return render_template("channel_posts.html", channel=channel, posts=posts, page=page, pages=pages,
                           link_args=link_args)


@app.route("/post/<post_id>")
@conditional
def single_post(post_id):
    post = Session.get(Post, post_id)
    if post is None:
        abort(404)
    reposts = Session.scalars(
        select(Post.post_id).where(Post.original_post_id == post_id).order_by(Post.published_at.desc())
    ).all()
    return render_template("single_post.html", post=post, reposts=reposts)


def rss_response(posts, title, description, link, self_url):
    for post in posts:
        images = post.files_of(models.KIND_IMAGE) or post.files_of(models.KIND_THUMBNAIL)
        if not images and post.original is not None:
            images = post.original.files_of(models.KIND_IMAGE) or post.original.files_of(models.KIND_THUMBNAIL)
        post.rss_images = images
    body = render_template("rss.xml", posts=posts, title=title, description=description, link=link,
                           self_url=self_url, guess_type=lambda p: mimetypes.guess_type(p)[0] or "application/octet-stream")
    return Response(body, mimetype="application/rss+xml")


@app.route("/rss/rss.xml")
@conditional
def rss_feed():
    posts = Session.scalars(
        select(Post).join(Channel, Channel.channel_id == Post.channel_id).where(Channel.listed.is_(True))
        .order_by(Post.published_at.desc(), Post.post_id.desc()).limit(RSS_ITEMS)
    ).all()
    return rss_response(posts, "YouTube community posts", "Archived YouTube community posts",
                        url_for("index", _external=True), url_for("rss_feed", _external=True))


@app.route("/rss/<channel_id>.xml")
@conditional
def channel_rss_feed(channel_id):
    channel = channel_or_404(channel_id)
    posts = Session.scalars(
        select(Post).where(Post.channel_id == channel_id)
        .order_by(Post.published_at.desc(), Post.post_id.desc()).limit(RSS_ITEMS)
    ).all()
    name = channel.channel_name or channel_id
    return rss_response(posts, f"{name} - community posts", f"Archived YouTube community posts of {name}",
                        url_for("channel_page", channel_id=channel_id, _external=True),
                        url_for("channel_rss_feed", channel_id=channel_id, _external=True))


IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "gif", "webp", "avif", "bmp", "heic", "jfif"}


@app.route("/files/<path:filename>")
def serve_file(filename):
    """Archived files. Better served by the reverse proxy directly (see README); this is the fallback."""
    download = request.args.get("download", "false").lower() == "true"
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    # images are never changed once saved; .json files are rewritten when a post is downloaded again
    max_age = IMAGE_MAX_AGE if extension in IMAGE_EXTENSIONS else FILE_MAX_AGE
    response = send_from_directory(FILES_DIR, filename, as_attachment=download, max_age=max_age)
    if extension in IMAGE_EXTENSIONS and max_age >= 86400:
        response.cache_control.immutable = True
    return response


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(app.static_folder, "favicon.ico", max_age=7 * 86400)


@app.route("/healthz")
def healthz():
    response = make_response("ok")
    response.mimetype = "text/plain"
    response.headers["Cache-Control"] = "no-store"
    return response


@app.errorhandler(404)
def not_found(_error):
    response = make_response(render_template("404.html"), 404)
    response.headers["Cache-Control"] = "public, max-age=60"
    return response


@app.errorhandler(SQLAlchemyError)
def database_error(error):
    log.exception("Database error: %s", error)
    Session.rollback()
    response = make_response(render_template("empty.html", database_error=True), 503)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Retry-After"] = "60"
    return response


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    app.run(debug=env_bool("FLASK_DEBUG", False), port=env_int("FLASK_RUN_PORT", 5000))
