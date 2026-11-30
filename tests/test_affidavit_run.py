"""Tests for main's --affidavits run, against a fake Graph client and a temp drive.

No network and no real mail: FakeGraph answers from what each test gives it
and records every mark and move. Subjects and names are made up.
"""

import io
import logging
import sys
from datetime import date
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402
from affidavits import Attachment  # noqa: E402
from exceptions import SystemProblem  # noqa: E402
from graph_client import MailItem  # noqa: E402

DAY = date(2026, 1, 5)
UCN = "00-0000-XX-000000-X000-XX"
SUBJECT = f"[External] SERVICE OF COURT DOCUMENT {UCN} DOE, JOHN ALAN"
SAVED_NAME = f"DOE, JOHN ALAN {UCN}.pdf"
GREEN, RED = "Green category", "Red category"


def make_pdf(*widths: int) -> bytes:
    """Build a PDF with one blank page per width, so pages can be told apart."""
    writer = PdfWriter()
    for width in widths:
        writer.add_blank_page(width=width, height=792)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def page_widths(path: Path) -> list[int]:
    """Return the width of each page of a saved PDF."""
    return [int(page.mediabox.width) for page in PdfReader(path).pages]


class FakeGraph:
    """Answers the calls run_affidavits makes and records the changes."""

    def __init__(self, emails: dict[str, tuple[str, list[Attachment]]]) -> None:
        """emails maps an id to its subject and attachments, oldest first."""
        self.emails = emails
        self.tags: list[tuple[str, str, bool]] = []
        self.moves: list[tuple[str, str]] = []
        self.folder_lookups: list[tuple[str, str]] = []
        self.listed_with: tuple | None = None
        self.fail_tag: set[str] = set()
        self.fail_move: set[str] = set()

    def find_folder(self, name: str, setting: str) -> str:
        """Return a fake id built from the name."""
        self.folder_lookups.append((name, setting))
        return f"id-{name}"

    def todays_messages(self, folder_id: str, day: date, phrase: str, skip: list[str]) -> list[MailItem]:
        """Return every email given, in order."""
        self.listed_with = (folder_id, day, phrase, skip)
        return [MailItem(i, subject) for i, (subject, _) in self.emails.items()]

    def attachments(self, message_id: str) -> list[Attachment]:
        """Return the email's attachments."""
        return self.emails[message_id][1]

    def tag(self, message_id: str, category: str, mark_read: bool) -> bool:
        """Record the mark, or fail like Graph would."""
        if message_id in self.fail_tag:
            raise SystemProblem("Graph request failed with 500.")
        self.tags.append((message_id, category, mark_read))
        return True

    def move(self, message_id: str, folder_id: str) -> bool:
        """Record the move, or fail like Graph would."""
        if message_id in self.fail_move:
            raise SystemProblem("Graph request failed with 500.")
        self.moves.append((message_id, folder_id))
        return True


def pdf(name: str, *widths: int) -> Attachment:
    """A PDF attachment with pages of the given widths."""
    return Attachment(name, False, make_pdf(*widths or (100,)))


@pytest.fixture
def config(tmp_path: Path) -> dict:
    """A config with a temp drive and the affidavit settings."""
    return {
        "paths": {"hearings_root": tmp_path},
        "affidavits": {
            "folder": "Test Papers",
            "finished_folder": "Test Papers Finished",
            "subject_contains": "service of court document",
            "done_category": GREEN,
            "problem_category": RED,
        },
    }


class Recorder(logging.Handler):
    """Keeps every log message."""

    def __init__(self) -> None:
        """Start empty."""
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Keep the formatted message."""
        self.lines.append(record.getMessage())


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    """Capture what the run logs."""
    recorder = Recorder()
    logger = logging.getLogger("HRS-test-affidavits")
    logger.handlers = [recorder]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    monkeypatch.setattr(main, "get_logger", lambda: logger)
    return recorder


def affidavit_dir(config: dict) -> Path:
    """Today's Affidavit folder under the temp drive."""
    return config["paths"]["hearings_root"] / "01.05.2026" / "Affidavit"


# The usual email


def test_two_documents_saved_marked_and_moved(config: dict, log: Recorder) -> None:
    """Affidavit and citation become one PDF; the email goes green, read, finished."""
    graph = FakeGraph({"m1": (SUBJECT, [pdf("affidavit.pdf", 100, 150), pdf("citation.pdf", 200)])})

    assert main.run_affidavits(config, DAY, graph) == 0

    saved = affidavit_dir(config) / SAVED_NAME
    assert page_widths(saved) == [100, 150, 200]
    assert graph.tags == [("m1", GREEN, True)]
    assert graph.moves == [("m1", "id-Test Papers Finished")]


def test_reads_the_right_folder_and_skips_both_categories(config: dict, log: Recorder) -> None:
    """The listing asks for the incoming folder, today, the phrase, and skips green and red."""
    graph = FakeGraph({})
    main.run_affidavits(config, DAY, graph)

    assert graph.folder_lookups == [
        ("Test Papers", "affidavits.folder"),
        ("Test Papers Finished", "affidavits.finished_folder"),
    ]
    assert graph.listed_with == ("id-Test Papers", DAY, "service of court document", [GREEN, RED])


def test_quiet_day_leaves_the_drive_alone(config: dict, log: Recorder) -> None:
    """No new email makes no day folder."""
    main.run_affidavits(config, DAY, FakeGraph({}))

    assert list(config["paths"]["hearings_root"].iterdir()) == []
    assert log.lines == ["No new affidavit emails"]


def test_first_email_makes_all_four_folders(config: dict, log: Recorder) -> None:
    """The affidavit run can come first on a day, and still builds the full set."""
    main.run_affidavits(config, DAY, FakeGraph({"m1": (SUBJECT, [pdf("a.pdf")])}))

    day_folder = config["paths"]["hearings_root"] / "01.05.2026"
    assert sorted(p.name for p in day_folder.iterdir()) == ["Affidavit", "CCIS", "PTR", "VIC"]


def test_missing_drive_stops_before_graph(config: dict, log: Recorder) -> None:
    """A dropped drive is reported without reading any mail."""
    config["paths"]["hearings_root"] = config["paths"]["hearings_root"] / "gone"
    graph = FakeGraph({"m1": (SUBJECT, [pdf("a.pdf")])})

    with pytest.raises(SystemProblem, match="cannot be reached"):
        main.run_affidavits(config, DAY, graph)
    assert graph.folder_lookups == []


# Emails that need a look


def test_bad_subject_goes_red_and_the_run_goes_on(config: dict, log: Recorder) -> None:
    """A red email stays unread and in place; the next email is still saved."""
    graph = FakeGraph({
        "bad": ("SERVICE OF COURT DOCUMENT with no case number", [pdf("a.pdf")]),
        "good": (SUBJECT, [pdf("a.pdf")]),
    })

    main.run_affidavits(config, DAY, graph)

    assert graph.tags == [("bad", RED, False), ("good", GREEN, True)]
    assert graph.moves == [("good", "id-Test Papers Finished")]
    assert [p.name for p in affidavit_dir(config).iterdir()] == [SAVED_NAME]
    assert "Email 1 of 2: needs a look: no case number (UCN) in the subject" in log.lines


@pytest.mark.parametrize("attachments", [
    [Attachment("logo.png", True, b"x")],
    [Attachment("a.pdf", False, b"not a pdf")],
    [Attachment("a.docx", False, b"word")],
])
def test_attachment_problems_go_red(config: dict, log: Recorder, attachments: list[Attachment]) -> None:
    """No document, a broken PDF, or Word with no converter needs a look."""
    graph = FakeGraph({"m1": (SUBJECT, attachments)})

    main.run_affidavits(config, DAY, graph)

    assert graph.tags == [("m1", RED, False)]
    assert graph.moves == []
    assert list(affidavit_dir(config).iterdir()) == []


def test_word_file_is_converted_when_a_converter_is_given(config: dict, log: Recorder) -> None:
    """With a converter, a Word citation is joined like a PDF."""
    graph = FakeGraph({"m1": (SUBJECT, [pdf("a.pdf", 100), Attachment("c.docx", False, b"word")])})

    main.run_affidavits(config, DAY, graph, word_to_pdf=lambda content, ext: make_pdf(300))

    assert page_widths(affidavit_dir(config) / SAVED_NAME) == [100, 300]
    assert graph.tags == [("m1", GREEN, True)]


# Saving


def test_extra_files_are_left_out_and_logged(config: dict, log: Recorder) -> None:
    """A stray picture does not stop the save; the count is logged."""
    graph = FakeGraph({"m1": (SUBJECT, [pdf("a.pdf"), Attachment("scan.jpg", False, b"x")])})

    main.run_affidavits(config, DAY, graph)

    assert graph.tags == [("m1", GREEN, True)]
    assert "Email 1 of 1: 1 attachment(s) left out, not PDF or Word" in log.lines


def test_three_documents_are_all_joined(config: dict, log: Recorder) -> None:
    """More than two documents still saves, with a note in the log."""
    graph = FakeGraph({"m1": (SUBJECT, [pdf("a.pdf", 100), pdf("b.pdf", 200), pdf("c.pdf", 300)])})

    main.run_affidavits(config, DAY, graph)

    assert page_widths(affidavit_dir(config) / SAVED_NAME) == [100, 200, 300]
    assert "Email 1 of 1: 3 documents joined" in log.lines


def test_resend_is_saved_as_a_copy(config: dict, log: Recorder) -> None:
    """Two emails for one person and case keep both files."""
    graph = FakeGraph({"m1": (SUBJECT, [pdf("a.pdf", 100)]), "m2": (SUBJECT, [pdf("a.pdf", 200)])})

    main.run_affidavits(config, DAY, graph)

    folder = affidavit_dir(config)
    assert page_widths(folder / SAVED_NAME) == [100]
    assert page_widths(folder / f"DOE, JOHN ALAN {UCN} (2).pdf") == [200]
    assert "Email 2 of 2: saved as a copy, the name was taken" in log.lines


# Marking and moving


def test_failed_mark_stops_the_run_and_keeps_the_pdf(config: dict, log: Recorder) -> None:
    """Marking is what prevents a second run; if it fails, nothing more is done."""
    graph = FakeGraph({"m1": (SUBJECT, [pdf("a.pdf")]), "m2": (SUBJECT, [pdf("a.pdf")])})
    graph.fail_tag = {"m1"}

    with pytest.raises(SystemProblem, match="Email 1 of 2: PDF saved, but the email could not be marked"):
        main.run_affidavits(config, DAY, graph)
    assert (affidavit_dir(config) / SAVED_NAME).is_file()
    assert graph.moves == []
    assert len(list(affidavit_dir(config).iterdir())) == 1


def test_failed_move_is_logged_and_the_run_goes_on(config: dict, log: Recorder, capsys: pytest.CaptureFixture) -> None:
    """A move that fails leaves a green email in place, which later runs skip."""
    graph = FakeGraph({"m1": (SUBJECT, [pdf("a.pdf")]), "m2": (SUBJECT, [pdf("a.pdf")])})
    graph.fail_move = {"m1"}

    assert main.run_affidavits(config, DAY, graph) == 0

    assert graph.tags == [("m1", GREEN, True), ("m2", GREEN, True)]
    assert graph.moves == [("m2", "id-Test Papers Finished")]
    assert any(line.startswith("Email 1 of 2: saved and marked, but not moved") for line in log.lines)
    assert "Saved, not moved:     1" in capsys.readouterr().out


def test_summary_counts_by_email_number(config: dict, log: Recorder, capsys: pytest.CaptureFixture) -> None:
    """The console summary gives counts and email numbers only."""
    graph = FakeGraph({
        "m1": (SUBJECT, [pdf("a.pdf")]),
        "m2": ("SERVICE OF COURT DOCUMENT nothing usable", [pdf("a.pdf")]),
    })

    main.run_affidavits(config, DAY, graph)

    out = capsys.readouterr().out
    assert "Affidavit emails:     2" in out
    assert "Saved:                1" in out
    assert "Needs a look:         1\n  email 2" in out


def test_nothing_personal_reaches_the_log_or_console(config: dict, log: Recorder, capsys: pytest.CaptureFixture) -> None:
    """No name or case number in any log line or the summary."""
    graph = FakeGraph({
        "m1": (SUBJECT, [pdf("a.pdf")]),
        "m2": (SUBJECT, [pdf("a.pdf")]),
        "m3": (f"SERVICE OF COURT DOCUMENT {UCN} DOE, JOHN - TRAFFIC", [pdf("a.pdf")]),
    })

    main.run_affidavits(config, DAY, graph)

    text = "\n".join(log.lines) + capsys.readouterr().out
    for private in ("DOE", "JOHN", UCN):
        assert private not in text


# The command line


def test_affidavits_flag_stands_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """It cannot be mixed with a booking run's options."""
    called = []
    monkeypatch.setattr(main, "affidavits", lambda run_date=None: called.append(1) or 0)

    assert main.main(["--affidavits", "--email"]) == 2
    assert main.main(["--affidavits", "--force"]) == 2
    assert called == []
    assert main.main(["--affidavits"]) == 0
    assert called == [1]


def test_affidavits_stop_is_reported(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    """A SystemProblem ends with exit code 1 and the reason."""
    bare = logging.getLogger("HRS-test-affidavits-bare")
    bare.handlers = []
    monkeypatch.setattr(main, "get_logger", lambda: bare)

    def stopped(run_date=None) -> int:
        raise SystemProblem("No folder under the Inbox named as affidavits.folder.")

    monkeypatch.setattr(main, "affidavits", stopped)

    assert main.main(["--affidavits"]) == 1
    assert "Stopped: No folder under the Inbox" in capsys.readouterr().out


def test_affidavits_uses_its_own_log_and_lock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The log name and lock file differ from the booking run's."""
    seen = {}
    config = {"paths": {"logs": tmp_path}}
    monkeypatch.setattr(main, "load_config", lambda: config)
    monkeypatch.setattr(main, "setup_logging", lambda path: seen.setdefault("log", path.name))
    monkeypatch.setattr(main, "graph_client", lambda config: "client")
    monkeypatch.setattr(main, "run_affidavits",
                        lambda config, today, client, word: seen.setdefault("word", word) and 0)

    assert main.affidavits() == 0
    assert seen["word"] is main.convert_word
    assert seen["log"].endswith(" affidavits.log")
    assert (tmp_path / "hrs-affidavits.lock").exists()
    assert not (tmp_path / "hrs.lock").exists()
