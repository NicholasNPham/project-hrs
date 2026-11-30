"""Tests for word_to_pdf. Word itself is never started: _save_as_pdf is replaced."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import word_to_pdf  # noqa: E402
from exceptions import RowProblem  # noqa: E402
from word_to_pdf import convert  # noqa: E402


def test_returns_the_pdf_word_wrote(monkeypatch: pytest.MonkeyPatch) -> None:
    """Word gets the bytes in a file with the right extension, and its PDF comes back."""
    seen = {}

    def fake_word(source: Path, target: Path) -> None:
        seen["source"] = (source.suffix, source.read_bytes())
        target.write_bytes(b"%PDF-fake")

    monkeypatch.setattr(word_to_pdf, "_save_as_pdf", fake_word)

    assert convert(b"word bytes", ".docx") == b"%PDF-fake"
    assert seen["source"] == (".docx", b"word bytes")


def test_temporary_files_are_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither the Word file nor the PDF is left behind."""
    folders = []

    def fake_word(source: Path, target: Path) -> None:
        folders.append(source.parent)
        target.write_bytes(b"%PDF-fake")

    monkeypatch.setattr(word_to_pdf, "_save_as_pdf", fake_word)
    convert(b"word bytes", ".doc")

    assert not folders[0].exists()


def test_word_error_flags_the_email_without_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """A COM failure becomes a RowProblem naming only the error type."""
    class FakeComError(Exception):
        pass

    def fake_word(source: Path, target: Path) -> None:
        raise FakeComError("text that could quote DOE, JOHN")

    monkeypatch.setattr(word_to_pdf, "_save_as_pdf", fake_word)

    with pytest.raises(RowProblem) as caught:
        convert(b"word bytes", ".docx")

    assert str(caught.value) == "Word could not turn it into a PDF: FakeComError"


def test_no_pdf_written_flags_the_email(monkeypatch: pytest.MonkeyPatch) -> None:
    """Word returning without writing a file is caught, not saved as empty."""
    monkeypatch.setattr(word_to_pdf, "_save_as_pdf", lambda source, target: None)

    with pytest.raises(RowProblem, match="did not produce a PDF"):
        convert(b"word bytes", ".docx")


def test_missing_pywin32_flags_the_email(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without pywin32 the email needs a look; the run itself carries on."""
    monkeypatch.setitem(sys.modules, "pythoncom", None)

    with pytest.raises(RowProblem, match="pywin32 is not installed"):
        convert(b"word bytes", ".docx")
