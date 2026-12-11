"""Real exclusive advisory locks on the two supported host platforms."""
import os
import errno
import time


def _wait():
    # Resolve sleep through the module: Eventlet patches it cooperatively in
    # the web runtime, while native terminal/worker threads release the GIL.
    # A blocking OS lock would freeze a web worker whose lock owner yielded
    # to its scanner subprocess in another greenlet.
    time.sleep(0.025)

if os.name == 'nt':
    import msvcrt

    def try_lock_exclusive(fd):
        """Take the lock without waiting. Returns False if another holder has it."""
        # Windows byte-range locks require a real byte and a stable offset.
        if os.fstat(fd).st_size == 0:
            os.write(fd, b'\0')
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            return False

    def unlock(fd):
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def try_lock_exclusive(fd):
        """Take the lock without waiting. Returns False if another holder has it."""
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def unlock(fd):
        fcntl.flock(fd, fcntl.LOCK_UN)


def lock_exclusive(fd):
    """Wait until the lock is taken, yielding between attempts (see _wait)."""
    while not try_lock_exclusive(fd):
        _wait()
