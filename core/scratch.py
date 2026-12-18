"""Owned, recoverable disk scratch; never used for saved review media."""
import os
import re
import shutil
import stat
import tempfile
import threading
import time

_MARKER = '.framereviewer-lease'
_RECOVERY = '.keep-recovery'
_SIGNATURE = b'FrameReviewer scratch lease v1\n'
_PRIVATE_KINDS = ('anchors', 'audio', 'export-input')
_STAGE_KIND = 'export'
_STARTUP_AGE = 60.0
# A decoder/encoder orphaned by a Maya crash might continue writing briefly.
_EXPORT_STAGE_AGE = 15 * 60.0
_THREAD_LOCK = threading.Lock()
_sweeper = None


def _uid():
    return os.getuid() if hasattr(os, 'getuid') else None


def _normal(st, kind):
    return (kind(st.st_mode)
            and not getattr(st, 'st_file_attributes', 0) & 0x400
            and (_uid() is None or st.st_uid == _uid()))


def _checked_dir(path):
    st = os.lstat(path)
    if not _normal(st, stat.S_ISDIR):
        raise OSError('Unsafe FrameReviewer scratch directory: ' + path)
    return st.st_dev, st.st_ino


def _root():
    identity = _uid()
    tag = str(identity) if identity is not None else 'user'
    path = os.path.join(tempfile.gettempdir(), 'framereviewer-scratch-v1-' + tag)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    _checked_dir(path)
    if os.name == 'posix' and os.lstat(path).st_mode & 0o077:
        raise OSError('FrameReviewer scratch directory is not private: ' + path)
    return path


def _lock(handle):
    if os.name == 'nt':
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _lease_file(path, create):
    marker = os.path.join(path, _MARKER)
    flags = os.O_RDWR | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    else:
        before = os.lstat(marker)
        if not _normal(before, stat.S_ISREG):
            raise OSError('Unsafe FrameReviewer scratch lease')
    fd = os.open(marker, flags, 0o600)
    handle = os.fdopen(fd, 'r+b', buffering=0)
    try:
        current = os.fstat(fd)
        if not _normal(current, stat.S_ISREG) or current.st_nlink != 1:
            raise OSError('Unsafe FrameReviewer scratch lease')
        after = os.lstat(marker)
        if ((after.st_dev, after.st_ino) != (current.st_dev, current.st_ino)
                or not _normal(after, stat.S_ISREG)):
            raise OSError('FrameReviewer scratch lease was replaced')
        _lock(handle)
        handle.seek(0)
        if create:
            handle.write(_SIGNATURE)
        elif handle.read(len(_SIGNATURE) + 1) != _SIGNATURE:
            raise OSError('Not a FrameReviewer scratch lease')
    except BaseException:
        handle.close()
        raise
    return handle


def _clear(path, identity, handle):
    """Retain the lease if a partial cleanup needs retry on the next launch."""
    try:
        if _checked_dir(path) != identity:
            return False
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name == _MARKER:
                    continue
                try:
                    attrs = entry.stat(follow_symlinks=False)
                    if getattr(attrs, 'st_file_attributes', 0) & 0x400:
                        # Windows junctions/directories must not be followed.
                        if entry.is_dir(follow_symlinks=False):
                            os.rmdir(entry.path)
                        else:
                            os.unlink(entry.path)
                    elif entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.path)
                    else:
                        os.unlink(entry.path)
                except FileNotFoundError:
                    pass
        if _checked_dir(path) != identity:
            return False
        if os.name == 'nt':
            handle.close()  # Windows cannot unlink a locked lease.
        os.unlink(os.path.join(path, _MARKER))
        os.rmdir(path)
        return True
    except OSError:
        return False
    finally:
        handle.close()


def sweep_scratch(parent=None, *, min_age=None, _scratch_root=None):
    """Reclaim only verified, unlocked directories of the expected kind.

    Destination staging is inspected only when that destination is exported
    to again. Its grace period also protects a still-exiting orphan encoder.
    Prefix-only legacy directories are intentionally never deleted.
    """
    age = (_STARTUP_AGE if parent is None else _EXPORT_STAGE_AGE) if min_age is None else min_age
    kinds = _PRIVATE_KINDS if parent is None else (_STAGE_KIND,)
    pattern = re.compile(r'^\.framereviewer-(?:{})-[a-z0-9_]{{8}}$'.format('|'.join(kinds)))
    try:
        root = (_scratch_root or _root()) if parent is None else os.path.realpath(parent)
        cutoff = time.time() - age
        with os.scandir(root) as entries:
            names = [entry.name for entry in entries if pattern.fullmatch(entry.name)]
    except OSError:
        return 0
    removed = 0
    for name in names:
        path = os.path.join(root, name)
        try:
            identity = _checked_dir(path)
            st = os.lstat(path)
            if st.st_mtime > cutoff or os.path.lexists(os.path.join(path, _RECOVERY)):
                continue
            handle = _lease_file(path, create=False)
        except OSError:
            continue  # Live, unmarked, symlink, another owner, or unavailable.
        try:
            # Even without a parent lease, an orphan decoder or encoder
            # that is still writing should not be removed.
            with os.scandir(path) as children:
                is_recent = any(entry.stat(follow_symlinks=False).st_mtime > cutoff
                                for entry in children)
        except OSError:
            is_recent = True
        if is_recent:
            handle.close()
            continue
        removed += _clear(path, identity, handle)
    return removed


def _sweep_at_open():
    try:
        # Keep both passes tied to the same directory even if the Python
        # host changes tempfile's settings while the daemon is asleep.
        root = _root()
    except OSError:
        return
    sweep_scratch(_scratch_root=root)
    # An immediate reopen after a crash may see the scratch inside its grace
    # period. Sleep off the UI thread, then revisit it once without a reopen.
    time.sleep(_STARTUP_AGE + 0.05)
    sweep_scratch(_scratch_root=root)


def start_scratch_sweep():
    """A best-effort sweep on opening the viewer, never on Maya's UI thread."""
    global _sweeper
    with _THREAD_LOCK:
        if _sweeper is not None and _sweeper.is_alive():
            return
        _sweeper = threading.Thread(target=_sweep_at_open, name='FrameReviewerScratch',
                                    daemon=True)
        _sweeper.start()


class ScratchDirectory:
    """A directory whose owner holds an OS lease for the whole operation."""

    def __init__(self, kind, parent=None):
        if kind not in (_PRIVATE_KINDS if parent is None else (_STAGE_KIND,)):
            raise ValueError('Invalid FrameReviewer scratch kind or destination')
        root = _root() if parent is None else os.path.realpath(parent)
        self.path = tempfile.mkdtemp(prefix='.framereviewer-' + kind + '-', dir=root)
        try:
            self._identity = _checked_dir(self.path)
            self._lease = _lease_file(self.path, create=True)
        except BaseException:
            shutil.rmtree(self.path, ignore_errors=True)
            raise

    @property
    def lease_fd(self):
        return self._lease.fileno()

    def protect(self):
        """Pin backups which may need recovery if the host exits mid-commit."""
        with open(os.path.join(self.path, _RECOVERY), 'xb') as marker:
            marker.write(b'FrameReviewer recovery files; do not prune automatically.\n')

    def close(self, discard=True):
        handle, self._lease = self._lease, None
        if handle is not None:
            if discard:
                _clear(self.path, self._identity, handle)
            else:
                handle.close()

    def __enter__(self):
        return self.path

    def __exit__(self, *exc):
        self.close()
