#!/usr/bin/env python3
"""Deletes stray files that Emscripten CI test runs have left behind in the user's temp directory.

On Windows, also cleans the temp directory that master.cfg sets for CI runs, and the batch files that Buildbot leaves
in the worker directory.

On macOS, also cleans Clang's module cache, and the sockets that Firefox leaves in /private/tmp.

When run with sudo, cleans the directories of the user who invoked sudo, not that of root.

Usage: clean_emscripten_temp.py [--dry-run] [--min-age-hours N] [--worker-dir DIR]
"""

import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

UUID = r'[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}'

BINARYEN_CATEGORY = 'Binaryen tmp????????'
MULTIPROCESSING_CATEGORY = 'multiprocessing pymp-*'
GECKO_CATEGORY = 'Firefox crash helper pipes'
CHROME_CATEGORY = 'Empty Chrome temp dirs'
WORKER_BATCH_CATEGORY = 'Buildbot tmp????????.bat'

# Batch files newer than this are kept even if --min-age-hours is smaller, since deleting the batch file of a running
# command makes the command fail.
WORKER_BATCH_MIN_AGE_HOURS = 24

# The TEMP directory that master.cfg sets for CI runs on Windows. Keep in sync with master.cfg.
WINDOWS_CI_TEMP_DIR = 'C:\\buildbot\\temp'

# Categories of files in the user's temp directory:
# (description, regex that the whole name must match, whether the entry is a directory (None: either))
CATEGORIES = [
    ('emrun Firefox profiles', r'temp_emrun_firefox_profile_.+', True),
    ('Firefox tmp-*.xpi', r'tmp-[^.]+\.xpi', False),
    # Plugins (OpenH264, Widevine) that Firefox downloads to each new profile.
    ('Firefox tmpaddon*', r'tmpaddon(-[0-9a-f]+)?', False),
    ('<UUID>.zip', UUID + r'\.zip', False),
    ('emtest_*', r'emtest_.+', True),
    ('emscripten_temp*', r'emscripten_temp.*', None),
    ('emscripten_*.rsp.utf-8', r'emscripten_[a-z0-9_]{8}\.rsp\.utf-8', False),
    # Clang crash reproducers from test_other.test_bad_triple, which compiles a file named a.bc. Reproducers
    # of other crashes are named after their own source files, and are kept since they may be of interest.
    ('Clang a-*.bc/.sh', r'a-[0-9a-f]{6}\.(bc|sh)', False),
    # From Binaryen's test_asyncify.py. Any Python program can create files with names like these, so they are
    # only deleted if their contents match, see is_binaryen_test_file().
    (BINARYEN_CATEGORY, r'tmp[a-z0-9_]{8}', False),
    # Left by Python's multiprocessing module when a test run is killed. Other Python programs create these too, so
    # they are only deleted if they hold nothing but sockets, see is_multiprocessing_dir().
    (MULTIPROCESSING_CATEGORY, r'pymp-[a-z0-9_]{8}', True),
    # Only Chrome for Testing: regular Chrome uses the name com.google.Chrome.
    ('Chrome for Testing', r'\.?com\.google\.chrome\.for\.testing\..+', None),
    # Regular Chrome creates directories with these names too, so they are only deleted if there are no files in them,
    # see has_no_files().
    (CHROME_CATEGORY, r'(chrome_(url_fetcher_|BITS_|ComponentUnpacker_BeginUnzipping|Unpacker_BeginUnzipping)'
                      r'|chromium_chrome_(DO_|Unpacker_BeginUnzipping)|scoped_dir)\d+_\d+', True),
    # Named <UUID>-<pid>-<16 hex digits>. Only deleted if the database itself is gone, see is_live_sqlite_file().
    ('Orphaned SQLite -wal/-shm', UUID + r'-\d+-[0-9a-fA-F]{16}-(wal|shm)', False),
]

# Subdirectories of clang/ModuleCache in the macOS user cache directory. Tests that build with -fmodules add a new one
# for each Clang build. Clang recreates these when needed, so deleting one that is still of use only costs time.
MODULE_CACHE_CATEGORIES = [
    ('Clang module cache', r'[0-9A-Z]{8,16}', True),
]

# Files in the Buildbot worker directory on Windows. The worker writes each command to a batch file there, and leaves it
# behind if the worker is killed during the command. See is_worker_batch_file().
WORKER_CATEGORIES = [
    (WORKER_BATCH_CATEGORY, r'tmp[a-z0-9_]{8}\.bat', False),
]

# Files in /private/tmp on macOS. Only sockets whose process is gone are deleted, see is_stale_gecko_pipe().
PRIVATE_TMP_CATEGORIES = [
    (GECKO_CATEGORY, r'gecko-crash-helper-pipe\.\d+', False),
]


def get_darwin_user_dir(name):
    cmd = ['/usr/bin/getconf', name]
    # The directory is specific to each user, so under sudo, ask for it as the original user.
    if os.getuid() == 0 and os.environ.get('SUDO_USER'):
        cmd = ['/usr/bin/sudo', '-u', os.environ['SUDO_USER']] + cmd
    return subprocess.check_output(cmd, text=True).strip()


def get_temp_dirs():
    """Returns the temp directories to scan."""
    if sys.platform == 'darwin':
        return [get_darwin_user_dir('DARWIN_USER_TEMP_DIR')]
    dirs = [tempfile.gettempdir()]
    if sys.platform == 'win32':
        # CI runs override TEMP but not TMP. Python prefers TEMP, but browsers and Clang prefer TMP, so files are left in
        # both directories. Look up both, no matter if this script is run from CI or from a regular command prompt.
        dirs += [d for d in (os.environ.get('TMP'), WINDOWS_CI_TEMP_DIR) if d and os.path.isdir(d)]
    unique = {os.path.normcase(os.path.realpath(d)): d for d in reversed(dirs)}
    return list(reversed(unique.values()))


def is_worker_dir(path):
    """Returns whether this is the base directory of a Buildbot worker."""
    try:
        with open(os.path.join(path, 'buildbot.tac'), encoding='utf-8', errors='replace') as f:
            # Buildbot itself also looks for this line to recognize a worker directory.
            return re.search(r'^application\s*=.*[\'"]buildbot-worker[\'"]', f.read(), re.MULTILINE) is not None
    except OSError:
        return False


def find_worker_dirs():
    """Finds Buildbot workers in the parents of the current directory and of this script (CI steps run inside the
    worker directory), and directly under the home directory and the roots of the drives that these are on."""
    candidates = []
    roots = [os.path.expanduser('~'), os.environ.get('SystemDrive', 'C:') + os.sep]
    for path in (os.getcwd(), os.path.dirname(os.path.abspath(__file__))):
        while True:
            candidates.append(path)
            parent = os.path.dirname(path)
            if parent == path:
                break
            path = parent
        roots.append(path)
    for root in roots:
        try:
            with os.scandir(root) as it:
                candidates += [e.path for e in it if e.is_dir(follow_symlinks=False)]
        except OSError:
            pass
    unique = {os.path.normcase(os.path.realpath(d)): d for d in candidates if is_worker_dir(d)}
    return list(unique.values())


def get_scan_dirs(worker_dirs):
    """Returns a list of (directory, categories to delete from it)."""
    is_mac = sys.platform == 'darwin'
    scan_dirs = []
    for temp_dir in get_temp_dirs():
        if not os.path.isabs(temp_dir) or not os.path.isdir(temp_dir):
            sys.exit(f'Could not find the temp directory (got "{temp_dir}")')
        scan_dirs.append((temp_dir, CATEGORIES))
    if sys.platform == 'win32':
        for worker_dir in worker_dirs or []:
            if not is_worker_dir(worker_dir):
                sys.exit(f'"{worker_dir}" is not a Buildbot worker directory')
        scan_dirs += [(d, WORKER_CATEGORIES) for d in worker_dirs or find_worker_dirs()]
    if is_mac:
        cache_dir = get_darwin_user_dir('DARWIN_USER_CACHE_DIR')
        module_cache = os.path.join(cache_dir, 'clang', 'ModuleCache')
        if os.path.isabs(cache_dir) and os.path.isdir(module_cache):
            scan_dirs.append((module_cache, MODULE_CACHE_CATEGORIES))
        scan_dirs.append(('/private/tmp', PRIVATE_TMP_CATEGORIES))
    return scan_dirs


def get_owner_uid():
    """Returns the uid whose files to delete, or None on Windows."""
    if not hasattr(os, 'getuid'):
        return None
    if os.getuid() == 0 and os.environ.get('SUDO_UID'):
        return int(os.environ['SUDO_UID'])
    return os.getuid()


def find_category(categories, name, is_dir):
    for description, regex, want_dir in categories:
        if re.fullmatch(regex, name) and want_dir in (None, is_dir):
            return description
    return None


def is_live_sqlite_file(path):
    """Returns whether this is a -wal or -shm file of an SQLite database that still exists."""
    return path.endswith(('-wal', '-shm')) and os.path.lexists(path[:-4])


def is_binaryen_test_file(path, st):
    """Returns whether this is a file written by test_asyncify_imports or test_asyncify_too_many_locals."""
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        with open(path, 'rb') as f:
            head = f.read(256)
    except OSError:
        return False
    return head == b'env.sleep' or (head.startswith(b'(module') and b'(func $many-locals' in head)


def is_worker_batch_file(path):
    """Returns whether this starts like the batch files that Buildbot writes."""
    try:
        with open(path, 'rb') as f:
            return f.readline(16).rstrip() == b'@echo off'
    except OSError:
        return False


def is_multiprocessing_dir(path):
    """Returns whether the directory is empty, or contains only listener-* sockets."""
    try:
        with os.scandir(path) as it:
            return all(e.name.startswith('listener-') and stat.S_ISSOCK(e.stat(follow_symlinks=False).st_mode) for e in it)
    except OSError:
        return False


def has_no_files(path):
    """Returns whether the directory tree contains nothing but directories."""
    errors = []
    for root, dirs, files in os.walk(path, onerror=errors.append):
        if files or any(os.path.islink(os.path.join(root, d)) for d in dirs):
            return False
    return not errors


def is_stale_gecko_pipe(path, st):
    """Returns whether this is a socket, and the number at the end of its name is not the ID of a running process."""
    if not stat.S_ISSOCK(st.st_mode):
        return False
    try:
        os.kill(int(path.rsplit('.', 1)[1]), 0)  # Signal 0 only checks whether the process exists.
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        pass
    return False


def disk_usage(st):
    # st_blocks does not exist on Windows.
    return st.st_blocks * 512 if hasattr(st, 'st_blocks') else st.st_size


def tree_size(path, errors):
    """Returns the disk usage of a directory tree, without following symlinks."""
    total = disk_usage(os.lstat(path))
    for root, dirs, files in os.walk(path, onerror=errors.append):
        for name in dirs + files:
            try:
                total += disk_usage(os.lstat(os.path.join(root, name)))
            except OSError as e:
                errors.append(e)
    return total


def print_free_space(dirs):
    """Prints the free space of each disk that the given directories are on."""
    disks = {}
    for d in dirs:
        try:
            disks.setdefault(os.stat(d).st_dev, d)
        except OSError:
            pass
    print()
    for d in disks.values():
        try:
            usage = shutil.disk_usage(d)
        except OSError as e:
            print(f'Could not get the free disk space of {d}: {e}', file=sys.stderr)
            continue
        # On Windows, name the drive. Elsewhere, name the directory, since its mount point is not known.
        name = os.path.splitdrive(os.path.abspath(d))[0] or d
        print(f'Free disk space ({name}) {usage.free / 1e9:.1f} GB of {usage.total / 1e9:.1f} GB')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('-n', '--dry-run', action='store_true', help='only report what would be deleted')
    parser.add_argument('--min-age-hours', type=float, default=24,
                        help='skip entries modified more recently than this, since a running test may be using them (default: %(default)s)')
    parser.add_argument('--worker-dir', action='append', metavar='DIR',
                        help='Buildbot worker directory to clean, on Windows. Can be repeated (default: search for workers)')
    args = parser.parse_args()

    scan_dirs = get_scan_dirs(args.worker_dir)
    owner_uid = get_owner_uid()
    now = time.time()
    stats = {description: {'count': 0, 'size': 0, 'recent': 0, 'failed': 0}
             for _, categories in scan_dirs for description, _, _ in categories}
    unreadable = 0

    # List everything up front, so that the directories are not modified while they are being iterated.
    entries = []
    for scan_dir, categories in scan_dirs:
        print(f'{"Scanning" if args.dry_run else "Cleaning"} {scan_dir}')
        with os.scandir(scan_dir) as it:
            entries += [(entry, categories) for entry in it]

    for entry, categories in entries:
        try:
            st = os.lstat(entry.path)
        except FileNotFoundError:
            continue
        # Never touch symlinks, as this may run as root.
        if stat.S_ISLNK(st.st_mode):
            continue
        is_dir = stat.S_ISDIR(st.st_mode)
        category = find_category(categories, entry.name, is_dir)
        if not category or (owner_uid is not None and st.st_uid != owner_uid):
            continue
        if not is_dir and is_live_sqlite_file(entry.path):
            continue
        if category == BINARYEN_CATEGORY and not is_binaryen_test_file(entry.path, st):
            continue
        if category == MULTIPROCESSING_CATEGORY and not is_multiprocessing_dir(entry.path):
            continue
        if category == CHROME_CATEGORY and not has_no_files(entry.path):
            continue
        if category == WORKER_BATCH_CATEGORY and not is_worker_batch_file(entry.path):
            continue
        if category == GECKO_CATEGORY and not is_stale_gecko_pipe(entry.path, st):
            continue
        s = stats[category]
        min_age_hours = args.min_age_hours
        if category == WORKER_BATCH_CATEGORY:
            min_age_hours = max(min_age_hours, WORKER_BATCH_MIN_AGE_HOURS)
        if st.st_mtime > now - min_age_hours * 3600:
            s['recent'] += 1
            continue

        try:
            size_errors = []
            if is_dir:
                # emrun has left its profiles without read and execute permissions. Root can delete
                # them regardless, but this lets the owner do so without sudo as well.
                if not args.dry_run and (st.st_mode & stat.S_IRWXU) != stat.S_IRWXU:
                    os.chmod(entry.path, stat.S_IRWXU)
                size = tree_size(entry.path, size_errors)
                if not args.dry_run:
                    shutil.rmtree(entry.path)
            else:
                size = disk_usage(st)
                if not args.dry_run:
                    os.remove(entry.path)
        except OSError as e:
            s['failed'] += 1
            print(f'Failed to delete {entry.path}: {e}', file=sys.stderr)
            continue
        s['count'] += 1
        s['size'] += size
        unreadable += bool(size_errors)

    print(f'\n{"Category":<28}{"Would delete" if args.dry_run else "Deleted":>13}{"Size (MB)":>13}{"Too recent":>13}{"Failed":>9}')
    total = {key: sum(s[key] for s in stats.values()) for key in ('count', 'size', 'recent', 'failed')}
    for description, s in list(stats.items()) + [('Total', total)]:
        print(f'{description:<28}{s["count"]:>13}{s["size"] / 1e6:>13.1f}{s["recent"]:>13}{s["failed"]:>9}')
    if unreadable:
        print(f'\n{unreadable} directories could not be fully read, so the real size is larger. Run with sudo to measure them.')

    print_free_space([scan_dir for scan_dir, _ in scan_dirs])

    return 1 if total['failed'] else 0


if __name__ == '__main__':
    sys.exit(main())
