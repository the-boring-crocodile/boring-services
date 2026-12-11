"""Attach this process to a kill-on-close job before starting a user's MCP program."""

import subprocess
import sys


def main() -> int:
    import win32api
    import win32job

    job = win32job.CreateJobObject(None, "")
    try:
        limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
        # The non-inherited handle belongs to this wrapper alone. Assignment precedes
        # Popen, so killing the wrapper during startup cannot strand an MCP child.
        win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
        return subprocess.call(sys.argv[1:], stdin=sys.stdin.buffer, stdout=sys.stdout.buffer,
                               stderr=sys.stderr.buffer, close_fds=True)
    finally:
        win32api.CloseHandle(job)


if __name__ == "__main__":
    raise SystemExit(main())
