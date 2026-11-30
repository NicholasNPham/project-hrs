"""Tests for affidavits, using made-up subjects only."""

import io
import sys
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from affidavits import (  # noqa: E402
    MAX_COPIES,
    Attachment,
    Filing,
    as_pdfs,
    file_name,
    join_pdfs,
    parse_subject,
    pick_attachments,
    save_unique,
)
from exceptions import RowProblem, SystemProblem  # noqa: E402

UCN = "00-0000-XX-000000-X000-XX"
PREFIX = "[External] SERVICE OF COURT DOCUMENT"


def test_reads_ucn_and_name() -> None:
    """The usual subject gives the UCN, last name and first name."""
    assert parse_subject(f"{PREFIX} {UCN} DOE, JOHN") == Filing(UCN, "DOE", "JOHN")


def test_multi_word_last_name_and_middle_name() -> None:
    """Every word before the comma is the last name; after it, first and middle."""
    filing = parse_subject(f"{PREFIX} {UCN} DOE SMITH, JOHN ALAN")

    assert filing == Filing(UCN, "DOE SMITH", "JOHN ALAN")


def test_file_name_is_last_first_ucn() -> None:
    """The file is LAST, FIRST MIDDLE UCN.pdf, a space before the UCN."""
    filing = parse_subject(f"{PREFIX} {UCN} DOE SMITH, JOHN ALAN")

    assert file_name(filing) == f"DOE SMITH, JOHN ALAN {UCN}.pdf"


def test_file_name_is_in_capitals() -> None:
    """A mixed-case name in the subject is saved in capitals."""
    filing = parse_subject(f"{PREFIX} {UCN} Doe Smith, John Alan")

    assert filing == Filing(UCN, "Doe Smith", "John Alan")
    assert file_name(filing) == f"DOE SMITH, JOHN ALAN {UCN}.pdf"


def test_ucn_is_uppercased() -> None:
    """A lowercase UCN is still found and saved in capitals."""
    filing = parse_subject(f"{PREFIX} {UCN.lower()} DOE, JOHN")

    assert filing.ucn == UCN


def test_extra_spaces_are_tidied() -> None:
    """Doubled and trailing spaces do not end up in the file name."""
    filing = parse_subject(f"  {PREFIX}   {UCN}   DOE   SMITH ,  JOHN   ALAN  ")

    assert filing == Filing(UCN, "DOE SMITH", "JOHN ALAN")


@pytest.mark.parametrize(
    ("name", "first"),
    [("DOE, JOHN, JR", "JOHN JR"), ("DOE, JOHN ALAN, III", "JOHN ALAN III"),
     ("DOE, JOHN, Sr.", "JOHN Sr."), ("DOE, JOHN, 2ND", "JOHN 2ND")],
)
def test_suffix_after_second_comma_joins_first_name(name: str, first: str) -> None:
    """A known suffix after a second comma stays with the first name."""
    filing = parse_subject(f"{PREFIX} {UCN} {name}")

    assert filing == Filing(UCN, "DOE", first)
    assert file_name(filing) == f"DOE, {first.upper()} {UCN}.pdf"


@pytest.mark.parametrize("prefix", ["", "RE:", "FW: [External]", "Service of Court Documents"])
def test_text_before_ucn_is_ignored(prefix: str) -> None:
    """Forward and reply markers, or a different phrase, do not matter."""
    assert parse_subject(f"{prefix} {UCN} DOE, JOHN") == Filing(UCN, "DOE", "JOHN")


@pytest.mark.parametrize("name", ["O'DOE, JOHN", "DOE-SMITH, JOHN", "DOE, JOHN A.", "DOE, J.R."])
def test_name_punctuation_allowed(name: str) -> None:
    """Apostrophes, hyphens and periods are part of real names."""
    filing = parse_subject(f"{PREFIX} {UCN} {name}")

    assert f"{filing.last}, {filing.first}" == name


@pytest.mark.parametrize(
    ("subject", "reason"),
    [
        (f"{PREFIX} DOE, JOHN", "no case number"),
        (f"{PREFIX} 00-0000-XX-00000-X000-XX DOE, JOHN", "no case number"),
        (f"{PREFIX} {UCN} {UCN} DOE, JOHN", "2 case numbers"),
        (f"{PREFIX} {UCN}", "no name"),
        (f"{PREFIX} {UCN} DOE JOHN", "0 commas"),
        (f"{PREFIX} {UCN} DOE, JOHN, TRAFFIC", "2 commas"),
        (f"{PREFIX} {UCN} DOE, JOHN, JR, SR", "3 commas"),
        (f"{PREFIX} {UCN} DOE, , JR", "first name is empty"),
        (f"{PREFIX} {UCN} , JOHN", "last name is empty"),
        (f"{PREFIX} {UCN} DOE, ", "first name is empty"),
        (f"{PREFIX} {UCN} DOE, JOHN - TRAFFIC 2", "first name has characters"),
        (f"{PREFIX} {UCN} DOE/SMITH, JOHN", "last name has characters"),
        (f"{PREFIX} {UCN} DOE, JOHN?", "first name has characters"),
    ],
)
def test_unreadable_subject_needs_a_look(subject: str, reason: str) -> None:
    """Anything not a clean UCN and single name is flagged, never guessed at."""
    with pytest.raises(RowProblem, match=reason):
        parse_subject(subject)


def test_reasons_do_not_quote_the_subject() -> None:
    """The reason reaches the console and logs, so the name stays out of it."""
    with pytest.raises(RowProblem) as caught:
        parse_subject(f"{PREFIX} {UCN} DOE, JOHN, TRAFFIC")

    assert "DOE" not in str(caught.value)
    assert UCN not in str(caught.value)


def make_pdf(*widths: int, user_password: str | None = None) -> bytes:
    """Build a PDF with one blank page per width, so pages can be told apart."""
    writer = PdfWriter()
    for width in widths:
        writer.add_blank_page(width=width, height=792)
    if user_password is not None:
        writer.encrypt(user_password=user_password, owner_password="owner")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def page_widths(content: bytes) -> list[int]:
    """Return the width of each page, in order."""
    return [int(page.mediabox.width) for page in PdfReader(io.BytesIO(content)).pages]


def attachment(name: str, inline: bool = False, content: bytes = b"") -> Attachment:
    """An attachment with only the fields under test filled in."""
    return Attachment(name, inline, content)


def test_pick_one_or_two_documents_in_order() -> None:
    """The documents come back in the order they were attached."""
    files = [attachment("citation.pdf"), attachment("affidavit.PDF")]

    assert pick_attachments(files) == (files, 0)
    assert pick_attachments(files[:1]) == (files[:1], 0)


def test_pick_accepts_word_files() -> None:
    """Word files pass through to be converted."""
    files = [attachment("affidavit.docx"), attachment("citation.doc")]

    assert pick_attachments(files) == (files, 0)


def test_pick_leaves_out_other_files_and_counts_them() -> None:
    """Logos and other files are left out, the documents still saved."""
    affidavit = attachment("affidavit.pdf")
    citation = attachment("citation.docx")
    files = [
        attachment("image001.png", inline=True),
        affidavit,
        attachment("scan.jpg"),
        citation,
        attachment("noextension"),
    ]

    assert pick_attachments(files) == ([affidavit, citation], 3)


def test_pick_inline_pdf_is_not_a_document() -> None:
    """Something shown inside the email body is not one of its attachments."""
    affidavit = attachment("affidavit.pdf")

    assert pick_attachments([attachment("x.pdf", inline=True), affidavit]) == ([affidavit], 1)


def test_pick_keeps_three_or_more_documents() -> None:
    """Extra documents are all kept, in order, so the email is still saved."""
    files = [attachment("a.pdf"), attachment("b.pdf"), attachment("c.doc"), attachment("d.PDF")]

    assert pick_attachments(files) == (files, 0)


@pytest.mark.parametrize(
    "files",
    [[], [attachment("logo.png", inline=True), attachment("scan.jpg")]],
)
def test_pick_flags_no_documents(files: list[Attachment]) -> None:
    """With no PDF or Word file there is nothing to save, so it needs a look."""
    with pytest.raises(RowProblem, match="no PDF or Word"):
        pick_attachments(files)


def test_join_three_pdfs() -> None:
    """Three documents become one PDF with every page, in order."""
    joined = join_pdfs([make_pdf(100), make_pdf(200, 250), make_pdf(300)])

    assert page_widths(joined) == [100, 200, 250, 300]


def test_as_pdfs_passes_pdfs_through() -> None:
    """PDF bytes come back unchanged and the converter is not called."""
    def fail(content: bytes, extension: str) -> bytes:
        raise AssertionError("converter called for a PDF")

    assert as_pdfs([attachment("a.pdf", content=b"one")], fail) == [b"one"]


def test_as_pdfs_converts_word_files() -> None:
    """A Word file goes through the converter with its extension."""
    calls = []

    def convert(content: bytes, extension: str) -> bytes:
        calls.append((content, extension))
        return b"converted"

    documents = [attachment("a.pdf", content=b"one"), attachment("b.DOCX", content=b"two")]

    assert as_pdfs(documents, convert) == [b"one", b"converted"]
    assert calls == [(b"two", ".docx")]


def test_as_pdfs_names_the_attachment_word_failed_on() -> None:
    """A conversion failure says which attachment it was."""
    def broken(content: bytes, extension: str) -> bytes:
        raise RowProblem("Word did not produce a PDF")

    with pytest.raises(RowProblem, match="attachment 2: Word did not produce a PDF"):
        as_pdfs([attachment("a.pdf"), attachment("b.doc")], broken)


def test_as_pdfs_without_converter_flags_word() -> None:
    """With no converter, a Word file needs a look."""
    with pytest.raises(RowProblem, match="attachment 2 is a Word file"):
        as_pdfs([attachment("a.pdf"), attachment("b.doc")])


def test_join_keeps_order_and_every_page() -> None:
    """All pages of the first PDF come before all pages of the second."""
    joined = join_pdfs([make_pdf(100, 200), make_pdf(300)])

    assert page_widths(joined) == [100, 200, 300]


def test_join_single_pdf() -> None:
    """One attachment is saved on its own."""
    assert page_widths(join_pdfs([make_pdf(100)])) == [100]


def test_join_opens_empty_password_pdf() -> None:
    """A PDF locked only against editing still joins."""
    joined = join_pdfs([make_pdf(100, user_password=""), make_pdf(200)])

    assert page_widths(joined) == [100, 200]


@pytest.mark.parametrize(
    ("pdfs", "reason"),
    [
        ([make_pdf(100), b"not a pdf"], "attachment 2 is not a readable PDF"),
        ([b""], "attachment 1 is not a readable PDF"),
        ([make_pdf(100, user_password="secret")], "attachment 1 is password-protected"),
    ],
)
def test_join_flags_bad_pdfs(pdfs: list[bytes], reason: str) -> None:
    """A damaged or locked PDF needs a look instead of a short file."""
    with pytest.raises(RowProblem, match=reason):
        join_pdfs(pdfs)


NAME = "DOE, JOHN 00-0000-XX-000000-X000-XX.pdf"


def test_save_writes_new_file(tmp_path: Path) -> None:
    """A new name is written as given."""
    path = save_unique(tmp_path, NAME, b"%PDF one")

    assert path == tmp_path / NAME
    assert path.read_bytes() == b"%PDF one"


def test_save_never_overwrites(tmp_path: Path) -> None:
    """A second and third copy get (2) and (3), and the first is kept."""
    first = save_unique(tmp_path, NAME, b"one")
    second = save_unique(tmp_path, NAME, b"two")
    third = save_unique(tmp_path, NAME, b"three")

    assert second.name == "DOE, JOHN 00-0000-XX-000000-X000-XX (2).pdf"
    assert third.name == "DOE, JOHN 00-0000-XX-000000-X000-XX (3).pdf"
    assert [p.read_bytes() for p in (first, second, third)] == [b"one", b"two", b"three"]


def test_save_gives_up_after_max_copies(tmp_path: Path) -> None:
    """Endless copies of one name flag the email rather than stop the run."""
    for _ in range(MAX_COPIES):
        save_unique(tmp_path, NAME, b"x")

    with pytest.raises(RowProblem, match="already"):
        save_unique(tmp_path, NAME, b"x")


def test_save_to_missing_folder_stops_run(tmp_path: Path) -> None:
    """A folder that cannot be written to stops the run, without the path in the message."""
    with pytest.raises(SystemProblem) as caught:
        save_unique(tmp_path / "gone", NAME, b"x")

    assert "DOE" not in str(caught.value)
    assert "gone" not in str(caught.value)
