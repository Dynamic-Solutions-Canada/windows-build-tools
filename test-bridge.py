"""Exercise real WSL/Windows staging, source fidelity, failure reporting, and isolation.

Packaging is a tiny fixture, not an app build. Full app MSIX builds are verified
separately. No fixture touches certificate stores or installed packages.
"""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import errno
import importlib.util
import io
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
import zipfile
from unittest import mock
import shutil
import signal
import sys

import build_lock
import build_output
import host_platform
import remote_install
import stage_cleanup
import staged_packages
import stand_in_signing
import vm_copies
import vm_transport

BRIDGE = Path(__file__).with_name('windows-build.py')

# These run Windows PowerShell through WSL's interop, so other machines (the dev server) skip them.
NEEDS_WSL = unittest.skipUnless(shutil.which('pwsh.exe'), 'needs WSL with Windows PowerShell 7')


class HostPlatformTests(unittest.TestCase):
    """Map the architecture names uname and .NET report to --platform values."""

    def test_known_architectures(self):
        for name, expected in (('x86_64', 'x64'), ('AMD64', 'x64'), ('X64', 'x64'),
                               ('aarch64', 'ARM64'), ('Arm64', 'ARM64'), ('Arm64\r\n', 'ARM64')):
            self.assertEqual(host_platform.platform_for(name), expected, name)

    def test_unsupported_architecture_asks_for_an_explicit_platform(self):
        with self.assertRaisesRegex(ValueError, '--platform'):
            host_platform.platform_for('X86')
PACKAGE_FIXTURE = '''param([string]$Platform, [string]$Configuration, [switch]$NoSign)
$ErrorActionPreference = 'Stop'
# Exercise a non-ASCII UTF-8 script under the Windows packaging runtime.
$unicodeText = 'caf\u00e9'
if ($unicodeText.Length -ne 4) { throw 'UTF-8 script was decoded as ANSI' }
$root = Split-Path $PSScriptRoot -Parent
if (Test-Path (Join-Path $root '.git')) { throw 'Root Git metadata was staged' }
if (Test-Path (Join-Path $root 'external/promo/.git')) { throw 'Submodule gitfile was staged' }
if (Test-Path (Join-Path $root 'App/bin/stale.txt')) { throw 'Old build output was staged' }
foreach ($inputPath in @('App/changed.txt', 'external/promo/uncommitted.txt', 'local.secrets.props', 'AppMSIX/App.pfx')) {
    if ((Get-Content -LiteralPath (Join-Path $root $inputPath) -Raw) -ne 'working-tree') { throw "Missing current input: $inputPath" }
}
# Named LAYOUT-12 copies, written before the failure check so a failed build has some too.
$named = Join-Path $root '.artifacts/packages/1.0.0'
New-Item -ItemType Directory -Path $named -Force | Out-Null
Set-Content -LiteralPath (Join-Path $named 'App-1.0.0-win-x64.msix') -Value 'named'
if (Test-Path (Join-Path $root 'fail')) { exit 9 }
if (Test-Path (Join-Path $root 'delay')) { Start-Sleep -Seconds 60 }
$output = Join-Path $PSScriptRoot 'bin/msix-output'
New-Item -ItemType Directory -Path $output -Force | Out-Null
Set-Content -LiteralPath (Join-Path $output 'fixture.msix') -Value 'fixture only'
'''


# Runs windows-build.py with its stage deletes failing like the /mnt/c client's transient ENOMEM:
# the first $STAGE_FAILURES deletes of a folder named $STAGE_PREFIX* fail (-1: every one).
CLEANUP_FAULT = r'''
import errno, os, runpy, shutil, sys
sys.path.insert(0, os.path.dirname(os.environ['BRIDGE']))
import stage_cleanup
stage_cleanup.RETRY_DELAY_SECONDS = 0
failures, prefix, real_rmtree = int(os.environ['STAGE_FAILURES']), os.environ['STAGE_PREFIX'], shutil.rmtree
calls = 0
def rmtree(path, *args, **kwargs):
    global calls
    if os.path.basename(str(path)).startswith(prefix):
        calls += 1
        if failures < 0 or calls <= failures:
            raise OSError(errno.ENOMEM, 'Cannot allocate memory', str(path))
    return real_rmtree(path, *args, **kwargs)
shutil.rmtree = rmtree
sys.argv = [os.environ['BRIDGE']] + sys.argv[1:]
runpy.run_path(os.environ['BRIDGE'], run_name='__main__')
'''


class AppTestLockTests(unittest.TestCase):
    """app_test_lock in vm/app-test/app-test.sh shares the VM build lock across shells."""

    APP_TEST = BRIDGE.parent / 'vm/app-test/app-test.sh'

    def app_test(self, cache, command):
        """Run one app-test helper in its own bash, as an agent's separate tool call would."""
        return subprocess.run(['bash', '-c', f'source "{self.APP_TEST}"; {command}'],
                              env=dict(os.environ, XDG_CACHE_HOME=cache, APP_TEST_LOCK_MINUTES='2'),
                              capture_output=True, text=True, timeout=60)

    def hold(self, cache, target, note):
        """Hold a lock in the test's own cache folder, as another run would."""
        with mock.patch.dict(os.environ, XDG_CACHE_HOME=cache):
            return build_lock.acquire(target, note)

    def holder(self, cache, target):
        with mock.patch.dict(os.environ, XDG_CACHE_HOME=cache):
            return build_lock.current_holder(target)

    def fake_holder(self, cache, copy, owner):
        """A process that looks like app_test_lock's holder of this copy; return its pid."""
        process = subprocess.Popen(['bash', '-c', 'exec -a "vm_copies.py hold" sleep 60'])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        lock = Path(cache) / 'windows-build-tools' / f'vm-{copy}.lock'
        lock.parent.mkdir(exist_ok=True)
        lock.write_text(f'pid {process.pid}, repo app-test (owner {owner}), for 60 min, held until later')
        return process.pid

    def test_the_system_name_means_this_runs_own_copy(self):
        with tempfile.TemporaryDirectory(prefix='app-test-lock-') as cache:
            pid = self.fake_holder(cache, 'win11-copy2', 'alpha')
            show = '_app_test_lock_holder; echo "vm $APP_TEST_VM port ${APP_TEST_PORT:-none}"'
            mine = self.app_test(cache, f'APP_TEST_OWNER=alpha; app_test_use win11; {show}')
            self.assertEqual(mine.stdout, f'{pid}\nvm win11-copy2 port 2242\n', mine.stderr)
            for command in ('APP_TEST_OWNER=beta; app_test_use win11', 'APP_TEST_OWNER=alpha; app_test_use win10'):
                other = self.app_test(cache, f'{command}; {show}')
                self.assertRegex(other.stdout, r'^vm win1[01] port none\n$', other.stderr)

    def test_unlock_ends_only_this_runs_hold(self):
        with tempfile.TemporaryDirectory(prefix='app-test-lock-') as cache:
            pid = self.fake_holder(cache, 'win11-copy1', 'alpha')
            other = self.app_test(cache, 'APP_TEST_OWNER=beta; app_test_use win11; app_test_unlock')
            self.assertIn('holds no copy', other.stdout)
            os.kill(pid, 0)
            with self.hold(cache, 'vm-win11-copy2', '/development/some-app'):
                build = self.app_test(cache, 'APP_TEST_OWNER=beta; app_test_use win11-copy2; app_test_unlock')
                self.assertIn('holds no copy', build.stdout)

    def test_a_vm_command_without_a_copy_says_what_to_do(self):
        with tempfile.TemporaryDirectory(prefix='app-test-lock-') as cache:
            result = self.app_test(cache, 'app_test_use win11; app_test_ssh exit')
            self.assertEqual(result.returncode, 1)
            self.assertIn('run app_test_lock', result.stderr)

    def test_a_request_whose_shell_is_stopped_never_takes_a_copy(self):
        with tempfile.TemporaryDirectory(prefix='app-test-lock-') as cache:
            held = [self.hold(cache, f'vm-{copy}', '/development/some-app') for copy in vm_copies.COPIES['win10']]
            shell = subprocess.Popen(['bash', '-c', f'source "{self.APP_TEST}"; app_test_use win10; app_test_lock'],
                                     env=dict(os.environ, XDG_CACHE_HOME=cache, APP_TEST_LOCK_MINUTES='2',
                                              WINDOWS_VM_PROXMOX_SSH_HOST='no-such-server.invalid'),
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            self.assertIn('all are in use', shell.stderr.readline())
            shell.kill()
            shell.wait()
            shell.stderr.close()
            time.sleep(2.5)
            for handle in held:
                handle.close()
            time.sleep(2.5)
            self.assertIsNone(self.holder(cache, 'vm-win10-copy1'))


class AppTestClaimTests(unittest.TestCase):
    """app_test_put claims C:\\apptest for one run and refuses another run's folder."""

    APP_TEST = BRIDGE.parent / 'vm/app-test/app-test.sh'

    # Stand-ins for the guest: the owner query answers with $FAKE_STATE (as cmd would, with CRLF),
    # the install record query with one entry, and every SSH command and copy is logged.
    STUBS = r'''
APP_TEST_VM=win11-copy1
APP_TEST_PORT=1
APP_TEST_OWNER=alpha
app_test_ssh() {
    echo "ssh $*" >> "$LOG"
    case "$*" in
        *'(type C:\apptest\owner.txt)'*) printf '%s\r\n' "$FAKE_STATE" ;;
        *installed.txt*) printf 'Some.App_1.0.0.0_x64__abc preexisting=no\r\n' ;;
    esac
}
_app_test_copy() { echo "copy $*" >> "$LOG"; }
'''

    def put(self, state):
        """Run app_test_put against a guest whose C:\\apptest is in `state`; return the result and log."""
        with tempfile.TemporaryDirectory(prefix='app-test-claim-') as scratch:
            log = Path(scratch) / 'log'
            log.touch()
            result = subprocess.run(['bash', '-c', f'source "{self.APP_TEST}"; {self.STUBS}\napp_test_put /etc/hostname'],
                                    env=dict(os.environ, LOG=str(log), FAKE_STATE=state),
                                    capture_output=True, text=True, timeout=30)
            return result, log.read_text()

    def test_claims_a_missing_folder(self):
        result, log = self.put('?absent')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(log, r'mkdir C:\\apptest && echo alpha, claimed \d{4}-\d\d-\d\d \d+:\d\d [ap]\.m\. E[SD]T>C:\\apptest\\owner.txt')
        self.assertIn('copy /etc/hostname C:/apptest/hostname', log)

    def test_uses_its_own_folder(self):
        result, log = self.put('alpha, claimed 2026-11-17 3:05 p.m. EST')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('mkdir', log)
        self.assertIn('copy /etc/hostname', log)

    def test_refuses_another_runs_folder_and_names_it(self):
        result, log = self.put('beta, claimed 2026-11-17 3:05 p.m. EST')
        self.assertEqual(result.returncode, 1)
        self.assertIn('belongs to another run: beta, claimed 2026-11-17 3:05 p.m. EST (this run is alpha)', result.stderr)
        self.assertNotIn('copy', log)

    def test_refuses_an_unowned_folder_and_shows_its_install_record(self):
        result, log = self.put('?unowned')
        self.assertEqual(result.returncode, 1)
        self.assertIn('has no owner record', result.stderr)
        self.assertIn('Some.App_1.0.0.0_x64__abc preexisting=no', result.stderr)
        self.assertNotIn('copy', log)


class AppTestRestartTests(unittest.TestCase):
    """app_test_restart waits for a new boot time, so a reboot between two checks still counts."""

    APP_TEST = BRIDGE.parent / 'vm/app-test/app-test.sh'

    # Stand-ins for the guest and the clock: the boot time query answers from $BOOTS, one line per
    # call (an empty line is a guest that does not answer), and each date call is 60 seconds later.
    STUBS = r'''
APP_TEST_VM=win11
app_test_ssh() {
    echo "ssh $*" >> "$LOG"
    case "$*" in
        *LastBootUpTime*)
            local line
            line=$(sed -n 1p "$BOOTS"); sed -i 1d "$BOOTS"
            [[ -n "$line" ]] || return 255
            printf '%s\r\n' "$line" ;;
    esac
}
sleep() { :; }
date() { local now=$(( $(cat "$CLOCK") + 60 )); echo "$now" > "$CLOCK"; echo "$now"; }
'''

    def restart(self, boots):
        """Run app_test_restart 1 against boot time answers `boots`; return the result and log."""
        with tempfile.TemporaryDirectory(prefix='app-test-restart-') as scratch:
            log, boot_file, clock = (Path(scratch) / name for name in ('log', 'boots', 'clock'))
            log.touch()
            boot_file.write_text(''.join(f'{boot}\n' for boot in boots))
            clock.write_text('0')
            result = subprocess.run(['bash', '-c', f'source "{self.APP_TEST}"; {self.STUBS}\napp_test_restart 1'],
                                    env=dict(os.environ, LOG=str(log), BOOTS=str(boot_file), CLOCK=str(clock)),
                                    capture_output=True, text=True, timeout=30)
            return result, log.read_text()

    def test_a_reboot_between_two_checks_counts(self):
        # The guest was already back, with a new boot time, at the first check after shutdown.
        result, log = self.restart(['100', '200'])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('shutdown /r', log)

    def test_waits_while_the_guest_is_down_or_still_up(self):
        result, _ = self.restart(['100', '100', '', '', '200'])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_fails_when_the_guest_never_reboots(self):
        result, _ = self.restart(['100'] + ['100'] * 20)
        self.assertEqual(result.returncode, 1)
        self.assertIn('did not restart within 6 minutes', result.stderr)

    def test_does_not_restart_a_guest_that_does_not_answer(self):
        result, log = self.restart([''])
        self.assertEqual(result.returncode, 1)
        self.assertNotIn('shutdown', log)


@NEEDS_WSL
class AppTestPackageTests(unittest.TestCase):
    """install-package.ps1 and remove-packages.ps1 against fake package cmdlets, in the host's pwsh.exe.

    Functions take precedence over cmdlets, so no real package is installed or removed.
    """

    APP_TEST_DIR = BRIDGE.parent / 'vm/app-test'
    PUBLISHER = 'CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US'
    FAKES = r"""
$global:Fake = [System.Collections.ArrayList]@()
function New-Fake($Full, $Deps = @()) {
    $parts = $Full.Split('_')
    $global:Fake.Add([pscustomobject]@{
        PackageFullName = $Full; Name = $parts[0]; Version = $parts[1]; Architecture = $parts[2]
        PackageFamilyName = "$($parts[0])_$($parts[4])"; Publisher = $global:Publisher
        Dependencies = @($Deps | ForEach-Object { [pscustomobject]@{ PackageFullName = $_ } })
    }) | Out-Null
}
function Get-AppxPackage { param($PackageTypeFilter) $global:Fake.ToArray() }
function Remove-AppxPackage {
    [CmdletBinding()] param([Parameter(Position = 0)] $Package)
    $global:Fake.Remove(($global:Fake | Where-Object PackageFullName -eq $Package | Select-Object -First 1))
}
$global:Offers = @{}
function Add-AppxPackage {
    [CmdletBinding()] param($Path, [switch]$ForceApplicationShutdown)
    New-Fake $global:Offers[(Split-Path $Path -Leaf)]
}
"""

    @staticmethod
    def windows(path):
        return subprocess.check_output(['wslpath', '-w', str(path)], text=True).strip()

    def run_pwsh(self, script):
        """Run fakes plus script in pwsh.exe and return its stdout; fail the test on a nonzero exit."""
        if shutil.which('pwsh.exe') is None:
            self.skipTest('needs the Windows host pwsh.exe')
        # Bypass applies to this process only: scripts on the WSL share count as remote and unsigned.
        result = subprocess.run(['pwsh.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                                 '-Command', f"$global:Publisher = '{self.PUBLISHER}'\n" + self.FAKES + script],
                                capture_output=True, text=True, timeout=120)
        output = result.stdout.replace('\r', '')
        self.assertEqual(result.returncode, 0, output + result.stderr)
        return output

    def write_msix(self, path, name, version):
        """A stand-in package: just the manifest identity install-package.ps1 reads."""
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('AppxManifest.xml', (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10">'
                f'<Identity Name="{name}" Publisher="{self.PUBLISHER}" Version="{version}" '
                'ProcessorArchitecture="x64" /></Package>'))

    RUNTIME = {  # file in the NuGet cache: package name, as in Windows App Runtime 1.8
        'Microsoft.WindowsAppRuntime.1.8.msix': 'Microsoft.WindowsAppRuntime.1.8',
        'Microsoft.WindowsAppRuntime.DDLM.1.8.msix': 'Microsoft.WinAppRuntime.DDLM.8000.770.0.0-x6',
        'Microsoft.WindowsAppRuntime.Main.1.8.msix': 'MicrosoftCorporationII.WinAppRuntime.Main.1.8',
        'Microsoft.WindowsAppRuntime.Singleton.1.8.msix': 'MicrosoftCorporationII.WinAppRuntime.Singleton',
    }

    def install_runtime(self, directory, guest_packages):
        """Offer the 770 runtime to a guest holding guest_packages; return (output, recorded names)."""
        deps = Path(directory) / 'deps'
        deps.mkdir()
        record = Path(directory) / 'installed.txt'
        offers = []
        for file, name in self.RUNTIME.items():
            self.write_msix(deps / file, name, '8000.770.0.0')
            offers.append(f"$global:Offers['{file}'] = '{name}_8000.770.0.0_x64__8wekyb3d8bbwe'")
        guest = [f"New-Fake '{full}'" for full in guest_packages]
        output = self.run_pwsh('\n'.join(guest + offers) + f"""
& '{self.windows(self.APP_TEST_DIR / 'install-package.ps1')}' -Deps '{self.windows(deps)}' -Record '{self.windows(record)}'
""")
        recorded = record.read_text().splitlines() if record.exists() else []
        return output, recorded

    def test_a_newer_guest_framework_keeps_back_the_whole_older_runtime(self):
        """Store-updated guests: nothing from the older release is installed or recorded."""
        with tempfile.TemporaryDirectory(prefix='install-package-') as directory:
            output, recorded = self.install_runtime(
                directory, ['Microsoft.WindowsAppRuntime.1.8_8000.994.0.0_x64__8wekyb3d8bbwe'])
            self.assertIn('kept installed 8000.994.0.0: Microsoft.WindowsAppRuntime.1.8 (offered 8000.770.0.0)', output)
            for file in ('DDLM', 'Main', 'Singleton'):
                self.assertIn(f'skipped Microsoft.WindowsAppRuntime.{file}.1.8.msix', output)
            self.assertEqual(recorded, [])

    def test_runtime_packages_are_kept_individually_when_newer(self):
        """Without a newer framework, each package is still skipped only if the guest's copy is newer."""
        with tempfile.TemporaryDirectory(prefix='install-package-') as directory:
            output, recorded = self.install_runtime(
                directory, ['MicrosoftCorporationII.WinAppRuntime.Singleton_8000.994.0.0_x64__8wekyb3d8bbwe'])
            self.assertIn('kept installed 8000.994.0.0: MicrosoftCorporationII.WinAppRuntime.Singleton', output)
            self.assertEqual(sorted(recorded), sorted(
                f'{name}_8000.770.0.0_x64__8wekyb3d8bbwe preexisting=no' for name in (
                    'Microsoft.WindowsAppRuntime.1.8', 'Microsoft.WinAppRuntime.DDLM.8000.770.0.0-x6',
                    'MicrosoftCorporationII.WinAppRuntime.Main.1.8')))

    def test_an_update_over_the_guests_own_package_is_recorded_as_preexisting(self):
        with tempfile.TemporaryDirectory(prefix='install-package-') as directory:
            _, recorded = self.install_runtime(
                directory, ['MicrosoftCorporationII.WinAppRuntime.Main.1.8_8000.600.0.0_x64__8wekyb3d8bbwe'])
            self.assertIn('MicrosoftCorporationII.WinAppRuntime.Main.1.8_8000.770.0.0_x64__8wekyb3d8bbwe '
                          'preexisting=yes', recorded)

    def remove_with_guest(self, directory, record_lines, guest_packages):
        """Run remove-packages.ps1 over record_lines with guest_packages installed; return (output, left)."""
        record = Path(directory) / 'installed.txt'
        record.write_text('\n'.join(record_lines) + '\n')
        guest = '\n'.join(f"New-Fake '{full}'" for full in guest_packages)
        output = self.run_pwsh(guest + f"""
& '{self.windows(self.APP_TEST_DIR / 'remove-packages.ps1')}' -Record '{self.windows(record)}'
'left: ' + (($global:Fake | ForEach-Object PackageFullName) -join ' ')
""")
        return output, output.split('left: ', 1)[1].split()

    def test_the_guests_own_newer_version_is_kept_unless_the_family_was_ours(self):
        """Old records (no preexisting field) and preexisting=yes remove only the exact recorded version."""
        main = 'MicrosoftCorporationII.WinAppRuntime.Main.1.8_8000.{}.0.0_x64__8wekyb3d8bbwe'
        for record_line in (main.format(770), f'{main.format(770)} preexisting=yes'):
            with self.subTest(record=record_line), tempfile.TemporaryDirectory(prefix='remove-packages-') as directory:
                output, left = self.remove_with_guest(directory, [record_line], [main.format(994)])
                self.assertIn('kept MicrosoftCorporationII.WinAppRuntime.Main.1.8 8000.994.0.0: not ours', output)
                self.assertEqual(left, [main.format(994)])
        with tempfile.TemporaryDirectory(prefix='remove-packages-') as directory:
            output, left = self.remove_with_guest(directory, [main.format(770)], [main.format(770)])
            self.assertIn(f'removed: {main.format(770)}', output)
            self.assertEqual(left, [])

    def test_updated_packages_are_removed_and_frameworks_in_use_are_kept(self):
        framework = 'Microsoft.WindowsAppRuntime.1.8_8000.{}.0.0_x64__8wekyb3d8bbwe'
        main = 'MicrosoftCorporationII.WinAppRuntime.Main.1.8_8000.{}.0.0_x64__8wekyb3d8bbwe'
        app = 'Example.TestApp_1.0.0.9_x64__abcdefghijklm'
        x86_framework = 'Microsoft.WindowsAppRuntime.1.8_8000.770.0.0_x86__8wekyb3d8bbwe'
        with tempfile.TemporaryDirectory(prefix='remove-packages-') as directory:
            # The test recorded the 770 runtime and the app; the Store then updated the runtime to 994.
            record = Path(directory) / 'installed.txt'
            record.write_text('\n'.join(f'{name} preexisting=no' for name in (
                framework.format(770), main.format(770), app)) + '\n')
            output = self.run_pwsh(f"""
New-Fake '{framework.format(994)}'
New-Fake '{x86_framework}'
New-Fake '{main.format(994)}' @('{framework.format(994)}')
New-Fake '{app}' @('{framework.format(994)}')
New-Fake 'Microsoft.DesktopAppInstaller_1.27.0.0_x64__8wekyb3d8bbwe' @('{framework.format(994)}')
& '{self.windows(self.APP_TEST_DIR / 'remove-packages.ps1')}' -Record '{self.windows(record)}'
'left: ' + (($global:Fake | ForEach-Object PackageFullName) -join ' ')
""")
            self.assertIn(f'removed: {app}', output)
            self.assertIn(f'removed: {main.format(994)}', output)
            self.assertIn(f'kept {framework.format(994)}, in use by Microsoft.DesktopAppInstaller', output)
            left = output.split('left: ', 1)[1]
            self.assertIn(framework.format(994), left)
            self.assertIn(x86_framework, left)
            self.assertNotIn(main.format(994), left)
            self.assertFalse(record.exists())


@NEEDS_WSL
class AppTestLanguageNeutralTests(unittest.TestCase):
    """The app-test helpers work in any guest display language, in the host's Windows PowerShell 5.1,
    which the guests run. Nothing here opens a window, takes focus or changes the host's settings:
    functions are loaded from the scripts' syntax trees, and guest-language.ps1 runs against fakes."""

    APP_TEST_DIR = BRIDGE.parent / 'vm/app-test'

    windows = staticmethod(AppTestPackageTests.windows)

    def run_powershell(self, script):
        """Run script in powershell.exe (5.1) and return its stdout; fail the test on a nonzero exit."""
        if shutil.which('powershell.exe') is None:
            self.skipTest('needs the Windows host powershell.exe')
        # From a file, not stdin: stdin input ends multi-line constructs such as here-strings early.
        # UTF-8 with a byte order mark, which Windows PowerShell 5.1 needs to read it as UTF-8.
        with tempfile.TemporaryDirectory(prefix='app-test-ps-') as directory:
            path = Path(directory) / 'test.ps1'
            path.write_text(script, encoding='utf-8-sig')
            result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                                     '-File', self.windows(path)], capture_output=True, text=True, timeout=120)
        output = result.stdout.replace('\r', '')
        self.assertEqual(result.returncode, 0, output + result.stderr)
        return output

    def load_function(self, script, name):
        """PowerShell that defines one function from script, without running the script itself."""
        return (f"$ast = [System.Management.Automation.Language.Parser]::ParseFile('{self.windows(script)}', [ref]$null, [ref]$null)\n"
                f"$fn = $ast.Find({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq '{name}' }}, $true)\n"
                "Invoke-Expression $fn.Extent.Text\n")

    def test_transcript_output_is_found_by_markers_not_by_english_header_labels(self):
        """A German transcript's header and footer drop out; the script's output and errors stay."""
        transcript = '\n'.join([
            '**********************',
            'Windows PowerShell-Transkriptstart',
            'Startzeit: 20261125192311',
            'Benutzername: WINDOWS\\Docker',
            'Computer: WINDOWS (Microsoft Windows NT 10.0.26200.0)',
            '**********************',
            'apptest-output-begin-apptest-1',
            'captured: 01-home-dark.png',
            'PS>TerminatingError(): "Fehler"',
            'ERROR: Fehler',
            'apptest-output-end-apptest-1',
            '**********************',
            'Windows PowerShell-Transkriptende',
            'Endzeit: 20261125192320',
            '**********************',
        ])
        output = self.run_powershell(
            self.load_function(self.APP_TEST_DIR / 'run-interactive.ps1', 'Select-TranscriptOutput') +
            f"$lines = @'\n{transcript}\n'@ -split \"`n\"\n"
            "Select-TranscriptOutput $lines 'apptest-output-begin-apptest-1' 'apptest-output-end-apptest-1'\n"
            "'---'\n"
            "Select-TranscriptOutput ($lines | Select-Object -First 9) 'apptest-output-begin-apptest-1' 'apptest-output-end-apptest-1'\n")
        complete, cut_off = output.split('---\n')
        self.assertEqual(complete.splitlines(), ['captured: 01-home-dark.png', 'ERROR: Fehler'])
        self.assertEqual(cut_off.splitlines(), ['captured: 01-home-dark.png'])

    def test_menu_and_combo_choices_take_exactly_one_kind_of_key(self):
        """A name, command ID or position: one of them, so a language-neutral call cannot silently match by text."""
        ui_lib = self.APP_TEST_DIR / 'ui-lib.ps1'
        output = self.run_powershell(
            self.load_function(ui_lib, 'Invoke-MenuItem') + self.load_function(ui_lib, 'Select-ComboOption') + """
foreach ($call in { Invoke-MenuItem }, { Invoke-MenuItem 'Quit' -Id 5 }, { Invoke-MenuItem -Id 5 -Position 1 },
                  { Select-ComboOption $null }, { Select-ComboOption $null 'Dark' -Index 1 }) {
    try { & $call; 'accepted' } catch { "$_" }
}
""")
        self.assertEqual(output.splitlines(), ['Invoke-MenuItem: pass exactly one of a name, -Id or -Position'] * 3 +
                         ['Select-ComboOption: pass either a text match or -Index'] * 2)

    # Every cmdlet guest-language.ps1 may call to change settings, faked so the host's own are never touched.
    LANGUAGE_FAKES = r"""
$global:Calls = [System.Collections.ArrayList]@()
function Get-InstalledLanguage { ,[System.Collections.Generic.List[object]]@(@('en-US', 'de-DE', 'ja-JP', 'zh-CN') | ForEach-Object { [pscustomobject]@{ LanguageId = $_ } }) }
function New-WinUserLanguageList($Language) {
    $tips = [System.Collections.Generic.List[string]]@('default-tip-' + $Language)
    ,[System.Collections.Generic.List[object]]@([pscustomobject]@{ LanguageTag = $Language; InputMethodTips = $tips })
}
function Set-WinUserLanguageList($LanguageList, [switch]$Force) { $global:Calls.Add("list $($LanguageList[0].LanguageTag) $($LanguageList[0].InputMethodTips -join ',')") | Out-Null }
function Set-WinUILanguageOverride($Language) { $global:Calls.Add("display $Language") | Out-Null }
function Set-WinDefaultInputMethodOverride($InputTip) { $global:Calls.Add("input $InputTip") | Out-Null }
function Set-WinHomeLocation($GeoId) { $global:Calls.Add("home $GeoId") | Out-Null }
function Set-Culture($CultureInfo) { $global:Calls.Add("format $CultureInfo") | Out-Null }
function Show-LanguageSettings { }
"""
    FAKED = {'Set-WinUserLanguageList', 'Set-WinUILanguageOverride', 'Set-WinDefaultInputMethodOverride',
             'Set-WinHomeLocation', 'Set-Culture'}

    def switch_language(self, arguments):
        """Run guest-language.ps1 with arguments against the fakes; return the settings it changed, in order."""
        script = self.APP_TEST_DIR / 'guest-language.ps1'
        # Refuse to run if the script calls a setter the fakes do not cover: it would change this PC.
        setters = set(re.findall(r'\b(Set-Win\w+|Set-Culture|Set-ItemProperty|Copy-UserInternationalSettingsToSystem)\b',
                                 script.read_text()))
        self.assertLessEqual(setters, self.FAKED, 'guest-language.ps1 calls a setter the test does not fake')
        # Show-LanguageSettings is redefined by the script, so the fakes are loaded into its functions'
        # scope by running the script's body in this one, with its own Show-LanguageSettings removed.
        output = self.run_powershell(self.LANGUAGE_FAKES + f"""
$body = (Get-Content -Raw '{self.windows(script)}') -replace '(?s)function Show-LanguageSettings \\{{.*?\\n\\}}', ''
$block = [scriptblock]::Create($body)
try {{ & $block {arguments} }} catch {{ 'refused: ' + $_ }}
'calls: ' + ($global:Calls -join '; ')
""")
        return output

    def test_an_ime_language_gets_one_plain_keyboard_and_its_home_location(self):
        output = self.switch_language('-Language zh-CN')
        self.assertIn('calls: list zh-CN 0804:00000409; display zh-CN; input 0804:00000409; home 45; format zh-CN', output)

    def test_japanese_keeps_its_ime_since_windows_has_no_plain_japanese_keyboard(self):
        output = self.switch_language('-Language ja-JP')
        self.assertIn('calls: list ja-JP default-tip-ja-JP; display ja-JP; input default-tip-ja-JP; home 122; format ja-JP', output)

    def test_other_languages_keep_their_default_keyboard_and_en_us_restores(self):
        self.assertIn('calls: list de-DE default-tip-de-DE; display de-DE; input default-tip-de-DE; home 94; format de-DE',
                      self.switch_language('-Language de-DE'))
        self.assertIn('calls: list en-US default-tip-en-US; display en-US; input default-tip-en-US; home 244; format en-US',
                      self.switch_language('-Language en-US'))

    def test_a_language_without_its_pack_is_refused_before_anything_changes(self):
        output = self.switch_language('-Language fr-FR')
        self.assertIn('refused: The fr-FR language pack is not installed', output)
        self.assertIn('calls: \n', output)


class StageCleanupTests(unittest.TestCase):
    """Stage deletion retries the transient ENOMEM, reports what it cannot remove, and prunes old stages."""

    ENOMEM = OSError(errno.ENOMEM, 'Cannot allocate memory')

    def setUp(self):
        patcher = mock.patch.object(stage_cleanup, 'RETRY_DELAY_SECONDS', 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_retries_enomem_until_the_delete_succeeds(self):
        with mock.patch.object(stage_cleanup.shutil, 'rmtree', side_effect=[self.ENOMEM, None]) as rmtree:
            self.assertTrue(stage_cleanup.remove_stage(Path('/stage')))
        self.assertEqual(rmtree.call_count, 2)

    def test_reports_a_stage_that_keeps_failing(self):
        with mock.patch.object(stage_cleanup.shutil, 'rmtree', side_effect=self.ENOMEM) as rmtree, \
                mock.patch('sys.stderr', new_callable=io.StringIO) as stderr:
            self.assertFalse(stage_cleanup.remove_stage(Path('/stage')))
        self.assertEqual(rmtree.call_count, stage_cleanup.REMOVE_ATTEMPTS)
        self.assertIn('stage not removed (Cannot allocate memory): /stage; delete it later', stderr.getvalue())

    def test_does_not_retry_other_errors(self):
        denied = OSError(errno.EACCES, 'Permission denied')
        with mock.patch.object(stage_cleanup.shutil, 'rmtree', side_effect=denied) as rmtree, \
                mock.patch('sys.stderr', new_callable=io.StringIO):
            self.assertFalse(stage_cleanup.remove_stage(Path('/stage')))
        self.assertEqual(rmtree.call_count, 1)

    def test_prunes_only_old_folders_named_like_a_stage(self):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-prune-') as directory:
            parent = Path(directory)
            now = time.time()
            two_days_ago = now - 2 * 24 * 60 * 60

            def folder(name, age_from=two_days_ago, with_log=None):
                """Create a folder holding build.log, both dated age_from (or the log dated with_log)."""
                path = parent / name
                path.mkdir()
                log = path / 'build.log'
                log.write_text('log')
                os.utime(log, (with_log or age_from,) * 2)
                os.utime(path, (age_from,) * 2)
                return path

            old = folder('immich-drive-htm0wm1g')
            fresh = folder('immich-drive-abcd1234', age_from=now)
            still_logging = folder('repilot-zz9_8x7w', with_log=now)
            not_a_stage = folder('keep-me')
            (parent / 'loose-file-12345678').write_text('file')

            removed = stage_cleanup.prune_old_stages(parent, now=now)

            self.assertEqual(removed, [old])
            self.assertFalse(old.exists())
            for kept in (fresh, still_logging, not_a_stage, parent / 'loose-file-12345678'):
                self.assertTrue(kept.exists(), kept)


class BuildOutputRetentionTests(unittest.TestCase):
    """Old .artifacts/windows-build runs are pruned, except ones still reusable or still running."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='windows-bridge-retention-')
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name)
        self.root = build_output.builds_root(self.repo)
        self.root.mkdir(parents=True)
        self.now = time.time()

    def build(self, day, result=None, age_days=2):
        """Create a build folder dated December `day`, with an optional result.json, aged `age_days`."""
        folder = self.root / f'202612{day:02d}T120000Z-{day:08x}'
        folder.mkdir()
        if result is not None:
            (folder / 'result.json').write_text(json.dumps(result))
        stamp = self.now - age_days * 24 * 60 * 60
        for path in [*folder.iterdir(), folder]:
            os.utime(path, (stamp, stamp))
        return folder

    def test_keeps_the_newest_builds_and_removes_the_rest_oldest_first(self):
        failed = {'success': False}
        builds = [self.build(day, failed) for day in range(1, 8)]

        removed = build_output.prune_old_builds(self.repo, keep=4, now=self.now)

        self.assertEqual(removed, builds[:3])
        self.assertEqual(sorted(self.root.iterdir()), builds[3:])

    def test_keeps_the_newest_reusable_dev_build_of_each_family_however_old(self):
        x64 = self.build(1, {'success': True, 'dev': True, 'platform': 'x64'})
        older_x64 = self.build(2, {'success': True, 'dev': True, 'platform': 'x64'})
        store = self.build(3, {'success': True, 'dev': True, 'platform': 'x64', 'store_identity': True})
        not_dev = self.build(4, {'success': True, 'dev': False, 'platform': 'ARM64'})
        newer = [self.build(day, {'success': False}) for day in range(5, 7)]

        removed = build_output.prune_old_builds(self.repo, keep=2, now=self.now)

        self.assertEqual(removed, [x64, not_dev])
        for kept in (older_x64, store, *newer):
            self.assertTrue(kept.exists(), kept)
        self.assertEqual(build_output.latest_dev_package(self.repo, 'x64'), older_x64)
        self.assertEqual(build_output.latest_dev_package(self.repo, 'x64', True), store)

    def test_leaves_unfinished_recent_builds_and_foreign_entries_alone(self):
        running = self.build(1, result=None, age_days=0)
        abandoned = self.build(2, result=None, age_days=3)
        foreign = self.root / '20261021T231556Z-79d9bbda-package'
        foreign.mkdir()
        (self.root / 'laptop-delivery.json').write_text('{}')
        newest = self.build(3, {'success': True})

        removed = build_output.prune_old_builds(self.repo, keep=1, now=self.now)

        self.assertEqual(removed, [abandoned])
        for kept in (running, foreign, self.root / 'laptop-delivery.json', newest):
            self.assertTrue(kept.exists(), kept)

    def test_a_missing_build_folder_prunes_nothing(self):
        self.assertEqual(build_output.prune_old_builds(self.repo / 'elsewhere', now=self.now), [])

    def test_create_counts_the_new_run_among_the_kept_builds(self):
        builds = [self.build(day, {'success': False}) for day in range(1, 6)]

        with contextlib.redirect_stdout(io.StringIO()) as printed:
            output = build_output.create_build_output(self.repo)

        self.assertTrue(output.is_dir())
        self.assertRegex(output.name, build_output.BUILD_NAME)
        kept = sorted(self.root.iterdir())
        self.assertEqual(kept, [*builds[-(build_output.KEEP_RECENT_BUILDS - 1):], output])
        self.assertIn('Removed old build output:', printed.getvalue())


class StagedPackagesTests(unittest.TestCase):
    """Named deliverables (LAYOUT-12) come back from the stage into the repository's .artifacts/packages."""

    @staticmethod
    def write(root, files):
        """Create each relative path in `files` under root, holding the given text."""
        for relative, text in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def test_merges_overwriting_same_names_and_keeping_the_rest(self):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-packages-') as directory:
            stage, repo = Path(directory) / 'stage', Path(directory) / 'repo'
            self.write(stage, {'.artifacts/packages/2.2.0/App-2.2.0-win-x64.msix': 'new',
                               '.artifacts/packages/2.2.0/App-2.2.0-win-arm64.msix': 'new arm'})
            self.write(repo, {'.artifacts/packages/2.2.0/App-2.2.0-win-x64.msix': 'old',
                              '.artifacts/packages/2.1.0/App-2.1.0-win-x64.msix': 'older version'})

            merged = staged_packages.merge_staged_packages(stage, repo)

            packages = repo / '.artifacts/packages'
            self.assertEqual(merged, [packages / '2.2.0/App-2.2.0-win-arm64.msix', packages / '2.2.0/App-2.2.0-win-x64.msix'])
            self.assertEqual((packages / '2.2.0/App-2.2.0-win-x64.msix').read_text(), 'new')
            self.assertEqual((packages / '2.1.0/App-2.1.0-win-x64.msix').read_text(), 'older version')

    def test_no_packages_folder_is_a_no_op(self):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-packages-') as directory:
            stage, repo = Path(directory) / 'stage', Path(directory) / 'repo'
            stage.mkdir()
            repo.mkdir()
            self.assertEqual(staged_packages.merge_staged_packages(stage, repo), [])
            self.assertFalse((repo / '.artifacts').exists())

    def test_vm_merges_only_a_successful_build_and_drops_the_downloaded_copy(self):
        for succeeded in (True, False):
            with self.subTest(succeeded=succeeded), tempfile.TemporaryDirectory(prefix='windows-bridge-packages-') as directory:
                output, repo = Path(directory) / 'output', Path(directory) / 'repo'
                self.write(output, {'source/.artifacts/packages/2.2.0/App-2.2.0-win-x64.msix': 'new'})
                repo.mkdir()

                vm_transport._merge_packages(output, repo, succeeded=succeeded)

                self.assertEqual((repo / '.artifacts/packages/2.2.0/App-2.2.0-win-x64.msix').exists(), succeeded)
                self.assertFalse((output / 'source').exists())


class VmTransportChoiceTests(unittest.TestCase):
    """--vm or WINDOWS_BUILD_VM chooses the VM transport, even with host build tools present."""

    def choose(self, requested, env_vm=None, available=False):
        """forced_vm_host(requested) with WINDOWS_BUILD_VM set to env_vm (None: unset), on a machine set up or not."""
        env = {key: value for key, value in os.environ.items() if key != 'WINDOWS_BUILD_VM'}
        if env_vm:
            env['WINDOWS_BUILD_VM'] = env_vm
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(vm_copies, 'available', return_value=available):
            return vm_transport.forced_vm_host(requested)

    def test_the_environment_variable_forces_its_destination(self):
        self.assertEqual(self.choose(False, env_vm='other-vm'), 'other-vm')

    def test_the_flag_uses_a_copy_of_win11(self):
        self.assertEqual(self.choose(True, available=True), 'win11')

    def test_the_flag_without_the_vms_says_what_is_missing(self):
        with self.assertRaisesRegex(RuntimeError, '--vm needs the test VMs set up'):
            self.choose(True)

    def test_neither_leaves_the_usual_choice(self):
        self.assertIsNone(self.choose(False, available=True))

    def test_the_bridge_builds_in_the_vm_although_pwsh_is_on_the_path(self):
        spec = importlib.util.spec_from_file_location('windows_build', BRIDGE)
        bridge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bridge)
        with tempfile.TemporaryDirectory(prefix='windows-bridge-choice-') as directory:
            repo = Path(directory)
            (repo / 'Lib').mkdir()
            (repo / 'Lib/Lib.csproj').write_text('<Project />')
            (repo / 'windows-build.json').write_text(json.dumps({'project': 'Lib/Lib.csproj'}))
            argv = ['windows-build.py', '--repo', str(repo), '--build-only']
            with mock.patch.object(sys, 'argv', argv), \
                    mock.patch.dict(os.environ, {'WINDOWS_BUILD_VM': 'win11'}), \
                    mock.patch.object(bridge.shutil, 'which', return_value='/mnt/c/pwsh.exe'), \
                    mock.patch.object(bridge.vm_transport, 'run', return_value=0) as run:
                self.assertEqual(bridge.main(), 0)
            run.assert_called_once()


class TemporaryCopyTests(unittest.TestCase):
    """vm_copies.py: which copy a run gets, when it waits, and when copies are kept or deleted."""

    def setUp(self):
        cache = tempfile.TemporaryDirectory(prefix='vm-copies-')
        self.addCleanup(cache.cleanup)
        self.calls = []
        self.clock = 1000.0
        self.create_code = 0
        self.on_sleep = lambda: None
        for patcher in (
                mock.patch.dict(os.environ, XDG_CACHE_HOME=cache.name),
                mock.patch.object(vm_copies, '_remote', side_effect=self.remote),
                mock.patch.object(vm_copies, 'start_keeper'),
                mock.patch.object(vm_copies, '_answers', side_effect=lambda copy: self.answers),
                mock.patch.object(vm_copies.time, 'monotonic', side_effect=lambda: self.clock),
                mock.patch.object(vm_copies.time, 'time', side_effect=lambda: self.clock),
                mock.patch.object(vm_copies.time, 'sleep', side_effect=self.sleep)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.answers = True

    def remote(self, command, copy, **settings):
        self.calls.append((command, copy))
        code = self.create_code if command == 'session-start' else 0
        return subprocess.CompletedProcess([], code, 'no room' if code else '', '')

    def sleep(self, seconds):
        self.clock += seconds
        self.on_sleep()

    def acquire(self, **options):
        with contextlib.redirect_stdout(io.StringIO()):
            return vm_copies.acquire_build_vm('next', **options)

    def hold(self, target, note='/development/app'):
        handle = build_lock.acquire(target, note)
        self.addCleanup(handle.close)
        return handle

    def claim(self, system='win11'):
        """Take a copy for a test session and keep it until the test ends."""
        lease = vm_copies.claim_slot('app-test (owner me)', system)
        self.addCleanup(lease.release)
        return lease

    def created(self):
        return [copy for command, copy in self.calls if command == 'session-start']

    def test_each_build_gets_its_own_copy_and_a_fourth_waits(self):
        leases = [self.acquire() for _ in range(3)]
        self.assertEqual([lease.host for lease in leases], ['win11-copy1', 'win11-copy2', 'win11-copy3'])
        with self.assertRaisesRegex(build_lock.BuildLockBusy, 'all are in use'):
            self.acquire(no_wait=True)
        self.on_sleep = lambda: leases[1].release() if self.clock >= 1500 else None
        fourth = self.acquire()
        self.assertEqual(fourth.host, 'win11-copy2')
        for lease in (*leases, fourth):
            lease.release()

    def test_release_deletes_once_and_frees_the_lock(self):
        lease = self.acquire()
        self.calls.clear()
        lease.release()
        lease.release()
        self.assertEqual(self.calls, [('session-end', 'win11-copy1')])
        self.assertIsNone(build_lock.current_holder('vm-win11-copy1'))

    def test_a_next_build_uses_the_copy_the_last_one_left_running(self):
        self.acquire().release(keep_running=True)
        self.calls.clear()
        self.clock += vm_copies.KEEP_SECONDS - 1
        lease = self.acquire()
        self.assertEqual((lease.host, self.calls), ('win11-copy1', []))
        # In use again, so nothing keeps it running if this build is killed.
        self.assertIsNone(vm_copies._read_keep_note('win11-copy1'))
        lease.release()

    def test_a_kept_copy_past_its_time_or_not_answering_is_replaced(self):
        for late, answers in ((True, True), (False, False)):
            with self.subTest(late=late):
                self.answers = True
                self.acquire().release(keep_running=True)
                self.calls.clear()
                self.clock += vm_copies.KEEP_SECONDS if late else 1
                self.answers = answers
                self.on_sleep = lambda: setattr(self, 'answers', True)
                self.acquire().release()
                self.assertEqual(self.created(), ['win11-copy1'])

    def test_an_old_copy_is_not_kept_however_often_it_was_used_again(self):
        lease = self.acquire()
        while self.clock < 1000 + vm_copies.KEEP_MAX_AGE_SECONDS:
            lease.release(keep_running=True)
            self.clock += 500
            lease = self.acquire()
        self.calls.clear()
        self.clock += 500
        lease.release(keep_running=True)
        self.assertIn(('session-end', lease.host), self.calls)

    def test_a_test_session_never_gets_a_used_copy_and_takes_kept_ones_last(self):
        self.acquire().release(keep_running=True)
        self.assertEqual(self.claim().host, 'win11-copy2')
        self.hold('vm-win11-copy3')
        self.calls.clear()
        self.assertEqual(self.claim().host, 'win11-copy1')
        self.assertEqual(self.calls, [('session-end', 'win11-copy1')])

    def test_win10_copies_are_separate(self):
        for copy in vm_copies.COPIES['win11']:
            self.hold(f'vm-{copy}')
        self.assertEqual(self.claim('win10').host, 'win10-copy1')

    def test_making_room_deletes_one_kept_copy_and_never_a_used_one(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.hold('vm-win11-copy2')
            self.assertFalse(vm_copies.drop_idle())
            self.acquire().release(keep_running=True)
            self.calls.clear()
            self.assertTrue(vm_copies.drop_idle())
        self.assertEqual(self.calls, [('session-end', 'win11-copy1')])

    def test_without_room_a_build_waits_and_frees_the_copys_lock_meanwhile(self):
        self.create_code = vm_copies.NO_ROOM

        def later():
            self.assertIsNone(build_lock.current_holder('vm-win11-copy1'))
            if self.clock >= 1090:
                self.create_code = 0

        self.on_sleep = later
        self.acquire().release()
        self.assertGreater(len(self.created()), 1)

    def test_a_copy_that_cannot_be_made_fails_the_build(self):
        self.create_code = 1
        with self.assertRaisesRegex(RuntimeError, 'No Windows VM for this build'):
            self.acquire()
        self.assertEqual(self.created(), ['win11-copy1'])
        self.assertIsNone(build_lock.current_holder('vm-win11-copy1'))

    def test_a_server_that_does_not_answer_is_not_reported_as_copies_in_use(self):
        with mock.patch.object(vm_copies, 'delete_copy', return_value=False), \
                self.assertRaisesRegex(vm_copies.CopyUnavailable, 'could not confirm'):
            vm_copies.claim_slot('next')
        self.assertIsNone(build_lock.current_holder('vm-win11-copy1'))

    def test_a_vm_the_caller_named_is_never_deleted(self):
        vm_copies.Lease('win11-copy1', build_lock.acquire('vm-win11-copy1', 'app')).release()
        self.assertEqual(self.calls, [])

    def test_the_keeper_deletes_only_after_the_holder_is_gone(self):
        held = self.hold('vm-win11-copy1', 'killed-job')
        with mock.patch.object(build_lock.time, 'sleep', side_effect=lambda _: (self.assertEqual(self.calls, []), held.close())), \
                contextlib.redirect_stdout(io.StringIO()):
            vm_copies.run_keeper('win11-copy1')
        self.assertEqual(self.calls, [('session-end', 'win11-copy1')])

    def test_the_keeper_leaves_a_kept_copy_alone_until_its_time_is_up(self):
        self.acquire().release(keep_running=True)
        self.calls.clear()
        start = self.clock

        def still_free():
            self.assertIsNone(build_lock.current_holder('vm-win11-copy1'))
            self.assertEqual(self.calls, [])

        self.on_sleep = still_free
        vm_copies.run_keeper('win11-copy1')
        self.assertGreaterEqual(self.clock - start, vm_copies.KEEP_SECONDS)
        self.assertEqual(self.calls, [('session-end', 'win11-copy1')])


class CopyServerGuardTests(unittest.TestCase):
    """vm/copy-server.sh deletes a VM only when its number, name and marker are all this tool's."""

    SCRIPT = BRIDGE.parent / 'vm/copy-server.sh'
    MARKER = 'windows-build-tools-temporary'

    def run_script(self, arguments, vms, clone_failures=0):
        """Run the script against a stand-in qm and these VMs, {number: {setting: value}}.

        clone_failures: how often qm clone first fails because Proxmox has the storage locked.
        Returns the exit code and the qm commands that change a VM.
        """
        with tempfile.TemporaryDirectory(prefix='copy-server-') as directory:
            root = Path(directory)
            log = root / 'log'
            log.touch()
            for number, settings in vms.items():
                (root / f'{number}.conf').write_text(''.join(f'{key}: {value}\n' for key, value in settings.items()))
            (root / 'qm').write_text(f'#!/bin/bash\n[ "$1" = config ] && exec cat {root}/$2.conf\n'
                                     f'[ "$1" = status ] && {{ echo "status: stopped"; exit; }}\n[ "$1" = list ] && exit\necho "$1 $2" >> {log}\n'
                                     f'[ "$1" = clone ] && [ "$(grep -c clone {log})" -le {clone_failures} ] && '
                                     """{ echo "can't lock file 'x' - got timeout" >&2; exit 1; }\nexit 0\n""")
            for tool in ('systemctl', 'systemd-run', 'sleep'):
                (root / tool).write_text('#!/bin/bash\n')
            (root / 'df').write_text('#!/bin/bash\necho 500G\n')
            for tool in ('qm', 'systemctl', 'systemd-run', 'sleep', 'df'):
                (root / tool).chmod(0o755)
            script = root / 'copy-server.sh'
            # Only the VMs' configuration files and the script's own copy are found by path.
            script.write_text(self.SCRIPT.read_text().replace('/etc/pve/qemu-server/', f'{root}/')
                              .replace('STATE_DIR=/run/windows-build-tools', f'STATE_DIR={root}/state'))
            result = subprocess.run(['bash', str(script), *arguments], capture_output=True, text=True,
                                    env=dict(os.environ, PATH=f'{root}:{os.environ["PATH"]}'))
            return result.returncode, log.read_text().split('\n')[:-1]

    def delete(self, arguments, name='win11-copy1', description=f'{MARKER} token=5', **settings):
        return self.run_script(['delete', *arguments], {122: dict(name=name, description=description, **settings)})

    def test_deletes_its_own_copy(self):
        self.assertEqual(self.delete(['win11-copy1']), (0, ['stop 122', 'destroy 122']))

    def test_refuses_every_other_name(self):
        for name in ('win11', 'win10', '110', 'linux', 'win11-update', 'win11-copy4'):
            with self.subTest(name):
                self.assertEqual(self.delete([name]), (2, []))

    def test_refuses_a_vm_that_is_not_its_own(self):
        self.assertEqual(self.delete(['win11-copy1'], name='somebody-elses'), (1, []))
        self.assertEqual(self.delete(['win11-copy1'], description='a real server'), (1, []))
        self.assertEqual(self.delete(['win11-copy1'], template='1'), (1, []))

    def test_an_old_time_limit_leaves_a_newer_copy_alone(self):
        self.assertEqual(self.delete(['win11-copy1', '4']), (0, []))
        self.assertEqual(self.delete(['win11-copy1', '5']), (0, ['stop 122', 'destroy 122']))

    def test_creating_a_copy_waits_while_the_server_copies_a_whole_disk(self):
        ours = {'name': 'win11', 'description': f'{self.MARKER} template', 'template': '1', 'memory': '1'}
        create = ['create', 'win11-copy1', '5', '60', '-9999999', '0']
        self.assertEqual(self.run_script(create, {110: ours}, clone_failures=2),
                         (0, ['clone 110', 'clone 110', 'clone 110', 'set 122']))

    def swap(self, template=None, state='ready'):
        """Swap in a win11 update in this state over this template (None: there is none)."""
        vms = {120: {'name': 'win11-update', 'description': f'{self.MARKER} update of the win11 template, {state}'}}
        if template:
            vms[110] = template
        return self.run_script(['update-swap', 'win11'], vms)

    def test_a_swap_replaces_only_this_tools_template(self):
        ours = {'name': 'win11', 'description': f'{self.MARKER} template', 'template': '1'}
        finished = ['clone 120', 'template 110', 'destroy 120']
        self.assertEqual(self.swap(ours), (0, ['destroy 110', *finished]))
        self.assertEqual(self.swap(None), (0, finished))
        self.assertEqual(self.swap({'name': 'win11'}), (1, []))

    def test_an_unfinished_update_is_never_swapped_in(self):
        self.assertEqual(self.swap(None, state='in progress'), (1, []))

    def test_the_last_copy_of_a_system_cannot_be_discarded(self):
        update = {120: {'name': 'win11-update', 'description': f'{self.MARKER} update, ready'}}
        self.assertEqual(self.run_script(['update-delete', 'win11'], update), (1, []))


class StandInSigningTests(unittest.TestCase):
    """A VM build is signed with a throwaway key, then here with the real one (stand_in_signing.py)."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='windows-bridge-stand-in-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        # The "real" key is a fixture made the same way: no test opens the shared dev keys.
        seed = self.root / 'seed.pem'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', str(self.root / 'seed.key'),
                        '-out', str(seed), '-days', '2', '-subj', '/CN=C21E6CEF-TEST'], check=True, capture_output=True)
        der = subprocess.run(['openssl', 'x509', '-in', str(seed), '-outform', 'DER'], check=True, capture_output=True).stdout
        self.pfx, self.password_file = self.root / 'real.pfx', self.root / 'real.password'
        self.password_file.write_text(stand_in_signing.create_stand_in(der, self.pfx) + '\n')
        self.certificate = stand_in_signing.public_certificate(self.pfx, self.password_file)

    def test_a_stand_in_has_the_real_subject_but_another_key(self):
        target, password_file = self.root / 'new/stand-in.pfx', self.root / 'stand-in.password'
        password_file.write_text(stand_in_signing.create_stand_in(self.certificate, target))
        stand_in = stand_in_signing.public_certificate(target, password_file)
        self.assertEqual(stand_in_signing._common_name(stand_in), 'C21E6CEF-TEST')
        self.assertNotEqual(stand_in, self.certificate)

    def test_only_the_staged_manifest_stops_signing_embedded_executables(self):
        (self.root / 'windows-build.json').write_text(json.dumps({'project': 'A', 'sign_embedded_executables': True}))
        with contextlib.redirect_stdout(io.StringIO()):
            stand_in_signing.skip_embedded_signing(self.root)
        self.assertEqual(json.loads((self.root / 'windows-build.json').read_text()),
                         {'project': 'A', 'sign_embedded_executables': False})

    def test_a_package_that_cannot_be_signed_is_removed_and_the_build_fails(self):
        output = self.root / 'output'
        (output / 'artifacts').mkdir(parents=True)
        (output / 'artifacts/App.msix').write_text('not a package')
        (output / 'result.json').write_text(json.dumps({'success': True, 'dev': True, 'platform': 'x64'}))
        signing = {'pfx': self.pfx, 'password_file': self.password_file, 'certificate': self.certificate}
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(vm_transport._apply_real_signature(output, signing, 0), 1)
        self.assertFalse((output / 'artifacts/App.msix').exists())
        self.assertFalse(json.loads((output / 'result.json').read_text())['success'])

    def test_a_failed_build_keeps_no_stand_in_signed_package(self):
        output = self.root / 'output'
        (output / 'artifacts').mkdir(parents=True)
        (output / 'artifacts/App.msix').write_text('stand-in signed')
        self.assertEqual(vm_transport._apply_real_signature(output, {}, 9), 9)
        self.assertFalse((output / 'artifacts/App.msix').exists())


class DevVersionTests(unittest.TestCase):
    """A VM build numbers itself after the PC's installed version or the newest kept build."""

    def floor(self, installed, kept):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-version-') as directory:
            repo = Path(directory)
            (repo / 'Directory.Build.props').write_text('<Project><PropertyGroup><Version>1.2.3</Version></PropertyGroup></Project>')
            for index, version in enumerate(kept):
                folder = build_output.builds_root(repo) / f'2026122{index}T120000Z-{index:08x}'
                folder.mkdir(parents=True)
                (folder / 'result.json').write_text(json.dumps(
                    {'success': True, 'dev': True, 'platform': 'x64', 'version': version}))
            return vm_transport._version_floor(repo, 'Directory.Build.props', installed)

    def test_the_newer_of_the_pc_and_the_kept_builds_wins(self):
        self.assertEqual(self.floor('1.2.3.4', ['1.2.3.9', '1.2.3.10']), '1.2.3.10')
        self.assertEqual(self.floor('1.2.3.12', ['1.2.3.10']), '1.2.3.12')

    def test_kept_builds_of_another_release_do_not_count(self):
        self.assertIsNone(self.floor(None, ['1.9.0.4']))


class RemoteInstallTests(unittest.TestCase):
    """What the PC reports over SSH, and that reinstalling needs no VM."""

    def describe(self, stdout, code=0):
        with mock.patch.object(vm_transport, '_pwsh', return_value=subprocess.CompletedProcess([], code, stdout, '')):
            return remote_install.describe_host('pc', 'App')

    def test_reads_the_architecture_and_newest_installed_version(self):
        self.assertEqual(self.describe('X64\r\n1.2.3.9\r\n1.2.3.10\r\n'), ('x64', '1.2.3.10'))
        self.assertEqual(self.describe('X64\r\n'), ('x64', None))

    def test_a_pc_that_does_not_answer_is_none(self):
        self.assertIsNone(self.describe('', code=255))

    def test_skip_build_goes_to_the_pc_without_a_vm(self):
        spec = importlib.util.spec_from_file_location('windows_build', BRIDGE)
        bridge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bridge)
        with tempfile.TemporaryDirectory(prefix='windows-bridge-choice-') as directory:
            repo = Path(directory)
            for name in ('App.csproj', 'package.ps1'):
                (repo / name).write_text('')
            (repo / 'windows-build.json').write_text(json.dumps({'project': 'App.csproj', 'package_script': 'package.ps1'}))
            argv = ['windows-build.py', '--repo', str(repo), '--install', '--skip-build']
            env = {key: value for key, value in os.environ.items() if not key.startswith('WINDOWS_BUILD_')}
            with mock.patch.object(sys, 'argv', argv), mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(bridge.shutil, 'which', return_value=None), \
                    mock.patch.object(bridge.vm_transport, 'run') as run, \
                    mock.patch.object(bridge.remote_install, 'install_previous', return_value=0) as install:
                self.assertEqual(bridge.main(), 0)
            install.assert_called_once()
            run.assert_not_called()


class SnapshotSourceTests(unittest.TestCase):
    """snapshot_source copies the working tree but never agent folders or nested worktrees."""

    def test_skips_agent_folders_and_worktrees(self):
        spec = importlib.util.spec_from_file_location('windows_build', BRIDGE)
        bridge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bridge)
        with tempfile.TemporaryDirectory(prefix='windows-bridge-snapshot-') as directory:
            repo, target = Path(directory) / 'repo', Path(directory) / 'stage'
            for relative in ('App/App.cs', '.agents/skills/release/SKILL.md',
                             '.worktrees/feature/App/App.cs', '.worktrees/feature/.git'):
                path = repo / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(relative)
            (repo / '.claude').mkdir()
            (repo / '.claude/skills').symlink_to('../.agents/skills')
            # A worktree carries its own agent symlink, which would otherwise fail the symlink check.
            (repo / '.worktrees/feature/.claude').mkdir()
            (repo / '.worktrees/feature/.claude/skills').symlink_to('../.agents/skills')

            bridge.snapshot_source(repo, target)

            staged = sorted(str(path.relative_to(target)) for path in target.rglob('*') if path.is_file())
            self.assertEqual(staged, ['App/App.cs'])
            self.assertTrue((repo / '.worktrees/feature/App/App.cs').is_file())


@NEEDS_WSL
class BridgeTests(unittest.TestCase):
    """Check the OS boundary and cleanup policy with lightweight Windows fixtures."""

    @staticmethod
    def make_fixture_repo(root, fail=False):
        """A packaging repo whose fake script checks what was staged; `fail` makes it exit 9."""
        for relative in ('App/changed.txt', 'external/promo/uncommitted.txt',
                         'local.secrets.props', 'AppMSIX/App.pfx'):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('working-tree')
        (root / '.git').mkdir()
        (root / '.git/private-metadata').write_text('not source')
        (root / 'external/promo/.git').write_text('gitdir: absent')
        (root / 'App/bin').mkdir()
        (root / 'App/bin/stale.txt').write_text('stale')
        (root / 'App/App.csproj').write_text('<Project />')
        (root / 'AppMSIX/build-msix.ps1').write_text(PACKAGE_FIXTURE)
        if fail:
            (root / 'fail').touch()
        (root / 'windows-build.json').write_text(json.dumps({
            'project': 'App/App.csproj', 'package_script': 'AppMSIX/build-msix.ps1',
            'package_output': 'AppMSIX/bin/msix-output', 'certificate': 'AppMSIX/App.pfx',
        }))

    @staticmethod
    def run_bridge(root, stage_failures=None):
        """Run the bridge on root; with stage_failures, through CLEANUP_FAULT (-1: every delete fails)."""
        if stage_failures is None:
            command, env = ['python3', str(BRIDGE)], os.environ
        else:
            command = ['python3', '-c', CLEANUP_FAULT]
            env = dict(os.environ, BRIDGE=str(BRIDGE), STAGE_FAILURES=str(stage_failures), STAGE_PREFIX=root.name + '-')
        return subprocess.run([*command, '--repo', str(root)], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    @staticmethod
    def staged_path(result):
        """The WSL path of the stage a bridge run announced in its "Staging ... in <path>" line."""
        line = next(line for line in result.stdout.splitlines() if line.startswith('Staging '))
        windows_stage = line.split(' in ', 1)[1]
        return windows_stage, Path(subprocess.check_output(['wslpath', '-u', windows_stage], text=True).strip())

    def run_fixture(self, fail=False, stage_failures=None):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-test-') as directory:
            root = Path(directory)
            self.make_fixture_repo(root, fail)
            result = self.run_bridge(root, stage_failures)
            output = next((root / '.artifacts/windows-build').iterdir())
            report = json.loads((output / 'result.json').read_text(encoding='utf-8-sig'))
            self.assertEqual(report['success'], not fail, result.stdout)
            self.assertEqual(result.returncode, 1 if fail else 0, result.stdout)
            self.assertTrue((output / 'console.log').exists())
            self.assertFalse(list(output.rglob('*.pfx')))
            # Windows path is emitted once at startup, then that exact stage is removed.
            windows_stage, linux_stage = self.staged_path(result)
            self.assertFalse(linux_stage.exists(), result.stdout)
            self.assertEqual((root / 'App/changed.txt').read_text(), 'working-tree')
            self.assertEqual((root / 'App/bin/stale.txt').read_text(), 'stale')
            # Only a build that succeeded brings its named packages back.
            named = root / '.artifacts/packages/1.0.0/App-1.0.0-win-x64.msix'
            self.assertEqual(named.exists(), not fail, result.stdout)
            return windows_stage

    def test_success_preserves_current_inputs_and_cleans_stage(self):
        self.run_fixture()

    def test_failure_returns_logs_and_cleans_stage(self):
        self.run_fixture(fail=True)

    def test_a_transient_enomem_on_cleanup_is_retried(self):
        self.run_fixture(stage_failures=1)

    def test_a_stage_that_cannot_be_deleted_keeps_the_builds_exit_code(self):
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory(prefix='windows-bridge-test-') as directory:
                root = Path(directory)
                self.make_fixture_repo(root, fail)
                result = self.run_bridge(root, stage_failures=-1)
                _, linux_stage = self.staged_path(result)
                try:
                    self.assertEqual(result.returncode, 1 if fail else 0, result.stdout)
                    self.assertIn('stage not removed (Cannot allocate memory)', result.stdout)
                    self.assertTrue(linux_stage.exists())
                finally:
                    shutil.rmtree(linux_stage, ignore_errors=True)

    def test_concurrent_builds_use_different_stages(self):
        with ThreadPoolExecutor(max_workers=2) as executor:
            stages = list(executor.map(lambda _: self.run_fixture(), range(2)))
        self.assertNotEqual(*stages)

    def test_cancellation_stops_only_its_windows_tree_before_cleanup(self):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-cancel-') as directory:
            root = Path(directory)
            # A minimal packaging fixture sleeps in the packaging child. This
            # checks Windows PID cancellation rather than merely killing Python.
            (root / 'App').mkdir()
            (root / 'App/App.csproj').write_text('<Project />')
            (root / 'AppMSIX').mkdir()
            (root / 'AppMSIX/App.pfx').write_text('fixture')
            # The script marks that it is running, so the test cancels a live packaging child.
            (root / 'AppMSIX/build-msix.ps1').write_text(
                'param([string]$Platform, [string]$Configuration)\n'
                "Set-Content -LiteralPath (Join-Path $PSScriptRoot 'started') -Value 'running'\n"
                'Start-Sleep -Seconds 120\n')
            (root / 'windows-build.json').write_text(json.dumps({
                'project': 'App/App.csproj', 'package_script': 'AppMSIX/build-msix.ps1',
                'package_output': 'AppMSIX/bin/msix-output', 'certificate': 'AppMSIX/App.pfx',
            }))
            process = subprocess.Popen(['python3', str(BRIDGE), '--repo', str(root)],
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                # The bridge may announce its chosen platform first; the stage line follows.
                line = process.stdout.readline()
                while line and not line.startswith('Staging '):
                    line = process.stdout.readline()
                windows_stage = line.strip().split(' in ', 1)[1]
                stage = Path(subprocess.check_output(['wslpath', '-u', windows_stage], text=True).strip())
                # Wait for the packaging child itself rather than a fixed delay: Windows process
                # startup and the fixture compile can take tens of seconds on a busy machine.
                started = stage / 'source/AppMSIX/started'
                deadline = time.monotonic() + 90
                while not started.exists() and time.monotonic() < deadline and process.poll() is None:
                    time.sleep(0.1)
                self.assertTrue((stage / 'windows.pid').exists())
                self.assertTrue(started.exists(), 'packaging child never started')
                # Interrupt the normal WSL invocation while that child is still sleeping.
                process.send_signal(signal.SIGINT)
                output, _ = process.communicate(timeout=60)
                self.assertEqual(process.returncode, 130, output)
                self.assertFalse(stage.exists(), output)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()


    def make_library_repo(self, root):
        """A compile-only repo: a project that builds with no SDK, agent folders and the AI-8 symlink.

        The project fails its own build if an agent folder was staged next to it.
        """
        (root / 'Lib').mkdir()
        (root / 'Lib/Lib.csproj').write_text(
            '<Project DefaultTargets="Build">\n'
            '  <Target Name="Restore" />\n'
            '  <Target Name="Build">\n'
            "    <Error Condition=\"Exists('$(MSBuildThisFileDirectory)../.claude') Or Exists('$(MSBuildThisFileDirectory)../.agents')\" Text=\"Agent folders were staged\" />\n"
            '    <MakeDir Directories="$(MSBuildThisFileDirectory)bin" />\n'
            '  </Target>\n'
            '</Project>\n')
        (root / '.agents/skills/release').mkdir(parents=True)
        (root / '.agents/skills/release/SKILL.md').write_text('skill')
        (root / '.claude').mkdir()
        (root / '.claude/skills').symlink_to('../.agents/skills')
        # Only "project": no package_script, package_output or certificate.
        (root / 'windows-build.json').write_text(json.dumps({'project': 'Lib/Lib.csproj'}))

    def test_build_only_needs_only_project_and_skips_agent_folders(self):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-library-') as directory:
            root = Path(directory)
            self.make_library_repo(root)
            result = subprocess.run(['python3', str(BRIDGE), '--repo', str(root), '--build-only',
                                     '--configuration', 'Debug', '--platform', 'x64'],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertTrue((root / '.claude/skills').is_symlink())

    def test_packaging_still_requires_package_script(self):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-library-') as directory:
            root = Path(directory)
            self.make_library_repo(root)
            result = subprocess.run(['python3', str(BRIDGE), '--repo', str(root), '--no-sign'],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn('package_script', result.stdout)

    def test_other_symlinks_are_still_rejected(self):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-library-') as directory:
            root = Path(directory)
            self.make_library_repo(root)
            (root / 'Lib/linked.txt').symlink_to('Lib.csproj')
            result = subprocess.run(['python3', str(BRIDGE), '--repo', str(root), '--build-only',
                                     '--configuration', 'Debug', '--platform', 'x64'],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn('Source symlinks need an explicit staging policy', result.stdout)

    def test_platform_defaults_to_the_build_hosts_architecture(self):
        """Without --platform, a build targets this Windows host's own architecture (AI-13)."""
        expected = host_platform.local_platform()
        with tempfile.TemporaryDirectory(prefix='windows-bridge-platform-') as directory:
            root = Path(directory)
            self.make_library_repo(root)
            result = subprocess.run(['python3', str(BRIDGE), '--repo', str(root), '--build-only',
                                     '--configuration', 'Debug'],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn(f'Platform: {expected} (this Windows host', result.stdout)
            report = next((root / '.artifacts/windows-build').glob('*/result.json'))
            self.assertEqual(json.loads(report.read_text(encoding='utf-8-sig'))['platform'], expected)

    def run_library_build(self, root, cache, *extra):
        """Start a compile-only library build that uses a private lock directory."""
        return subprocess.Popen(['python3', str(BRIDGE), '--repo', str(root), '--build-only',
                                 '--configuration', 'Debug', *extra],
                                env=dict(os.environ, XDG_CACHE_HOME=str(cache)),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def test_no_wait_fails_fast_while_another_run_holds_the_host(self):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-lock-') as directory:
            root, cache = Path(directory) / 'repo', Path(directory) / 'cache'
            root.mkdir()
            self.make_library_repo(root)
            with mock.patch.dict(os.environ, XDG_CACHE_HOME=str(cache)):
                held = build_lock.acquire('local', 'other-repo')
            with held:
                process = self.run_library_build(root, cache, '--no-wait')
                output, _ = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 1, output)
            self.assertIn(f'pid {os.getpid()}, repo other-repo', output)
            self.assertFalse((root / '.artifacts').exists(), output)

    def test_a_second_run_waits_for_the_host_then_builds(self):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-lock-') as directory:
            root, cache = Path(directory) / 'repo', Path(directory) / 'cache'
            root.mkdir()
            self.make_library_repo(root)
            with mock.patch.dict(os.environ, XDG_CACHE_HOME=str(cache)):
                held = build_lock.acquire('local', 'other-repo')
            process = self.run_library_build(root, cache)
            try:
                line = process.stdout.readline()
                while line and not line.startswith('Waiting for another windows-build run'):
                    line = process.stdout.readline()
                self.assertIn('repo other-repo', line)
                self.assertFalse((root / '.artifacts').exists(), 'built while the host was locked')
            finally:
                held.close()
            output, _ = process.communicate(timeout=120)
            self.assertEqual(process.returncode, 0, output)

    def test_a_killed_holder_never_leaves_a_stale_lock(self):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-lock-') as directory:
            env = dict(os.environ, XDG_CACHE_HOME=directory)
            holder = subprocess.Popen(
                ['python3', '-c', 'import build_lock, sys, time; build_lock.acquire("local", "held"); '
                                  'print("held", flush=True); time.sleep(120)'],
                cwd=str(BRIDGE.parent), env=env, stdout=subprocess.PIPE, text=True)
            self.assertEqual(holder.stdout.readline().strip(), 'held')
            holder.kill()
            holder.wait()
            holder.stdout.close()
            with mock.patch.dict(os.environ, XDG_CACHE_HOME=directory):
                build_lock.acquire('local', 'next', no_wait=True).close()

    def fake_interop_failure(self, directory, failures):
        """Put a pwsh.exe first on PATH that fails `failures` times with WSL's interop timeout.

        After that it hands every call to the real pwsh.exe, so the build still runs on
        Windows. Returns the environment to run the bridge with.
        """
        real = shutil.which('pwsh.exe')
        fake_bin = Path(directory) / 'bin'
        fake_bin.mkdir()
        counter = Path(directory) / 'failures-left'
        counter.write_text(str(failures))
        fake = fake_bin / 'pwsh.exe'
        fake.write_text(
            '#!/usr/bin/env bash\n'
            f'left=$(cat "{counter}")\n'
            'if [ "$left" -gt 0 ]; then\n'
            f'  echo $((left - 1)) > "{counter}"\n'
            "  echo '<3>WSL (1) ERROR: UtilAcceptVsock:281: accept4 failed 110' >&2\n"
            '  exit 1\n'
            'fi\n'
            f'exec "{real}" "$@"\n')
        fake.chmod(0o755)
        return dict(os.environ, PATH=f'{fake_bin}:{os.environ["PATH"]}')

    def test_first_interop_timeout_is_retried_once(self):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-interop-') as directory:
            root = Path(directory) / 'repo'
            root.mkdir()
            self.make_library_repo(root)
            env = self.fake_interop_failure(directory, failures=1)
            result = subprocess.run(['python3', str(BRIDGE), '--repo', str(root), '--build-only',
                                     '--configuration', 'Debug'],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn('retrying once', result.stdout)

    def test_a_second_interop_timeout_fails_with_its_error(self):
        with tempfile.TemporaryDirectory(prefix='windows-bridge-interop-') as directory:
            root = Path(directory) / 'repo'
            root.mkdir()
            self.make_library_repo(root)
            env = self.fake_interop_failure(directory, failures=2)
            result = subprocess.run(['python3', str(BRIDGE), '--repo', str(root), '--build-only',
                                     '--configuration', 'Debug'],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertEqual(result.stdout.count('retrying once'), 1, result.stdout)
            self.assertIn('accept4 failed 110', result.stdout)
            self.assertFalse((root / '.artifacts').exists(), result.stdout)

    def test_signed_shared_dev_build_needs_the_private_password_file(self):
        """A signed build stops before any Windows work when the password file is absent (SEC-11)."""
        with tempfile.TemporaryDirectory(prefix='windows-bridge-signing-') as directory:
            root = Path(directory) / 'repo'
            home = Path(directory) / 'home'
            home.mkdir()
            root.mkdir()
            self.make_library_repo(root)
            (root / 'Lib/package.ps1').write_text('exit 0')
            (root / 'windows-build.json').write_text(json.dumps({
                'project': 'Lib/Lib.csproj', 'package_script': 'Lib/package.ps1',
                'certificate': 'Lib/dev.pfx', 'signing': 'shared-dev'}))
            # An empty HOME stands in for a machine without ~/.secrets/windows-build-tools/signing/.
            result = subprocess.run(['python3', str(BRIDGE), '--repo', str(root)],
                                    env=dict(os.environ, HOME=str(home)),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn('Shared dev signing password missing', result.stdout)
            self.assertIn('windows-apps-dev.password', result.stdout)

if __name__ == '__main__':
    unittest.main(verbosity=2)
