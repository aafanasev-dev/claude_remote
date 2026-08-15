"""Minimal Notion REST client for the board <-> Claude Code runner.

Only the endpoints the runner needs are implemented, on top of ``requests``.
The API version is explicit (default ``2025-09-03``, the data-source model), so
the request/response shapes below stay pinned regardless of Notion's default.
"""

from __future__ import annotations

import time
from typing import Any, Iterator

import requests

API_ROOT = "https://api.notion.com/v1"

# Notion rejects any single rich-text item longer than this.
RICH_TEXT_CHUNK = 2000
# Rich-text arrays are capped at 100 elements per request.
MAX_RICH_TEXT_ITEMS = 100


class NotionError(Exception):
    """A Notion API error with the code Notion returned."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"[{status} {code}] {message}")
        self.status = status
        self.code = code
        self.message = message


class BoardNotFound(Exception):
    pass


class AmbiguousBoard(Exception):
    def __init__(self, name: str, matches: list[dict]):
        super().__init__(name)
        self.name = name
        self.matches = matches


def rich_text_to_text(items: list[dict] | None) -> str:
    """Flatten a Notion rich-text array into a plain string."""
    if not items:
        return ""
    return "".join(item.get("plain_text", "") for item in items)


def text_to_rich_text(text: str) -> list[dict]:
    """Split ``text`` into rich-text items that respect Notion's size caps."""
    if not text:
        return [{"type": "text", "text": {"content": ""}}]
    chunks = [
        text[i : i + RICH_TEXT_CHUNK] for i in range(0, len(text), RICH_TEXT_CHUNK)
    ]
    return [{"type": "text", "text": {"content": c}} for c in chunks[:MAX_RICH_TEXT_ITEMS]]


def object_title(obj: dict) -> str:
    """Title of a database / data source / page object, whatever shape it uses."""
    title = obj.get("title")
    if isinstance(title, list):
        return rich_text_to_text(title)
    if isinstance(title, str):
        return title
    name = obj.get("name")
    if isinstance(name, str):
        return name
    # Pages carry their title inside a property of type "title".
    for prop in (obj.get("properties") or {}).values():
        if prop.get("type") == "title":
            return rich_text_to_text(prop.get("title"))
    return ""


class NotionClient:
    def __init__(self, token: str, version: str = "2025-09-03", timeout: int = 30):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Notion-Version": version,
                "Content-Type": "application/json",
            }
        )

    # ------------------------------------------------------------------ core

    def _request(self, method: str, path: str, **kwargs) -> dict:
        url = f"{API_ROOT}{path}"
        for attempt in range(5):
            resp = self.session.request(method, url, timeout=self.timeout, **kwargs)
            if resp.status_code == 429:
                wait = float(resp.headers.get("Retry-After", 2))
                time.sleep(min(wait, 30))
                continue
            if resp.status_code >= 500 and attempt < 4:
                time.sleep(2 ** attempt)
                continue
            if resp.status_code >= 400:
                try:
                    body = resp.json()
                except ValueError:
                    body = {}
                raise NotionError(
                    resp.status_code,
                    body.get("code", "unknown_error"),
                    body.get("message", resp.text[:300]),
                )
            return resp.json()
        raise NotionError(429, "rate_limited", "Notion kept returning 429")

    def _paginate(self, method: str, path: str, payload: dict | None = None) -> Iterator[dict]:
        cursor: str | None = None
        while True:
            if method == "GET":
                params = dict(payload or {})
                if cursor:
                    params["start_cursor"] = cursor
                data = self._request("GET", path, params=params)
            else:
                body = dict(payload or {})
                if cursor:
                    body["start_cursor"] = cursor
                data = self._request(method, path, json=body)
            yield from data.get("results", [])
            if not data.get("has_more"):
                return
            cursor = data.get("next_cursor")

    # ----------------------------------------------------------------- board

    def find_data_source(self, board_name: str) -> dict:
        """Resolve a board name to its data source object.

        Search only sees pages and data sources that the integration has been
        connected to, so "not found" almost always means "not shared".
        """
        payload = {
            "query": board_name,
            "filter": {"value": "data_source", "property": "object"},
        }
        try:
            results = list(self._paginate("POST", "/search", payload))
        except NotionError as exc:
            if exc.code != "validation_error":
                raise
            # Older API versions only know about "database" objects.
            payload["filter"] = {"value": "database", "property": "object"}
            results = list(self._paginate("POST", "/search", payload))

        wanted = board_name.strip().casefold()
        matches = [r for r in results if object_title(r).strip().casefold() == wanted]
        if not matches:
            raise BoardNotFound(board_name)
        if len(matches) > 1:
            raise AmbiguousBoard(board_name, matches)

        match = matches[0]
        if match.get("object") == "database":
            match = self._database_data_source(match["id"])
        return match

    def _database_data_source(self, database_id: str) -> dict:
        db = self._request("GET", f"/databases/{database_id}")
        sources = db.get("data_sources") or []
        if not sources:
            # Pre-data-source API version: the database *is* the data source.
            return db
        return self.get_data_source(sources[0]["id"])

    def get_data_source(self, ds_id: str) -> dict:
        return self._request("GET", f"/data_sources/{ds_id}")

    def update_properties(self, ds_id: str, properties: dict) -> dict:
        return self._request(
            "PATCH", f"/data_sources/{ds_id}", json={"properties": properties}
        )

    def query(self, ds_id: str, status_property: str, status_value: str) -> list[dict]:
        payload = {
            "filter": {"property": status_property, "status": {"equals": status_value}},
            "sorts": [{"timestamp": "created_time", "direction": "ascending"}],
        }
        try:
            return list(self._paginate("POST", f"/data_sources/{ds_id}/query", payload))
        except NotionError as exc:
            if exc.status != 404:
                raise
            # Pre-data-source API version.
            return list(self._paginate("POST", f"/databases/{ds_id}/query", payload))

    # ------------------------------------------------------------------ page

    def get_page(self, page_id: str) -> dict:
        return self._request("GET", f"/pages/{page_id}")

    def set_status(self, page_id: str, status_property: str, value: str) -> dict:
        return self._request(
            "PATCH",
            f"/pages/{page_id}",
            json={"properties": {status_property: {"status": {"name": value}}}},
        )

    # -------------------------------------------------------------- comments

    def list_comments(self, page_id: str) -> list[dict]:
        """All comments on a page, oldest first, flattened to what we need."""
        raw = list(self._paginate("GET", "/comments", {"block_id": page_id}))
        comments = [
            {
                "id": c["id"],
                "discussion_id": c.get("discussion_id"),
                "created_time": c.get("created_time", ""),
                "created_by": (c.get("created_by") or {}).get("id", ""),
                "text": rich_text_to_text(c.get("rich_text")),
            }
            for c in raw
        ]
        comments.sort(key=lambda c: c["created_time"])
        return comments

    def add_comment(self, page_id: str, text: str) -> dict:
        return self._request(
            "POST",
            "/comments",
            json={"parent": {"page_id": page_id}, "rich_text": text_to_rich_text(text)},
        )

    def reply(self, discussion_id: str, text: str) -> dict:
        return self._request(
            "POST",
            "/comments",
            json={"discussion_id": discussion_id, "rich_text": text_to_rich_text(text)},
        )

    # ------------------------------------------------------------------ misc

    def whoami(self) -> dict[str, Any]:
        return self._request("GET", "/users/me")
