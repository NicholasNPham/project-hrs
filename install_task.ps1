# Create or replace HRS's two tasks in Task Scheduler. Run it from the HRS
# folder, beside HRS.exe, signed in as the Windows account that will run HRS:
#
#     powershell -ExecutionPolicy Bypass -File .\install_task.ps1
#
# That account must have run HRS.exe --setup, because Credential Manager
# keeps secrets per account, and must stay signed in: the tasks run only
# while it is, so Chrome has a screen (headless: false) and Word can start
# for a Word attachment. A locked screen is fine.
#
# "HRS" starts HRS.exe --email at -Start and again every -EveryMinutes until
# -Until. HRS itself waits for the email until graph.check_until, so the
# first start normally does the whole day; the later starts are skipped
# while it runs, and say "Already ran today" once it has finished. They only
# matter if a run stops early, for example on a network blip, so the next
# one tries again. Keep -Until equal to graph.check_until in config.yaml.
#
# "HRS Affidavits" starts HRS.exe --affidavits at -AffidavitStart and again
# every -AffidavitEveryMinutes until -AffidavitUntil. Each run saves the
# service emails that came in since the last one, then exits. It has its own
# lock, so it runs even while the booking run is still waiting.

param(
    [string]$Start = "05:30",
    [string]$Until = "08:00",
    [int]$EveryMinutes = 10,
    [string]$TaskName = "HRS",
    [string]$AffidavitStart = "07:00",
    [string]$AffidavitUntil = "14:00",
    [int]$AffidavitEveryMinutes = 10,
    [string]$AffidavitTaskName = "HRS Affidavits"
)

$ErrorActionPreference = "Stop"

$exe = Join-Path $PSScriptRoot "HRS.exe"
if (-not (Test-Path $exe)) {
    Write-Host "HRS.exe is not in this folder. Put this script beside HRS.exe and run it there."
    exit 1
}
if (-not (Test-Path (Join-Path $PSScriptRoot "config.yaml"))) {
    Write-Host "No config.yaml beside HRS.exe. Copy config.example.yaml to config.yaml and fill it in first."
    exit 1
}
if ($TaskName -eq $AffidavitTaskName) {
    Write-Host "-TaskName and -AffidavitTaskName must be different."
    exit 1
}

$user = "$env:USERDOMAIN\$env:USERNAME"

function Get-Window {
    <#
    .SYNOPSIS
    Return the start time and the length of a daily window, or stop the
    script if the window is shorter than one repeat.
    #>
    param([string]$From, [string]$To, [int]$Every, [string]$FromName, [string]$ToName)
    $fromTime = [datetime]::ParseExact($From, "HH:mm", $null)
    $toTime = [datetime]::ParseExact($To, "HH:mm", $null)
    $window = $toTime - $fromTime
    if ($window.TotalMinutes -lt $Every) {
        Write-Host "$ToName must be at least $Every minutes after $FromName."
        exit 1
    }
    return $fromTime, $window
}

function Register-HrsTask {
    <#
    .SYNOPSIS
    Create or replace one daily task that starts HRS.exe with the given
    argument, then repeats it through the window.
    #>
    param(
        [string]$Name,
        [string]$Argument,
        [datetime]$At,
        [timespan]$Repeat,
        [int]$Every,
        [timespan]$TimeLimit,
        [string]$Description,
        [switch]$AtLogOn
    )
    $action = New-ScheduledTaskAction -Execute $exe -Argument $Argument -WorkingDirectory $PSScriptRoot

    # A daily trigger cannot be given a repetition directly, so it borrows one
    # from a one-time trigger. StopAtDurationEnd stays false: at the end of the
    # window, a run still working must be left to finish, not killed.
    $trigger = New-ScheduledTaskTrigger -Daily -At $At
    $repeatTrigger = New-ScheduledTaskTrigger -Once -At $At `
        -RepetitionInterval (New-TimeSpan -Minutes $Every) `
        -RepetitionDuration $Repeat
    $trigger.Repetition = $repeatTrigger.Repetition
    $trigger.Repetition.StopAtDurationEnd = $false
    $triggers = @($trigger)

    # The tasks run only while the account is signed in, so after a restart
    # with no one signed in the whole window can pass and StartWhenAvailable
    # does not make it up. A sign-in start catches up: past check_until, HRS
    # checks for the email once, and a day already done says so and stops.
    # The delay gives the network and the drive time to come up first.
    if ($AtLogOn) {
        $logOn = New-ScheduledTaskTrigger -AtLogOn -User $user
        $logOn.Delay = "PT2M"
        $triggers += $logOn
    }

    # Interactive: runs in the signed-in session, with no stored password.
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

    # IgnoreNew: a start while HRS is still running is skipped, never queued.
    # StartWhenAvailable: a computer that was off at the start time runs HRS
    # when it is back.
    $settings = New-ScheduledTaskSettingsSet `
        -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit $TimeLimit `
        -StartWhenAvailable `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -WakeToRun

    Register-ScheduledTask -TaskName $Name -Action $action -Trigger $triggers `
        -Principal $principal -Settings $settings `
        -Description $Description -Force | Out-Null
}

$bookingAt, $bookingWindow = Get-Window $Start $Until $EveryMinutes "-Start" "-Until"
$affidavitAt, $affidavitWindow = Get-Window $AffidavitStart $AffidavitUntil $AffidavitEveryMinutes `
    "-AffidavitStart" "-AffidavitUntil"

# The time limit covers the wait for the email plus a long list of people.
Register-HrsTask -Name $TaskName -Argument "--email" -At $bookingAt `
    -Repeat $bookingWindow -Every $EveryMinutes `
    -TimeLimit ($bookingWindow + (New-TimeSpan -Hours 2)) `
    -Description "Searches CCIS for today's booking sheet. Runs HRS.exe --email." `
    -AtLogOn

# One more minute, so a start lands on -AffidavitUntil itself and an email
# just before it is still saved that day. A run normally takes seconds; the
# 30 minute limit ends one stuck on Word, so the next start can try again.
Register-HrsTask -Name $AffidavitTaskName -Argument "--affidavits" -At $affidavitAt `
    -Repeat ($affidavitWindow + (New-TimeSpan -Minutes 1)) -Every $AffidavitEveryMinutes `
    -TimeLimit (New-TimeSpan -Minutes 30) `
    -Description "Saves today's service of court document emails into Affidavit. Runs HRS.exe --affidavits."

Write-Host "Tasks saved for $user."
Write-Host "'$TaskName' runs HRS.exe --email daily at $Start, then every $EveryMinutes minutes until $Until."
Write-Host "Set graph.check_until: `"$Until`" and graph.check_every_minutes: $EveryMinutes in config.yaml to match."
Write-Host "'$AffidavitTaskName' runs HRS.exe --affidavits daily at $AffidavitStart, then every $AffidavitEveryMinutes minutes until $AffidavitUntil."
Write-Host "Try them now: Start-ScheduledTask -TaskName '$TaskName'  or  Start-ScheduledTask -TaskName '$AffidavitTaskName'"
