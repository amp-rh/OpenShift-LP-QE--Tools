#!/usr/bin/env python3
'''
bridge--host-guest.py -- Drive a KubeVirt Windows guest through the
qemu-guest-agent.

Every agent command runs in the virt-launcher Pod's compute container as
    oc -n <ns> exec <virt-launcher-pod> -c compute -- \\
        virsh qemu-agent-command <ns>_<vm> '<qmp-json>'
so no SSH, guest network access or guest credentials are needed; guest-exec
runs with the agent service's privileges (`nt authority\\system` on Windows).

USAGE
    bridge--host-guest.py ping
        Agent liveness check; prints the reply ({}).
    bridge--host-guest.py exec <program> [args...]
        Run, poll up to 600s for exit, relay output and exit code.
    bridge--host-guest.py exec-crash <program> [args...]
        Launch a crash trigger; agent loss after launch = success.
    bridge--host-guest.py put <localPath> <guestPath>
        Upload a file.
    bridge--host-guest.py psfile <local.ps1> [args...]
    bridge--host-guest.py psfile <local.ps1>
            [--companion <localPath> <guestPath>]... [-- args...]
        Upload a PowerShell script to C:\\Windows\\Temp and run it.

TARGET
    BSOD_DET__NS, BSOD_DET__VM__NAME, BSOD_DET__POD__NAME
        All three must be set to the actual target: its Namespace,
        VirtualMachine name and running virt-launcher Pod. A missing one
        raises KeyError; nothing is discovered or looked up. The libvirt
        domain is always '<ns>_<vm>'.

ENVIRONMENT
    BSOD_TRIGGER_CONFIRM_TIMEOUT
        The exec-crash confirmation window in seconds (default 45).

EXIT STATUS
    The exec, exec-crash and psfile subcommands exit with the low 8 bits of
    the guest exit code (256 becomes 0). Otherwise: 0 success (exec-crash:
    the expected agent loss), 1 error (e.g. missing target setting, agent or
    transport failure), 2 usage or unknown command (other than a missing
    subcommand or argument, only reported once the TARGET settings are set),
    124 not exited in time, 125 no exit code.
'''
import base64
import json
import os
import subprocess
import sys
import time
from typing import Any, Optional


def Log(message: str) -> None:
    '''Write one diagnostic line to STDERR, keeping STDOUT for results.'''
    # STDERR is line-buffered on Python 3.9+, so the line is not held back.
    print(message, file=sys.stderr)


def ExitedResult(
    pid: int,
    status: dict[str, Any],
) -> dict[str, Any]:
    '''
    Convert an exited guest-exec-status reply into
    {pid, exitcode, stdout, stderr}; undecodable bytes are replaced.
    '''
    (stdout, stderr) = (
        base64.b64decode(status.get(key, '')).decode('utf-8', 'replace')
        for key in ('out-data', 'err-data')
    )
    return {
        'pid': pid,
        'exitcode': status.get('exitcode'),
        'stdout': stdout,
        'stderr': stderr,
    }


class GuestAgent:
    '''
    The `qemu-guest-agent` client for one guest.

    The target is fixed at construction and kept on this instance only;
    create a new instance to address a different guest.
    '''

    def __init__(
        self,
        ns: Optional[str] = None,
        vmName: Optional[str] = None,
        podName: Optional[str] = None,
    ) -> None:
        '''
        Take each target field from its argument if truthy, else from its
        BSOD_DET__* key in `os.environ`, read here (see TARGET in the module
        docstring).

        Raises KeyError for the first such key that is not set; an omitted,
        None or `''` argument needs its key.
        '''
        self.ns = ns or os.environ['BSOD_DET__NS']
        self.vmName = vmName or os.environ['BSOD_DET__VM__NAME']
        self.podName = podName or os.environ['BSOD_DET__POD__NAME']

    def SendCommand(
        self,
        qmpCommand: dict[str, Any],
        timeout: int = 300,
    ) -> Any:
        '''
        Send one QMP command and return the reply's `return` payload.

        The `timeout` bounds the virsh wait (the subprocess gets 5s more).
        Raises RuntimeError on a transport or virsh failure, non-JSON output,
        or a JSON object without `return`.
        '''
        processTimeout = timeout + 5
        try:
            completed = subprocess.run(
                [
                    'oc', '-n', self.ns,
                    'exec', self.podName, '-c', 'compute', '--',
                    'virsh', 'qemu-agent-command', '--timeout', str(timeout),
                    f'{self.ns}_{self.vmName}', json.dumps(qmpCommand),
                ],
                capture_output=True,
                timeout=processTimeout,
                check=False,
                text=True,
            )
        except subprocess.TimeoutExpired as err:
            raise RuntimeError(
                f'The `oc exec` timed out after {processTimeout}s: {err}'
            ) from err
        except Exception as err:
            raise RuntimeError(f'The `oc exec` failed: {err}') from err
        if completed.returncode:
            failure = (
                completed.stderr.strip() or
                completed.stdout.strip() or
                'unknown error'
            )
            raise RuntimeError(
                f'The `virsh` failed (timeout={timeout}): {failure}'
            )
        try: return json.loads(completed.stdout)['return']
        except (json.JSONDecodeError, KeyError) as err:
            raise RuntimeError(
                f'Invalid response from `virsh`: {completed.stdout}: {err}'
            ) from err

    def LaunchProgram(self, path: str, args: list[str], timeout: int) -> int:
        '''Start a guest program with captured output; return its guest PID.'''
        arguments = {'path': path, 'arg': args, 'capture-output': True}
        launched = self.SendCommand(
            {'execute': 'guest-exec', 'arguments': arguments},
            timeout=timeout,
        )
        return int(launched['pid'])

    def GetExecStatus(self, pid: int, timeout: int) -> dict[str, Any]:
        '''Return the raw guest-exec-status reply for a guest PID.'''
        status: dict[str, Any] = self.SendCommand(
            {'execute': 'guest-exec-status', 'arguments': {'pid': pid}},
            timeout=timeout,
        )
        return status

    def GuestExec(
        self,
        path: str,
        args: list[str],
        pollTimeout: int = 600,
    ) -> dict[str, Any]:
        '''
        Run a guest program and poll for up to `pollTimeout` seconds until it
        exits.

        Returns ExitedResult() or a {'pid', 'timeout': True, 'message'}
        record. Status-poll errors are retried every 3s until 10s or less of
        the window remain, then raised as RuntimeError. A launch failure is
        raised immediately.
        '''
        pid = self.LaunchProgram(path, args, timeout=300)
        deadline = time.monotonic() + pollTimeout
        while (time.monotonic() < deadline):
            try:
                status = self.GetExecStatus(pid, timeout=300)
                if status.get('exited'):
                    return ExitedResult(pid, status)
            except RuntimeError as err:
                if ((deadline - time.monotonic()) <= 10):
                    raise RuntimeError(
                        'The `guest-exec` timed out waiting for '
                        f'pid {pid}: {err}'
                    ) from err
            time.sleep(3)
        return {
            'pid': pid,
            'timeout': True,
            'message': f'Waited {pollTimeout}s without exit.',
        }

    def GuestExecCrash(
        self,
        path: str,
        args: list[str],
        pollTimeout: int = 45,
    ) -> dict[str, Any]:
        '''
        Launch a crash-inducing guest program and report how it ended.

        A launch failure is raised and is never reported as a crash. After
        the launch is acknowledged, any agent error is the crash signal and
        returns {'pid', 'disconnected': True, 'message'}; otherwise
        ExitedResult() or a timeout record.
        '''
        pid = self.LaunchProgram(path, args, timeout=20)
        deadline = time.monotonic() + pollTimeout
        while (time.monotonic() < deadline):
            try:
                status = self.GetExecStatus(pid, timeout=5)
            except RuntimeError as err:
                return {'pid': pid, 'disconnected': True, 'message': str(err)}
            if status.get('exited'):
                return ExitedResult(pid, status)
            time.sleep(1)
        return {
            'pid': pid,
            'timeout': True,
            'message': (
                f'Crash command remained observable for {pollTimeout}s.'
            ),
        }

    def GuestPut(self, localPath: str, guestPath: str) -> int:
        '''
        Upload a local file to `guestPath` in 64 KiB chunks; return its size.

        The local file is read before any agent call, and closing the guest
        handle is always attempted. The `count` that guest-file-write reports
        is not checked.
        '''
        with open(localPath, 'rb') as localFile:
            fileData = localFile.read()
        fileSize = len(fileData)
        # About 85 KiB of base64 keeps each `oc exec` argument under Linux's
        # 128 KiB per-argument limit.
        chunkSize = 64 * 1024
        mebibyte = 1024 * 1024
        progressStep = 50 * mebibyte
        handle = self.SendCommand(
            {
                'execute': 'guest-file-open',
                'arguments': {'path': guestPath, 'mode': 'wb'},
            },
            timeout=300,
        )
        try:
            for offset in range(0, fileSize, chunkSize):
                chunk = fileData[offset:(offset + chunkSize)]
                self.SendCommand(
                    {
                        'execute': 'guest-file-write',
                        'arguments': {
                            'handle': handle,
                            'buf-b64': base64.b64encode(chunk).decode(),
                        },
                    },
                    timeout=600,
                )
                uploadedSize = offset + chunkSize
                if ((uploadedSize // progressStep) > (offset // progressStep)):
                    Log(f'  Uploaded {(uploadedSize // mebibyte)} MB...')
        finally:
            self.SendCommand(
                {
                    'execute': 'guest-file-close',
                    'arguments': {'handle': handle},
                },
                timeout=300,
            )
        fileMiB = fileSize // mebibyte
        Log(f'Wrote {fileSize} bytes -> {guestPath} ({fileMiB} MB).')
        return fileSize


def PrintExecResult(result: dict[str, Any]) -> int:
    '''
    Relay a guest command's output; return its exit code, 124 on timeout or
    125 without an exit code.

    The process exit status keeps only the low 8 bits of the returned code.
    '''
    for (stream, key) in ((sys.stdout, 'stdout'), (sys.stderr, 'stderr')):
        if result.get(key): print(result[key].removesuffix('\n'), file=stream)
    if result.get('timeout'):
        Log(result['message'])
        return 124
    exitCode = result.get('exitcode')
    if (exitCode is None):
        Log('Guest command did not report an exit code.')
        return 125
    return int(exitCode)


def ParsePSfileArgs(
    arguments: list[str],
) -> tuple[list[tuple[str, str]], list[str]]:
    '''
    Split psfile arguments into (companion uploads, script arguments).

    Without a leading `--companion` or `--` every argument belongs to the
    script; otherwise `--companion <localPath> <guestPath>` entries repeat
    until `--`. Raises ValueError on a malformed companion entry.
    '''
    if (arguments and (arguments[0] not in {'--companion', '--'})):
        return ([], arguments)
    companions: list[tuple[str, str]] = []
    remaining = arguments
    while remaining:
        if (remaining[0] == '--'): return (companions, remaining[1:])
        if ((remaining[0] != '--companion') or (len(remaining) < 3)):
            raise ValueError(
                'The `psfile` expects --companion <local> <guest-path> '
                'entries followed by -- and PowerShell args.'
            )
        companions.append((remaining[1], remaining[2]))
        remaining = remaining[3:]
    return (companions, [])


def Main(argv: list[str]) -> int:
    '''
    Run one subcommand and return its exit status (see EXIT STATUS in the
    module docstring).

    The `argv` includes the program name. Usage errors and unknown commands
    return 2 before any `oc` call. Each call builds its own GuestAgent, so no
    target state outlives the call. The GuestAgent is built after the
    argument-count check, so a missing target setting raises KeyError before
    an unknown command or malformed psfile companions are reported.
    '''
    if (len(argv) < 2):
        print(__doc__)
        return 2
    subCmd = argv[1]
    # subCmd -> (argCount, argText); others default to (0, ''): ping needs
    # none and unknown commands reach 'Unknown cmd' below.
    requiredArgs = {
        'exec': (1, 'a program'),
        'exec-crash': (1, 'a program'),
        'put': (2, 'a local path and a guest path'),
        'psfile': (1, 'a local PowerShell file'),
    }
    (argCount, argText) = requiredArgs.get(subCmd, (0, ''))
    if (len(argv) < (2 + argCount)):
        Log(f'The `{subCmd}` requires {argText}.')
        return 2
    guestAgent = GuestAgent()
    if (subCmd == 'ping'):
        pingCommand = {'execute': 'guest-ping'}
        print(guestAgent.SendCommand(pingCommand, timeout=10))
        return 0
    if (subCmd == 'exec'):
        return PrintExecResult(guestAgent.GuestExec(argv[2], argv[3:]))
    if (subCmd == 'exec-crash'):
        confirmTimeout = int(
            os.environ.get('BSOD_TRIGGER_CONFIRM_TIMEOUT', '45')
        )
        result = guestAgent.GuestExecCrash(
            argv[2],
            argv[3:],
            pollTimeout=confirmTimeout,
        )
        if result.get('disconnected'):
            print(json.dumps(result, sort_keys=True))
            return 0
        return PrintExecResult(result)
    if (subCmd == 'put'):
        fileSize = guestAgent.GuestPut(argv[2], argv[3])
        print(f'Wrote {fileSize} bytes: {argv[3]}')
        return 0
    if (subCmd == 'psfile'):
        # The script goes to the Windows system temporary directory, which
        #   always exists.
        localPath = argv[2]
        scriptName = localPath.replace('\\', '/').split('/')[-1]
        guestPath = 'C:\\Windows\\Temp\\' + scriptName
        try: (companions, psArgs) = ParsePSfileArgs(argv[3:])
        except ValueError as err:
            Log(str(err))
            return 2
        uploads = [(localPath, guestPath), *companions]
        for (uploadLocal, uploadGuest) in uploads:
            uploadSize = guestAgent.GuestPut(uploadLocal, uploadGuest)
            Log(f'Uploaded {uploadSize} bytes: {uploadGuest}')
        psCommand = [
            '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', guestPath,
            *psArgs,
        ]
        return PrintExecResult(
            guestAgent.GuestExec('powershell.exe', psCommand)
        )
    print('Unknown cmd:', subCmd)
    return 2


if (__name__ == '__main__'):
    sys.exit(Main(sys.argv))
