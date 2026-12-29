"""Run a bridge build inside the win11 VM over key-only SSH.

The VM has no view of the WSL checkout, so this transport snapshots the source on
the Linux side, streams it into the VM user's TEMP/WindowsAppBuilds, runs the same
build-staged.ps1 there, copies logs and artifacts back, and removes the VM stage.

Signed builds use a throwaway stand-in key in the VM and are signed with the real key on this
side (stand_in_signing.py), so the private key never enters the VM. Installs run on the PC over
SSH (remote_install.py), never in the build VM.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid

import build_lock
import build_output
import staged_packages
import stand_in_signing
import vm_copies

# LogLevel hides OpenSSH's post-quantum notice, which Windows' OpenSSH triggers on every call.
SSH_OPTIONS = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'LogLevel=ERROR']
RETURNED_FILES = ('build.log', 'console.log', 'result.json')


DEFAULT_VM = 'win11'


def _vm_running():
    """True when win11 is up on the Proxmox server, as vm/remote.sh's tunnel shows.

    vm/remote.sh opens an SSH tunnel to the VM when it starts it, and the tunnel closes by itself when
    the VM stops, so an open tunnel is the VM's own "up" signal. The check asks only the local SSH
    control socket: builds on a machine with no VM make no network call. Any failure, or no answer
    within 10 seconds, counts as not running.
    """
    cache = os.environ.get('XDG_CACHE_HOME') or os.path.join(os.path.expanduser('~'), '.cache')
    socket = os.path.join(cache, 'windows-build-tools', f'tunnel-{DEFAULT_VM}.sock')
    if not os.path.exists(socket):
        return False
    try:
        return subprocess.run(['ssh', '-S', socket, '-O', 'check', 'placeholder'],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def vm_host():
    """Return the SSH destination for the VM, or None when the VM transport does not apply.

    WINDOWS_BUILD_VM selects a destination explicitly. Otherwise a running win11
    VM is used automatically, so projects need no extra setting. win11 is never
    started here: starting it reserves memory and is the caller's decision. While another run holds
    win11's lock it counts as present even if it is stopped at that moment (a test session restarts
    it), since run() can then queue or use a temporary copy.
    """
    explicit = os.environ.get('WINDOWS_BUILD_VM')
    if explicit:
        return explicit
    return DEFAULT_VM if _vm_running() or build_lock.current_holder(f'vm-{DEFAULT_VM}') else None


def forced_vm_host(requested):
    """Return the VM's SSH destination when the caller forced the VM transport, else None.

    requested: the bridge's --vm flag. Setting WINDOWS_BUILD_VM forces it too, even on a machine
    with host build tools (pwsh.exe on the WSL path): a destination that was named but silently
    ignored would build somewhere the caller did not ask for. --vm without WINDOWS_BUILD_VM needs
    the win11 VM running, and raises a RuntimeError saying how to start it.
    """
    host = vm_host()
    if os.environ.get('WINDOWS_BUILD_VM'):
        return host
    if not requested:
        return None
    if host is None:
        raise RuntimeError('--vm needs the win11 VM running (/development/windows-build-tools/vm/remote.sh up) '
                           'or WINDOWS_BUILD_VM naming an SSH destination')
    return host


def _ssh(host, command, **kwargs):
    """Run one command in the VM. Windows OpenSSH hands it to cmd.exe."""
    return subprocess.run(['ssh', *SSH_OPTIONS, *vm_copies.ssh_destination(host), command], **kwargs)


def _pwsh(host, script, **kwargs):
    """Run a short PowerShell 7 snippet in the VM and return the completed process."""
    return _ssh(host, f'pwsh -NoProfile -NonInteractive -Command "{script}"', **kwargs)


def _guest_platform(host):
    """Return the guest's --platform value from its OS architecture.

    OSArchitecture reports the real Windows architecture even when pwsh itself runs
    emulated, unlike PROCESSOR_ARCHITECTURE, which reports the emulated one.
    """
    import host_platform
    architecture = _pwsh(host, '[Runtime.InteropServices.RuntimeInformation]::OSArchitecture',
                         capture_output=True, text=True, check=True).stdout
    return host_platform.platform_for(architecture)


def _remote_stage(host, repo_name):
    """Choose a unique stage under the VM user's TEMP, as build-staged.ps1 requires."""
    temp = _pwsh(host, '[IO.Path]::GetTempPath()', capture_output=True, text=True, check=True).stdout.strip()
    if not temp.lower().startswith('c:\\'):
        raise RuntimeError('VM TEMP must be on C:; refusing a different staging drive')
    return temp.rstrip('\\') + '\\WindowsAppBuilds\\' + repo_name + '-' + uuid.uuid4().hex[:12]


def _upload(host, local_stage, remote_stage):
    """Stream the prepared local stage into the VM with tar (bsdtar ships with Windows)."""
    _pwsh(host, f"New-Item -ItemType Directory -Force -Path '{remote_stage}' | Out-Null", check=True)
    with tempfile.TemporaryFile() as archive:
        with tarfile.open(fileobj=archive, mode='w') as tar:
            tar.add(local_stage, arcname='.')
        archive.seek(0)
        subprocess.run(['ssh', *SSH_OPTIONS, *vm_copies.ssh_destination(host), f'tar -xf - -C "{remote_stage}"'],
                       stdin=archive, check=True)


# The named deliverables a LAYOUT-12 packaging script writes in the staged source. They arrive in
# the build's output folder first, and run() merges them into the repository from there.
STAGED_PACKAGES = 'source/.artifacts/packages'


def _download(host, remote_stage, output):
    """Copy back whichever logs, result, artifacts and named packages exist; a failed build has fewer."""
    candidates = ', '.join(f"'{name}'" for name in (*RETURNED_FILES, 'artifacts', STAGED_PACKAGES))
    listing = _pwsh(host, f"Set-Location '{remote_stage}'; @({candidates}) | Where-Object {{ Test-Path $_ }}",
                    capture_output=True, text=True)
    names = [line.strip() for line in listing.stdout.splitlines() if line.strip()]
    if not names:
        return
    with tempfile.TemporaryFile() as archive:
        subprocess.run(['ssh', *SSH_OPTIONS, *vm_copies.ssh_destination(host), f'tar -cf - -C "{remote_stage}" ' + ' '.join(names)],
                       stdout=archive, check=False)
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode='r') as tar:
            tar.extractall(output, filter='data')


def _merge_packages(output, repo, succeeded):
    """Merge the downloaded named packages into the repository, then drop the downloaded copy.

    Only a build that succeeded contributes, so a failed run never replaces a good package of the
    same name. The copy under output/source is removed either way: the build's output folder holds
    logs and artifacts, not a partial source tree.
    """
    staged_source = output / 'source'
    try:
        if succeeded:
            for package in staged_packages.merge_staged_packages(staged_source, repo):
                print(f'Package copy: {package}', flush=True)
    finally:
        shutil.rmtree(staged_source, ignore_errors=True)


def _stop_remote_tree(host, remote_stage):
    """Stop this build's Windows process tree using the PID build-staged.ps1 recorded."""
    result = _pwsh(host, f"$p = Get-Content -LiteralPath '{remote_stage}\\windows.pid' -ErrorAction Stop; "
                         "taskkill.exe /PID $p /T /F | Out-Null; exit $LASTEXITCODE",
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return result.returncode == 0


def _version_floor(repo, version_file, installed):
    """The highest version the next dev build must exceed, or None when nothing sets one.

    The VM never has the app installed, so build-staged.ps1 cannot see the last dev version itself.
    It is the PC's installed version or a kept build of the same release here, whichever is newer.
    """
    import remote_install
    release = re.search(r'<Version>\s*([\d.]+)\s*</Version>', (repo / version_file).read_text(encoding='utf-8-sig'))
    versions = [installed] if installed else []
    if release:
        prefix = remote_install.version_key(release.group(1))[:3]
        versions += [version for version in build_output.dev_versions(repo)
                     if remote_install.version_key(version)[:3] == prefix]
    return max(versions, key=remote_install.version_key, default=None)


def _apply_real_signature(output, signing, code):
    """Give every returned package the real signature and return the build's final exit code.

    A package that cannot be signed is deleted and the build is recorded as failed, so --skip-build
    never picks up a package that carries only the stand-in's signature.
    """
    packages = stand_in_signing.packages_under(output / 'artifacts', output / STAGED_PACKAGES)
    try:
        if code != 0:
            return code
        for package in packages:
            stand_in_signing.resign(package, signing['pfx'], signing['password_file'], signing['certificate'])
        (output / 'artifacts' / 'signing.cer').write_bytes(signing['certificate'])
        print('Signed with the dev key on this machine.', flush=True)
        packages = []
        return 0
    except Exception as error:
        print(f'Signing failed: {error}', file=sys.stderr)
        result_file = output / 'result.json'
        result = json.loads(result_file.read_text(encoding='utf-8-sig'))
        result.update(success=False, error=f'Signing failed: {error}')
        result_file.write_text(json.dumps(result), encoding='utf-8')
        return 1
    finally:
        for package in packages:
            package.unlink(missing_ok=True)


def run(args, repo, config, snapshot_source, scripts_dir, signing=None):
    """Build in the VM, then sign and install when asked; return the exit code.

    signing: for a signed build, the real key's "pfx" and "password_file" on this machine. It is
    None for compile-only and unsigned builds.

    args: parsed bridge arguments; repo: resolved WSL checkout; config: validated
    windows-build.json; snapshot_source: the bridge's source copier; scripts_dir:
    directory holding build-staged.ps1 and install-staged.ps1.
    """
    host = vm_host()
    version_floor = None
    if signing is not None:
        import remote_install
        stand_in_signing.require_tools()
        signing = dict(signing, certificate=stand_in_signing.public_certificate(signing['pfx'], signing['password_file']))
        # The PC's version and architecture decide this build, not the VM's.
        pc = remote_install.install_host()
        described = remote_install.describe_host(pc, config['dev_identity']) if args.dev or args.install else None
        if described is None and args.install:
            raise RuntimeError(f'The PC ({pc}) does not answer over SSH, so this build could not be installed')
        if described:
            if args.platform is None:
                args.platform = described[0]
                print(f'Platform: {args.platform} ({pc}; pass --platform to override)', flush=True)
        elif args.dev:
            print(f'The PC ({pc}) does not answer; numbering this dev build from earlier builds only', flush=True)
        if args.dev or args.install:
            version_floor = _version_floor(repo, config['version_file'], described[1] if described else None)

    # Queue behind other runs on this VM only; local Windows builds use their own lock. A busy win11
    # may be replaced by a temporary copy, but a destination the caller named is used as named.
    if os.environ.get('WINDOWS_BUILD_VM'):
        lease = vm_copies.Lease(host, build_lock.acquire(f'vm-{host}', repo, no_wait=args.no_wait))
    else:
        lease = vm_copies.acquire_build_vm(repo, _vm_running, no_wait=args.no_wait)
    try:
        code, output = _build(lease.host, args, repo, config, snapshot_source, scripts_dir, signing, version_floor)
        # A copy has nothing left to do; win11 stays held through the install, as before.
        if lease.is_copy:
            lease.release()
        if code == 0 and args.install:
            code = remote_install.install(args, repo, config, scripts_dir, output)
        return code
    finally:
        lease.release()


def _build(host, args, repo, config, snapshot_source, scripts_dir, signing, version_floor):
    """Build in the VM this run holds, and return (exit code, output folder).

    host: win11, a temporary copy or the named destination; version_floor: the version a dev build
    must exceed, or None. The other arguments are run()'s.
    """
    if args.platform is None:
        args.platform = _guest_platform(host)
        print(f'Platform: {args.platform} ({host}; pass --platform to override)', flush=True)

    # This run's folder; older runs beyond the retention in build_output.py go now.
    output = build_output.create_build_output(repo)
    remote_stage = _remote_stage(host, repo.name)
    code = 1
    cleanup_allowed = True
    process = None

    try:
        # Phase 1: prepare the same stage layout the local transport uses.
        with tempfile.TemporaryDirectory(prefix=repo.name + '-vm-') as directory:
            local_stage = Path(directory)
            source_directory = config.get('source_directory', '.')
            snapshot_source(repo / source_directory, local_stage / 'source' / source_directory)
            for name in ('build-staged.ps1', 'install-staged.ps1'):
                (local_stage / name).write_bytes((scripts_dir / name).read_bytes())
            request = dict(config, platform=args.platform, configuration=args.configuration,
                           build_only=args.build_only, no_sign=args.no_sign, dev=args.dev or args.install,
                           install=False, skip_build=False, dry_run=False, no_launch=False,
                           store_identity_mode=args.store_identity, version_floor=version_floor)
            # The real key and its password stay on this side; the VM only ever gets a stand-in.
            request.pop('certificate_password', None)
            if signing is not None:
                staged_source = local_stage / 'source'
                request['certificate_password'] = stand_in_signing.create_stand_in(
                    signing['certificate'], staged_source / config['certificate'])
                stand_in_signing.skip_embedded_signing(staged_source)
            (local_stage / 'request.json').write_text(json.dumps(request), encoding='ascii')
            print(f'Staging {repo.name} in {host}:{remote_stage}', flush=True)
            _upload(host, local_stage, remote_stage)

        # Phase 2: run the shared build script, teeing output into console.log.
        with (output / 'console.log').open('wb') as console:
            process = subprocess.Popen(
                ['ssh', *SSH_OPTIONS, *vm_copies.ssh_destination(host),
                 f'pwsh -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{remote_stage}\\build-staged.ps1" -Stage "{remote_stage}"'],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            for line in process.stdout:
                console.write(line)
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            code = process.wait()
    except BaseException:
        # Interrupted: stop only this build's VM process tree before removing inputs.
        if process is not None and process.poll() is None:
            process.terminate()
            cleanup_allowed = _stop_remote_tree(host, remote_stage)
        raise
    finally:
        # Phase 3: return results, then remove the VM stage unless a build may still run.
        try:
            _download(host, remote_stage, output)
            if signing is not None:
                code = _apply_real_signature(output, signing, code)
            _merge_packages(output, repo, succeeded=code == 0)
        finally:
            if cleanup_allowed:
                _pwsh(host, f"Remove-Item -LiteralPath '{remote_stage}' -Recurse -Force", check=False)
            else:
                print(f'Build may still be running; VM stage preserved: {remote_stage}', file=sys.stderr)
            print(f'Results: {output}', flush=True)

    return code, output
