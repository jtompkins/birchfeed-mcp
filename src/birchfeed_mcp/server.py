"""Read-only MCP server for Birchfeed, speaking its Reader (Google Reader) API."""

from __future__ import annotations

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html import unescape
from typing import Any
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import FastMCP

DEFAULT_BASE_URL = "https://birchfeed.app/api/greader.php"
READING_LIST = "user/-/state/com.google/reading-list"
READ_STATE = "user/-/state/com.google/read"
STARRED_STATE = "user/-/state/com.google/starred"
LABEL_PREFIX = "user/-/label/"
LONG_ITEM_PREFIX = "tag:google.com,2005:reader/item/"
MAX_CONTENT_CHARS = 50_000
MAX_SUMMARY_CHARS = 300

mcp = FastMCP("birchfeed")


class BirchfeedError(RuntimeError):
    """Failure reported to the MCP client as a tool error."""


def _token() -> str:
    token = os.environ.get("BIRCHFEED_TOKEN", "").strip()
    if token:
        return token
    token_file = os.environ.get("BIRCHFEED_TOKEN_FILE", "").strip()
    if token_file:
        path = os.path.expanduser(token_file)
        try:
            with open(path, encoding="utf-8") as handle:
                token = handle.read().strip()
        except OSError as exc:
            raise BirchfeedError(f"Could not read BIRCHFEED_TOKEN_FILE ({path}): {exc.strerror or exc}") from exc
        if not token:
            raise BirchfeedError(f"BIRCHFEED_TOKEN_FILE ({path}) is empty.")
        return token
    raise BirchfeedError(
        "BIRCHFEED_TOKEN or BIRCHFEED_TOKEN_FILE is not set. Create an API key under "
        "Birchfeed Settings and pass it in this server's environment."
    )


def _request(path: str, params: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    token = _token()
    base_url = (os.environ.get("BIRCHFEED_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/")
    url = f"{base_url}/reader/api/0/{path}"
    headers = {
        "Authorization": f"GoogleLogin auth={token}",
        "Accept": "application/json",
    }
    try:
        response = httpx.get(url, params=params, headers=headers, timeout=30.0)
    except httpx.HTTPError as exc:
        raise BirchfeedError(f"Request to Birchfeed failed: {exc}") from exc
    if response.status_code == 429:
        raise BirchfeedError("Birchfeed rate limit reached (HTTP 429). Back off and retry shortly.")
    if response.status_code in (401, 403):
        raise BirchfeedError(
            f"Birchfeed rejected the API key (HTTP {response.status_code}). Check BIRCHFEED_TOKEN; "
            "a revoked key has to be replaced in Settings."
        )
    if response.is_error:
        detail = response.text.strip()[:200]
        raise BirchfeedError(f"Birchfeed returned HTTP {response.status_code}: {detail}")
    try:
        data = response.json()
    except ValueError as exc:
        raise BirchfeedError("Birchfeed returned a non-JSON response.") from exc
    if not isinstance(data, dict):
        raise BirchfeedError("Birchfeed returned an unexpected response body.")
    return data


def _iso(unix_seconds: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(unix_seconds), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _plain_text(html: str | None, limit: int) -> str:
    if not html:
        return ""
    text = _WS_RE.sub(" ", unescape(_TAG_RE.sub(" ", html))).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _short_id(item_id: str | None) -> str:
    """Convert the long tag form to the short decimal id accepted everywhere."""
    if not item_id:
        return ""
    if item_id.startswith(LONG_ITEM_PREFIX):
        try:
            return str(int(item_id[len(LONG_ITEM_PREFIX):], 16))
        except ValueError:
            return item_id
    return item_id


def _item_url(item: dict[str, Any]) -> str | None:
    for key in ("alternate", "canonical"):
        links = item.get(key)
        if isinstance(links, list) and links:
            href = links[0].get("href")
            if href:
                return href
    return None


def _feed_stream(feed_id: str) -> str:
    value = feed_id.strip()
    if not value:
        raise BirchfeedError("feed_id must not be empty.")
    if value.startswith("feed/"):
        return value
    if value.startswith(("http://", "https://")):
        return f"feed/{value}"
    raise BirchfeedError('feed_id must be a feed stream id ("feed/https://...") or a feed URL.')


def _label_stream(folder: str) -> str:
    value = folder.strip()
    if not value:
        raise BirchfeedError("folder must not be empty.")
    if value.startswith("user/"):
        return value
    return f"{LABEL_PREFIX}{value}"


def _unread_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in _request("unread-count").get("unreadcounts") or []:
        try:
            counts[entry.get("id") or ""] = int(entry.get("count") or 0)
        except (AttributeError, TypeError, ValueError):
            continue
    return counts


@mcp.tool()
def list_feeds() -> dict[str, Any]:
    """List the account's Birchfeed subscriptions and folders with their unread counts.

    Each feed's `id` can be passed to `unread` to fetch its unread items.
    """
    subscriptions = _request("subscription/list").get("subscriptions") or []
    tags = _request("tag/list").get("tags") or []
    counts = _unread_counts()

    folders: dict[str, dict[str, Any]] = {}
    for tag in tags:
        tag_id = tag.get("id") or ""
        if tag_id.startswith(LABEL_PREFIX):
            folders[tag_id] = {
                "id": tag_id,
                "name": tag.get("label") or tag_id[len(LABEL_PREFIX):],
                "unread": counts.get(tag_id, 0),
            }

    feeds: list[dict[str, Any]] = []
    for sub in subscriptions:
        stream_id = sub.get("id") or ""
        folder_ids: list[str] = []
        for category in sub.get("categories") or []:
            category_id = category.get("id") or ""
            if not category_id.startswith(LABEL_PREFIX):
                continue
            folder_ids.append(category_id)
            if category_id not in folders:
                folders[category_id] = {
                    "id": category_id,
                    "name": category.get("label") or category_id[len(LABEL_PREFIX):],
                    "unread": counts.get(category_id, 0),
                }
        feeds.append(
            {
                "id": stream_id,
                "title": sub.get("title") or "",
                "folders": [folders[folder_id]["name"] for folder_id in folder_ids],
                "unread": counts.get(stream_id, 0),
            }
        )
    feeds.sort(key=lambda feed: (feed["folders"], feed["title"].lower()))

    return {
        "total_unread": counts.get(READING_LIST, 0),
        "folders": sorted(folders.values(), key=lambda folder: folder["name"].lower()),
        "feeds": feeds,
    }


def _arrival_usec(item: dict[str, Any]) -> int:
    for key, scale in (("timestampUsec", 1), ("crawlTimeMsec", 1000), ("published", 1_000_000)):
        try:
            return int(item.get(key)) * scale
        except (TypeError, ValueError):
            continue
    return 0


def _fetch_feed_unread(feed_id: str, limit: int) -> list[dict[str, Any]]:
    data = _request(
        f"stream/contents/{quote(feed_id, safe='')}",
        params=[("xt", READ_STATE), ("n", str(limit))],
    )
    return data.get("items") or []


def _collect_unread(feed_ids: list[str], limit: int) -> list[dict[str, Any]]:
    """Merge unread items from several feeds, newest arrival first."""
    if not feed_ids:
        return []
    if len(feed_ids) == 1:
        groups = [_fetch_feed_unread(feed_ids[0], limit)]
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(feed_ids))) as pool:
            groups = list(pool.map(lambda feed_id: _fetch_feed_unread(feed_id, limit), feed_ids))
    merged = [item for group in groups for item in group]
    merged.sort(key=_arrival_usec, reverse=True)
    return merged[:limit]


def _resolve_folder(folder: str, subscriptions: list[dict[str, Any]]) -> tuple[str, list[str]]:
    wanted = folder.strip()
    match_by_id = wanted.startswith("user/")
    label_stream = _label_stream(wanted)
    feed_ids: list[str] = []
    stream_id = label_stream
    for sub in subscriptions:
        for category in sub.get("categories") or []:
            category_id = category.get("id") or ""
            if category_id == label_stream or (not match_by_id and (category.get("label") or "") == wanted):
                if sub.get("id"):
                    feed_ids.append(sub["id"])
                if category_id:
                    stream_id = category_id
                break
    return stream_id, feed_ids


def _item_summary(item: dict[str, Any]) -> dict[str, Any]:
    origin = item.get("origin") or {}
    summary_html = (item.get("summary") or {}).get("content") or (item.get("content") or {}).get("content")
    return {
        "id": _short_id(item.get("id")),
        "title": item.get("title") or "",
        "feed": origin.get("title") or "",
        "feed_id": origin.get("streamId"),
        "url": _item_url(item),
        "published": _iso(item.get("published")),
        "summary": _plain_text(summary_html, MAX_SUMMARY_CHARS),
    }


@mcp.tool()
def unread(feed_id: str | None = None, folder: str | None = None, limit: int = 50) -> dict[str, Any]:
    """List unread items, newest arrival first.

    With no arguments, returns unread items across all subscribed feeds.
    Pass `feed_id` (a feed stream id or URL from `list_feeds`) or `folder` (a folder
    name from `list_feeds`) to narrow the list. `limit` is capped at 500.
    Each item carries an `id` to pass to `get_item` for full content.
    """
    if feed_id and folder:
        raise BirchfeedError("Pass at most one of feed_id or folder.")
    try:
        count = max(1, min(int(limit), 500))
    except (TypeError, ValueError) as exc:
        raise BirchfeedError("limit must be an integer.") from exc

    if feed_id:
        stream = _feed_stream(feed_id)
        data = _request(
            f"stream/contents/{quote(stream, safe='')}",
            params=[("xt", READ_STATE), ("n", str(count))],
        )
        return {
            "stream": stream,
            "items": [_item_summary(item) for item in data.get("items") or []],
            "has_more": bool(data.get("continuation")),
        }

    # Folder stream queries with xt=read stall on large accounts, so multi-feed
    # scopes are answered from unread-count and per-feed requests instead.
    counts = _unread_counts()
    if folder:
        subscriptions = _request("subscription/list").get("subscriptions") or []
        stream, feed_ids = _resolve_folder(folder, subscriptions)
        total = counts.get(stream)
        if total is None:
            total = sum(counts.get(fid, 0) for fid in feed_ids)
    else:
        stream = READING_LIST
        total = counts.get(READING_LIST, 0)
        feed_ids = [fid for fid in counts if fid.startswith("feed/")]

    items = _collect_unread([fid for fid in feed_ids if counts.get(fid, 0) > 0], count)
    return {
        "stream": stream,
        "items": [_item_summary(item) for item in items],
        "has_more": total > len(items),
    }


@mcp.tool()
def get_item(item_id: str) -> dict[str, Any]:
    """Fetch one article's full content by the item id returned from `unread`.

    Accepts short decimal ids, bare hex, or long tag ids. Content is Birchfeed's
    sanitised article HTML, truncated at 50,000 characters with `content_truncated`.
    """
    value = (item_id or "").strip()
    if not value:
        raise BirchfeedError("item_id must not be empty.")

    data = _request("stream/items/contents", params=[("i", value)])
    items = data.get("items") or []
    if not items:
        raise BirchfeedError(f"No item found for id {value!r}.")

    item = items[0]
    origin = item.get("origin") or {}
    categories = item.get("categories") or []
    content = (item.get("content") or {}).get("content") or (item.get("summary") or {}).get("content") or ""
    truncated = len(content) > MAX_CONTENT_CHARS
    if truncated:
        content = content[:MAX_CONTENT_CHARS]

    return {
        "id": _short_id(item.get("id")),
        "title": item.get("title") or "",
        "feed": origin.get("title") or "",
        "feed_id": origin.get("streamId"),
        "url": _item_url(item),
        "author": item.get("author") or None,
        "published": _iso(item.get("published")),
        "read": READ_STATE in categories,
        "starred": STARRED_STATE in categories,
        "content": content,
        "content_truncated": truncated,
    }


def main() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    mcp.run()
