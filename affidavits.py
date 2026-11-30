"""Turn a service-of-court-documents email into one PDF for the Affidavit folder.

The subject names the case and the person, for example (fake values):

    [External] SERVICE OF COURT DOCUMENT 00-0000-XX-000000-X000-XX DOE SMITH, JOHN ALAN

and the saved file is named LAST, FIRST MIDDLE UCN.pdf, in capitals, the way
staff already name these files by hand (with the full UCN in place of the
short case number they used):

    DOE SMITH, JOHN ALAN 00-0000-XX-000000-X000-XX.pdf

An email that cannot be read cleanly raises RowProblem so it is marked for a
person to handle, never saved under a guessed name. A wrong name would put
the papers under the wrong person with nothing to show it happened.
"""

import io
import re
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError

from excel_reader import SUFFIXES
from exceptions import RowProblem, SystemProblem

PDF = ".pdf"
WORD = (".doc", ".docx")

# One affidavit, plus a citation on a traffic case. More are still saved;
# the count is only for a log line.
USUAL_DOCUMENTS = 2

# Copies past this mean something is resending in a loop, not a correction.
MAX_COPIES = 20

# Uniform case number: county, year, case type, sequence, a four-character
# field, and the court. Word boundaries keep it from matching inside a
# longer run of digits and dashes.
UCN = re.compile(r"\b\d{2}-\d{4}-[A-Z]{2}-\d{6}-[A-Z0-9]{4}-[A-Z]{2}\b", re.IGNORECASE)

# Letters (any alphabet), spaces, hyphens, apostrophes and periods. Nothing
# Windows refuses in a file name can get through, so the name needs no
# rewriting before it becomes one.
NAME_PART = re.compile(r"[^\W\d_]+(?:[ .'’-]+[^\W\d_]+)*\.?")


class Filing(NamedTuple):
    """The case number and the person, as read from the subject."""

    ucn: str
    last: str
    first: str


class Attachment(NamedTuple):
    """One file attached to an email, as Graph returns it."""

    name: str
    is_inline: bool
    content: bytes


# Takes a Word file's bytes and its extension, returns PDF bytes.
WordConverter = Callable[[bytes, str], bytes]


def parse_subject(subject: str) -> Filing:
    """Read the UCN and LAST, FIRST MIDDLE from an email subject.

    Whatever comes before the UCN ([External], the phrase, RE: and so on) is
    ignored. Everything after it must be exactly one LAST, FIRST MIDDLE.
    Spaces are tidied; case is left as sent, and file_name capitalizes.

    Raises:
        RowProblem: If there is not exactly one UCN, or the text after it is
            not a single comma-separated name. The reason never quotes the
            subject, since it reaches the console and logs.
    """
    text = " ".join(subject.split())
    found = UCN.findall(text)
    if not found:
        raise RowProblem("no case number (UCN) in the subject")
    if len(found) > 1:
        raise RowProblem(f"{len(found)} case numbers in the subject, expected one")

    ucn = found[0].upper()
    name = text[UCN.search(text).end():].strip()
    if not name:
        raise RowProblem("no name after the case number")
    parts = [part.strip() for part in name.split(",")]
    suffix = ""
    # DOE, JOHN, JR keeps the suffix with the first name, as DOE, JOHN JR.
    # Only a known suffix is taken; any other third part is flagged.
    if len(parts) == 3 and parts[2].rstrip(".").upper() in SUFFIXES:
        suffix = parts.pop()
    if len(parts) != 2:
        raise RowProblem(
            f"name after the case number has {name.count(',')} commas, expected one"
        )
    last, first = parts
    for label, part in (("last", last), ("first", first)):
        if not part:
            raise RowProblem(f"{label} name is empty")
        if not NAME_PART.fullmatch(part):
            raise RowProblem(f"{label} name has characters that are not part of a name")
    if suffix:
        first = f"{first} {suffix}"
    return Filing(ucn, last, first)


def file_name(filing: Filing) -> str:
    """Return LAST, FIRST MIDDLE UCN.pdf in capitals for a parsed filing."""
    return f"{filing.last}, {filing.first} {filing.ucn}".upper() + PDF


def _extension(attachment: Attachment) -> str:
    """Return the attachment's extension in lower case, such as .pdf."""
    return Path(attachment.name.strip()).suffix.lower()


class Picked(NamedTuple):
    """The documents to save, and how many other attachments were left out."""

    documents: list[Attachment]
    ignored: int


def pick_attachments(attachments: list[Attachment]) -> Picked:
    """Return the email's PDF and Word documents, in the order sent.

    Usually there are one or two (affidavit, plus a citation on a traffic
    case), but every document is kept however many there are, so an extra
    one never stops the email from being saved. The caller logs when there
    are more than USUAL_DOCUMENTS.

    Anything else, such as a signature logo or another picture, is left out
    and only counted, for the same reason. The caller logs the count, since
    a citation sent as a picture would be among them.

    Raises:
        RowProblem: If there is no PDF or Word document at all.
    """
    documents = [
        a for a in attachments
        if not a.is_inline and _extension(a) in (PDF, *WORD)
    ]
    if not documents:
        raise RowProblem("no PDF or Word attachment")
    return Picked(documents, len(attachments) - len(documents))


def as_pdfs(
    documents: list[Attachment], word_to_pdf: WordConverter | None = None
) -> list[bytes]:
    """Return each document as PDF bytes, converting Word files when a converter is given.

    Raises:
        RowProblem: If a Word file comes with no converter, or the converter
            fails on it.
    """
    pdfs = []
    for number, document in enumerate(documents, start=1):
        extension = _extension(document)
        if extension == PDF:
            pdfs.append(document.content)
        elif word_to_pdf is None:
            raise RowProblem(f"attachment {number} is a Word file, which is not converted yet")
        else:
            try:
                pdfs.append(word_to_pdf(document.content, extension))
            except RowProblem as error:
                raise RowProblem(f"attachment {number}: {error}") from error
    return pdfs


def join_pdfs(pdfs: list[bytes]) -> bytes:
    """Join the PDFs into one, in the order given.

    Each one is read in full first, so a damaged or locked file flags the
    email instead of producing a PDF with pages quietly missing.

    Raises:
        RowProblem: If a PDF cannot be read, is password-protected, or has
            no pages.
    """
    writer = PdfWriter()
    for number, content in enumerate(pdfs, start=1):
        try:
            reader = PdfReader(io.BytesIO(content), strict=False)
            # Many court PDFs are "encrypted" with an empty password only to
            # stop editing; those open fine. A real password cannot be guessed.
            if reader.is_encrypted and not reader.decrypt(""):
                raise RowProblem(f"attachment {number} is password-protected")
            if not reader.pages:
                raise RowProblem(f"attachment {number} has no pages")
            writer.append(reader)
        except (PdfReadError, ValueError, KeyError, OSError) as error:
            raise RowProblem(
                f"attachment {number} is not a readable PDF: {type(error).__name__}"
            ) from error
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def save_unique(folder: Path, name: str, content: bytes) -> Path:
    """Write content to folder/name, or to "name (2)" and up if that is taken.

    Nothing already in the folder is ever overwritten: a second email for the
    same person and case, such as a corrected resend, is kept beside the
    first for a person to sort out. Each name is claimed with exclusive
    create, so two runs can never write over each other either.

    Raises:
        SystemProblem: If the folder cannot be written to. That fails every
            email after this one too, so it stops the run.
        RowProblem: If every name up to MAX_COPIES is taken.
    """
    stem = name.removesuffix(PDF)
    for copy in range(1, MAX_COPIES + 1):
        path = folder / (name if copy == 1 else f"{stem} ({copy}){PDF}")
        try:
            with open(path, "xb") as handle:
                try:
                    handle.write(content)
                except OSError:
                    handle.close()
                    # A half-written PDF would look done to anyone opening
                    # the folder, so it is removed.
                    path.unlink(missing_ok=True)
                    raise
        except FileExistsError:
            continue
        except OSError as error:
            raise SystemProblem(
                f"Could not save an affidavit PDF: {type(error).__name__}"
            ) from error
        return path
    # Only this email is stuck, so it is flagged and the run goes on.
    raise RowProblem(f"already {MAX_COPIES} affidavit PDFs with this name today")
