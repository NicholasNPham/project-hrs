"""Turn a Word attachment into a PDF by driving Microsoft Word through COM.

Most service emails carry PDFs only. This is the fallback for the odd .doc or
.docx, and it needs Word installed on the computer that runs HRS. Each call
starts its own hidden copy of Word and always quits it, so a copy someone
has open on the same computer is never touched.
"""

import tempfile
from pathlib import Path

from exceptions import RowProblem

# Word's own constants, written out because win32com only knows them by
# name after a makepy step that a built exe does not have.
WD_FORMAT_PDF = 17
WD_DO_NOT_SAVE_CHANGES = 0
WD_ALERTS_NONE = 0
MSO_AUTOMATION_SECURITY_FORCE_DISABLE = 3

# Given to every Open. An unprotected file ignores it; a password-protected
# one fails at once instead of showing a password box that nobody will answer.
WRONG_PASSWORD = "hrs-no-password"


def convert(content: bytes, extension: str) -> bytes:
    """Return the PDF bytes of one Word document.

    The bytes are written to a private temporary folder, converted there,
    and the folder is deleted afterward, file and all.

    Raises:
        RowProblem: If Word cannot be started or cannot convert the file,
            for example a damaged or password-protected document. Only this
            email is flagged, so emails with PDFs carry on even when Word is
            missing.
    """
    with tempfile.TemporaryDirectory(prefix="hrs-word-") as folder:
        source = Path(folder) / f"document{extension}"
        target = Path(folder) / "document.pdf"
        source.write_bytes(content)
        try:
            _save_as_pdf(source, target)
        except RowProblem:
            raise
        except Exception as error:
            # COM errors carry Word's own text, which can quote the file;
            # only the type is kept.
            raise RowProblem(f"Word could not turn it into a PDF: {type(error).__name__}") from error
        if not target.is_file() or target.stat().st_size == 0:
            raise RowProblem("Word did not produce a PDF")
        return target.read_bytes()


def _save_as_pdf(source: Path, target: Path) -> None:
    """Open source in a hidden Word, save it as target in PDF format, and quit Word.

    Raises:
        RowProblem: If pywin32 is missing from this install.
        Exception: Whatever COM raises; convert turns it into a RowProblem.
    """
    try:
        import pythoncom
        from win32com.client import DispatchEx
    except ImportError as error:
        raise RowProblem("Word conversion is not available: pywin32 is not installed") from error

    pythoncom.CoInitialize()
    try:
        # DispatchEx, not Dispatch: a new Word process, not the one on screen.
        word = DispatchEx("Word.Application")
        try:
            word.Visible = False
            word.DisplayAlerts = WD_ALERTS_NONE
            # Attachments come from outside the court; their macros never run.
            word.AutomationSecurity = MSO_AUTOMATION_SECURITY_FORCE_DISABLE
            document = word.Documents.Open(
                str(source),
                ConfirmConversions=False,
                ReadOnly=True,
                AddToRecentFiles=False,
                PasswordDocument=WRONG_PASSWORD,
                Visible=False,
            )
            try:
                document.SaveAs2(str(target), FileFormat=WD_FORMAT_PDF)
            finally:
                document.Close(SaveChanges=WD_DO_NOT_SAVE_CHANGES)
        finally:
            word.Quit(SaveChanges=WD_DO_NOT_SAVE_CHANGES)
    finally:
        pythoncom.CoUninitialize()
