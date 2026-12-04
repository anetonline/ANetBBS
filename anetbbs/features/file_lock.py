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

    def lock_exclusive(fd):
        # Windows byte-range locks require a real byte and a stable offset.
        if os.fstat(fd).st_size == 0:
            os.write(fd, b'\0')
        os.lseek(fd, 0, os.SEEK_SET)
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                _wait()

    def unlock(fd):
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def lock_exclusive(fd):
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                _wait()

    def unlock(fd):
        fcntl.flock(fd, fcntl.LOCK_UN)
