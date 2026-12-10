"""Tests for the Grimmory library provider."""

from __future__ import annotations

from typing import Any

import pytest

from shelfmark.core import library_index
from shelfmark.core.library_providers import all_providers, grimmory
from shelfmark.metadata_providers import BookMetadata

pytestmark = pytest.mark.usefixtures("config")


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Settings the provider reads, starting empty."""
    values: dict[str, Any] = {}
    monkeypatch.setattr(
        grimmory.app_config,
        "get",
        lambda key, default=None, user_id=None: values.get(key, default),
    )
    monkeypatch.setattr(library_index, "_cache", {})
    return values


def _book(
    book_id: int,
    title: str,
    authors: list[str],
    *,
    library_id: int = 4,
    book_type: str | None = "EPUB",
    alternative: list[str] | None = None,
    physical: bool = False,
    **meta: Any,
) -> dict[str, Any]:
    book: dict[str, Any] = {
        "id": book_id,
        "libraryId": library_id,
        "isPhysical": physical,
        "metadata": {"bookId": book_id, "title": title, "authors": authors, **meta},
    }
    if book_type:
        book["primaryFile"] = {
            "bookType": book_type,
            "fileName": f"{title} - {authors[0] if authors else 'Unknown'}.epub",
        }
    if alternative:
        book["alternativeFormats"] = [{"bookType": kind} for kind in alternative]
    return book


def _searching(title: str, author: str, isbn: str | None = None) -> BookMetadata:
    return BookMetadata(
        provider="hardcover",
        provider_id="1",
        title=title,
        authors=[author],
        isbn_13=isbn,
        search_title=title,
        search_author=author,
    )


class _Response:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> object:
        return self.payload


class _NetworkSession:
    """Grimmory's sign-in and book list, recording what was sent."""

    def __init__(self, books: object, login_status: int = 200) -> None:
        self.books = books
        self.login_status = login_status
        self.headers: dict[str, str] = {}
        self.calls: list[tuple[str, str, object]] = []

    def __call__(self) -> _NetworkSession:
        return self

    def post(self, url: str, json: object = None, timeout: int = 0) -> _Response:
        self.calls.append(("POST", url, json))
        return _Response({"accessToken": "jwt", "refreshToken": "r"}, self.login_status)

    def get(self, url: str, timeout: int = 0) -> _Response:
        self.calls.append(("GET", url, dict(self.headers)))
        return _Response(self.books)


def _install(monkeypatch: pytest.MonkeyPatch, session: _NetworkSession) -> None:
    monkeypatch.setattr("shelfmark.download.network.NetworkSession", session)


def _configure(config: dict[str, Any], **extra: Any) -> None:
    config.update(
        LIBRARY_CHECK_GRIMMORY_ENABLED=True,
        GRIMMORY_URL="http://grimmory:6060/",
        GRIMMORY_USERNAME="reader",
        GRIMMORY_PASSWORD="secret",
        **extra,
    )


def test_book_to_entry_reads_title_authors_series_and_isbns() -> None:
    book = _book(
        584,
        "Gardens of the Moon",
        ["Steven Erikson"],
        seriesName="Malazan Book of the Fallen",
        seriesNumber=1.0,
        isbn13="9780765322883",
        isbn10="0765322889",
    )

    entry = grimmory._book_to_entry(book)

    assert entry.item_id == "584"
    assert entry.title == "Gardens of the Moon"
    assert entry.author == "Steven Erikson"
    assert {"gardens", "moon"} <= entry.title_tokens
    assert {"malazan", "fallen", "steven", "erikson"} <= entry.context_tokens
    assert entry.tokens == entry.title_tokens | entry.context_tokens
    assert entry.isbns >= {"9780765322883", "0765322889"}
    assert (entry.series_name, entry.series_index) == ("Malazan Book of the Fallen", 1.0)


def test_a_series_position_without_a_series_is_dropped() -> None:
    entry = grimmory._book_to_entry(_book(1, "Standalone", ["A. Writer"], seriesNumber=3))

    assert (entry.series_name, entry.series_index) == (None, None)


def test_a_book_without_a_title_is_named_by_its_file() -> None:
    book = _book(7, "", ["Martha Wells"])
    book["primaryFile"]["fileName"] = "All Systems Red - Martha Wells.epub"

    entry = grimmory._book_to_entry(book)

    assert entry.title == "All Systems Red - Martha Wells"
    assert {"systems", "red"} <= entry.title_tokens


def test_book_to_entry_tolerates_missing_metadata() -> None:
    entry = grimmory._book_to_entry({})

    assert (entry.tokens, entry.isbns, entry.title, entry.author) == (
        frozenset(),
        frozenset(),
        "",
        None,
    )


def test_fetch_signs_in_and_reads_the_book_list(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    _configure(config)
    session = _NetworkSession([_book(1, "Red Rising", ["Pierce Brown"])])
    _install(monkeypatch, session)

    entries = grimmory.GrimmoryLibrary().fetch_entries()

    assert [entry.title for entry in entries] == ["Red Rising"]
    assert session.calls[0] == (
        "POST",
        "http://grimmory:6060/api/v1/auth/login",
        {"username": "reader", "password": "secret"},
    )
    assert session.calls[1] == (
        "GET",
        "http://grimmory:6060/api/v1/books",
        {"Authorization": "Bearer jwt"},
    )


def test_physical_books_and_audiobooks_are_not_ebooks_on_the_shelf(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    _configure(config)
    books = [
        _book(1, "Ebook", ["A"]),
        _book(2, "Paperback", ["A"], book_type=None, physical=True),
        _book(3, "Audiobook only", ["A"], book_type="AUDIOBOOK"),
        _book(4, "Audiobook with an ebook", ["A"], book_type="AUDIOBOOK", alternative=["MOBI"]),
        _book(5, "Listed without files", ["A"], book_type=None),
    ]
    _install(monkeypatch, _NetworkSession(books))

    titles = [entry.title for entry in grimmory.GrimmoryLibrary().fetch_entries()]

    assert titles == ["Ebook", "Audiobook with an ebook", "Listed without files"]


def test_library_ids_limit_the_check(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    _configure(config, GRIMMORY_LIBRARY_IDS=" 4, 6 ")
    books = [
        _book(1, "Novel", ["A"], library_id=4),
        _book(2, "Comic", ["A"], library_id=5),
        _book(3, "Reference", ["A"], library_id=6),
    ]
    _install(monkeypatch, _NetworkSession(books))

    titles = [entry.title for entry in grimmory.GrimmoryLibrary().fetch_entries()]

    assert titles == ["Novel", "Reference"]


@pytest.mark.parametrize("status", [400, 401, 403])
def test_a_refused_sign_in_says_so(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any], status: int
) -> None:
    _configure(config)
    _install(monkeypatch, _NetworkSession([], login_status=status))

    with pytest.raises(PermissionError, match="username and password"):
        grimmory.GrimmoryLibrary().fetch_entries()


def test_an_answer_that_is_not_a_book_list_is_an_error_not_an_empty_shelf(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    _configure(config)
    _install(monkeypatch, _NetworkSession({"error": "maintenance"}))

    with pytest.raises(TypeError, match="unexpected shape"):
        grimmory.GrimmoryLibrary().fetch_entries()


@pytest.mark.parametrize(
    ("values", "enabled"),
    [
        ({}, True),
        ({"GRIMMORY_PASSWORD": ""}, False),
        ({"GRIMMORY_USERNAME": " "}, False),
        ({"LIBRARY_CHECK_GRIMMORY_ENABLED": False}, False),
    ],
    ids=["configured", "missing-password", "missing-username", "disabled"],
)
def test_provider_is_enabled_only_when_configured(
    config: dict[str, Any], values: dict[str, Any], enabled: bool
) -> None:
    _configure(config)
    config.update(values)
    provider = grimmory.GrimmoryLibrary()

    assert provider.is_enabled() is enabled
    assert provider.describe() == "Grimmory at http://grimmory:6060"
    assert provider.fingerprint() is None
    assert provider.content_types == {"ebook"}


def test_fetch_entries_requires_the_sign_in_details() -> None:
    provider = grimmory.GrimmoryLibrary()

    assert provider.describe() == "Grimmory"
    with pytest.raises(ValueError, match="URL, username and password"):
        provider.fetch_entries()


def test_unsaved_form_values_override_the_saved_settings(config: dict[str, Any]) -> None:
    _configure(config)

    provider = grimmory.GrimmoryLibrary({"GRIMMORY_URL": "grimmory.lan:6060"})

    assert provider.describe() == "Grimmory at http://grimmory.lan:6060"


def test_the_provider_is_listed_with_the_other_libraries() -> None:
    assert [provider.name for provider in all_providers()] == [
        "calibre",
        "grimmory",
        "audiobookshelf",
    ]


def test_an_owned_ebook_is_found_by_isbn_or_by_title_and_author(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]
) -> None:
    _configure(config)
    books = [
        _book(
            584,
            "Gardens of the Moon",
            ["Steven Erikson"],
            seriesName="Malazan Book of the Fallen",
            seriesNumber=1.0,
            isbn13="9780765322883",
        ),
        _book(1376, "All Systems Red", ["Martha Wells"]),
    ]
    _install(monkeypatch, _NetworkSession(books))

    def owned(book: BookMetadata) -> bool:
        return library_index.is_in_library(book, content_type="ebook", strict=True)

    assert owned(_searching("Gardens of the Moon", "Steven Erikson"))
    assert owned(_searching("Some Other Title", "Someone Else", isbn="9780765322883"))
    assert owned(_searching("All Systems Red", "Martha Wells"))
    assert not owned(_searching("Artificial Condition", "Martha Wells"))
    assert not owned(_searching("Deadhouse Gates", "Steven Erikson"))
