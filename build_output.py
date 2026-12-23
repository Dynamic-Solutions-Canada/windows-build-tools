"""Create, find and prune the per-run folders under <repo>/.artifacts/windows-build/ (LAYOUT-10).

Each run of either transport (local Windows or a VM) writes its logs, result.json and packages to
its own folder named "<UTC timestamp>-<8 hex characters>". Nothing used to remove them, so an
active app gathered about a hundred a month (over 40 GB across the apps by December 2026). Every
new run now keeps the newest few and removes the rest, never touching a build that --skip-build
could still reinstall or one that may still be running.
"""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import sys
import time
import uuid

import stage_cleanup

# This run plus the three before it, the same depth LOG-2 keeps for app logs.
KEEP_RECENT_BUILDS = 4
# Local and VM builds hold separate locks, so another run of the same repo may still be writing
# its folder. A folder without a result.json that changed within this window is left alone.
IN_PROGRESS_SECONDS = 24 * 60 * 60
# Only folders named like a build ID are ever removed; anything else in the folder is left alone.
BUILD_NAME = re.compile(r'^\d{8}T\d{6}Z-[0-9a-f]{8}$')


def builds_root(repo):
    """The folder holding every build run of `repo`."""
    return Path(repo) / '.artifacts' / 'windows-build'


def create_build_output(repo):
    """Create this run's output folder, then prune old runs around it; return the new folder.

    Pruning runs after the folder exists so this run counts as one of the kept builds. Removed
    folders are printed; a failed removal is reported and never stops the build.
    """
    build_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    output = builds_root(repo) / build_id
    output.mkdir(parents=True)
    for old_build in prune_old_builds(repo):
        print(f'Removed old build output: {old_build}', flush=True)
    return output


def _read_result(folder):
    """The folder's result.json as a dict, or None when it is missing or unreadable."""
    try:
        return json.loads((folder / 'result.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return None


def _reusable_key(result):
    """(platform, store_identity) of a successful dev build --skip-build can reuse, else None."""
    if not result or not result.get('success') or not result.get('dev'):
        return None
    return (result.get('platform'), bool(result.get('store_identity', False)))


def latest_dev_package(repo, platform, store_identity=False):
    """Find the newest successful dev artifact for this platform and package family.

    Failed builds, non-dev builds and the other package family (Store identity or dev identity)
    are skipped. Raises FileNotFoundError when there is none to reuse.
    """
    for path in sorted(builds_root(repo).glob('*/result.json'), reverse=True):
        if _reusable_key(_read_result(path.parent)) == (platform, store_identity):
            return path.parent
    raise FileNotFoundError('No successful dev package for this platform; run npm run build:desktop first')


def dev_versions(repo):
    """Versions of the successful dev builds still kept for `repo`, in no particular order."""
    results = (_read_result(path.parent) for path in builds_root(repo).glob('*/result.json'))
    return [result['version'] for result in results if _reusable_key(result) and result.get('version')]


def _protected_builds(builds, keep, now):
    """The subset of `builds` (newest first) that pruning must keep.

    That is the `keep` newest, the newest reusable dev build for each platform and package family
    (what latest_dev_package would return), and any unfinished build that may still be running.
    """
    protected = set(builds[:keep])
    reusable_seen = set()
    for folder in builds:
        result = _read_result(folder)
        key = _reusable_key(result)
        if key is not None and key not in reusable_seen:
            reusable_seen.add(key)
            protected.add(folder)
        if result is None:
            try:
                running = now - stage_cleanup.last_change(folder) < IN_PROGRESS_SECONDS
            except OSError:
                running = True  # Cannot tell; keeping it is the safe choice.
            if running:
                protected.add(folder)
    return protected


def prune_old_builds(repo, keep=KEEP_RECENT_BUILDS, now=None):
    """Remove old build folders of `repo`; return the removed paths, oldest first.

    `keep` is how many of the newest builds always stay. `now` (epoch seconds) is for tests.
    A folder that cannot be removed is reported on stderr and skipped, so pruning never fails
    a build.
    """
    root = builds_root(repo)
    if not root.is_dir():
        return []
    now = time.time() if now is None else now

    # Build IDs start with a UTC timestamp, so a reverse name sort is newest first.
    builds = sorted(
        (entry for entry in root.iterdir()
         if entry.is_dir() and not entry.is_symlink() and BUILD_NAME.match(entry.name)),
        reverse=True,
    )
    protected = _protected_builds(builds, keep, now)

    removed = []
    for folder in reversed(builds):
        if folder in protected:
            continue
        try:
            shutil.rmtree(folder)
        except OSError as error:
            print(f'Warning: old build output not removed ({error.strerror}): {folder}',
                  file=sys.stderr, flush=True)
            continue
        removed.append(folder)
    return removed
