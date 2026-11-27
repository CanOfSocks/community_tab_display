# Community Tab Display

A small web server for browsing an archive of YouTube community posts saved by
[youtube-community-tab](https://github.com/HoloArchivists/youtube-community-tab) (`ytct.py`).

It has two parts:

- **`generate.py`** reads the `.json` files and images that ytct saved and loads them into a database
  (MySQL/MariaDB, or SQLite). Runs are incremental, so you can schedule it right after ytct.
- **`app.py`** is a Flask app that shows the posts: a channel list, a paginated page per channel, a page per post,
  and RSS feeds. It only reads the database and serves the archived files.

The database is only a cache of the `.json` files. It can always be rebuilt from the archive.

## What is shown

- Post text with links, line breaks, bold and italics. YouTube's `/redirect?q=` links point at the real target.
- Images (all images of multi-image posts), video and playlist attachments with a link and thumbnail, and polls and
  quizzes with their choices and vote totals.
- Reposts, with the original post embedded, or YouTube's "no longer available" message when it was deleted.
- Members-only badge, likes and comment count.
- The publish date. With ytct's `--dates` option (dev branch) it's exact. Otherwise it's estimated from YouTube's
  "3 months ago" text and the download time, and shown as "≈ date". The page shows times in the reader's time zone.
- Download buttons for the `.json`, every image, and any extra files saved next to the post.
- RSS feeds: `/rss/rss.xml` for all channels and `/rss/<channel id>.xml` for one channel. Members-only posts
  (posts with YouTube's members badge) also have their own feeds: `/rss/members.xml` and `/rss/<channel id>/members.xml`.

## Archive layout

Point the generator at the folder that holds ytct's output, with any number of subfolders (usually one per channel):

```
CommunityPosts/
├── Channel A/
│   ├── UgkxAbc….json            the post (required)
│   ├── UgkxAbc….png             single image
│   ├── UgkxDef…_0.jpg           multi-image posts: _0, _1, … _10
│   ├── UgkxGhi…_thumb.jpg       video thumbnail
│   └── UgkxAbc…-anything.zip    any other file whose name starts with the post id is offered as a download
└── Channel B/
    └── …
```

Files that are still being written (`*.tmp`, `*.part`, `*.partial`) and error pages that older ytct versions saved
as images (`<id>.html; charset=utf-8`) are ignored. If the same post is saved in more than one folder (ytct saves a
repost's original next to the repost), the newest `.json` is used, together with the files of every copy.

Both ytct's `master` and `dev` output formats are supported. The `dev` branch adds the exact publish time
(`--dates`), exact likes, the comment count and deleted-repost messages, and these are shown when present.

## Setup

Python 3.10 or newer.

```sh
pip install -r requirements.txt
```

Create a `.env` file (or set environment variables):

```ini
# read-only user is enough for the web app
DATABASE_URL=mysql+pymysql://reader:password@db-host:3306/community
# the generator creates and writes tables; defaults to DATABASE_URL
DATABASE_ADMIN_URL=mysql+pymysql://writer:password@db-host:3306/community
```

`mysql+mysqlconnector://` and `mysql://` URLs from older setups still work: they are switched to PyMySQL
automatically. For a single machine, SQLite needs no server: `DATABASE_URL=sqlite:////path/to/archive.db`.

If your MySQL 8 server uses `caching_sha2_password` authentication without TLS, also run `pip install cryptography`.
MariaDB's default authentication doesn't need it.

Tell the generator where the archive is, in `config.json`:

```json
{
    "post_root": "Y:\\CommunityPosts"
}
```

or with `POST_ROOT=…` / `--post-root …`.

## Loading the archive

```sh
python generate.py               # uses config.json in the current folder
python generate.py other.json    # or a different config file
```

The first run reads every post. Later runs list the folders, compare each post's `.json` (size and modification
time) and the names and sizes of its files with what is stored, and only read posts that are new or changed. On an
archive of ~22,000 posts over a network share, the first run took about 100 s and an incremental run about 20 s.

| Option | |
|---|---|
| `--full` | read every post again, even unchanged ones |
| `--prune` | remove posts whose `.json` no longer exists (skipped if a folder can't be read, or nothing was found) |
| `--rebuild` | drop and recreate the tables, then load everything (needed after a schema change; the generator says so) |
| `--post-root PATH` | archive folder (overrides `POST_ROOT` and `config.json`) |
| `--database-url URL` | database (default: `DATABASE_ADMIN_URL`, then `DATABASE_URL`) |
| `--break-lock` | run even though the database says another run is in progress (after a run was killed) |
| `--batch-size N` | posts per transaction (default 500) |
| `--workers N` | threads reading `.json` files; helps a lot on network drives (default 8) |
| `-v` / `-q` | more / less output |

A post that changed is replaced as a whole. Edited text, new images, new like counts and exact dates show up after
the next run. A file that can't be read, or a batch the database rejects, is logged and retried on the next run.
The exit code is 1 if anything failed, so it's easy to spot in a scheduled job.

Only one run writes at a time, even from different machines: a run that finds another one in progress exits with
code 3. A lock left behind by a run that was killed expires after 6 hours, or can be taken over with `--break-lock`.

Run it after ytct, for example:

```sh
python ytct.py --dates --post-archive archive.txt -d "/archive/Channel A" https://www.youtube.com/@ChannelA/posts
python generate.py -q
```

### Upgrading from the previous version

This version uses new tables (`ctd_posts`, `ctd_post_blocks`, `ctd_post_files`, `ctd_channels`, `ctd_meta`). The
first run builds them from the archive. The old tables are not touched. Once you're happy with the new version, drop
them:

```sql
DROP TABLE post_content_blocks, post_attachments, community_posts;
```

`web_root` in `config.json` is no longer used. File paths are stored relative to `post_root`, and the web app decides
where files are served from (`FILES_DIR` / `FILES_BASE_URL`, see below). `--skip-existing` is still accepted, but
unchanged posts are now always skipped.

## Running the web app

For development:

```sh
python app.py          # http://127.0.0.1:5000
```

In production, use gunicorn (as the Docker image does) behind a reverse proxy.

### Configuration

| Variable | Default | |
|---|---|---|
| `DATABASE_URL` | (required) | database to read |
| `FILES_DIR` | `./files` (`/app/files` in Docker) | the archive folder (the same folder as the generator's `post_root`) |
| `FILES_BASE_URL` | empty | when set (e.g. `/files` or `https://cdn.example.org/posts`), pages link to files there instead of `/files` served by the app |
| `TRUSTED_PROXIES` | `0` (`1` in Docker) | number of reverse proxies in front of the app, so `X-Forwarded-For` and `X-Forwarded-Proto` are trusted. Set `0` if clients reach the app directly, or they can choose the http/https of generated links |
| `TRUST_FORWARDED_HOST` | `0` | also trust `X-Forwarded-Host` / `X-Forwarded-Port` (only if the proxy always sets them, see below) |
| `TRUST_FORWARDED_PREFIX` | `0` | also trust `X-Forwarded-Prefix`, for running under a sub-path (the proxy must always set it) |
| `COMPRESS` | `1` | gzip/brotli responses in the app; set `0` if the proxy compresses |
| `PAGE_CACHE_CONTROL` | `public, max-age=60, stale-while-revalidate=300` | `Cache-Control` of pages and feeds |
| `IMAGE_MAX_AGE` / `FILE_MAX_AGE` | 1 year / 1 hour | cache lifetime of archived images / other files (`.json` files can be rewritten) |
| `POSTS_PER_PAGE` / `MAX_POSTS_PER_PAGE` | 20 / 50 | page size (`?limit=` can ask for up to the maximum) |
| `RSS_ITEMS` | 50 | posts per feed |
| `DATA_VERSION_TTL` | 5 | seconds a worker reuses the "data changed" check |
| `GUNICORN_WORKERS` / `GUNICORN_THREADS` | 2 / 4 | gunicorn `gthread` workers and threads per worker |
| `GUNICORN_BIND` | `0.0.0.0:9000` | `host:port` or `unix:/path/to.sock`; the health check follows it |
| `HEALTHCHECK_URL` | empty | URL the Docker health check requests instead of `/healthz` on `GUNICORN_BIND` |
| `GUNICORN_KEEP_ALIVE`, `GUNICORN_MAX_REQUESTS`, `GUNICORN_MAX_REQUESTS_JITTER` | 5, 1000, 100 | |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | gunicorn's own list of trusted proxy IPs |
| `GUNICORN_ACCESS_LOG` | `-` (stdout) | access log file; empty turns it off (the proxy usually logs too) |

Put an icon at `static/favicon.ico` if you want one; it isn't part of the repository.

### Caching

Pages are cheap to make, and the app avoids making them at all when it can:

- Every page and feed has an `ETag` and `Last-Modified` header based on when the generator last changed the data
  (and on the app version). When a browser or proxy asks again with `If-None-Match` / `If-Modified-Since`, the app
  answers `304 Not Modified` before running any query. New posts appear as soon as the generator finishes; there is
  no server-side cache to expire.
- Stylesheet and script URLs include a hash of the file (`style.css?v=…`) and are cached for a year.
- Archived images never change once saved, so they are cached for a year (`immutable`). Range requests and
  conditional requests work for all files.
- A page needs 1 to 4 small queries: the channel list is precomputed by the generator, and a post's text, files and
  reposted original are loaded together for the whole page.

### Docker

```yaml
# docker-compose.yml
services:
  community-tab-display:
    image: canofsocks/community-tab-display:latest
    restart: unless-stopped
    environment:
      DATABASE_URL: mysql+pymysql://reader:password@db:3306/community
      GUNICORN_WORKERS: 2
    volumes:
      - /mnt/archive/CommunityPosts:/app/files:ro
    ports:
      - "127.0.0.1:9000:9000"
```

Builds of the `dev` branch are published as `ghcr.io/canofsocks/community-tab-display:dev` (and `dev-<short sha>`).

The image trusts one reverse proxy (`TRUSTED_PROXIES=1`), so publish the port only to the proxy, as above
(`127.0.0.1:9000`). If clients can reach port 9000 directly, set `TRUSTED_PROXIES=0`.

The container runs as uid 1000, so the archive must be readable by that user (or set `user:`). It has a health check
on `/healthz`. The generator can run from the same image:

```sh
docker compose run --rm --entrypoint python \
  -e DATABASE_ADMIN_URL=mysql+pymysql://writer:password@db:3306/community \
  community-tab-display generate.py --post-root /app/files
```

(With `--post-root /app/files`, the stored paths are relative to that folder, so they match what the web app serves.
It doesn't matter whether the generator and the web app see the archive at the same absolute path.)

### Reverse proxy (nginx)

```nginx
proxy_cache_path /var/cache/nginx/ctd levels=1:2 keys_zone=ctd:10m max_size=200m inactive=1d;

server {
    server_name archive.example.org;
    # listen / TLS settings …

    gzip on;
    gzip_types text/css application/javascript application/rss+xml;

    location / {
        proxy_pass http://127.0.0.1:9000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        # nginx passes on headers the client sent; never let a client choose the host or prefix of generated links
        proxy_set_header X-Forwarded-Host "";
        proxy_set_header X-Forwarded-Port "";
        proxy_set_header X-Forwarded-Prefix "";
        proxy_http_version 1.1;
        proxy_set_header Connection "";

        proxy_cache ctd;
        proxy_cache_revalidate on;          # refresh with If-None-Match, the app answers 304
        proxy_cache_use_stale updating error timeout;
        proxy_cache_background_update on;
        proxy_cache_lock on;
    }

    # Optional: serve the archive directly, without going through gunicorn
    location /files/ {
        alias /mnt/archive/CommunityPosts/;
        expires 1y;
        add_header Cache-Control "public, immutable";
        if ($arg_download = "true") {
            add_header Content-Disposition "attachment";
        }
    }
}
```

With nginx compressing, set `COMPRESS=0` in the app. When nginx serves `/files/` itself, you don't need to mount the
archive into the app at all; pages still link to `/files/…`. To serve the files from another host, set `FILES_BASE_URL`.

The app builds links from the `Host` header nginx sends. Links in pages and feeds affect every visitor once the
proxy caches them, so the forwarded host and prefix headers are ignored unless you turn them on, and the config above
clears whatever a client sent.

**Under a sub-path** (e.g. `https://example.org/community/`): set `TRUST_FORWARDED_PREFIX=1` (with
`TRUSTED_PROXIES` ≥ 1) and have the proxy always send the prefix, replacing anything the client sent:

```nginx
location /community/ {
    proxy_pass http://127.0.0.1:9000/;
    proxy_set_header X-Forwarded-Prefix /community;
    # plus the other headers above
}
```

All links, feeds and assets then use the prefix. If another proxy in between rewrites the host, set
`TRUST_FORWARDED_HOST=1` and make the outermost proxy set `X-Forwarded-Host` / `X-Forwarded-Port` itself.

## Troubleshooting

- **"The archive is empty"**: run `python generate.py`. **"not available"**: the database can't be read; the
  server log has the error.
- **The generator says to run `--rebuild`**: the table layout changed in an update. `--rebuild` recreates the tables
  from the archive (the `.json` files are only read).
- **Dates show "≈"**: those posts have no exact publish time. Downloading them again with ytct's `--dates` (dev branch)
  stores it, and the next generator run picks it up.
- **RSS links point at the wrong host or use http**: set `TRUSTED_PROXIES` to the number of proxies in front of the
  app, and make sure the proxy sends `Host $host` and `X-Forwarded-Proto` (and see `TRUST_FORWARDED_HOST`).
- **"Another run is writing to the database"**: a generator run is still going, or one was killed. Wait, or run
  again with `--break-lock` if you're sure none is running.
- **Some channels are missing from the home page**: channels whose only posts in the archive are originals of
  reposts by other channels aren't listed; their posts are shown inside the reposts and at `/post/<id>`.
