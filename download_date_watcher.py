#!/usr/bin/env python3
"""Sort new items in the Downloads root into a folder named for today's date.

When a file or folder appears directly in the Downloads root, it is moved into
Downloads/<YYYY>-<MM>-<DD> <Day>, for example Downloads/2026-10-10 Sat. That folder is
created if it does not exist yet. Only the root is watched: anything already
inside a subfolder is left alone.

Usage:
    python3 download_date_watcher.py [download_dir ...]
    Defaults to ~/Downloads if no paths are given. Each folder gets its own
    date subfolders inside it.

Logs one line per move to ~/Library/Logs/download_date_watcher.log and rotates
that file in place, keeping LOGFILE_BACKUP_COUNT rolled copies.
"""

import os
import sys
import time
import shutil
import logging
import subprocess
import threading
from datetime import date, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

DEFAULT_DOWNLOAD_DIR = os.path.expanduser("~/Downloads")

# strftime pattern for the date folders, e.g. "2026-10-10 Sat". The year-first
# form sorts chronologically in Finder.
DATE_FORMAT = "%Y-%m-%d %a"

# Browsers and download tools write partial downloads under these suffixes and
# rename them when finished. Moving one mid-download would break the download,
# so they are skipped until they are renamed to their final name. Firefox also
# leaves an empty placeholder under the final name while the data goes into
# the .part file, so a name with a partial copy beside it is skipped too.
TEMP_SUFFIXES = (
    ".crdownload", ".download", ".part", ".partial", ".tmp", ".temp",
    ".opdownload", ".downloading", ".unfinished", ".filepart", ".!qb", ".ytdl",
)

# A new item is moved only once its size stops changing, so a download or an
# unzip that is still writing is not split from its own folder.
STABLE_INTERVAL = 2  # seconds between size checks
STABLE_CHECKS = 2  # consecutive unchanged checks required
MAX_STABLE_CHECKS = 150  # give up waiting after about 5 minutes and move anyway

POLL_SECONDS = 30  # rescan the root this often, in case an event is missed

# Spoken with the macOS `say` command after a new item is moved. Set to "" for silence.
ANNOUNCEMENT = "Download processed"
ANNOUNCE_COOLDOWN = 30  # seconds; moves inside this window of the last announcement stay quiet

LOGFILE_PATH = os.path.expanduser("~/Library/Logs/download_date_watcher.log")
LOGFILE_MAX_BYTES = 1 * 1024 * 1024  # roll over at 1 MiB
LOGFILE_BACKUP_COUNT = 5  # keep 5 rolled files, so at most ~6 MiB of history

LOG_FORMAT = logging.Formatter("%(asctime)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

log = logging.getLogger(__name__)

_announce_lock = threading.Lock()
_last_announced = None  # time.monotonic() of the last announcement


def configure_logging(log_path=LOGFILE_PATH):
    """Log to a size-rotated file and to the terminal."""
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=LOGFILE_MAX_BYTES,
        backupCount=LOGFILE_BACKUP_COUNT,
        encoding="utf-8",
    )
    stream_handler = logging.StreamHandler()
    for handler in (file_handler, stream_handler):
        handler.setFormatter(LOG_FORMAT)

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(file_handler)
    root.addHandler(stream_handler)


def is_date_folder_name(name):
    """True for names this tool creates, such as 2026-10-10 Sat."""
    try:
        datetime.strptime(name, DATE_FORMAT)
    except ValueError:
        return False
    return True


def is_temp_or_hidden(name):
    """Hidden files such as .DS_Store, and browser partial downloads."""
    return name.startswith(".") or name.lower().endswith(TEMP_SUFFIXES)


def partial_stems(names):
    """The lowercased names of in-progress downloads, minus their partial suffix."""
    stems = []
    for name in names:
        lower = name.lower()
        for suffix in TEMP_SUFFIXES:
            if lower.endswith(suffix):
                stems.append(lower[: -len(suffix)])
                break
    return stems


def is_placeholder(name, size, stems):
    """True if `name` is the placeholder for one of the partial downloads.

    Firefox leaves an empty file under the final name while the data goes into
    a partial file. That file is the final name plus ".part" (report.pdf.part),
    or the final name with a random token inserted: for
    solidcraft-0.59.0-macos.dmg it wrote solidcraft-0.AxhASs5-.59.0-macos.dmg.part.
    So an empty file counts as a placeholder when a partial's name is its own
    name with extra characters inserted somewhere.
    """
    name = name.lower()
    for stem in stems:
        if stem == name:
            return True
        if size != 0 or len(stem) <= len(name):
            continue
        common = 0  # length of the shared prefix
        while common < len(name) and name[common] == stem[common]:
            common += 1
        if common < len(name) and stem.endswith(name[common:]):
            return True
    return False


def has_temp_sibling(path):
    """True while a partial download that this name is the placeholder for sits beside it."""
    path = Path(path)
    try:
        names = os.listdir(path.parent)
        st = os.lstat(path)
    except OSError:
        return False
    size = st.st_size if os.path.isfile(path) else -1  # only an empty file can be a fuzzy placeholder
    return is_placeholder(path.name, size, partial_stems(names))


def is_wanted(path):
    """Whether a new root entry should be sorted at all."""
    if is_temp_or_hidden(path.name):
        return False
    if path.is_dir() and is_date_folder_name(path.name):  # never sort a date folder into itself
        return False
    return True


def signature(path):
    """A value that changes whenever the file or anything inside the folder changes."""
    if not path.is_dir():
        return path.stat().st_size
    total = 0
    count = 0
    for dirpath, dirnames, filenames in os.walk(path):
        for name in dirnames + filenames:
            count += 1
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass  # vanished between listing and stat
    return (count, total)


def wait_until_stable(path):
    """Return once the item has stopped changing, or after the wait cap."""
    last = None
    unchanged = 0
    for _ in range(MAX_STABLE_CHECKS):
        current = signature(path)
        if current == last:
            unchanged += 1
            if unchanged >= STABLE_CHECKS:
                return
        else:
            last = current
            unchanged = 0
        time.sleep(STABLE_INTERVAL)
    log.warning("still changing after wait cap, moving anyway: %s", path)


def unique_destination(dest):
    """Return dest, or dest with a ' (n)' suffix if that name is already taken."""
    if not os.path.lexists(dest):
        return dest
    if dest.is_dir():
        stem, suffix = dest.name, ""
    else:
        stem, suffix = dest.stem, dest.suffix
    counter = 1
    while True:
        candidate = dest.with_name(f"{stem} ({counter}){suffix}")
        if not os.path.lexists(candidate):
            return candidate
        counter += 1


def date_added(path):
    """The local date macOS recorded as this item's Date Added, or None."""
    try:
        out = subprocess.run(
            ["mdls", "-raw", "-name", "kMDItemDateAdded", str(path)],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    if not out or out == "(null)":
        return None
    try:
        added = datetime.strptime(out, "%Y-%m-%d %H:%M:%S %z")
    except ValueError:
        return None
    return added.astimezone().date()


def item_date(path):
    """Date Added if macOS recorded it, otherwise the modification date."""
    return date_added(path) or datetime.fromtimestamp(os.lstat(path).st_mtime).date()


def announce():
    """Speak ANNOUNCEMENT unless one was spoken in the last ANNOUNCE_COOLDOWN
    seconds. A failure here is logged and otherwise ignored."""
    global _last_announced
    if not ANNOUNCEMENT:
        return
    with _announce_lock:
        now = time.monotonic()
        if _last_announced is not None and now - _last_announced < ANNOUNCE_COOLDOWN:
            return
        _last_announced = now
    try:
        subprocess.run(["say", ANNOUNCEMENT], check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("could not announce: %s", e)


class DownloadDateHandler(FileSystemEventHandler):
    """Files every new entry that appears in the Downloads root.

    The watcher is non-recursive, and on macOS FSEvents does not report
    directory creation at that level, so per-event paths can't be trusted to
    catch new folders. Instead, any event touching the root (and a periodic
    poll from main) rescans the root's entries. An entry is new when its inode
    was not present at the previous scan. Inodes mean a plain rename of an item
    already in the root is not new, while a browser renaming its temp file to
    the final name is.
    """

    def __init__(self, download_dir):
        super().__init__()
        self.root = Path(os.path.abspath(download_dir))
        self._known = set()
        self._lock = threading.Lock()
        self._flight_lock = threading.Lock()
        self._in_flight = set()  # paths currently being waited on or moved
        # Everything already loose in the root at startup. main() files these
        # by their Date Added, so items left behind by an outage still get sorted.
        self.startup_items = self.scan()

    def on_any_event(self, event):
        self.file_fresh(self.scan())

    def scan(self):
        """Return the wanted entries that appeared since the last scan."""
        with self._lock:
            try:
                entries = list(os.scandir(self.root))
            except OSError as e:
                log.warning("could not list %s: %s", self.root, e)
                return []

            stems = partial_stems(e.name for e in entries)
            settled = set()
            fresh = []
            for entry in entries:
                # Partial downloads stay out of `settled`, so the rename to the
                # final name shows up as new.
                if is_temp_or_hidden(entry.name):
                    continue
                try:
                    ino = entry.inode()
                except OSError:
                    continue
                if ino not in self._known and stems:
                    try:
                        size = entry.stat(follow_symlinks=False).st_size if entry.is_file(follow_symlinks=False) else -1
                    except OSError:
                        continue
                    if is_placeholder(entry.name, size, stems):
                        continue  # placeholder for a download still in progress
                settled.add(ino)
                if ino not in self._known:
                    fresh.append(Path(entry.path))
            self._known = settled
        return [path for path in fresh if is_wanted(path)]

    def file_fresh(self, paths, day=None):
        """File each path in its own thread. `day` None means today."""
        for path in paths:
            with self._flight_lock:
                if path in self._in_flight:
                    continue  # already being filed
                self._in_flight.add(path)
            threading.Thread(target=self._file, args=(path, day), daemon=True).start()

    def _file(self, path, day):
        try:
            wait_until_stable(path)
            if not os.path.lexists(path):
                return  # moved or removed while we were waiting
            if has_temp_sibling(path):
                # Left in place. When the partial file is renamed to this name,
                # the finished file shows up as new and is filed then.
                log.info("waiting  %s, a partial download is still beside it", path)
                return
            folder = (day or date.today()).strftime(DATE_FORMAT)
            target_dir = self.root / folder
            target_dir.mkdir(exist_ok=True)
            dest = unique_destination(target_dir / path.name)
            shutil.move(str(path), str(dest))
            log.info("moved    %s -> %s", path, dest)
            if day is None:  # a live arrival; the startup sweep stays quiet
                announce()
        except FileNotFoundError:
            pass  # moved or removed by something else while we waited
        except OSError as e:
            log.warning("could not move %s: %s", path, e)
        finally:
            with self._flight_lock:
                self._in_flight.discard(path)


def main():
    configure_logging()

    requested = [os.path.expanduser(d) for d in (sys.argv[1:] or [DEFAULT_DOWNLOAD_DIR])]
    handlers = []
    observer = Observer()
    for download_dir in requested:
        if not os.path.isdir(download_dir):
            log.warning("skipping non-existent directory: %s", download_dir)
            continue
        handler = DownloadDateHandler(download_dir)
        observer.schedule(handler, download_dir, recursive=False)
        handlers.append(handler)
        log.info("watching  %s", download_dir)

    if not handlers:
        log.error("nothing to watch, exiting")
        return 1

    observer.start()

    for handler in handlers:
        loose = handler.startup_items
        if loose:
            log.info("sorting %d item(s) already in %s", len(loose), handler.root)
        for path in loose:
            handler.file_fresh([path], day=item_date(path))

    try:
        ticks = 0
        while True:
            time.sleep(1)
            ticks += 1
            if ticks % POLL_SECONDS == 0:
                for handler in handlers:
                    handler.file_fresh(handler.scan())  # backstop in case the observer misses an event
    except KeyboardInterrupt:
        pass
    finally:
        observer.stop()
        observer.join()
    return 0


if __name__ == "__main__":
    sys.exit(main())
