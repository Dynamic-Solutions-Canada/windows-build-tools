#!/usr/bin/env python3
"""Give each run its own Windows VM: a temporary copy of the win11 or win10 template.

A copy belongs to whoever holds its lock (build_lock, for example target vm-win11-copy1). vm/remote.sh
creates a copy with session-start and deletes it with session-end. The kernel frees a lock when its holder
ends for any reason, so every copy gets a "keeper": a small background process that waits for the copy's
lock and then deletes whatever is left. A copy whose job was killed is therefore gone seconds later, and
one in use can never be deleted.

Starting a copy takes about as long as a build, so a finished build leaves its copy running for the next
build. A note beside the lock (keep-<copy>.json) says until when; without one, a copy that nobody holds is
deleted. Test sessions always get a new copy, and a kept one gives way to them when room is short.

Run as a program (vm/app-test/app-test.sh and vm/remote.sh do):
    vm_copies.py hold <system> <minutes> <owner> <shell pid>   take a free copy for a test run and hold it that long
    vm_copies.py keeper <copy>                                 the background cleanup described above
    vm_copies.py drop-idle                                     delete one copy kept for a next build; exit 1 if none
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import build_lock

BUILD_SYSTEM = 'win11'
# Each system's copies, with their SSH ports here as forwarded by vm/remote.sh.
COPIES = {
    'win11': {'win11-copy1': 2241, 'win11-copy2': 2242, 'win11-copy3': 2243},
    'win10': {'win10-copy1': 2244, 'win10-copy2': 2245},
}
COPY_PORTS = {copy: port for copies in COPIES.values() for copy, port in copies.items()}
# A copy has its template's host key, saved under the port the template's VM once had.
HOST_KEY_ALIASES = {'win11': '[127.0.0.1]:2229', 'win10': '[127.0.0.1]:2230'}
REMOTE_SCRIPT = Path(__file__).resolve().parent / 'vm' / 'remote.sh'
VM_SETTINGS = Path.home() / '.secrets' / 'windows-build-tools' / 'test-vms' / 'vm.env'

# How long a finished build's copy stays up for the next build.
KEEP_SECONDS = 10 * 60
# The server deletes any copy 3.5 hours after its creation, so an older one is not offered to a next build:
# that leaves every build at least an hour.
KEEP_MAX_AGE_SECONDS = 2 * 60 * 60
# How long to wait before asking the server for room again. Free copies are looked for every poll.
COPY_RETRY_SECONDS = 30
COPY_BOOT_SECONDS = 300
POLL_SECONDS = 2

# vm/copy-server.sh's exit code for "no memory or disk right now".
NO_ROOM = 75


class CopyUnavailable(RuntimeError):
    """No copy can be used now.

    retry: whether asking again later makes sense; retry_seconds: how long to wait before that.
    """

    def __init__(self, message, retry, retry_seconds=COPY_RETRY_SECONDS):
        super().__init__(message)
        self.retry = retry
        self.retry_seconds = retry_seconds


class Lease:
    """The VM this run holds: its SSH name, its lock, and for a copy it took, the copy's end."""

    def __init__(self, host, handle, is_copy=False, created=None):
        """is_copy: this run took the copy, so releasing it ends it; created: when it was made, if it runs already."""
        self.host = host
        self.is_copy = is_copy
        self.created = created
        self._handle = handle

    def release(self, keep_running=False):
        """Delete a copy, or leave it running for a next build, then free the lock. Safe to call twice."""
        if self._handle is None:
            return
        try:
            if self.is_copy and not (keep_running and self._keep()):
                delete_copy(self.host)
        finally:
            self._handle.close()
            self._handle = None

    def _keep(self):
        """Write the note that keeps this copy running; False when it is too old for another build."""
        now = time.time()
        if self.created is None or now - self.created > KEEP_MAX_AGE_SECONDS:
            return False
        _keep_note(self.host).write_text(json.dumps({'until': now + KEEP_SECONDS, 'created': self.created}),
                                         encoding='utf-8')
        return True


def available():
    """True on a machine set up to use the Windows VMs. Asks no server."""
    return VM_SETTINGS.is_file()


def _system_of(copy):
    return copy.split('-')[0]


def _keep_note(copy):
    return build_lock._lock_directory() / f'keep-{copy}.json'


def _read_keep_note(copy):
    """Return the note of a copy kept for a next build, or None when there is none or it has run out."""
    try:
        note = json.loads(_keep_note(copy).read_text(encoding='utf-8'))
        return note if note['until'] > time.time() else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def ssh_destination(host):
    """Return the ssh arguments that reach host: options and a destination for a copy, else its alias.

    A copy needs no entry in ~/.ssh/config or known_hosts: its host key is checked against its template's.
    """
    if host not in COPY_PORTS:
        return [host]
    system = _system_of(host)
    settings = VM_SETTINGS.read_text(encoding='utf-8')
    user = next(line.split('=', 1)[1].strip() for line in settings.splitlines() if line.startswith('USERNAME='))
    ssh = Path.home() / '.ssh'
    return ['-p', str(COPY_PORTS[host]), '-i', str(ssh / 'id_ed25519'), '-o', 'IdentitiesOnly=yes',
            '-o', f'UserKnownHostsFile={ssh / f"known_hosts_{system}"}',
            '-o', f'HostKeyAlias={HOST_KEY_ALIASES[system]}', f'{user}@127.0.0.1']


def _remote(command, copy, **settings):
    """Run one vm/remote.sh command on a copy this process holds; output is returned, not printed."""
    environment = dict(os.environ, WINDOWS_VM_COPY_HOLDER=str(os.getpid()), **settings)
    return subprocess.run([str(REMOTE_SCRIPT), command, copy], env=environment, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def delete_copy(copy):
    """Delete a copy this process holds, if it exists. A failure is reported, never raised.

    The keeper and the server's time limit both try again later.
    """
    _keep_note(copy).unlink(missing_ok=True)
    result = _remote('session-end', copy)
    if result.returncode != 0:
        print(f'Could not delete {copy} yet; its cleanup will retry: {result.stdout.strip()}', file=sys.stderr, flush=True)
    return result.returncode == 0


def start_keeper(copy):
    """Start the background process that deletes the copy once nobody holds or keeps it, unless one runs."""
    if build_lock.current_holder(f'keeper-{copy}'):
        return
    log = build_lock._lock_directory() / f'keeper-{copy}.log'
    with open(log, 'a', encoding='utf-8') as output:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'keeper', copy], cwd='/',
                         stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True)


def run_keeper(copy):
    """Wait until nobody holds the copy and no note keeps it running, then delete it."""
    turn = build_lock.acquire(f'keeper-{copy}', 'keeper')
    while True:
        # A kept copy's lock stays free, so that a next build can take it.
        while _read_keep_note(copy):
            time.sleep(POLL_SECONDS)
        handle = build_lock.acquire(f'vm-{copy}', 'cleanup')
        if not _read_keep_note(copy):
            break
        # A build finished just now and left the copy for the next one.
        handle.close()

    try:
        for _ in range(10):
            if delete_copy(copy):
                return 0
            time.sleep(COPY_RETRY_SECONDS)
        return 1
    finally:
        # The keeper's own lock goes first: whoever takes the copy next must see that it needs a new one.
        turn.close()
        handle.close()


def _answers(copy):
    """True when the copy answers over SSH now."""
    command = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', '-o', 'LogLevel=ERROR',
               *ssh_destination(copy), 'exit 0']
    return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def _claim(copy, note):
    """Take one copy's lock, or return None when it is in use."""
    try:
        return build_lock.acquire(f'vm-{copy}', note, no_wait=True)
    except build_lock.BuildLockBusy:
        return None


def claim_running(note):
    """Take a copy that an earlier build left running; return its Lease, or None."""
    for copy in COPIES[BUILD_SYSTEM]:
        if not _read_keep_note(copy):
            continue
        handle = _claim(copy, note)
        if handle is None:
            continue
        kept = _read_keep_note(copy)
        # From here on the copy is this run's: if this run is killed, the keeper finds no note and deletes it.
        _keep_note(copy).unlink(missing_ok=True)
        start_keeper(copy)
        if kept and _answers(copy):
            return Lease(copy, handle, is_copy=True, created=kept['created'])
        Lease(copy, handle, is_copy=True).release()
    return None


def claim_slot(note, system=BUILD_SYSTEM):
    """Take the lock of a copy nobody uses, clearing any leftover first; return its Lease or None.

    note: who asks, for the lock's holder note. Nothing is created yet. Copies kept for a next build are
    taken last. Raises CopyUnavailable when a free copy's leftovers could not be checked, which usually
    means the server does not answer.
    """
    unchecked = None
    for copy in sorted(COPIES[system], key=lambda name: _read_keep_note(name) is not None):
        handle = _claim(copy, note)
        if handle is None:
            continue
        if delete_copy(copy):
            start_keeper(copy)
            return Lease(copy, handle, is_copy=True)
        handle.close()
        unchecked = copy
    if unchecked:
        raise CopyUnavailable(f'the server could not confirm that {unchecked} is clean', retry=True)
    return None


def drop_idle():
    """Delete one copy that is only kept for a next build, to make room; return whether there was one."""
    for copy in COPY_PORTS:
        if not _read_keep_note(copy):
            continue
        handle = _claim(copy, 'making room')
        if handle is None:
            continue
        deleted = delete_copy(copy)
        handle.close()
        if deleted:
            print(f'Deleted {copy}, which was kept for a next build, to make room', flush=True)
            return True
    return False


def _wait_until_ready(copy):
    """Wait until the copy answers over SSH; raise CopyUnavailable when it does not in time."""
    deadline = time.monotonic() + COPY_BOOT_SECONDS
    while not _answers(copy):
        if time.monotonic() >= deadline:
            raise CopyUnavailable(f'{copy} did not answer within {COPY_BOOT_SECONDS // 60} minutes', retry=False)
        time.sleep(POLL_SECONDS)


def _create_copy(repo):
    """Take, create and start a copy for a build; return its Lease once it answers.

    Raises CopyUnavailable when every copy is in use, the server has no room, or creation fails.
    """
    started = time.monotonic()
    lease = claim_slot(repo)
    if lease is None:
        raise CopyUnavailable('all are in use', retry=True, retry_seconds=POLL_SECONDS)
    try:
        lease.created = time.time()
        result = _remote('session-start', lease.host, WINDOWS_VM_COPY_NO_WAIT='1')
        if result.returncode != 0:
            raise CopyUnavailable(result.stdout.strip(), retry=result.returncode == NO_ROOM)
        print(f'Created {lease.host}, a temporary copy of {BUILD_SYSTEM}; waiting for Windows to start', flush=True)
        _wait_until_ready(lease.host)
    except BaseException:
        lease.release()
        raise
    print(f'{lease.host} is ready after {time.monotonic() - started:.0f} s', flush=True)
    return lease


def acquire_build_vm(repo, no_wait=False):
    """Return a Lease on a copy for a build: one an earlier build left running, or a new one.

    repo: the repository being built, for the holder note. While no copy can be had, this keeps waiting.
    no_wait: never queue; BuildLockBusy is raised instead. A copy that cannot be made at all is a RuntimeError.
    """
    announced = None
    next_attempt = time.monotonic()
    while True:
        lease = claim_running(repo)
        if lease:
            print(f'Using {lease.host}, still running from an earlier build', flush=True)
            return lease

        if time.monotonic() >= next_attempt:
            try:
                return _create_copy(repo)
            except CopyUnavailable as error:
                if not error.retry:
                    raise RuntimeError(f'No Windows VM for this build: {error}') from error
                if no_wait:
                    raise build_lock.BuildLockBusy(f'no temporary copy of {BUILD_SYSTEM} can be used now ({error}); '
                                                   'retry later or drop --no-wait to queue') from error
                if str(error) != announced:
                    print(f'Waiting for a temporary copy of {BUILD_SYSTEM}: {error}', flush=True)
                    announced = str(error)
                next_attempt = time.monotonic() + error.retry_seconds
        time.sleep(POLL_SECONDS)


def hold_for_tests(system, minutes, owner, requester):
    """Hold a free copy for a test run, waiting for one if needed; its keeper deletes it afterwards.

    system: win11 or win10; requester: pid of the shell that asked; if it is stopped while this waits, the
    request ends too. app-test.sh follows this output and reads the copy's name from the "holding" line.
    """
    lock_taken = build_lock.quit_with_requester(requester)
    end = time.localtime(time.time() + minutes * 60)
    expires = time.strftime('%Y-%m-%d ', end) + time.strftime('%I:%M', end).lstrip('0') \
        + (' a.m. ' if end.tm_hour < 12 else ' p.m. ') + time.strftime('%Z', end)
    note = f'app-test (owner {owner}), for {minutes} min, held until {expires}'
    lease = announced = None
    while lease is None:
        reason, pause = 'all are in use', POLL_SECONDS
        try:
            lease = claim_slot(note, system)
        except CopyUnavailable as error:
            reason, pause = str(error), error.retry_seconds
        if lease is None:
            if reason != announced:
                print(f'Waiting for a temporary copy of {system}: {reason}', flush=True)
                announced = reason
            time.sleep(pause)
    lock_taken()
    print(f'app-test: holding {lease.host} until {expires}; it is deleted then', flush=True)
    time.sleep(minutes * 60)
    print(f'app-test: time limit of {minutes} min reached; {lease.host} is being deleted', flush=True)
    return 0


if __name__ == '__main__':
    arguments = sys.argv[1:]
    if len(arguments) == 5 and arguments[0] == 'hold' and arguments[1] in COPIES:
        sys.exit(hold_for_tests(arguments[1], int(arguments[2]), arguments[3], int(arguments[4])))
    if len(arguments) == 2 and arguments[0] == 'keeper' and arguments[1] in COPY_PORTS:
        sys.exit(run_keeper(arguments[1]))
    if arguments == ['drop-idle']:
        sys.exit(0 if drop_idle() else 1)
    sys.exit(__doc__)
