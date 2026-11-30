"""Prepare the day's folder on the network drive.

Each day gets one folder under the hearings root, named for the date, with
four subfolders. HRS fills CCIS from the booking sheet and Affidavit from the
service emails; PTR and VIC are made empty for staff to fill by hand.
"""

from datetime import date
from pathlib import Path

from exceptions import SystemProblem

AFFIDAVIT_FOLDER = "Affidavit"
CCIS_FOLDER = "CCIS"
SUBFOLDERS = (AFFIDAVIT_FOLDER, CCIS_FOLDER, "PTR", "VIC")

# Windows does not allow slashes in a folder name.
DATE_FOLDER_FORMAT = "%m.%d.%Y"


def check_root(root: Path) -> None:
    """Raise if the hearings folder is not there, without creating anything.

    Called at the start of a run as well as before the folders are made, so
    a disconnected drive is caught before hours of waiting for the email.
    """
    # The path is left out of messages because they reach the console and logs.
    if not root.is_dir():
        raise SystemProblem(
            "The hearings folder in config.yaml cannot be reached. "
            "Check that the drive is connected."
        )


def day_folder(root: Path, day: date) -> Path:
    """Return the path of the day's folder, without creating it."""
    return root / day.strftime(DATE_FOLDER_FORMAT)


def prepare_day_folder(root: Path, day: date) -> Path:
    """Create root/<date>/ with its four subfolders and return the CCIS folder.

    An existing day folder is reused, so a second run on the same day adds to
    it instead of stopping. The root itself must already exist: creating it
    would hide a disconnected or mistyped drive by building a new tree in the
    wrong place.
    """
    check_root(root)
    folder = day_folder(root, day)
    try:
        for name in SUBFOLDERS:
            (folder / name).mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise SystemProblem(
            f"Could not create today's folders: {type(error).__name__}"
        ) from error
    return folder / CCIS_FOLDER


def prepare_affidavit_folder(root: Path, day: date) -> Path:
    """Create the day's four folders if needed and return the Affidavit folder.

    All four are made, not just Affidavit, because the affidavit run can come
    before the booking run on a day that one is late or failed, and staff
    expect the full set either way.
    """
    return prepare_day_folder(root, day).parent / AFFIDAVIT_FOLDER
