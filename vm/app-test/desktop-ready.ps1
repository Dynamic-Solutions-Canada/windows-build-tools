<#
.SYNOPSIS
Report whether the signed-in desktop is ready for UI work, and its display language.

.DESCRIPTION
Run in the desktop session (app_test_ui). Prints "ready <language>" once File Explorer runs and the
taskbar and its notification area exist, otherwise "waiting". SSH answering is not enough after a
restart: the shell can still be starting, and tray icons registered then get lost. The language is
the user's real display language (Get-DisplayLanguage), which is what a language switch must change.
#>
. C:\apptest\ui-lib.ps1

Add-Type -Namespace DesktopReady -Name Native -MemberDefinition @'
[DllImport("user32.dll", CharSet = CharSet.Unicode)]
public static extern IntPtr FindWindow(string className, string windowName);
[DllImport("user32.dll", CharSet = CharSet.Unicode)]
public static extern IntPtr FindWindowEx(IntPtr parent, IntPtr after, string className, string windowName);
'@

$explorer = Get-Process explorer -ErrorAction SilentlyContinue
$taskbar = [DesktopReady.Native]::FindWindow('Shell_TrayWnd', $null)
$notify = if ($taskbar -ne [IntPtr]::Zero) { [DesktopReady.Native]::FindWindowEx($taskbar, [IntPtr]::Zero, 'TrayNotifyWnd', $null) } else { [IntPtr]::Zero }

if ($explorer -and $notify -ne [IntPtr]::Zero) {
    "ready $(Get-DisplayLanguage)"
} else {
    'waiting'
}
