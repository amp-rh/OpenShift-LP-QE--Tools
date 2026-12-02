#!/usr/bin/env python3
'''
bridge--host-guest.py -- drive a KubeVirt Windows guest through the
qemu-guest-agent.

Every agent command runs in the virt-launcher Pod's compute container as
    oc -n <ns> exec <virt-launcher-pod> -c compute -- \\
        virsh qemu-agent-command <domain> '<qmp-json>'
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
    BSOD_DET__NS, BSOD_DET__VM__NAME, BSOD_DET__POD__NAME, BSOD_DET__DOM__NAME
        Explicit values win. A missing Namespace or VM is taken from a
        '<ns>_<vm>' domain name; a still-missing VM is discovered only if
        exactly one VirtualMachineInstance exists (in the Namespace, if
        known, else cluster-wide). The domain defaults to '<ns>_<vm>'; the
        virt-launcher Pod is looked up by its 'virt-launcher-<vm>-' prefix.
        The target is resolved once per invocation, on the first agent
        command.

ENVIRONMENT
    BSOD_TRIGGER_CONFIRM_TIMEOUT
        exec-crash confirmation window in seconds (default 45).

EXIT STATUS
    exec, exec-crash and psfile exit with the low 8 bits of the guest exit
    code (256 becomes 0). Otherwise: 0 success (exec-crash: the expected agent
    loss), 1 error (e.g. unresolvable target, agent or transport failure),
    2 usage or unknown command, 124 not exited in time, 125 no exit code.
'''
import base64
from collections.abc import Mapping
import json
import os
import subprocess
import sys
import time
from typing import Any, NamedTuple, Optional


class TargetError(Exception):
    '''
    The guest target cannot be identified unambiguously.

    Not a RuntimeError on purpose: exec polling treats RuntimeError as a
    transient (exec) or crash-signalling (exec-crash) agent failure, which a
    configuration error must never be.
    '''


class GuestTarget(NamedTuple):
    '''Resolved Namespace, VM, virt-launcher Pod and libvirt domain.'''
    ns: str
    vmName: str
    podName: str
    domName: str


def RunOC(args: list[str]) -> str:
    '''
    Run a bounded `oc` read; return its stripped stdout, or `''` on any failure
    (missing client, timeout, error).
    '''
    try:
        completed = subprocess.run(
            ['oc', '--request-timeout=20s', *args],
            capture_output=True,
            timeout=25,
            check=False,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired): return ''
    return (completed.stdout.strip() if (completed.returncode == 0) else '')


def FindLauncherPod(ns: str, vmName: str) -> str:
    '''
    Return the Namespace's first `'virt-launcher-<vmName>-*'` Pod, or `''`.
    '''
    podPrefix = f'virt-launcher-{vmName}-'
    podRefs = RunOC(['get', '-n', ns, 'pod', '-o', 'name']).splitlines()
    for podRef in podRefs:
        podName = podRef.split('/', 1)[-1]
        if podName.startswith(podPrefix): return podName
    return ''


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

    The target (including the virt-launcher Pod lookup) is resolved lazily by
    the first agent command and cached on this instance only; create a new
    instance to address a different guest.
    '''

    def __init__(
        self,
        ns: Optional[str] = None,
        vmName: Optional[str] = None,
        podName: Optional[str] = None,
        domName: Optional[str] = None,
        *,
        environ: Optional[Mapping[str, str]] = None,
    ) -> None:
        '''
        Take each target field from its argument; only an omitted (None)
        field falls back to its BSOD_DET__* key. The keys come from `environ`
        when given (even if empty), else from `os.environ`, and are read here,
        not when the target resolves.

        ResolveTarget derives or looks up an explicit `''` like an unset
        field, but uses a non-empty Pod or domain as is, even one that came
        from the environment for an overridden `ns` or `vmName`; pass
        `podName=''` and `domName=''` to force their lookup and derivation.
        '''
        if (environ is None): environ = os.environ
        if (ns is None): ns = environ.get('BSOD_DET__NS', '')
        if (vmName is None): vmName = environ.get('BSOD_DET__VM__NAME', '')
        if (podName is None): podName = environ.get('BSOD_DET__POD__NAME', '')
        if (domName is None): domName = environ.get('BSOD_DET__DOM__NAME', '')
        self.ns = ns
        self.vmName = vmName
        self.podName = podName
        self.domName = domName
        self.target: Optional[GuestTarget] = None

    def ResolveTarget(self) -> GuestTarget:
        '''
        Return the guest target, resolving it on first use (rules: see TARGET
        in the module docstring).

        Only a fully resolved target is cached. Raises TargetError if no
        unambiguous VM, ns or virt-launcher Pod is found.
        '''
        if (self.target is not None): return self.target
        ns = self.ns
        vmName = self.vmName

        # Kubernetes names never contain '_', so the domain splits
        # unambiguously.
        if (('_' in self.domName) and not (ns and vmName)):
            (domainNamespace, domainVM) = self.domName.split('_', 1)
            ns = (ns or domainNamespace)
            vmName = (vmName or domainVM)

        if not vmName:
            vmiScope = (['-n', ns] if ns else ['-A'])
            vmiFormat = (
                'jsonpath={range .items[*]}'
                '{.metadata.namespace} {.metadata.name}{"\\n"}{end}'
            )
            vmiRows = RunOC(
                ['get', 'vmi', *vmiScope, '-o', vmiFormat]
            ).splitlines()
            if not vmiRows:
                raise TargetError(
                    'no VirtualMachineInstance found; set BSOD_DET__VM__NAME '
                    '(and BSOD_DET__NS)'
                )
            if (len(vmiRows) > 1):
                vmiList = '\n  '.join(vmiRows)
                raise TargetError(
                    'multiple VMs found -- set BSOD_DET__VM__NAME '
                    f'(and BSOD_DET__NS):\n  {vmiList}'
                )
            # A known Namespace scopes the query, so the row repeats it.
            (ns, vmName) = vmiRows[0].split()[:2]

        if not ns:
            raise TargetError(
                'Namespace unknown; set BSOD_DET__NS '
                '(or BSOD_DET__DOM__NAME=<ns>_<vm>).'
            )

        podName = (self.podName or FindLauncherPod(ns, vmName))
        if not podName:
            raise TargetError(
                f'No running virt-launcher pod for VM `{vmName}` '
                f'in ns `{ns}`.'
            )
        self.target = GuestTarget(
            ns=ns,
            vmName=vmName,
            podName=podName,
            domName=(self.domName or f'{ns}_{vmName}'),
        )
        return self.target

    def SendCommand(
        self,
        qmpCommand: dict[str, Any],
        timeout: int = 300,
    ) -> Any:
        '''
        Send one QMP command and return the reply's `return` payload.

        The `timeout` bounds the oc request and the virsh wait (the subprocess
        gets 5s more). Raises TargetError if the target cannot be resolved,
        and RuntimeError on a transport or virsh failure, non-JSON output, or
        a JSON object without `return`.
        '''
        target = self.ResolveTarget()
        processTimeout = timeout + 5
        try:
            completed = subprocess.run(
                [
                    'oc', '-n', target.ns, f'--request-timeout={timeout}s',
                    'exec', target.podName, '-c', 'compute', '--',
                    'virsh', 'qemu-agent-command', '--timeout', str(timeout),
                    target.domName, json.dumps(qmpCommand),
                ],
                capture_output=True,
                timeout=processTimeout,
                check=False,
                text=True,
            )
        except subprocess.TimeoutExpired as err:
            raise RuntimeError(
                f'oc exec timed out after {processTimeout}s: {err}'
            ) from err
        except Exception as err:
            raise RuntimeError(f'oc exec failed: {err}') from err
        if completed.returncode:
            failure = (
                completed.stderr.strip() or
                completed.stdout.strip() or
                'unknown error'
            )
            raise RuntimeError(f'virsh failed (timeout={timeout}): {failure}')
        try: return json.loads(completed.stdout)['return']
        except (json.JSONDecodeError, KeyError) as err:
            raise RuntimeError(
                f'invalid response from virsh: {completed.stdout}: {err}'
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
        deadline = time.time() + pollTimeout
        while (time.time() < deadline):
            try:
                status = self.GetExecStatus(pid, timeout=300)
                if status.get('exited'):
                    return ExitedResult(pid, status)
            except RuntimeError as err:
                if ((deadline - time.time()) <= 10):
                    raise RuntimeError(
                        f'guest-exec timed out waiting for pid {pid}: {err}'
                    ) from err
            time.sleep(3)
        return {
            'pid': pid,
            'timeout': True,
            'message': f'waited {pollTimeout}s without exit',
        }

    def GuestExecCrash(
        self,
        path: str,
        args: list[str],
        pollTimeout: int = 45,
    ) -> dict[str, Any]:
        '''
        Launch a crash-inducing guest program and report how it ended.

        A launch failure is raised (RuntimeError or TargetError) and is never
        reported as a crash. After the launch is acknowledged, any agent error
        is the crash signal and returns
        {'pid', 'disconnected': True, 'message'}; otherwise ExitedResult() or
        a timeout record.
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
            'message': f'crash command remained observable for {pollTimeout}s',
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
        Log(f'Wrote {fileSize} bytes -> {guestPath} ({fileMiB} MB)')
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
        Log('guest command did not report an exit code')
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


def Main(argv: list[str], environ: Mapping[str, str]) -> int:
    '''
    Run one subcommand and return its exit status (see EXIT STATUS in the
    module docstring).

    The `argv` includes the program name. Usage errors and unknown commands
    return 2 before any `oc` call. Each call builds its own GuestAgent, so no
    target state outlives the call.
    '''
    if (len(argv) < 2):
        print(__doc__)
        return 2
    subCmd = argv[1]
    # subCmd -> (argCount, argText); others default to (0, ''): ping needs
    # none and unknown commands reach 'unknown cmd' below.
    requiredArgs = {
        'exec': (1, 'a program'),
        'exec-crash': (1, 'a program'),
        'put': (2, 'a local path and a guest path'),
        'psfile': (1, 'a local PowerShell file'),
    }
    (argCount, argText) = requiredArgs.get(subCmd, (0, ''))
    if (len(argv) < (2 + argCount)):
        Log(f'{subCmd} requires {argText}')
        return 2
    guestAgent = GuestAgent(environ=environ)
    try:
        if (subCmd == 'ping'):
            pingCommand = {'execute': 'guest-ping'}
            print(guestAgent.SendCommand(pingCommand, timeout=10))
            return 0
        if (subCmd == 'exec'):
            return PrintExecResult(guestAgent.GuestExec(argv[2], argv[3:]))
        if (subCmd == 'exec-crash'):
            confirmTimeout = int(
                environ.get('BSOD_TRIGGER_CONFIRM_TIMEOUT', '45')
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
            print(f'wrote {fileSize} bytes -> {argv[3]}')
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
                Log(f'uploaded {uploadSize} bytes -> {uploadGuest}')
            psCommand = [
                '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', guestPath,
                *psArgs,
            ]
            return PrintExecResult(
                guestAgent.GuestExec('powershell.exe', psCommand)
            )
    except TargetError as err:
        Log(f'bridge--host-guest: {err}')
        return 1
    print('unknown cmd', subCmd)
    return 2


if (__name__ == '__main__'):
    sys.exit(Main(sys.argv, os.environ))
