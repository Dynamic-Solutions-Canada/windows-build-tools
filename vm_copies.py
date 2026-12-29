#!/usr/bin/env python3
"""Decide which Windows 11 VM a run uses: win11, or a temporary copy of it when win11 is busy.

A copy belongs to whoever holds its lock (build_lock, target vm-win11-copy1 or vm-win11-copy2), just as
win11 belongs to the holder of vm-win11. vm/remote.sh creates a copy with session-start and deletes it
with session-end. The kernel frees a lock when its holder ends for any reason, so every copy gets a
"keeper": a small background process that waits for the copy's lock and then deletes whatever is left.
A copy whose job was killed is therefore gone seconds later, and one in use can never be deleted.

Run as a program (vm/app-test/app-test.sh does):
    vm_copies.py hold <minutes> <owner> <shell pid>   take a free copy for a test run and hold it that long
    vm_copies.py keeper <copy>                        the background cleanup described above
"""
import os
from pathlib import Path
import subprocess
import sys
import time

import build_lock

WIN11 = 'win11'
# Each copy's SSH port here, as forwarded by vm/remote.sh.
COPY_PORTS = {'win11-copy1': 2241, 'win11-copy2': 2242}
REMOTE_SCRIPT = Path(__file__).resolve().parent / 'vm' / 'remote.sh'

# Builds usually take about a minute, less than a copy needs to start, so a build queues behind another
# one for this long before it asks for a copy. A test session can last hours, so nothing waits for it.
BUILD_WAIT_SECONDS = 120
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
    """The VM this run holds: its SSH name, its lock, and for a copy it made, the copy's deletion."""

    def __init__(self, host, handle, is_copy=False):
        """is_copy: this run made the copy, so releasing it deletes it."""
        self.host = host
        self.is_copy = is_copy
        self._handle = handle

    def release(self):
        """Delete a copy, then free the lock. Safe to call twice."""
        if self._handle is None:
            return
        try:
            if self.is_copy:
                delete_copy(self.host)
        finally:
            self._handle.close()
            self._handle = None


def ssh_destination(host):
    """Return the ssh arguments that reach host: options and a destination for a copy, else its alias.

    A copy has win11's own host key, so it is checked against the key saved for win11 and needs no
    entry in ~/.ssh/config or known_hosts.
    """
    if host not in COPY_PORTS:
        return [host]
    home = Path.home()
    settings = (home / '.secrets' / 'windows-build-tools' / 'test-vms' / 'vm.env').read_text(encoding='utf-8')
    user = next(line.split('=', 1)[1].strip() for line in settings.splitlines() if line.startswith('USERNAME='))
    return ['-p', str(COPY_PORTS[host]), '-i', str(home / '.ssh' / 'id_ed25519'), '-o', 'IdentitiesOnly=yes',
            '-o', f'UserKnownHostsFile={home / ".ssh" / "known_hosts_win11"}',
            '-o', 'HostKeyAlias=[127.0.0.1]:2229', f'{user}@127.0.0.1']


def _remote(command, copy, **settings):
    """Run one vm/remote.sh command on a copy this process holds; output is returned, not printed."""
    environment = dict(os.environ, WINDOWS_VM_COPY_HOLDER=str(os.getpid()), **settings)
    return subprocess.run([str(REMOTE_SCRIPT), command, copy], env=environment, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def delete_copy(copy):
    """Delete a copy this process holds, if it exists. A failure is reported, never raised.

    The keeper and the server's time limit both try again later.
    """
    result = _remote('session-end', copy)
    if result.returncode != 0:
        print(f'Could not delete {copy} yet; its cleanup will retry: {result.stdout.strip()}', file=sys.stderr, flush=True)
    return result.returncode == 0


def start_keeper(copy):
    """Start the background process that deletes the copy once this process no longer holds it."""
    log = build_lock._lock_directory() / f'keeper-{copy}.log'
    with open(log, 'a', encoding='utf-8') as output:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'keeper', copy], cwd='/',
                         stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True)


def run_keeper(copy):
    """Wait until nobody holds the copy, then delete it.

    Keepers of one copy queue on a lock of their own, so a new holder's keeper never gives way to an
    earlier one that is just finishing.
    """
    turn = build_lock.acquire(f'keeper-{copy}', 'keeper')
    handle = build_lock.acquire(f'vm-{copy}', 'cleanup')
    try:
        for _ in range(10):
            if delete_copy(copy):
                return 0
            time.sleep(COPY_RETRY_SECONDS)
        return 1
    finally:
        handle.close()
        turn.close()


def claim_slot(note):
    """Take the lock of a copy nobody uses, clearing any leftover first; return its Lease or None.

    note: who asks, for the lock's holder note. Nothing is created yet. Raises CopyUnavailable when a
    free copy's leftovers could not be checked, which usually means the server does not answer.
    """
    unchecked = None
    for copy in COPY_PORTS:
        try:
            handle = build_lock.acquire(f'vm-{copy}', note, no_wait=True)
        except build_lock.BuildLockBusy:
            continue
        if delete_copy(copy):
            start_keeper(copy)
            return Lease(copy, handle, is_copy=True)
        handle.close()
        unchecked = copy
    if unchecked:
        raise CopyUnavailable(f'the server could not confirm that {unchecked} is clean', retry=True)
    return None


def _wait_until_ready(copy):
    """Wait until the copy answers over SSH; raise CopyUnavailable when it does not in time."""
    deadline = time.monotonic() + COPY_BOOT_SECONDS
    command = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', '-o', 'LogLevel=ERROR',
               *ssh_destination(copy), 'exit 0']
    while subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL).returncode != 0:
        if time.monotonic() >= deadline:
            raise CopyUnavailable(f'{copy} did not answer within {COPY_BOOT_SECONDS // 60} minutes', retry=False)
        time.sleep(POLL_SECONDS)


def _create_copy(repo):
    """Take, create and start a copy for a build; return its Lease once it answers.

    Raises CopyUnavailable when both copies are in use, the server has no room, or creation fails.
    """
    started = time.monotonic()
    lease = claim_slot(repo)
    if lease is None:
        raise CopyUnavailable('both temporary copies are in use', retry=True, retry_seconds=POLL_SECONDS)
    try:
        result = _remote('session-start', lease.host, WINDOWS_VM_COPY_NO_WAIT='1')
        if result.returncode != 0:
            raise CopyUnavailable(result.stdout.strip(), retry=result.returncode == NO_ROOM)
        print(f'Created {lease.host}; waiting for Windows to start', flush=True)
        _wait_until_ready(lease.host)
    except BaseException:
        lease.release()
        raise
    print(f'{lease.host} is ready after {time.monotonic() - started:.0f} s', flush=True)
    return lease


def acquire_build_vm(repo, win11_running, no_wait=False):
    """Return a Lease on win11, or on a temporary copy when win11 is busy.

    repo: the repository being built, for the holder note; win11_running: tells whether win11 is up.
    A build ahead gets BUILD_WAIT_SECONDS to finish before a copy is made; a test session gets none.
    While no copy can be had, this keeps waiting for whichever VM is free first.
    no_wait: never queue. A free copy is still used; otherwise BuildLockBusy is raised.
    """
    target = f'vm-{WIN11}'
    started = time.monotonic()
    next_attempt = started
    copies_possible = True
    announced = reason = None

    while True:
        # Phase 1: win11 first, whenever it is free. A session that just ended may have left it stopped.
        holder = build_lock.current_holder(target)
        stopped = holder is None and not win11_running()
        if holder is None and not stopped:
            try:
                return Lease(WIN11, build_lock.acquire(target, repo, no_wait=True))
            except build_lock.BuildLockBusy:
                holder = build_lock.current_holder(target)
        if holder and holder != announced:
            print(f'Waiting for another windows-build run on {target} ({holder})', flush=True)
            announced = holder

        # Phase 2: a copy, when waiting for win11 would take longer than making one.
        in_session = holder is not None and 'repo app-test' in holder
        long_wait = no_wait or stopped or in_session or time.monotonic() - started >= BUILD_WAIT_SECONDS
        if long_wait and copies_possible and time.monotonic() >= next_attempt:
            if reason is None:
                print('Using a temporary copy of win11 instead', flush=True)
            try:
                return _create_copy(repo)
            except CopyUnavailable as error:
                copies_possible = error.retry
                next_attempt = time.monotonic() + error.retry_seconds
                if str(error) != reason:
                    print(f'No temporary copy: {error}', flush=True)
                    reason = str(error)

        # Phase 3: nothing free. Give up when asked to, or when waiting cannot help.
        if no_wait:
            raise build_lock.BuildLockBusy(f'win11 is busy ({holder}) and no temporary copy can be used '
                                           f'({reason}); retry later or drop --no-wait to queue')
        if stopped and not copies_possible:
            raise RuntimeError(f'win11 was stopped while this build waited, and no copy can be used ({reason}); '
                               'start it with /development/windows-build-tools/vm/remote.sh up')
        time.sleep(POLL_SECONDS)


def hold_for_tests(minutes, owner, requester):
    """Hold a free copy for a test run, waiting for one if needed; its keeper deletes it afterwards.

    requester: pid of the shell that asked; if it is stopped while this waits, the request ends too.
    app-test.sh follows this output and reads the copy's name from the "holding" line.
    """
    lock_taken = build_lock.quit_with_requester(requester)
    end = time.localtime(time.time() + minutes * 60)
    expires = time.strftime('%Y-%m-%d ', end) + time.strftime('%I:%M', end).lstrip('0') \
        + (' a.m. ' if end.tm_hour < 12 else ' p.m. ') + time.strftime('%Z', end)
    note = f'app-test (owner {owner}), for {minutes} min, held until {expires}'
    lease = announced = None
    while lease is None:
        reason, pause = 'both are in use', POLL_SECONDS
        try:
            lease = claim_slot(note)
        except CopyUnavailable as error:
            reason, pause = str(error), error.retry_seconds
        if lease is None:
            if reason != announced:
                print(f'Waiting for a temporary copy: {reason}', flush=True)
                announced = reason
            time.sleep(pause)
    lock_taken()
    print(f'app-test: holding {lease.host} until {expires}; it is deleted then', flush=True)
    time.sleep(minutes * 60)
    print(f'app-test: time limit of {minutes} min reached; {lease.host} is being deleted', flush=True)
    return 0


if __name__ == '__main__':
    if len(sys.argv) == 5 and sys.argv[1] == 'hold':
        sys.exit(hold_for_tests(int(sys.argv[2]), sys.argv[3], int(sys.argv[4])))
    if len(sys.argv) == 3 and sys.argv[1] == 'keeper' and sys.argv[2] in COPY_PORTS:
        sys.exit(run_keeper(sys.argv[2]))
    sys.exit(__doc__)
