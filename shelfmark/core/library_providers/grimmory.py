"""Grimmory library provider.

Signs in to a Grimmory server (formerly Booklore) with a username and password and reads
its book list over the REST API: title, authors, series and ISBNs per book. Grimmory's
API has no long-lived tokens, so every read starts with a fresh sign-in, and nothing is
ever written back.

Physical books and books whose only file is an audiobook are left out, because the check
answers "is this ebook already on the shelf".
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from shelfmark.core.config import config as app_config
from shelfmark.core.library_providers import LibraryEntry, setting
from shelfmark.core.text_match import isbn_variants, tokens
from shelfmark.core.utils import normalize_http_url

if TYPE_CHECKING:
    from collections.abc import Mapping

    import requests

_REQUEST_TIMEOUT = 30
_AUDIOBOOK_TYPE = "AUDIOBOOK"


def _config(
    overrides: Mapping[str, Any] | None = None,
) -> tuple[bool, str, str, str, set[str]]:
    enabled = bool(setting(app_config, "LIBRARY_CHECK_GRIMMORY_ENABLED", False, overrides))
    url = normalize_http_url(str(setting(app_config, "GRIMMORY_URL", "", overrides) or ""))
    username = str(setting(app_config, "GRIMMORY_USERNAME", "", overrides) or "").strip()
    password = str(setting(app_config, "GRIMMORY_PASSWORD", "", overrides) or "")
    lib_ids_raw = str(setting(app_config, "GRIMMORY_LIBRARY_IDS", "", overrides) or "")
    lib_ids = {s.strip() for s in lib_ids_raw.split(",") if s.strip()}
    return enabled, url, username, password, lib_ids


def _session(url: str, username: str, password: str) -> requests.Session:
    """A session signed in to one Grimmory server.

    The proxy and certificate rules come from ``NetworkSession`` per request, so a LAN
    server goes direct and ``CERTIFICATE_VALIDATION=disabled_local`` covers it.
    """
    from shelfmark.download.network import NetworkSession

    session = NetworkSession()
    resp = session.post(
        f"{url}/api/v1/auth/login",
        json={"username": username, "password": password},
        timeout=_REQUEST_TIMEOUT,
    )
    if resp.status_code in (400, 401, 403):
        msg = f"Grimmory refused the sign-in ({resp.status_code}): check the username and password"
        raise PermissionError(msg)
    resp.raise_for_status()
    payload = resp.json()
    access_token = payload.get("accessToken") if isinstance(payload, dict) else None
    if not access_token:
        msg = "Grimmory's sign-in answer has no access token"
        raise ValueError(msg)
    session.headers.update({"Authorization": f"Bearer {access_token}"})
    return session


def _book_types(book: dict[str, Any]) -> set[str]:
    files = [book.get("primaryFile"), *(book.get("alternativeFormats") or [])]
    return {str(f.get("bookType") or "").upper() for f in files if isinstance(f, dict)} - {""}


def _holds_an_ebook(book: dict[str, Any]) -> bool:
    if book.get("isPhysical"):
        return False
    types = _book_types(book)
    # A book listed without its files is still a book on the shelf; only one whose
    # every known file is an audiobook is not an ebook.
    return not types or types != {_AUDIOBOOK_TYPE}


def _file_title(book: dict[str, Any]) -> str:
    primary = book.get("primaryFile")
    if not isinstance(primary, dict):
        return ""
    return PurePosixPath(str(primary.get("fileName") or "")).stem


def _series_index(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _book_to_entry(book: dict[str, Any]) -> LibraryEntry:
    meta = book.get("metadata") or {}
    title = str(meta.get("title") or "").strip() or _file_title(book)
    authors = [str(a).strip() for a in (meta.get("authors") or []) if str(a or "").strip()]
    series_name = str(meta.get("seriesName") or "").strip() or None

    title_tok = set(tokens(title))
    context_tok = set(tokens(series_name))
    for name in authors:
        context_tok |= set(tokens(name))

    # The book list carries ISBNs but none of the external ids (ASIN, Hardcover, Goodreads)
    # Grimmory keeps per book; those need one request per book.
    isbns = isbn_variants(meta.get("isbn13")) | isbn_variants(meta.get("isbn10"))
    return LibraryEntry(
        frozenset(title_tok | context_tok),
        isbns,
        frozenset(),
        frozenset(),
        frozenset(title_tok),
        frozenset(context_tok),
        item_id=str(book.get("id") or ""),
        title=title,
        author=authors[0] if authors else None,
        series_name=series_name,
        series_index=_series_index(meta.get("seriesNumber")) if series_name else None,
    )


def _fetch_entries(url: str, username: str, password: str, lib_ids: set[str]) -> list[LibraryEntry]:
    session = _session(url, username, password)
    resp = session.get(f"{url}/api/v1/books", timeout=_REQUEST_TIMEOUT)
    resp.raise_for_status()
    books = resp.json()
    if not isinstance(books, list):
        # An answer without a book list is not an empty library.
        msg = "Grimmory's book list has an unexpected shape"
        raise TypeError(msg)
    return [
        _book_to_entry(book)
        for book in books
        if isinstance(book, dict)
        and (not lib_ids or str(book.get("libraryId")) in lib_ids)
        and _holds_an_ebook(book)
    ]


class GrimmoryLibrary:
    """Ebook ownership via the Grimmory (formerly Booklore) REST API."""

    name = "grimmory"
    display_name = "Grimmory"
    content_types = frozenset({"ebook"})

    def __init__(self, overrides: Mapping[str, Any] | None = None) -> None:
        self._overrides = overrides

    def is_enabled(self) -> bool:
        enabled, url, username, password, _lib_ids = _config(self._overrides)
        return enabled and bool(url) and bool(username) and bool(password)

    def describe(self) -> str:
        _enabled, url, _username, _password, _lib_ids = _config(self._overrides)
        return f"Grimmory at {url}" if url else "Grimmory"

    def fingerprint(self) -> None:
        return None

    def fetch_entries(self) -> list[LibraryEntry]:
        _enabled, url, username, password, lib_ids = _config(self._overrides)
        if not url or not username or not password:
            msg = "Set the Grimmory URL, username and password first."
            raise ValueError(msg)
        return _fetch_entries(url, username, password, lib_ids)
