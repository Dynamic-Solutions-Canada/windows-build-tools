"""Install a dev package on the Windows PC over SSH, from a machine with no Windows of its own.

The package already exists here, so the PC runs the same build-staged.ps1 in its --skip-build mode,
which validates and installs without building. The PC therefore needs PowerShell 7 and OpenSSH only.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import build_lock
import build_output
import host_platform
import vm_transport

DEFAULT_HOST = 'windows'


def install_host():
    """SSH destination of the PC that installs run on (WINDOWS_INSTALL_HOST, else "windows")."""
    return os.environ.get('WINDOWS_INSTALL_HOST') or DEFAULT_HOST


def describe_host(host, identity):
    """Return (platform, installed version or None) from the PC, or None when it does not answer.

    identity: the package name whose installed version sets the next dev version.
    """
    script = ("[Runtime.InteropServices.RuntimeInformation]::OSArchitecture; "
              f"Get-AppxPackage -Name '{identity}' | ForEach-Object Version")
    try:
        result = vm_transport._pwsh(host, script, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if result.returncode != 0 or not lines:
        return None
    versions = sorted(lines[1:], key=version_key)
    return host_platform.platform_for(lines[0]), versions[-1] if versions else None


def version_key(version):
    """Sort key for a dotted version; missing parts count as zero."""
    parts = [int(part) for part in version.split('.')]
    return tuple(parts + [0] * (4 - len(parts)))


def install(args, repo, config, scripts_dir, build):
    """Install the package in `build`/artifacts on the PC and return the exit code.

    Copies the install log and result into `build`. The PC's stage is removed unless a scheduled
    install task might still be using it.
    """
    host = install_host()
    held_lock = build_lock.acquire(f'install-{host}', repo, no_wait=args.no_wait)  # noqa: F841 (kept open until return)
    remote_stage = vm_transport._remote_stage(host, repo.name)
    print(f'Installing on {host} from {build}', flush=True)

    with tempfile.TemporaryDirectory(prefix=repo.name + '-install-') as directory:
        stage = Path(directory)
        (stage / 'source').mkdir()
        shutil.copytree(build / 'artifacts', stage / 'artifacts')
        for name in ('build-staged.ps1', 'install-staged.ps1'):
            shutil.copy2(scripts_dir / name, stage / name)
        request = dict(config, platform=args.platform, configuration=args.configuration, build_only=False,
                       no_sign=False, dev=True, install=True, skip_build=True, dry_run=args.dry_run,
                       no_launch=args.no_launch, store_identity_mode=args.store_identity)
        # Installing needs only the public certificate in artifacts/.
        request.pop('certificate_password', None)
        (stage / 'request.json').write_text(json.dumps(request), encoding='ascii')
        vm_transport._upload(host, stage, remote_stage)

    code = subprocess.call(
        ['ssh', '-n', *vm_transport.SSH_OPTIONS, host,
         f'pwsh -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{remote_stage}\\build-staged.ps1" -Stage "{remote_stage}"'])

    for remote_name, local_name in (('build.log', 'install.log'), ('install-result.json', 'install-result.json')):
        content = vm_transport._pwsh(host, f"Get-Content -Raw -LiteralPath '{remote_stage}\\{remote_name}' -ErrorAction Ignore",
                                     capture_output=True)
        if content.stdout.strip():
            (build / local_name).write_bytes(content.stdout)

    # Same rule as the local transport: an unconfirmed interactive task keeps its inputs.
    cleanup = vm_transport._pwsh(
        host, f"if ((Test-Path '{remote_stage}\\cleanup-blocked') -or (Test-Path '{remote_stage}\\interactive-task.txt')) {{ exit 3 }}; "
              f"Remove-Item -LiteralPath '{remote_stage}' -Recurse -Force")
    if cleanup.returncode != 0:
        print(f'Install stage kept on {host} for recovery: {remote_stage}', file=sys.stderr)
    return code


def install_previous(args, repo, config, scripts_dir):
    """Install the newest reusable dev build (--install --skip-build); the VM is not needed."""
    if args.platform is None:
        host = install_host()
        described = describe_host(host, config['dev_identity'])
        if described is None:
            raise RuntimeError(f'The PC ({host}) does not answer over SSH, so nothing can be installed on it')
        args.platform = described[0]
        print(f'Platform: {args.platform} ({host}; pass --platform to override)', flush=True)
    build = build_output.latest_dev_package(repo, args.platform, args.store_identity)
    return install(args, repo, config, scripts_dir, build)
