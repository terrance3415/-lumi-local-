#!/usr/bin/env python3
"""Own a subprocess group until its controller exits or closes the control pipe."""
import os
import select
import signal
import subprocess
import sys


stopping = False


def stop(_signum, _frame):
    global stopping
    stopping = True


def main():
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    lock_fd = int(sys.argv[1])
    inherited = (lock_fd,) if lock_fd >= 0 else ()
    child = subprocess.Popen(sys.argv[2:], stdin=subprocess.PIPE, start_new_session=True,
                             pass_fds=inherited)
    try:
        while child.poll() is None and not stopping:
            ready, _, _ = select.select([0], [], [], 0.25)
            if ready and not os.read(0, 4096):
                break
        if child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
            except ProcessLookupError:
                pass
        return child.returncode if child.returncode is not None and child.returncode >= 0 else 1
    finally:
        child.stdin.close()


if __name__ == "__main__":
    sys.exit(main())
