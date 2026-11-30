# HRS: daily booking-sheet criminal history lookup

## 1. What problem it solves

Before each day's hearings, staff had to pull a criminal history for every
person on the jail booking sheet, one person at a time. HRS has every record
saved in that day's hearing folder before anyone gets to work.

## 2. How it works

1. HRS finds today's booking email in the mailbox, from the expected sender
   with the expected subject, and downloads the spreadsheet. Exactly one
   matching email with exactly one spreadsheet is required, or the run stops.
   The email is never marked read or moved.
2. It reads each person's name and date of birth. People are recognized by
   the date in the DOB column, so the charge, case number and bail rows
   between them are skipped instead of trusted to fixed positions.
3. Any row with a name or date it cannot search is listed with the reason.
   Nobody drops out silently.
4. It creates today's hearing folder (`mm.dd.yyyy`) with its four subfolders:
   Affidavit, CCIS, PTR and VIC.
5. It searches each person in the court records system (CCIS) and saves the
   result as `LAST_FIRST.pdf` in the CCIS folder, adding a number when two
   people share a name.
6. It prints a summary: records found, no results, needs a look by hand, and
   rows not searched.

A scheduled task starts HRS early every morning. If the email has not
arrived yet, HRS checks again every few minutes until a cutoff, then stops.
A finished run leaves a marker in the day's folder, so a second run that day,
from any computer, stops at once.

## 3. Tech used

| Purpose | Tool |
|---|---|
| Language | Python 3 |
| Reading the booking email | Microsoft Graph API (`msal`, `requests`) |
| Booking spreadsheet | `openpyxl` |
| Court records web app | `selenium`, `webdriver-manager` |
| Secrets | Windows Credential Manager via `keyring` |
| Config | `PyYAML`, validated at startup with no defaults |
| Packaging | PyInstaller (`build.bat` builds `HRS.exe`) |
| Tests | `pytest`, 139 tests, no network or live systems |

Design choices worth knowing:
- **Reuses proven code.** The CCIS browser code is ported element for element
  from Project Rap Sheet, an earlier tool that already searches CCIS
  reliably.
- **Stops before doing damage.** A missing setting, a missing secret or an
  unreachable network folder stops the run before Chrome opens. HRS refuses
  to create a missing hearings root, so a disconnected drive is caught
  instead of quietly building folders in the wrong place.
- **One run at a time, one finished run per day.** A lock file stops a
  second copy starting mid-run, and the done marker lives on the shared drive
  so it works across computers.
- **No personal data in output.** Console and log lines name spreadsheet
  rows, never people, so a log is always safe to share. Booking sheets, PDFs
  and logs are gitignored.

## 4. Results

- Removes the daily manual lookup of every person on the booking sheet.
- Records are waiting in the hearing folder before the workday starts,
  instead of being pulled while hearings approach.
- Every row ends with an outcome, so staff work only the short list that
  needs judgment.
- A bad setup or unreachable drive never produces a half-finished folder;
  the run stops with a plain-English reason.

## 5. How to run it

**Setup**
1. Install Python 3 and run `pip install -r requirements.txt`.
2. Copy `config.example.yaml` to `config.yaml` and fill it in. Every setting
   is required; the comments in the file explain each one.
3. Run `python main.py --setup` as the Windows account that will run HRS.
   It stores the CCIS login and the Graph client secret in Windows Credential
   Manager and confirms the hearings folder.

The Graph app registration needs `Mail.Read` on the mailbox that receives
the booking email.

**Usage**
```
python main.py --email                        use today's booking email
python main.py --email --check                fetch it and read it, no CCIS
python main.py --email --force                run again on a day already done
python main.py --email --date 01-03-26        catch up a missed day (MM-DD-YY or MM-DD-YYYY)
python main.py <spreadsheet.xlsx>             search everyone on a saved sheet
python main.py <spreadsheet.xlsx> --limit 3   search the first 3 only
python main.py <spreadsheet.xlsx> --check     read the sheet only, no CCIS
python main.py --drive                        confirm or change the hearings folder
python -m pytest                              tests
```
Add `--headless` or `--no-headless` to any run to override `ccis.headless`
for that run only.

**Running it every morning**
1. Run `build.bat`. Tests run first, and a failure stops the build.
2. Copy `dist\HRS\` to where HRS will run. Beside `HRS.exe`, create
   `config.yaml` and run `HRS.exe --setup`.
3. As the account that will run it:
   `powershell -ExecutionPolicy Bypass -File .\install_task.ps1`

The task starts `HRS.exe --email` early every day and retries every few
minutes until a cutoff; the times are set in `install_task.ps1`. Keep `graph.check_until` and `graph.check_every_minutes` in
`config.yaml` matching the task. The account must stay signed in so Chrome
has a screen; a locked screen is fine.

Double-clicking `HRS.exe` with no arguments runs the same as `--email`, but
asks first and waits for Enter before closing, so the summary can be read.
