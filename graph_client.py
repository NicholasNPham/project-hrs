"""Read one mailbox through Microsoft Graph: the booking email and the affidavit emails.

Ported from PROJECT-DALYN's graph_client. HRS signs in as DALYN's app
registration, which has mail access wider than one mailbox, so every URL is
built for the single configured mailbox and nothing else.

The booking email is never changed: it stays in the Inbox, unread or read as
a person left it, and a rerun the same day finds it again. Affidavit emails
are the only ones HRS changes: each gets a category, and once its PDF is
saved it is marked read and moved to the finished folder.

No address, subject or file name goes into a message or log line, since
they reach the console and the logs.
"""

import base64
import re
import time
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock
from typing import NamedTuple

import msal
import requests

from affidavits import Attachment
from exceptions import SystemProblem
from logger import get_logger


class BookingSheet(NamedTuple):
    """The booking email's .xlsx: its file name as attached, and its bytes."""

    name: str
    content: bytes


GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = ["https://graph.microsoft.com/.default"]

# Only the Inbox is read. Searching every folder would also find copies in
# Sent Items or Deleted Items and count them as a second booking email.
FOLDER = "inbox"

# One sender sends a handful of emails a day at most. More pages than this
# means the filter is not doing what it should.
PAGE_SIZE = 50
MAX_PAGES = 10

# Microsoft's detail codes for a refused sign-in, in plain words. The code is
# taken from the error description on its own, because the rest of the
# description can quote the tenant and client ids.
SIGN_IN_CODE = re.compile(r"AADSTS\d+")
SIGN_IN_PROBLEMS = {
    "AADSTS7000215": "the client secret is wrong. Store the secret's Value, "
                     "not its Secret ID, with --setup",
    "AADSTS7000222": "the client secret has expired. Make a new one in Entra "
                     "and store it with --setup",
    "AADSTS7000218": "no client secret was sent. Store it with --setup",
    "AADSTS700016": "graph.client_id is not an app in this tenant. Check "
                    "graph.client_id and graph.tenant_id in config.yaml",
    "AADSTS90002": "graph.tenant_id is not a tenant Microsoft knows. Check "
                   "it in config.yaml",
}

MAX_RETRIES = 5
MAX_BACKOFF_SECONDS = 60

# Sign-in errors that mean Microsoft is briefly unable to answer, not that
# it refuses the app. Anything else, such as invalid_client for a wrong or
# expired secret, will not change by waiting and stops at once.
TEMPORARY_SIGN_IN_ERRORS = frozenset({"temporarily_unavailable", "server_error"})

# Microsoft is throttling or briefly down. Every request is safe to repeat:
# GETs change nothing, a category PATCH sets the whole list so sending it
# twice gives the same result, and a move sent twice finds the email gone
# the second time, which is read as already moved.
RETRY_STATUSES = frozenset({429, 502, 503, 504})


class EmailNotArrived(SystemProblem):
    """No booking email yet today. The only Graph result worth checking again later."""


class MailItem(NamedTuple):
    """An email to handle: its Graph id and its subject."""

    id: str
    subject: str


def _literal(text: str) -> str:
    """Escape text for a Graph string literal, which doubles a single quote."""
    return text.replace("'", "''")


class GraphClient:
    """Signs in as the Graph app and reads one mailbox's Inbox."""

    def __init__(self, tenant_id: str, client_id: str, client_secret: str, mailbox: str) -> None:
        """Build the MSAL client. Does not contact Microsoft until a token is needed.

        Raises:
            SystemProblem: If MSAL rejects the tenant or client id as malformed.
        """
        try:
            self._msal_app = msal.ConfidentialClientApplication(
                client_id=client_id,
                authority=f"https://login.microsoftonline.com/{tenant_id}",
                client_credential=client_secret,
            )
        except ValueError as error:
            raise SystemProblem(
                "Could not set up the Graph sign-in. Check graph.tenant_id and "
                "graph.client_id in config.yaml."
            ) from error
        self._session = requests.Session()
        self._base = f"{GRAPH_BASE_URL}/users/{mailbox.strip().lower()}"
        self._log = get_logger()

    def _get_token(self) -> str:
        """Return an access token, reusing MSAL's cached one until it nears expiry.

        A network blip or a briefly unavailable Microsoft is retried with the
        same backoff as Graph calls, so a scheduled run does not die on one
        dropped connection. A refused sign-in stops at once.

        Raises:
            SystemProblem: If Microsoft refuses the app, or cannot be reached
                or stays unavailable for MAX_RETRIES tries.
        """
        for attempt in range(MAX_RETRIES):
            last = attempt == MAX_RETRIES - 1
            try:
                result = self._msal_app.acquire_token_for_client(scopes=GRAPH_SCOPE)
            except (requests.ConnectionError, requests.Timeout) as error:
                if last:
                    raise SystemProblem(
                        f"Could not reach Microsoft for a Graph token: {type(error).__name__}"
                    ) from error
                self._wait(None, attempt, f"sign-in {type(error).__name__}")
                continue
            if "access_token" in result:
                return result["access_token"]
            error_code = result.get("error", "unknown_error")
            if error_code in TEMPORARY_SIGN_IN_ERRORS:
                if last:
                    raise SystemProblem(
                        f"Microsoft's sign-in was still unavailable after {MAX_RETRIES} "
                        f"attempts: {error_code}"
                    )
                self._wait(None, attempt, f"sign-in {error_code}")
                continue
            raise SystemProblem(self._refusal(error_code, result))
        raise SystemProblem(f"Graph sign-in still failing after {MAX_RETRIES} attempts.")

    @staticmethod
    def _refusal(error_code: str, result: dict) -> str:
        """Describe a refused sign-in by its codes only, never the description text."""
        # invalid_client alone covers a wrong, expired or missing secret, so
        # the AADSTS code is added to tell them apart.
        message = f"Microsoft refused the Graph sign-in: {error_code}"
        code = SIGN_IN_CODE.search(str(result.get("error_description", "")))
        if code:
            message += f" ({code.group()})"
            if code.group() in SIGN_IN_PROBLEMS:
                message += f": {SIGN_IN_PROBLEMS[code.group()]}."
        return message

    def _get(self, url: str, params: dict | None = None) -> dict:
        """GET a Graph URL and return the JSON, retrying throttling and outages.

        Raises:
            SystemProblem: On a refused token, a missing permission, an
                unknown mailbox, or when retries run out.
        """
        return self._request(url, params).json()

    def _get_bytes(self, url: str) -> bytes:
        """GET a Graph URL that answers with a file, and return its bytes.

        Raises:
            SystemProblem: As for _get.
        """
        return self._request(url, None).content

    def _change(self, method: str, url: str, body: dict) -> bool:
        """Send a PATCH or POST that changes an email. Returns False if the email is gone.

        A 404 here means the email is no longer where it was: a person moved
        or deleted it, or an earlier try of this same move already went
        through and its answer was lost. Neither is a reason to stop the run.

        Raises:
            SystemProblem: On any other Graph failure.
        """
        return self._request(url, None, method, body, missing_ok=True) is not None

    def _request(
        self,
        url: str,
        params: dict | None,
        method: str = "GET",
        body: dict | None = None,
        missing_ok: bool = False,
    ) -> requests.Response | None:
        """Send a Graph request and return the successful response, retrying as _get does.

        With missing_ok, a 404 returns None instead of stopping the run.

        Raises:
            SystemProblem: As for _get.
        """
        for attempt in range(MAX_RETRIES):
            headers = {"Authorization": f"Bearer {self._get_token()}"}
            try:
                response = self._session.request(
                    method, url, headers=headers, params=params, json=body, timeout=30
                )
            except (requests.ConnectionError, requests.Timeout) as error:
                if attempt == MAX_RETRIES - 1:
                    raise SystemProblem(
                        f"Could not reach Graph: {type(error).__name__}"
                    ) from error
                self._wait(None, attempt, type(error).__name__)
                continue

            if response.ok:
                return response
            if response.status_code == 401:
                raise SystemProblem("Graph rejected the sign-in token (401).")
            if response.status_code == 403:
                raise SystemProblem(
                    "Graph refused with 403. The app is probably missing Mail.Read "
                    "(Mail.ReadWrite for affidavits), or IT's mailbox scope on the "
                    "app does not cover graph.mailbox."
                )
            if response.status_code == 404 and missing_ok:
                return None
            if response.status_code == 404:
                raise SystemProblem(
                    "Graph returned 404. Check graph.mailbox in config.yaml."
                )
            if response.status_code in RETRY_STATUSES and attempt < MAX_RETRIES - 1:
                self._wait(response, attempt, str(response.status_code))
                continue
            raise SystemProblem(f"Graph request failed with {response.status_code}.")
        raise SystemProblem(f"Graph still failing after {MAX_RETRIES} attempts.")

    def _wait(self, response: requests.Response | None, attempt: int, reason: str) -> None:
        """Sleep before a retry, honoring Retry-After when Microsoft sends one."""
        seconds = 2**attempt
        retry_after = response.headers.get("Retry-After") if response is not None else None
        if retry_after and retry_after.isdigit():
            seconds = int(retry_after)
        seconds = min(seconds, MAX_BACKOFF_SECONDS)
        self._log.warning("Graph %s, waiting %ss (attempt %d of %d)",
                          reason, seconds, attempt + 1, MAX_RETRIES)
        time.sleep(seconds)

    def _all_pages(self, url: str, params: dict | None, what: str) -> list[dict]:
        """GET a Graph listing and every page after it, up to MAX_PAGES.

        Raises:
            SystemProblem: On a Graph failure or if paging runs past MAX_PAGES.
        """
        items: list[dict] = []
        next_url: str | None = url
        for _ in range(MAX_PAGES):
            payload = self._get(next_url, params)
            items.extend(payload.get("value", []))
            # nextLink already carries every query option.
            next_url, params = payload.get("@odata.nextLink"), None
            if not next_url:
                return items
        raise SystemProblem(f"More than {MAX_PAGES} pages of {what}.")

    def _received_on(
        self, folder: str, day: date, select: str, also: str | None = None
    ) -> list[dict]:
        """List a mail folder's messages received on day, local time, newest first.

        also, when given, is one more $filter condition. folder is a well-known
        name such as inbox, or a folder id.

        Raises:
            SystemProblem: On a Graph failure or if paging runs past MAX_PAGES.
        """
        start = datetime.combine(day, clock.min).astimezone().astimezone(timezone.utc)
        end = start + timedelta(days=1)
        # receivedDateTime comes first in $filter because it is also the
        # $orderby property; Graph rejects the query otherwise.
        conditions = [
            f"receivedDateTime ge {start:%Y-%m-%dT%H:%M:%SZ}",
            f"receivedDateTime lt {end:%Y-%m-%dT%H:%M:%SZ}",
        ]
        if also:
            conditions.append(also)
        params = {
            "$filter": " and ".join(conditions),
            "$orderby": "receivedDateTime desc",
            "$select": select,
            "$top": PAGE_SIZE,
        }
        return self._all_pages(
            f"{self._base}/mailFolders/{folder}/messages", params, "mail in one day"
        )

    def _messages_on(self, day: date, sender: str) -> list[dict]:
        """List Inbox messages from sender received on day, local time, newest first.

        Raises:
            SystemProblem: On a Graph failure or if paging runs past MAX_PAGES.
        """
        return self._received_on(
            FOLDER, day, "id,subject,receivedDateTime,hasAttachments",
            f"from/emailAddress/address eq '{_literal(sender.strip().lower())}'",
        )

    def find_folder(self, name: str, setting: str) -> str:
        """Return the id of the folder directly under the Inbox with this name.

        The whole name must match, ignoring case, so one folder's name being
        the start of another's (a folder and its "... FINISHED" partner) is
        not a match. Outlook does not allow two folders with one name in the
        same place, so there is at most one. setting names the config.yaml
        key for the message, since the folder name itself is left out.

        Raises:
            SystemProblem: If no folder under the Inbox has the name, or Graph fails.
        """
        wanted = name.strip().casefold()
        folders = self._all_pages(
            f"{self._base}/mailFolders/{FOLDER}/childFolders",
            {"$select": "id,displayName", "$top": PAGE_SIZE},
            "folders under the Inbox",
        )
        for folder in folders:
            if (folder.get("displayName") or "").casefold() == wanted:
                return folder["id"]
        raise SystemProblem(
            f"No folder under the Inbox named as {setting}. Check the name in config.yaml."
        )

    def todays_messages(
        self, folder_id: str, day: date, phrase: str, skip_categories: list[str]
    ) -> list[MailItem]:
        """List the folder's emails received on day with phrase in the subject, oldest first.

        An email already carrying any of skip_categories is left out, so one
        already saved or set aside is never handled twice. Categories and the
        phrase are matched ignoring case. Oldest first means that when a
        person's papers are resent, the resend is the one saved with (2).

        Raises:
            SystemProblem: On a Graph failure or if paging runs past MAX_PAGES.
        """
        wanted = phrase.casefold()
        skip = {category.casefold() for category in skip_categories}
        messages = self._received_on(folder_id, day, "id,subject,receivedDateTime,categories")
        return [
            MailItem(message["id"], message.get("subject") or "")
            for message in reversed(messages)
            if wanted in (message.get("subject") or "").casefold()
            and not skip & {c.casefold() for c in message.get("categories") or []}
        ]

    def attachments(self, message_id: str) -> list[Attachment]:
        """Return every attachment on an email, in the order Graph lists them.

        Only file attachments carry content. An attached email or a cloud
        link comes back with no content, so if it looks like a document the
        join fails and the email is set aside rather than saved without it.

        Raises:
            SystemProblem: On a Graph failure.
        """
        url = f"{self._base}/messages/{message_id}/attachments"
        found = []
        for item in self._all_pages(url, None, "attachments on one email"):
            name = item.get("name") or ""
            is_inline = bool(item.get("isInline"))
            if item.get("@odata.type") != "#microsoft.graph.fileAttachment":
                found.append(Attachment(name, is_inline, b""))
                continue
            encoded = item.get("contentBytes")
            # Graph can leave a large file's content out of the listing; it
            # is then fetched on its own.
            content = (
                base64.b64decode(encoded) if encoded
                else self._get_bytes(f"{url}/{item['id']}/$value")
            )
            found.append(Attachment(name, is_inline, content))
        return found

    def tag(self, message_id: str, category: str, mark_read: bool) -> bool:
        """Add a category to an email, keeping the ones it has, and mark it read if asked.

        Not marking read leaves the read state as a person left it, rather
        than forcing it unread. Returns False if the email is gone.

        Raises:
            SystemProblem: On a Graph failure other than the email being gone.
        """
        url = f"{self._base}/messages/{message_id}"
        current = self._request(url, {"$select": "categories"}, missing_ok=True)
        if current is None:
            return False
        categories = list(current.json().get("categories") or [])
        # A category someone already put on by hand under different case is
        # the same category to Outlook, so it is not added twice.
        if category.casefold() not in {c.casefold() for c in categories}:
            categories.append(category)
        body: dict = {"categories": categories}
        if mark_read:
            body["isRead"] = True
        return self._change("PATCH", url, body)

    def move(self, message_id: str, folder_id: str) -> bool:
        """Move an email into another folder. Returns False if it was not there to move.

        Raises:
            SystemProblem: On a Graph failure other than the email being gone.
        """
        return self._change(
            "POST", f"{self._base}/messages/{message_id}/move", {"destinationId": folder_id}
        )

    def fetch_booking_sheet(self, day: date, sender: str, subject_phrase: str) -> BookingSheet:
        """Return the .xlsx attached to the day's booking email, with its name.

        The email must come from sender, be received on day (local time), and
        have subject_phrase in its subject, ignoring case. Exactly one such
        email, with exactly one .xlsx attached, is required. Zero or more than
        one of either stops the run instead of picking one, because the wrong
        sheet means searching the wrong people with no sign anything is off.

        Raises:
            EmailNotArrived: If no email matches yet. The caller may check again.
            SystemProblem: If more than one email matches, the attachment is
                missing or ambiguous, or Graph fails.
        """
        phrase = subject_phrase.casefold()
        from_sender = self._messages_on(day, sender)
        matches = [
            message for message in from_sender
            if phrase in (message.get("subject") or "").casefold()
        ]
        # Counts only: which setting to look at, without quoting any email.
        if not from_sender:
            raise EmailNotArrived(
                f"No email from graph.sender in the Inbox on {day:%m/%d/%Y}. If it "
                "has come, check graph.sender, or whether a rule moved it out of the Inbox."
            )
        if not matches:
            raise EmailNotArrived(
                f"{len(from_sender)} email(s) from graph.sender in the Inbox on "
                f"{day:%m/%d/%Y}, but none with graph.subject_contains in the subject."
            )
        # Two matches will not become one by waiting, so this stops for good.
        if len(matches) > 1:
            raise SystemProblem(
                f"Expected one booking email on {day:%m/%d/%Y}, found {len(matches)}. "
                "Check the Inbox, or graph.sender and graph.subject_contains."
            )

        payload = self._get(f"{self._base}/messages/{matches[0]['id']}/attachments")
        sheets = [
            attachment for attachment in payload.get("value", [])
            if attachment.get("@odata.type") == "#microsoft.graph.fileAttachment"
            and not attachment.get("isInline")
            and (attachment.get("name") or "").lower().endswith(".xlsx")
        ]
        if len(sheets) != 1:
            raise SystemProblem(
                f"Expected one .xlsx on the booking email, found {len(sheets)}."
            )
        content = sheets[0].get("contentBytes")
        if not content:
            raise SystemProblem("Graph returned the .xlsx with no content.")
        # The name comes from whoever sent the email and becomes a file name on
        # the drive, so anything that reads as a folder is cut off.
        name = re.split(r"[\\/]", sheets[0]["name"])[-1].strip()
        self._log.info("Booking email found, spreadsheet downloaded")
        return BookingSheet(name, base64.b64decode(content))
