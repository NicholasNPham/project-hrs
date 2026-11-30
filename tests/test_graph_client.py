"""Tests for graph_client against fake Graph responses. No network.

GraphClient is built without __init__ and given a fake MSAL app and a fake
HTTP session that answers from a queue, so each test says exactly what
Graph returns.
"""

import base64
import sys
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import graph_client  # noqa: E402
from affidavits import Attachment  # noqa: E402
from exceptions import SystemProblem  # noqa: E402
from graph_client import MAX_PAGES, MAX_RETRIES, BookingSheet, EmailNotArrived, GraphClient  # noqa: E402
from logger import get_logger  # noqa: E402

MAILBOX = "mailbox@example.com"
SENDER = "sender@example.com"
PHRASE = "Daily Bookings"
DAY = date(2026, 1, 5)
SHEET = b"fake xlsx bytes"


class FakeResponse:
    """The parts of a requests.Response that graph_client reads."""

    def __init__(
        self, status: int, payload: dict | None = None, headers: dict | None = None,
        content: bytes = b"",
    ) -> None:
        """Hold a status, a JSON payload, headers and raw content."""
        self.status_code = status
        self.ok = 200 <= status < 300
        self._payload = payload or {}
        self.headers = headers or {}
        self.content = content

    def json(self) -> dict:
        """Return the payload."""
        return self._payload


class FakeSession:
    """Answers each request with the next queued response and records the call.

    A queued exception is raised instead, like a dropped connection.
    """

    def __init__(self, responses: list[FakeResponse | Exception]) -> None:
        """Queue the responses to give, in order."""
        self.responses = list(responses)
        self.calls: list[tuple[str, dict | None]] = []
        self.changes: list[tuple[str, str, dict | None]] = []

    def request(
        self, method: str, url: str, headers: dict, params: dict | None,
        json: dict | None, timeout: int,
    ) -> FakeResponse:
        """Record the call, then give the next response."""
        self.calls.append((url, params))
        if method != "GET":
            self.changes.append((method, url, json))
        answer = self.responses.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


TOKEN = {"access_token": "placeholder"}


class FakeMsal:
    """Gives queued token answers in order, then repeats the last one.

    An exception in the queue is raised instead of returned, the way MSAL
    lets a dropped connection through.
    """

    def __init__(self, answers: list[dict | Exception]) -> None:
        """Remember the answers."""
        self.answers = list(answers)
        self.calls = 0

    def acquire_token_for_client(self, scopes: list[str]) -> dict:
        """Return or raise the next answer."""
        self.calls += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _client(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[FakeResponse],
    token: dict | list[dict | Exception] | None = None,
) -> tuple[GraphClient, FakeSession, list[float]]:
    """A client with fake MSAL and session, and sleeps recorded instead of taken."""
    sleeps: list[float] = []
    monkeypatch.setattr(graph_client.time, "sleep", sleeps.append)
    client = GraphClient.__new__(GraphClient)
    answers = token if isinstance(token, list) else [token or TOKEN]
    client._msal_app = FakeMsal(answers)
    client._session = FakeSession(responses)
    client._base = f"{graph_client.GRAPH_BASE_URL}/users/{MAILBOX}"
    client._log = get_logger()
    return client, client._session, sleeps


def _message(message_id: str, subject: str | None = f"{PHRASE} report") -> dict:
    """One message as Graph lists it."""
    return {"id": message_id, "subject": subject, "hasAttachments": True}


def _file(name: str, content: bytes = SHEET, inline: bool = False) -> dict:
    """One file attachment as Graph returns it."""
    return {
        "@odata.type": "#microsoft.graph.fileAttachment",
        "name": name,
        "isInline": inline,
        "contentBytes": base64.b64encode(content).decode() if content else "",
    }


def _listing(*messages: dict, next_link: str | None = None) -> FakeResponse:
    """A page of messages, with a nextLink when there is more."""
    payload: dict = {"value": list(messages)}
    if next_link:
        payload["@odata.nextLink"] = next_link
    return FakeResponse(200, payload)


def _attachments(*files: dict) -> FakeResponse:
    """The attachments of one message."""
    return FakeResponse(200, {"value": list(files)})


def _fetch(client: GraphClient) -> BookingSheet:
    """Fetch the sheet with the test's day, sender and phrase."""
    return client.fetch_booking_sheet(DAY, SENDER, PHRASE)


# Finding the email


def test_one_email_with_one_sheet_returns_its_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The happy path decodes the attachment and keeps its name as sent."""
    client, session, _ = _client(monkeypatch, [
        _listing(_message("m1")),
        _attachments(_file("Copy of Bookings List.xlsx")),
    ])

    assert _fetch(client) == BookingSheet("Copy of Bookings List.xlsx", SHEET)
    assert session.calls[1][0].endswith("/messages/m1/attachments")


@pytest.mark.parametrize("sent", [r"..\..\bookings.xlsx", "../bookings.xlsx", " sub/bookings.xlsx"])
def test_a_name_that_reads_as_a_folder_is_cut_to_the_file(monkeypatch: pytest.MonkeyPatch, sent: str) -> None:
    """The name becomes a file on the drive, so it cannot point anywhere else."""
    client, _, _ = _client(monkeypatch, [
        _listing(_message("m1")),
        _attachments(_file(sent)),
    ])

    assert _fetch(client).name == "bookings.xlsx"


def test_listing_asks_for_the_inbox_sender_and_whole_local_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """The query names the Inbox, the sender, and midnight to midnight local time."""
    client, session, _ = _client(monkeypatch, [
        _listing(_message("m1")),
        _attachments(_file("bookings.xlsx")),
    ])
    _fetch(client)

    url, params = session.calls[0]
    start = datetime.combine(DAY, clock.min).astimezone().astimezone(timezone.utc)
    end = start + timedelta(days=1)
    assert url == f"{graph_client.GRAPH_BASE_URL}/users/{MAILBOX}/mailFolders/inbox/messages"
    assert params["$filter"] == (
        f"receivedDateTime ge {start:%Y-%m-%dT%H:%M:%SZ} and "
        f"receivedDateTime lt {end:%Y-%m-%dT%H:%M:%SZ} and "
        f"from/emailAddress/address eq '{SENDER}'"
    )
    assert params["$orderby"] == "receivedDateTime desc"


def test_sender_is_lowercased_and_quotes_doubled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A quote in the address cannot break out of the Graph string literal."""
    client, session, _ = _client(monkeypatch, [
        _listing(_message("m1")),
        _attachments(_file("bookings.xlsx")),
    ])
    client.fetch_booking_sheet(DAY, " O'Doe@Example.com ", PHRASE)

    assert session.calls[0][1]["$filter"].endswith("address eq 'o''doe@example.com'")


def test_subject_match_ignores_case(monkeypatch: pytest.MonkeyPatch) -> None:
    """The phrase matches whatever case the subject uses."""
    client, _, _ = _client(monkeypatch, [
        _listing(_message("m1", subject=f"FW: {PHRASE.upper()}")),
        _attachments(_file("bookings.xlsx")),
    ])

    assert _fetch(client).content == SHEET


def test_other_subjects_from_the_sender_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mail from the same sender without the phrase does not count."""
    client, session, _ = _client(monkeypatch, [
        _listing(_message("m0", subject="Something else"), _message("m1"), _message("m2", subject=None)),
        _attachments(_file("bookings.xlsx")),
    ])

    assert _fetch(client).content == SHEET
    assert session.calls[1][0].endswith("/messages/m1/attachments")


def test_no_matching_email_is_not_arrived(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mail from the sender without the phrase says the subject is the mismatch."""
    client, _, _ = _client(monkeypatch, [_listing(_message("m0", subject="Something else"))])

    with pytest.raises(
        EmailNotArrived, match=r"1 email\(s\) from graph.sender .* none with graph.subject_contains"
    ) as caught:
        _fetch(client)
    assert "Something else" not in str(caught.value)


def test_empty_inbox_is_not_arrived(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing from the sender today points at the sender or the folder."""
    client, _, _ = _client(monkeypatch, [_listing()])

    with pytest.raises(EmailNotArrived, match="No email from graph.sender in the Inbox on 01/05/2026"):
        _fetch(client)


def test_not_arrived_still_stops_callers_that_do_not_wait() -> None:
    """Code that only catches SystemProblem still stops on it."""
    assert issubclass(EmailNotArrived, SystemProblem)


def test_two_matching_emails_stop_for_good(monkeypatch: pytest.MonkeyPatch) -> None:
    """A resend is not guessed between, and is not something to wait out."""
    client, _, _ = _client(monkeypatch, [_listing(_message("m1"), _message("m2"))])

    with pytest.raises(SystemProblem, match="found 2") as caught:
        _fetch(client)
    assert not isinstance(caught.value, EmailNotArrived)


@pytest.mark.parametrize("attachments", [
    _attachments(),
    _attachments(_file("a.xlsx"), _file("b.xlsx")),
    _attachments(_file("bookings.xlsx", content=b"")),
])
def test_attachment_problems_are_not_waited_out(monkeypatch: pytest.MonkeyPatch, attachments: FakeResponse) -> None:
    """The email is there, so a bad attachment stops rather than waits."""
    client, _, _ = _client(monkeypatch, [_listing(_message("m1")), attachments])

    with pytest.raises(SystemProblem) as caught:
        _fetch(client)
    assert not isinstance(caught.value, EmailNotArrived)


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_graph_errors_are_not_waited_out(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    """A permission or mailbox problem will not fix itself by 9:00."""
    client, _, _ = _client(monkeypatch, [FakeResponse(status)])

    with pytest.raises(SystemProblem) as caught:
        _fetch(client)
    assert not isinstance(caught.value, EmailNotArrived)


def test_paging_follows_next_link_without_resending_params(monkeypatch: pytest.MonkeyPatch) -> None:
    """A match on the second page is found, and nextLink is used as given."""
    client, session, _ = _client(monkeypatch, [
        _listing(_message("m0", subject="Something else"), next_link="https://next.example/page2"),
        _listing(_message("m1")),
        _attachments(_file("bookings.xlsx")),
    ])

    assert _fetch(client).content == SHEET
    assert session.calls[1] == ("https://next.example/page2", None)


def test_paging_that_never_ends_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    """A nextLink on every page stops after MAX_PAGES instead of looping."""
    pages = [_listing(next_link="https://next.example/more") for _ in range(MAX_PAGES)]
    client, _, _ = _client(monkeypatch, pages)

    with pytest.raises(SystemProblem, match="pages"):
        _fetch(client)


# Picking the attachment


def test_only_real_xlsx_files_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inline files, other types and attached emails are passed over."""
    client, _, _ = _client(monkeypatch, [
        _listing(_message("m1")),
        _attachments(
            _file("logo.xlsx", content=b"inline", inline=True),
            _file("notes.pdf", content=b"pdf"),
            {"@odata.type": "#microsoft.graph.itemAttachment", "name": "fwd.xlsx"},
            _file("BOOKINGS.XLSX"),
        ),
    ])

    assert _fetch(client).content == SHEET


def test_no_xlsx_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    """An email without a spreadsheet stops the run."""
    client, _, _ = _client(monkeypatch, [
        _listing(_message("m1")),
        _attachments(_file("bookings.xls"), _file("bookings.csv")),
    ])

    with pytest.raises(SystemProblem, match="found 0"):
        _fetch(client)


def test_two_xlsx_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two spreadsheets on the email are not guessed between."""
    client, _, _ = _client(monkeypatch, [
        _listing(_message("m1")),
        _attachments(_file("a.xlsx"), _file("b.xlsx")),
    ])

    with pytest.raises(SystemProblem, match="found 2"):
        _fetch(client)


def test_empty_attachment_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    """An .xlsx with no content is refused rather than read as an empty sheet."""
    client, _, _ = _client(monkeypatch, [
        _listing(_message("m1")),
        _attachments(_file("bookings.xlsx", content=b"")),
    ])

    with pytest.raises(SystemProblem, match="no content"):
        _fetch(client)


# Graph errors and retries


@pytest.mark.parametrize("status, text", [
    (401, "rejected the sign-in token"),
    (403, "Mail.Read"),
    (404, "graph.mailbox"),
    (500, "failed with 500"),
])
def test_errors_stop_without_retry(monkeypatch: pytest.MonkeyPatch, status: int, text: str) -> None:
    """Errors a retry cannot fix stop on the first answer."""
    client, session, sleeps = _client(monkeypatch, [FakeResponse(status)])

    with pytest.raises(SystemProblem, match=text):
        _fetch(client)
    assert len(session.calls) == 1
    assert sleeps == []


def test_throttling_is_retried_honoring_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429 waits as long as Graph asks, then carries on."""
    client, _, sleeps = _client(monkeypatch, [
        FakeResponse(429, headers={"Retry-After": "7"}),
        FakeResponse(503),
        _listing(_message("m1")),
        _attachments(_file("bookings.xlsx")),
    ])

    assert _fetch(client).content == SHEET
    assert sleeps == [7, 2]


def test_retry_after_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A huge Retry-After cannot stall the run."""
    client, _, sleeps = _client(monkeypatch, [
        FakeResponse(429, headers={"Retry-After": "86400"}),
        _listing(_message("m1")),
        _attachments(_file("bookings.xlsx")),
    ])
    _fetch(client)

    assert sleeps == [graph_client.MAX_BACKOFF_SECONDS]


def test_retries_run_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Graph that stays down stops after MAX_RETRIES tries."""
    client, session, _ = _client(monkeypatch, [FakeResponse(503) for _ in range(MAX_RETRIES)])

    with pytest.raises(SystemProblem, match="503"):
        _fetch(client)
    assert len(session.calls) == MAX_RETRIES


def test_refused_token_names_the_error_code_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """The code says what is wrong; Microsoft's description is not echoed."""
    client, session, _ = _client(
        monkeypatch, [], token={"error": "invalid_client", "error_description": "secret detail"}
    )

    with pytest.raises(SystemProblem, match="invalid_client") as caught:
        _fetch(client)
    assert "secret detail" not in str(caught.value)
    assert session.calls == []


def test_refused_token_explains_a_wrong_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """The AADSTS code is pulled out and explained; the ids around it are not."""
    description = (
        "AADSTS7000215: Invalid client secret provided. Ensure the secret being sent "
        "is the client secret value, not the client secret ID, for a secret added to "
        "app 'FAKE-CLIENT-ID'. Trace ID: FAKE-TRACE"
    )
    client, _, _ = _client(
        monkeypatch, [], token={"error": "invalid_client", "error_description": description}
    )

    with pytest.raises(SystemProblem, match=r"invalid_client \(AADSTS7000215\): the client secret is wrong") as caught:
        _fetch(client)
    for detail in ("FAKE-CLIENT-ID", "FAKE-TRACE"):
        assert detail not in str(caught.value)


def test_unknown_aadsts_code_is_still_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    """A code without an explanation is passed on for looking up."""
    client, _, _ = _client(
        monkeypatch, [], token={"error": "invalid_request", "error_description": "AADSTS12345: something"}
    )

    with pytest.raises(SystemProblem, match=r"invalid_request \(AADSTS12345\)$"):
        _fetch(client)


# Retrying the sign-in


@pytest.mark.parametrize("blip", [
    graph_client.requests.ConnectionError("fake"),
    graph_client.requests.Timeout("fake"),
    {"error": "temporarily_unavailable"},
    {"error": "server_error"},
])
def test_sign_in_blip_is_retried(monkeypatch: pytest.MonkeyPatch, blip: dict | Exception) -> None:
    """A dropped connection or a busy Microsoft is waited out, then the run goes on."""
    client, _, sleeps = _client(
        monkeypatch,
        [_listing(_message("m1")), _attachments(_file("bookings.xlsx"))],
        token=[blip, blip, TOKEN],
    )

    assert _fetch(client).content == SHEET
    assert client._msal_app.calls == 4  # three for the listing, one for the attachments
    assert sleeps == [1, 2]


def test_sign_in_unreachable_stops_after_max_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """A network that stays down stops with the error type, after MAX_RETRIES tries."""
    client, session, sleeps = _client(
        monkeypatch, [], token=[graph_client.requests.ConnectionError("fake detail")]
    )

    with pytest.raises(SystemProblem, match="Could not reach Microsoft.*ConnectionError") as caught:
        _fetch(client)
    assert "fake detail" not in str(caught.value)
    assert client._msal_app.calls == MAX_RETRIES
    assert len(sleeps) == MAX_RETRIES - 1
    assert session.calls == []


def test_sign_in_unavailable_stops_after_max_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Microsoft that stays unavailable stops, saying so rather than 'refused'."""
    client, _, _ = _client(monkeypatch, [], token=[{"error": "temporarily_unavailable"}])

    with pytest.raises(SystemProblem, match="still unavailable after 5 attempts"):
        _fetch(client)
    assert client._msal_app.calls == MAX_RETRIES


@pytest.mark.parametrize("error", ["invalid_client", "unauthorized_client", "invalid_request"])
def test_refused_sign_in_is_not_retried(monkeypatch: pytest.MonkeyPatch, error: str) -> None:
    """A wrong or expired secret will not fix itself, so it stops on the first answer."""
    client, _, sleeps = _client(
        monkeypatch, [], token=[{"error": error, "error_description": "AADSTS7000222: expired"}]
    )

    with pytest.raises(SystemProblem, match=error):
        _fetch(client)
    assert client._msal_app.calls == 1
    assert sleeps == []


# Finding the affidavit folder


def _folders(*names: tuple[str, str]) -> FakeResponse:
    """A page of mail folders as (id, displayName) pairs."""
    return FakeResponse(200, {"value": [{"id": i, "displayName": n} for i, n in names]})


INCOMING = "Test Papers"
FINISHED = "Test Papers Finished"


def test_find_folder_under_inbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """A folder under the Inbox is found, ignoring case and spaces around it."""
    client, session, _ = _client(monkeypatch, [_folders(("f1", "Other"), ("f2", INCOMING))])

    assert client.find_folder(f" {INCOMING.upper()} ", "affidavits.folder") == "f2"
    assert session.calls[0][0].endswith("/mailFolders/inbox/childFolders")
    assert len(session.calls) == 1


@pytest.mark.parametrize("order", [(FINISHED, INCOMING), (INCOMING, FINISHED)])
def test_whole_name_must_match(monkeypatch: pytest.MonkeyPatch, order: tuple[str, str]) -> None:
    """A folder and its "... Finished" partner are told apart, in either order."""
    folders = [(f"id-{name}", name) for name in order]
    client, _, _ = _client(monkeypatch, [_folders(*folders), _folders(*folders)])

    assert client.find_folder(INCOMING, "affidavits.folder") == f"id-{INCOMING}"
    assert client.find_folder(FINISHED, "affidavits.finished_folder") == f"id-{FINISHED}"


def test_find_folder_missing_stops_without_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """A typo stops the run, and the message names the setting, not the folder."""
    client, _, _ = _client(monkeypatch, [_folders(("f1", "Other"))])

    with pytest.raises(SystemProblem, match="named as affidavits.folder") as caught:
        client.find_folder(INCOMING, "affidavits.folder")
    assert INCOMING not in str(caught.value)


# Today's affidavit emails

SERVICE = "SERVICE OF COURT DOCUMENT"


def _service(message_id: str, subject: str = f"[External] {SERVICE} 00-0000-XX-000000-X000-XX DOE, JOHN",
             categories: list[str] | None = None) -> dict:
    """One email in the affidavit folder as Graph lists it."""
    return {"id": message_id, "subject": subject, "categories": categories or []}


def test_todays_messages_oldest_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """Graph lists newest first; they come back oldest first, so a resend gets (2)."""
    client, _, _ = _client(monkeypatch, [_listing(_service("new"), _service("mid"), _service("old"))])

    found = client.todays_messages("folder-id", DAY, SERVICE.lower(), [])

    assert [m.id for m in found] == ["old", "mid", "new"]
    assert found[0].subject.endswith("DOE, JOHN")


def test_todays_messages_reads_the_folder_for_the_whole_local_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """The query names the folder and midnight to midnight, with no sender filter."""
    client, session, _ = _client(monkeypatch, [_listing()])
    client.todays_messages("folder-id", DAY, SERVICE, [])

    url, params = session.calls[0]
    start = datetime.combine(DAY, clock.min).astimezone().astimezone(timezone.utc)
    end = start + timedelta(days=1)
    assert url == f"{graph_client.GRAPH_BASE_URL}/users/{MAILBOX}/mailFolders/folder-id/messages"
    assert params["$filter"] == (
        f"receivedDateTime ge {start:%Y-%m-%dT%H:%M:%SZ} and "
        f"receivedDateTime lt {end:%Y-%m-%dT%H:%M:%SZ}"
    )
    assert "categories" in params["$select"]


def test_todays_messages_needs_the_phrase(monkeypatch: pytest.MonkeyPatch) -> None:
    """Something else the rule caught is left alone; the phrase ignores case."""
    client, _, _ = _client(monkeypatch, [_listing(
        _service("a", subject="Lunch on Friday"),
        _service("b", subject=f"re: {SERVICE.lower()}s 00-0000-XX-000000-X000-XX DOE, JOHN"),
        {"id": "c", "subject": None},
    )])

    assert [m.id for m in client.todays_messages("f", DAY, SERVICE, [])] == ["b"]


def test_todays_messages_skips_done_and_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    """Green and red emails were handled already; other categories do not matter."""
    client, _, _ = _client(monkeypatch, [_listing(
        _service("done", categories=["Green category"]),
        _service("problem", categories=["Blue category", "RED CATEGORY"]),
        _service("other", categories=["Blue category"]),
        _service("new"),
    )])

    found = client.todays_messages("f", DAY, SERVICE, ["Green category", "Red category"])

    assert [m.id for m in found] == ["new", "other"]


# Attachments


def test_attachments_in_order_with_inline_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every attachment comes back decoded, in Graph's order."""
    client, session, _ = _client(monkeypatch, [_attachments(
        _file("affidavit.pdf", content=b"one"),
        _file("image001.png", content=b"logo", inline=True),
        _file("citation.docx", content=b"two"),
    )])

    assert client.attachments("m1") == [
        Attachment("affidavit.pdf", False, b"one"),
        Attachment("image001.png", True, b"logo"),
        Attachment("citation.docx", False, b"two"),
    ]
    assert session.calls[0][0].endswith("/messages/m1/attachments")


def test_attachment_without_content_is_fetched_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """A large file left out of the listing is downloaded by itself."""
    big = _file("affidavit.pdf", content=b"")
    big["id"] = "a1"
    client, session, _ = _client(monkeypatch, [
        _attachments(big),
        FakeResponse(200, content=b"big pdf"),
    ])

    assert client.attachments("m1") == [Attachment("affidavit.pdf", False, b"big pdf")]
    assert session.calls[1][0].endswith("/messages/m1/attachments/a1/$value")


def test_attached_email_or_link_has_no_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only file attachments carry bytes; the others are kept so they can be counted."""
    client, _, _ = _client(monkeypatch, [_attachments(
        {"@odata.type": "#microsoft.graph.itemAttachment", "name": "Fw: papers", "isInline": False},
        {"@odata.type": "#microsoft.graph.referenceAttachment", "name": "linked.pdf"},
    )])

    assert client.attachments("m1") == [
        Attachment("Fw: papers", False, b""),
        Attachment("linked.pdf", False, b""),
    ]


# Marking and moving affidavit emails

GREEN = "Green category"


def _categories(*names: str) -> FakeResponse:
    """One email's categories as Graph returns them."""
    return FakeResponse(200, {"categories": list(names)})


def test_tag_adds_category_and_marks_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Green keeps the categories already there and marks the email read."""
    client, session, _ = _client(monkeypatch, [_categories("Blue category"), FakeResponse(200)])

    assert client.tag("m1", GREEN, mark_read=True) is True
    assert session.calls[0] == (f"{client._base}/messages/m1", {"$select": "categories"})
    assert session.changes == [(
        "PATCH", f"{client._base}/messages/m1",
        {"categories": ["Blue category", GREEN], "isRead": True},
    )]


def test_tag_without_read_leaves_read_state_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Red does not send isRead at all, so it is neither marked read nor forced unread."""
    client, session, _ = _client(monkeypatch, [_categories(), FakeResponse(200)])

    client.tag("m1", "Red category", mark_read=False)

    assert session.changes[0][2] == {"categories": ["Red category"]}


def test_tag_does_not_add_a_category_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """A category already there under any case is kept as it is."""
    client, session, _ = _client(monkeypatch, [_categories("GREEN CATEGORY"), FakeResponse(200)])

    client.tag("m1", GREEN, mark_read=True)

    assert session.changes[0][2]["categories"] == ["GREEN CATEGORY"]


@pytest.mark.parametrize("gone_at", [0, 1])
def test_tag_on_a_gone_email_returns_false(monkeypatch: pytest.MonkeyPatch, gone_at: int) -> None:
    """An email moved or deleted by hand does not stop the run."""
    responses = [_categories(), FakeResponse(200)]
    responses[gone_at] = FakeResponse(404)
    client, _, _ = _client(monkeypatch, responses[: gone_at + 1])

    assert client.tag("m1", GREEN, mark_read=True) is False


def test_move_posts_the_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    """The email is moved to the finished folder by its id."""
    client, session, _ = _client(monkeypatch, [FakeResponse(201)])

    assert client.move("m1", "finished-id") is True
    assert session.changes == [
        ("POST", f"{client._base}/messages/m1/move", {"destinationId": "finished-id"})
    ]


def test_move_retried_after_lost_answer_counts_as_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    """A move whose answer timed out finds the email gone on the retry, and that is fine."""
    client, session, sleeps = _client(monkeypatch, [
        graph_client.requests.Timeout("fake"),
        FakeResponse(404),
    ])

    assert client.move("m1", "finished-id") is False
    assert len(session.changes) == 2
    assert sleeps == [1]


def test_move_throttled_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429 on a move waits and tries again."""
    client, _, sleeps = _client(monkeypatch, [
        FakeResponse(429, headers={"Retry-After": "3"}), FakeResponse(201),
    ])

    assert client.move("m1", "finished-id") is True
    assert sleeps == [3]


@pytest.mark.parametrize("status, text", [(403, "Mail.ReadWrite"), (401, "401"), (500, "500")])
def test_write_errors_stop_the_run(monkeypatch: pytest.MonkeyPatch, status: int, text: str) -> None:
    """A missing write permission stops at once, naming what to check."""
    client, _, _ = _client(monkeypatch, [FakeResponse(status)])

    with pytest.raises(SystemProblem, match=text):
        client.move("m1", "finished-id")


def test_booking_lookup_still_stops_on_404(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only email changes treat 404 as gone; a bad mailbox still stops the run."""
    client, _, _ = _client(monkeypatch, [FakeResponse(404)])

    with pytest.raises(SystemProblem, match="graph.mailbox"):
        client.find_folder(INCOMING, "affidavits.folder")


# What reaches the console and logs


def test_messages_leave_out_address_sender_and_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop messages never repeat the mailbox, sender or phrase."""
    client, _, _ = _client(monkeypatch, [_listing(_message("m1"), _message("m2"))])

    with pytest.raises(SystemProblem) as caught:
        _fetch(client)
    for private in (MAILBOX, SENDER, PHRASE):
        assert private.lower() not in str(caught.value).lower()
