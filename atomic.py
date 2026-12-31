"""Atomic file writes: write to a temp file, then os.replace over the target.

Prevents truncated/corrupt vacancies.md or analyses.json if a process is
interrupted or the Flask app and cron scripts write at the same time.
"""
import os
import tempfile
from contextlib import contextmanager


@contextmanager
def atomic_write(path, encoding="utf-8"):
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp_", suffix=os.path.basename(path))
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            yield f
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, os.stat(path).st_mode & 0o777)
        except OSError:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
