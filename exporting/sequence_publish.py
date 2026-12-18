"""Publish a verified image sequence without truncating the prior output."""
import os
import stat

from .spec import sequence_files


class SequenceRecoveryError(RuntimeError):
    """Publication could not restore one or more files; backups must remain."""


def _identity(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError('A sequence frame path is not a regular file: ' + path)
    return info.st_dev, info.st_ino


def _check_path(path, expected):
    if _identity(path) != expected:
        raise RuntimeError('Sequence changed while publishing: ' + path)


def publish_sequence(stage, staged_pattern, requested, overwrite, check_cancelled):
    """Publish only matching frames; restore original links on any failure.

    The destination may contain unrelated files, so an atomic whole-folder
    swap is not safe. Each frame is published atomically, and prior frames
    stay backed up until all changes succeed. An exclusive hard link is also
    safe when a previously empty destination races with another producer.
    """
    requested = os.path.abspath(requested)
    folder = os.path.dirname(requested)
    staged = sequence_files(staged_pattern)
    old = sequence_files(requested, include_nonfiles=True)
    if old and not overwrite:
        raise FileExistsError('Image sequence already exists: {}'.format(requested))

    original = {path: _identity(path) for path in old}
    backups = {}
    if old:
        # Never sweep a backup after a host crash halfway through publication.
        stage.protect()
        previous = os.path.join(stage.path, 'previous')
        os.mkdir(previous)
        for path, identity in original.items():
            check_cancelled()
            backup = os.path.join(previous, os.path.basename(path))
            os.link(path, backup, follow_symlinks=False)
            _check_path(backup, identity)
            backups[path] = backup

    applied = []
    try:
        for encoded in staged:
            check_cancelled()
            path = os.path.join(folder, os.path.basename(encoded))
            delivered = _identity(encoded)
            if path in original:
                _check_path(path, original[path])
                os.replace(encoded, path)
            else:
                os.link(encoded, path, follow_symlinks=False)
            applied.append((path, delivered))
        new_paths = {path for path, _ in applied}
        for path in old:
            if path in new_paths:
                continue
            check_cancelled()
            _check_path(path, original[path])
            os.unlink(path)
            applied.append((path, None))
        check_cancelled()
    except Exception as exc:
        missing = []
        for path, delivered in reversed(applied):
            try:
                current = _identity(path)
                backup = backups.get(path)
                if backup is not None:
                    if current is None:
                        os.link(backup, path, follow_symlinks=False)
                    else:
                        _check_path(path, delivered)
                        os.replace(backup, path)
                elif current == delivered and current is not None:
                    os.unlink(path)
            except Exception:
                missing.append(path)
        if missing:
            raise SequenceRecoveryError(
                '{}. Incomplete sequence rollback; recovery files kept at {}'.format(
                    exc, stage.path)) from exc
        raise
