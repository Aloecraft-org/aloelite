# ./manager/engine/mount_child.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
manager.engine.mount_child — one FUSE mount, in a process of its own.

Entry point: `python -m manager.engine.mount_child`, started by the
supervisor (manager/engine/supervisor.py), never by hand.

Protocol, configurable here:
  stdin   line 1: the job, one JSON object (JOB_FIELDS). The PIN travels
          here, never in argv or the environment, so `ps` cannot see it.
          After that, stdin stays open for the mount's life: EOF means
          "stop". The supervisor closes it to unmount, and a manager that
          dies, however it dies, closes it too, so no mount outlives it.
  stdout  at most one line: the error that ended the mount, as JSON
          {"error": <exception class name>, "message": <text>}. Nothing
          else is written there: stray output goes to stderr.
  stderr  the mount's log, inherited from the manager.
  exit    0 after a clean unmount, EXIT_FAILED after an error.

Why a process per mount: pyfuse3 keeps ONE session per process (module
globals), so a second mount in the manager's own process took over the
first one's session and froze the manager. A process also confines a crash
(segfault, OOM kill) to the one volume.
"""

from __future__ import annotations

import json
import os
import sys
import threading

# Keys of the job line on stdin.
JOB_FIELDS = ("sqlite_path", "volume", "mountpoint", "pin_hex", "allow_other", "create")

# Exit status after an error (the error itself is on stdout).
EXIT_FAILED = 1


def main() -> int:
    status = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)  # anything else printed lands in the log, not the status
    job = json.loads(sys.stdin.readline())
    import logging

    logging.basicConfig(
        level=logging.INFO,
        format=f"%(asctime)s mount[{job['volume']}] %(name)s %(levelname)s %(message)s",
    )
    stop = threading.Event()
    threading.Thread(target=_stop_at_eof, args=(stop,), daemon=True).start()
    try:
        _mount(job, stop)
    except BaseException as e:  # noqa: BLE001 - reported to the supervisor
        e = _single(e)
        status.write(json.dumps({"error": type(e).__name__, "message": str(e)}))
        status.write("\n")
        status.flush()
        return EXIT_FAILED
    return 0


# depth: running the mount


def _single(e: BaseException) -> BaseException:
    """The one error inside trio's exception group, when there is one."""
    while isinstance(e, BaseExceptionGroup) and len(e.exceptions) == 1:
        e = e.exceptions[0]
    return e


def _stop_at_eof(stop: threading.Event) -> None:
    while sys.stdin.readline():
        pass
    stop.set()


def _mount(job: dict, stop: threading.Event) -> None:
    import functools

    import trio

    from aloelite.fuse import fuse_main

    pin = bytes.fromhex(job["pin_hex"]) if job["pin_hex"] is not None else None
    trio.run(
        functools.partial(
            fuse_main,
            job["sqlite_path"],
            job["volume"],
            job["mountpoint"],
            pin,
            stop_event=stop,
            allow_other=job["allow_other"],
            create=job["create"],
        )
    )


if __name__ == "__main__":
    sys.exit(main())

# Copyright Michael Godfrey 2026 | aloecraft.org <michael@aloecraft.org>
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
