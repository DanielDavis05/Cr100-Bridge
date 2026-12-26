"""Lifetime of an inherited, exclusive lease for a radio helper."""
import errno
import fcntl
import os
import stat
import threading


def acquire_lease(path, helper):
    """Return a locked descriptor to pass to exactly one helper via pass_fds."""
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW |
                         os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0), 0o600)
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.geteuid()):
            raise OSError(errno.EPERM, 'Unsafe %s lease file' % helper)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise OSError(errno.EBUSY, 'Another %s owns the radio lease' % helper) from error
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


class LeasedHelper:
    """Common parent-side cleanup. Only the owner decides when to start a new child."""

    def __init__(self):
        self._state_lock, self._pipe_lock = threading.Lock(), threading.Lock()
        self._process = self._lease_fd = None
        self._retiring = self._closed = False

    def _close_pipes(self, process):
        with self._pipe_lock:
            for stream in (getattr(process, 'stdin', None), process.stdout):
                if stream is not None:
                    try: stream.close()
                    except OSError: pass

    def _release_lease(self):
        with self._state_lock:
            descriptor, self._lease_fd = self._lease_fd, None
        if descriptor is not None:
            # Never unlink or explicitly unlock. The child must retain its own
            # reference to the locked open-file description until it really exits.
            os.close(descriptor)

    def _retire(self):
        with self._state_lock:
            process = self._process
            self._retiring = True
        if process is not None:
            try: process.kill()
            except OSError: pass
            self._close_pipes(process)
            process.poll()  # Never wait for a kernel-stuck PID.
        self._release_lease()
