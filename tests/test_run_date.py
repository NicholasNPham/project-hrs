"""Tests for --date: parsing it, and that every file and folder follows it.

No network, no CCIS and no real drive: Graph, the sheet reader and the
search are replaced with fakes, and the drive is a temp folder.
"""

import logging
import sys
from datetime import date, datetime, timedelta
from datetime import time as clock
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402
from exceptions import SystemProblem  # noqa: E402
from folders import day_folder  # noqa: E402
from graph_client import BookingSheet, EmailNotArrived  # noqa: E402
from run_guard import DONE_MARKER  # noqa: E402

TODAY = date(2026, 1, 5)
PAST = date(2026, 1, 3)
UNTIL = clock(8, 0)


# Parsing


@pytest.mark.parametrize("text, expected", [
    ("01-03-26", PAST),
    ("01-03-2026", PAST),
    ("1-3-26", PAST),
    (" 01-03-26 ", PAST),
    ("01-05-26", TODAY),
    ("12-31-25", date(2025, 12, 31)),
])
def test_date_forms_accepted(text: str, expected: date) -> None:
    """Two or four digit years, with or without leading zeros, up to today."""
    assert main.parse_run_date(text, TODAY) == expected


@pytest.mark.parametrize("text", [
    "01/03/26", "2026-01-03", "01-03-226", "01-03", "010326", "", "Jan-03-26", "01-03-26x",
])
def test_date_forms_refused(text: str) -> None:
    """Anything but MM-DD-YY or MM-DD-YYYY is refused with the expected form."""
    with pytest.raises(ValueError, match="MM-DD-YY or MM-DD-YYYY"):
        main.parse_run_date(text, TODAY)


@pytest.mark.parametrize("text", ["02-30-26", "13-01-26", "00-10-26", "11-31-2025"])
def test_impossible_dates_refused(text: str) -> None:
    """A date the calendar does not have is refused, not rolled over."""
    with pytest.raises(ValueError, match="not a real date"):
        main.parse_run_date(text, TODAY)


@pytest.mark.parametrize("text", ["01-06-26", "01-06-2026", "01-05-27"])
def test_future_dates_refused(text: str) -> None:
    """A day that has not happened has no email and no folder to catch up."""
    with pytest.raises(ValueError, match="cannot be in the future"):
        main.parse_run_date(text, TODAY)


# Waiting for the email on a past day


class LaterClock:
    """A clock fixed on TODAY, after PAST's deadline. Sleeping is recorded."""

    def __init__(self) -> None:
        """Start early on TODAY, before TODAY's own deadline."""
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        """Return a time that is before UNTIL, but on a later day than PAST."""
        return datetime.combine(TODAY, clock(6, 0))

    def sleep(self, seconds: float) -> None:
        """Record the wait instead of waiting."""
        self.sleeps.append(seconds)


def test_past_day_without_email_checks_once_and_stops() -> None:
    """The deadline is PAST at UNTIL, long gone, so there is no waiting."""
    fake_clock = LaterClock()
    checks = []

    def fetch() -> BookingSheet:
        checks.append(1)
        raise EmailNotArrived("none that day")

    with pytest.raises(SystemProblem, match="No booking email arrived by 08:00"):
        main.wait_for_email(fetch, PAST, UNTIL, timedelta(minutes=10),
                            now=fake_clock.now, sleep=fake_clock.sleep)

    assert checks == [1]
    assert fake_clock.sleeps == []


def test_past_day_with_email_returns_it() -> None:
    """A past day's email that is there is taken on the one check."""
    fake_clock = LaterClock()
    sheet = BookingSheet("sheet.xlsx", b"fake xlsx bytes")

    got = main.wait_for_email(lambda: sheet, PAST, UNTIL, timedelta(minutes=10),
                              now=fake_clock.now, sleep=fake_clock.sleep)

    assert got == sheet
    assert fake_clock.sleeps == []


# Names that follow the date


@pytest.fixture
def quiet_log(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Keep what main logs in a list instead of a real log file."""
    lines: list[str] = []

    class Keep(logging.Handler):
        """Collects messages."""

        def emit(self, record: logging.LogRecord) -> None:
            """Keep the formatted message."""
            lines.append(record.getMessage())

    logger = logging.getLogger("HRS-test-run-date")
    logger.handlers = [Keep()]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    monkeypatch.setattr(main, "get_logger", lambda: logger)
    return lines


@pytest.fixture
def drive(tmp_path: Path) -> dict:
    """A config with a temp hearings root and logs folder."""
    root = tmp_path / "hearings"
    root.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    return {
        "paths": {"hearings_root": root, "logs": logs},
        "ccis": {"headless": True},
        "graph": {
            "tenant_id": "t", "client_id": "c", "client_secret": "s", "mailbox": "m",
            "sender": "bookings@example.com", "subject_contains": "booking",
            "check_until": UNTIL, "check_every_minutes": 10,
        },
    }


@pytest.mark.parametrize("suffix", ["", " affidavits"])
def test_log_is_named_for_the_given_day(
    monkeypatch: pytest.MonkeyPatch, drive: dict, quiet_log: list[str], suffix: str
) -> None:
    """start uses the given day for the log name and returns that day."""
    named = []
    monkeypatch.setattr(main, "load_config", lambda: drive)
    monkeypatch.setattr(main, "setup_logging", lambda path: named.append(path))

    config, day = main.start(log_suffix=suffix, run_date=PAST)

    assert day == PAST
    assert named == [drive["paths"]["logs"] / f"2026-01-03{suffix}.log"]
    assert any("Catching up a past day" in line for line in quiet_log)


def test_without_a_date_the_log_is_today(
    monkeypatch: pytest.MonkeyPatch, drive: dict, quiet_log: list[str]
) -> None:
    """No --date keeps today, and writes no catch-up line."""
    named = []
    monkeypatch.setattr(main, "load_config", lambda: drive)
    monkeypatch.setattr(main, "setup_logging", lambda path: named.append(path))

    _, day = main.start()

    assert day == date.today()
    assert named == [drive["paths"]["logs"] / f"{date.today():%Y-%m-%d}.log"]
    assert quiet_log == []


def test_emailed_sheet_is_searched_and_saved_for_the_given_day(
    monkeypatch: pytest.MonkeyPatch, drive: dict, quiet_log: list[str]
) -> None:
    """The Graph search asks for the given day, and the copy is named for it."""
    asked = []

    class FakeGraph:
        """Returns one sheet and records the day asked for."""

        def fetch_booking_sheet(self, day: date, sender: str, phrase: str) -> BookingSheet:
            """Record the day and hand back a fake sheet."""
            asked.append(day)
            return BookingSheet("Bookings.xlsx", b"fake xlsx bytes")

    monkeypatch.setattr(main, "graph_client", lambda config: FakeGraph())

    path, name = main.fetch_from_email(drive, PAST)

    assert asked == [PAST]
    assert path == drive["paths"]["logs"] / "2026-01-03.xlsx"
    assert path.read_bytes() == b"fake xlsx bytes"
    assert name == "Bookings.xlsx"
    assert not (drive["paths"]["logs"] / f"{date.today():%Y-%m-%d}.xlsx").exists()


@pytest.fixture
def fake_run(monkeypatch: pytest.MonkeyPatch, drive: dict, tmp_path: Path) -> dict:
    """Replace the email, reader and search, recording the day the email was asked for."""
    state = {"asked": []}
    sheet = tmp_path / "sheet.xlsx"
    sheet.write_bytes(b"fake xlsx bytes")

    def fetch(config: dict, day: date) -> tuple[Path, str]:
        state["asked"].append(day)
        return sheet, "Bookings.xlsx"

    def search(config: dict, people: list, pdf_dir: Path) -> dict:
        state["pdf_dir"] = pdf_dir
        return {main.HISTORY: [], main.NO_RESULTS: [], main.NEEDS_A_LOOK: []}

    monkeypatch.setattr(main, "fetch_from_email", fetch)
    monkeypatch.setattr(main, "read_people", lambda path: [])
    monkeypatch.setattr(main, "search_people", search)
    return state


def test_email_run_for_a_past_day_uses_only_that_days_folder(
    drive: dict, fake_run: dict, quiet_log: list[str]
) -> None:
    """Folders, sheet copy and done marker go to PAST; TODAY's folder is not touched."""
    root = drive["paths"]["hearings_root"]
    today_folder = day_folder(root, TODAY)
    today_folder.mkdir()
    (today_folder / DONE_MARKER).write_text("today's marker", encoding="utf-8")

    assert main._guarded_run(drive, PAST, None, None, False) == 0

    past_folder = root / "01.03.2026"
    assert fake_run["asked"] == [PAST]
    assert fake_run["pdf_dir"] == past_folder / "CCIS"
    assert sorted(p.name for p in past_folder.iterdir() if p.is_dir()) == [
        "Affidavit", "CCIS", "PTR", "VIC",
    ]
    assert (past_folder / "Bookings.xlsx").is_file()
    assert (past_folder / DONE_MARKER).is_file()
    assert [p.name for p in today_folder.iterdir()] == [DONE_MARKER]
    assert (today_folder / DONE_MARKER).read_text(encoding="utf-8") == "today's marker"


def test_past_day_already_done_is_skipped_without_force(
    drive: dict, fake_run: dict, quiet_log: list[str]
) -> None:
    """The done marker checked is the given day's, so a finished day is not redone."""
    past_folder = day_folder(drive["paths"]["hearings_root"], PAST)
    past_folder.mkdir()
    (past_folder / DONE_MARKER).write_text("done", encoding="utf-8")

    assert main._guarded_run(drive, PAST, None, None, False) == 0

    assert fake_run["asked"] == []
    assert any("Already ran for 01/03/2026" in line for line in quiet_log)


def test_local_sheet_for_a_past_day_goes_to_that_folder_and_marks_nothing(
    drive: dict, fake_run: dict, quiet_log: list[str], tmp_path: Path
) -> None:
    """A local file run with --date saves PDFs to that day, and never marks it done."""
    local = tmp_path / "local.xlsx"
    local.write_bytes(b"fake xlsx bytes")

    assert main._guarded_run(drive, PAST, local, None, False) == 0

    past_folder = day_folder(drive["paths"]["hearings_root"], PAST)
    assert fake_run["pdf_dir"] == past_folder / "CCIS"
    assert not (past_folder / DONE_MARKER).exists()
    assert not day_folder(drive["paths"]["hearings_root"], TODAY).exists()


# The command line


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Replace run, affidavits and the check path, recording the day each was given."""
    seen: dict = {}

    def run(path, limit, force, interactive, headless, run_date=None) -> int:
        seen["run"] = (path, limit, force, run_date)
        return 0

    def affidavits(run_date=None) -> int:
        seen["affidavits"] = run_date
        return 0

    def start(*args, run_date=None, **kwargs):
        seen["start"] = run_date
        return {}, run_date

    def fetch(config: dict, day: date) -> tuple[Path, str]:
        seen["fetch"] = day
        return Path("unused.xlsx"), "unused.xlsx"

    monkeypatch.setattr(main, "run", run)
    monkeypatch.setattr(main, "affidavits", affidavits)
    monkeypatch.setattr(main, "start", start)
    monkeypatch.setattr(main, "fetch_from_email", fetch)
    monkeypatch.setattr(main, "describe_layout", lambda path: None)
    monkeypatch.setattr(main, "read_people", lambda path: [])
    monkeypatch.setattr(main, "describe_people", lambda people: None)
    return seen


def test_date_reaches_an_email_run_with_limit_and_force(calls: dict) -> None:
    """--date is passed through beside the other options."""
    argv = ["--email", "--date", "01-03-2026", "--limit", "2", "--force"]
    assert main.main(argv) == 0
    assert calls["run"] == (None, 2, True, PAST)


def test_date_reaches_a_local_sheet_run(calls: dict, tmp_path: Path) -> None:
    """A local spreadsheet run takes --date too."""
    sheet = tmp_path / "sheet.xlsx"
    sheet.write_bytes(b"fake xlsx bytes")
    assert main.main([str(sheet), "--date", "01-03-26"]) == 0
    assert calls["run"] == (sheet, None, False, PAST)


def test_date_reaches_an_email_check(calls: dict) -> None:
    """--email --check fetches the given day's email."""
    assert main.main(["--email", "--check", "--date", "01-03-26"]) == 0
    assert calls["start"] == PAST
    assert calls["fetch"] == PAST
    assert "run" not in calls


def test_date_reaches_the_affidavit_run(calls: dict) -> None:
    """--affidavits accepts --date, and nothing else."""
    assert main.main(["--affidavits", "--date", "01-03-26"]) == 0
    assert calls["affidavits"] == PAST
    assert main.main(["--affidavits", "--date", "01-03-26", "--force"]) == 2


def test_no_date_means_none(calls: dict) -> None:
    """Without --date, run and affidavits get None and fall back to today."""
    assert main.main(["--email"]) == 0
    assert calls["run"][3] is None
    assert main.main(["--affidavits"]) == 0
    assert calls["affidavits"] is None


def test_bad_or_future_date_stops_before_anything_runs(
    calls: dict, capsys: pytest.CaptureFixture
) -> None:
    """A refused --date exits 2 with the reason, and nothing starts."""
    tomorrow = date.today() + timedelta(days=1)
    assert main.main(["--email", "--date", f"{tomorrow:%m-%d-%Y}"]) == 2
    assert main.main(["--affidavits", "--date", "02-30-26"]) == 2
    out = capsys.readouterr().out
    assert "cannot be in the future" in out
    assert "not a real date" in out
    assert calls == {}


def test_date_is_refused_with_setup_and_drive(calls: dict) -> None:
    """Setup is not tied to a day, so a date there is a mistake."""
    assert main.main(["--setup", "--date", "01-03-26"]) == 2
    assert main.main(["--drive", "--date", "01-03-26"]) == 2
