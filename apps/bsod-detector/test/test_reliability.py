#!/usr/bin/env python3
import __future__
import ast
import base64
import contextlib
import hashlib
import importlib.util
import inspect
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import types
import typing
import unittest
from pathlib import Path
from unittest import mock


APP = Path(__file__).resolve().parents[1]
HOST = APP / "src" / "scripts" / "host"
RELIABILITY = HOST / "reliability.py"
FIXTURES = APP / "test" / "fixtures"


def run_helper(*args, stdin=""):
    return subprocess.run(
        [sys.executable, str(RELIABILITY), *args], input=stdin, text=True,
        capture_output=True, check=False, timeout=10,
    )


def png_bytes():
    import zlib

    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">II5B", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IEND", b"")


def elf_bytes():
    data = bytearray(124)
    data[:16] = b"\x7fELF\x02\x01\x01" + bytes(9)
    struct.pack_into("<H", data, 0x10, 4)
    struct.pack_into("<Q", data, 0x20, 64)
    struct.pack_into("<H", data, 0x34, 64)
    struct.pack_into("<HH", data, 0x36, 56, 1)
    struct.pack_into("<IIQ", data, 64, 1, 0, 120)
    struct.pack_into("<Q", data, 64 + 32, 4)
    data[120:] = b"CORE"
    return bytes(data)


def pagedu64_bytes(code=1):
    data = bytearray(0x2000)
    data[:8] = b"PAGEDU64"
    struct.pack_into("<I", data, 0x38, code)
    return bytes(data)


def minidump_bytes():
    data = bytearray(44)
    data[:4] = b"MDMP"
    struct.pack_into("<II", data, 8, 1, 32)
    return bytes(data)


def evtx_bytes():
    data = bytearray(4096)
    data[:8] = b"ElfFile\x00"
    struct.pack_into("<I", data, 0x78, 4096)
    return bytes(data)


class ReliabilityTests(unittest.TestCase):
    def test_unknown_domstate_fails_at_threshold_instead_of_looping(self):
        for misses in (2, 3, 108):
            result = run_helper(
                "decision", "--misses", str(misses), "--threshold", "2",
                "--domstate", "unknown", "--vmi-phase", "Running", "--pod-present",
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout)["reason"], "ambiguous-domstate-unknown")

    def test_current_pvpanic_corroborates_unavailable_domstate(self):
        result = run_helper(
            "decision", "--misses", "2", "--threshold", "2", "--domstate", "unavailable",
            "--vmi-phase", "Running", "--pod-present", "--pvpanic",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["decision"], "capture")

    def test_running_domain_after_guest_agent_loss_is_captured(self):
        result = run_helper(
            "decision", "--misses", "2", "--threshold", "2", "--domstate", "running",
            "--vmi-phase", "Running", "--pod-present",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        decision = json.loads(result.stdout)
        self.assertEqual(decision["decision"], "capture")
        self.assertEqual(decision["reason"], "qga-threshold-domstate-running")

    def test_write_progress_then_quiescence_completes(self):
        sequence = (FIXTURES / "domstats-progress.json").read_text(encoding="utf-8")
        result = run_helper("progress-sequence", "--device", "vda", "--idle-samples", "3", stdin=sequence)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["reason"], "progress-then-quiescence")

    def test_no_progress_at_baseline_completes_but_missing_statistics_fail(self):
        result = run_helper(
            "progress-sequence", "--device", "vda",
            stdin=(FIXTURES / "domstats-no-progress.json").read_text(encoding="utf-8"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["reason"], "pre-quiescent-at-baseline")

        result = run_helper(
            "progress-sequence", "--device", "vda",
            stdin=(FIXTURES / "domstats-missing.json").read_text(encoding="utf-8"),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["reason"], "statistics-unavailable")

    def test_structural_artifact_validation(self):
        samples = {"screenshot": png_bytes(), "memory": elf_bytes(), "dump": pagedu64_bytes(), "evtx": evtx_bytes()}
        with tempfile.TemporaryDirectory() as temporary:
            for kind, data in samples.items():
                path = Path(temporary) / kind
                path.write_bytes(data)
                result = run_helper("validate-artifact", "--type", kind, "--path", str(path))
                self.assertEqual(result.returncode, 0, (kind, result.stdout, result.stderr))
            mini = Path(temporary) / "mini.dmp"
            mini.write_bytes(minidump_bytes())
            self.assertEqual(run_helper("validate-artifact", "--type", "dump", "--path", str(mini)).returncode, 0)

    def test_truncated_and_malformed_artifacts_fail(self):
        malformed = {
            "screenshot": b"\x89PNG\r\n\x1a\nfixture",
            "memory": b"\x7fELFfixture",
            "dump": b"PAGEDU64" + bytes(8),
            "evtx": b"ElfFile\x00fixture",
        }
        with tempfile.TemporaryDirectory() as temporary:
            for kind, data in malformed.items():
                path = Path(temporary) / kind
                path.write_bytes(data)
                self.assertNotEqual(run_helper("validate-artifact", "--type", kind, "--path", str(path)).returncode, 0, kind)
            bad_mini = Path(temporary) / "bad-mini"
            bad_mini.write_bytes(b"MDMP" + bytes(40))
            self.assertNotEqual(run_helper("validate-artifact", "--type", "dump", "--path", str(bad_mini)).returncode, 0)
            trailing = Path(temporary) / "memory-with-status"
            trailing.write_bytes(elf_bytes() + b"Domain dumped successfully\n")
            self.assertNotEqual(run_helper("validate-artifact", "--type", "memory", "--path", str(trailing)).returncode, 0)

    def test_summary_modes_and_semantic_stage_results(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            (out / "MEMORY.DMP").write_bytes(pagedu64_bytes())
            (out / "vm-memory.elf").write_bytes(elf_bytes())
            (out / "System.evtx").write_bytes(evtx_bytes())
            (out / "recovery.log").write_text("fixture\n", encoding="utf-8")
            (out / "parse-dump-header.json").write_text('{"ok":true}\n', encoding="utf-8")
            (out / "events.json").write_text('{"ok":true}\n', encoding="utf-8")
            artifact_names = ("MEMORY.DMP", "vm-memory.elf", "System.evtx", "parse-dump-header.json", "events.json")

            def write_manifest():
                rows = [f"{hashlib.sha256((out / name).read_bytes()).hexdigest()}  {name}\n" for name in artifact_names]
                (out / "checksums.sha256").write_text("".join(rows), encoding="utf-8")

            write_manifest()
            errors = out / "stage-errors.jsonl"
            errors.write_text("", encoding="utf-8")
            result = run_helper(
                "write-summary", "--out", str(out), "--stage-errors", str(errors),
                "--mode", "rhov-snapshot-recovery", "--vm", "fixture-vm", "--namespace", "fixture-ns", "--run-id", "fixture-run",
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            summary = json.loads((out / "evidence-summary.json").read_text(encoding="utf-8"))
            self.assertTrue(summary["ok"])
            self.assertNotIn("screenshot", summary["missingRequiredArtifactTypes"])
            (out / "events.json").write_text('{"ok":true,"extra":1}\n', encoding="utf-8")
            tampered = run_helper(
                "write-summary", "--out", str(out), "--stage-errors", str(errors),
                "--mode", "rhov-snapshot-recovery", "--vm", "fixture-vm", "--namespace", "fixture-ns",
            )
            self.assertNotEqual(tampered.returncode, 0)
            self.assertIn("manifest-hash-mismatch", tampered.stdout)
            (out / "events.json").write_text('{"ok":true}\n', encoding="utf-8")
            (out / "parse-dump-header.json").write_text('{"ok":false}\n', encoding="utf-8")
            write_manifest()
            failed = run_helper(
                "write-summary", "--out", str(out), "--stage-errors", str(errors),
                "--mode", "rhov-snapshot-recovery", "--vm", "fixture-vm", "--namespace", "fixture-ns",
            )
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("stage-result-reports-failure", failed.stdout)

    def test_summary_requires_named_parser_results_not_arbitrary_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            (out / "MEMORY.DMP").write_bytes(pagedu64_bytes())
            (out / "System.evtx").write_bytes(evtx_bytes())
            (out / "recovery.log").write_text("fixture\n", encoding="utf-8")
            (out / "recovery-metadata.json").write_text('{"ok":true}\n', encoding="utf-8")
            (out / "checksums.sha256").write_text("fixture\n", encoding="utf-8")
            errors = out / "stage-errors.jsonl"
            errors.write_text("", encoding="utf-8")
            result = run_helper(
                "write-summary", "--out", str(out), "--stage-errors", str(errors),
                "--mode", "rhov-snapshot-recovery", "--vm", "fixture", "--namespace", "fixture",
            )
            self.assertNotEqual(result.returncode, 0)
            body = json.loads(result.stdout)
            self.assertIn("json:events.json", body["missingRequiredArtifactTypes"])
            self.assertIn("json:parse-dump-header.json", body["missingRequiredArtifactTypes"])

    def test_disk_target_maps_to_exact_vmi_pvc(self):
        vmi = {
            "spec": {"volumes": [
                {"name": "rootdisk", "persistentVolumeClaim": {"claimName": "root-pvc"}},
                {"name": "tools", "containerDisk": {"image": "example.invalid/tools"}},
                {"name": "data", "dataVolume": {"name": "data-pvc"}},
            ]}
        }
        xml = """<domain><devices>
          <disk><target dev='vda'/><alias name='ua-rootdisk'/></disk>
          <disk><target dev='vdb'/><alias name='ua-tools'/></disk>
          <disk><target dev='vdc'/><alias name='ua-data'/></disk>
        </devices></domain>"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "vmi.json").write_text(json.dumps(vmi), encoding="utf-8")
            (root / "domain.xml").write_text(xml, encoding="utf-8")
            selected = run_helper("map-disk", "--vmi-json", str(root / "vmi.json"), "--domain-xml", str(root / "domain.xml"), "--target", "vda")
            self.assertEqual(selected.returncode, 0, selected.stdout)
            self.assertEqual(json.loads(selected.stdout)["guestPvc"], "root-pvc")
            ambiguous = run_helper("map-disk", "--vmi-json", str(root / "vmi.json"), "--domain-xml", str(root / "domain.xml"))
            self.assertNotEqual(ambiguous.returncode, 0)
            wrong = run_helper("map-disk", "--vmi-json", str(root / "vmi.json"), "--domain-xml", str(root / "domain.xml"), "--target", "vdb")
            self.assertNotEqual(wrong.returncode, 0)


class UnexpectedCall(BaseException):
    '''
    Raised by the fakes for an unanticipated call; a BaseException, so the
    agent's `except Exception` cannot absorb it.
    '''


class RawStdout(str):
    '''A FakeOC reply printed verbatim with exit status 0, e.g. non-JSON.'''


def SplitOC(argv):
    '''
    Split an `oc` argv into (verb, Namespace, container, operands), dropping
    the `-n`, `-c`, `-A` and `--request-timeout` flags that precede `--`.
    '''
    (verb, ns, container, operands) = ('', '', '', [])
    remaining = argv[1:]
    while remaining:
        (token, remaining) = (remaining[0], remaining[1:])
        if (token == '--'):
            operands += [token, *remaining]
            break
        if (token == '-n'):
            (ns, remaining) = (remaining[0], remaining[1:])
        elif (token == '-c'):
            (container, remaining) = (remaining[0], remaining[1:])
        elif not (token.startswith('--request-timeout=') or (token == '-A')):
            if verb: operands.append(token)
            else: verb = token
    return (verb, ns, container, operands)


def FullWriteReply(arguments):
    '''Acknowledge a guest-file-write of its whole decoded chunk.'''
    return {'count': len(base64.b64decode(arguments['buf-b64'])), 'eof': False}


class FakeOC:
    '''
    Inert stand-in for the guest agent's subprocess.run: answers `oc get`
    reads and qemu-agent-command calls from fixtures.

    `replies` maps a QMP `execute` name to replies consumed in order (the last
    one repeats). A dict is the `return` payload, a callable builds it from
    the QMP `arguments`, a RawStdout is printed as is, another str is a failed
    virsh call with that stderr text, and an exception instance is raised.
    An agent command outside the `compute` container and any other call
    raise UnexpectedCall.
    '''

    def __init__(self, pods=(), vmiRows=(), replies=None):
        self.calls = []
        self.pods = list(pods)
        self.vmiRows = list(vmiRows)
        self.replies = {
            execute: list(queue)
            for (execute, queue) in (replies or {}).items()
        }

    def Run(self, argv, **kwargs):
        '''Record `argv` and answer it like `oc` would, from fixtures only.'''
        self.calls.append(list(argv))
        (verb, _, container, operands) = SplitOC(argv)
        if ((verb == 'get') and (operands[:1] == ['pod'])):
            podRefs = '\n'.join(f'pod/{podName}' for podName in self.pods)
            return subprocess.CompletedProcess(argv, 0, podRefs, '')
        if ((verb == 'get') and (operands[:1] == ['vmi'])):
            vmiRows = '\n'.join(self.vmiRows)
            return subprocess.CompletedProcess(argv, 0, vmiRows, '')
        if ((verb == 'exec') and (container != 'compute')):
            raise UnexpectedCall(f'agent command outside compute: {argv}')
        qmpCommand = (json.loads(argv[-1]) if (verb == 'exec') else {})
        execute = qmpCommand.get('execute', '')
        if (execute not in self.replies):
            raise UnexpectedCall(f'unexpected oc call: {argv}')
        queue = self.replies[execute]
        reply = (queue.pop(0) if (len(queue) > 1) else queue[0])
        if callable(reply):
            reply = reply(qmpCommand.get('arguments', {}))
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, RawStdout):
            return subprocess.CompletedProcess(argv, 0, str(reply), '')
        if isinstance(reply, str):
            return subprocess.CompletedProcess(argv, 1, '', reply)
        stdout = json.dumps({'return': reply})
        return subprocess.CompletedProcess(argv, 0, stdout, '')

    def Lookups(self):
        '''Return [verb, Namespace, kind] per `oc get` target lookup.'''
        return [
            [verb, ns, operands[0]]
            for (verb, ns, _, operands) in map(SplitOC, self.calls)
            if (verb == 'get')
        ]

    def AgentCalls(self):
        '''Return (namespace, pod, domain, execute) per agent command.'''
        return [
            (ns, operands[0], call[-2], json.loads(call[-1])['execute'])
            for (call, (verb, ns, _, operands)) in zip(
                self.calls,
                map(SplitOC, self.calls),
            )
            if (verb == 'exec')
        ]

    def ExecuteNames(self):
        '''Return the QMP `execute` name of every agent command, in order.'''
        return [agentCall[3] for agentCall in self.AgentCalls()]

    def Arguments(self, execute):
        '''Return the QMP `arguments` of every call to `execute`.'''
        qmpCommands = [
            json.loads(call[-1])
            for call in self.calls
            if (SplitOC(call)[0] == 'exec')
        ]
        return [
            qmpCommand.get('arguments')
            for qmpCommand in qmpCommands
            if (qmpCommand['execute'] == execute)
        ]


class FakeClock:
    '''
    Deterministic replacement for the guest agent's time module: sleep()
    advances time instantly.
    '''

    def __init__(self):
        self.now = 1000.0

    def Now(self):
        '''Serve both time() and monotonic().'''
        return self.now

    def Sleep(self, seconds):
        '''Advance the clock without waiting.'''
        self.now += seconds


def B64(text):
    '''Encode `text` the way qemu-guest-agent returns captured output.'''
    return base64.b64encode(text.encode()).decode()


explicitTarget = types.MappingProxyType({
    'BSOD_DET__NS': 'ns-a',
    'BSOD_DET__VM__NAME': 'vm-a',
    'BSOD_DET__POD__NAME': 'pod-a',
})
ambientTarget = types.MappingProxyType({
    'BSOD_DET__NS': 'ns-env',
    'BSOD_DET__VM__NAME': 'vm-env',
    'BSOD_DET__POD__NAME': 'pod-env',
    'BSOD_DET__DOM__NAME': 'dom-env',
})
inertExe = r'C:\fixture\inert.exe'
noVMIError = (
    'bridge--host-guest: no VirtualMachineInstance found;'
    ' set BSOD_DET__VM__NAME (and BSOD_DET__NS)\n'
)
companionUsage = (
    'The `psfile` expects --companion <local> <guest-path> '
    'entries followed by -- and PowerShell args.'
)


class GuestAgentExitTests(unittest.TestCase):
    '''
    bridge--host-guest.py, fully mocked: no `oc`, cluster, guest or crash
    action is ever reached.
    '''

    @staticmethod
    def LoadModule():
        '''
        Load bridge--host-guest.py as a module; loading has no side effects.
        '''
        scriptPath = HOST / 'bridge--host-guest.py'
        spec = importlib.util.spec_from_file_location(
            'bridge_host_guest',
            scriptPath,
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @classmethod
    def setUpClass(cls):
        cls.module = cls.LoadModule()

    def setUp(self):
        # Fail closed: any subprocess call not answered by a FakeOC errors the
        # test instead of running.
        self.UseOC(None)
        # A GuestAgent built without an environ mapping reads os.environ, so
        # no ambient BSOD_DET__* target may reach it.
        self.SetAmbientTarget({})
        self.clock = FakeClock()
        self.Patch(self.module, 'time', new=types.SimpleNamespace(
            time=self.clock.Now,
            monotonic=self.clock.Now,
            sleep=self.clock.Sleep,
        ))

    def Patch(self, target, name, **kwargs):
        '''Patch `target`.`name` for this test only; return the replacement.'''
        patcher = mock.patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def SetAmbientTarget(self, target):
        '''
        Replace the BSOD_DET__* keys of os.environ with `target` for this test
        only.
        '''
        patcher = mock.patch.dict(os.environ)
        self.addCleanup(patcher.stop)
        patcher.start()
        staleKeys = [key for key in os.environ if key.startswith('BSOD_DET__')]
        for key in staleKeys: del os.environ[key]
        os.environ.update(target)

    def PatchAgent(self, name, **kwargs):
        '''Patch the GuestAgent attribute `name` for this test only.'''
        return self.Patch(self.module.GuestAgent, name, **kwargs)

    def PatchOpen(self, content):
        '''Serve `content` to the module's open() for this test only.'''
        openMock = mock.mock_open(read_data=content)
        return self.Patch(self.module, 'open', new=openMock, create=True)

    def UseOC(self, fakeOC):
        '''
        Route the module's subprocess.run to `fakeOC` for this test only; None
        blocks every call.
        '''
        def Blocked(argv, **kwargs):
            raise UnexpectedCall(f'unmocked subprocess call: {argv}')

        self.Patch(self.module, 'subprocess', new=types.SimpleNamespace(
            run=(fakeOC.Run if fakeOC else Blocked),
            TimeoutExpired=subprocess.TimeoutExpired,
        ))
        return fakeOC

    @contextlib.contextmanager
    def CaptureOutput(self):
        '''Capture STDOUT and STDERR; yield both buffers.'''
        (out, err) = (io.StringIO(), io.StringIO())
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            yield (out, err)

    def RunMain(self, *cliArgs, environ=None):
        '''Run Main() with an explicit environment; return status, output.'''
        argv = ['bridge--host-guest.py', *cliArgs]
        environ = ({} if (environ is None) else environ)
        with self.CaptureOutput() as (stdout, stderr):
            status = self.module.Main(argv, environ)
        return (status, stdout.getvalue(), stderr.getvalue())

    def Resolve(self, **target):
        '''
        Resolve the target of a new GuestAgent built from the `target`
        keywords; omitted fields come from a passed `environ`, else from the
        os.environ that setUp() cleared of BSOD_DET__* keys.
        '''
        return self.module.GuestAgent(**target).ResolveTarget()

    def test_Main_ExecPropagatesNonzeroGuestExit(self):
        result = {'exitcode': 7, 'stdout': 'out', 'stderr': 'err'}
        self.PatchAgent('GuestExec', return_value=result)
        outcome = self.RunMain('exec', 'fixture.exe')
        self.assertEqual(outcome, (7, 'out\n', 'err\n'))

    def test_Main_ExecCrashPropagatesImmediateGuestExit(self):
        exited = {'exited': True, 'exitcode': 9, 'err-data': B64('failed')}
        environ = {'BSOD_TRIGGER_CONFIRM_TIMEOUT': '2'}
        self.PatchAgent('SendCommand', side_effect=[{'pid': 42}, exited])
        outcome = self.RunMain('exec-crash', 'fixture.exe', environ=environ)
        self.assertEqual(outcome, (9, '', 'failed\n'))

    def test_Main_ExecCrashConfirmedLaunchThenDisconnectSucceeds(self):
        replies = [{'pid': 42}, RuntimeError('transport lost')]
        environ = {'BSOD_TRIGGER_CONFIRM_TIMEOUT': '2'}
        self.PatchAgent('SendCommand', side_effect=replies)
        (status, stdout, _) = self.RunMain(
            'exec-crash',
            'fixture.exe',
            environ=environ,
        )
        self.assertEqual(status, 0)
        self.assertEqual(
            json.loads(stdout),
            {'pid': 42, 'disconnected': True, 'message': 'transport lost'},
        )

    def test_ParsePSfileArgs_CompanionContract(self):
        guestJSON = r'C:\Windows\Temp\local.json'
        for (arguments, expected) in (
            ([], ([], [])),
            (['-VerifyOnly'], ([], ['-VerifyOnly'])),
            (['--', '--companion'], ([], ['--companion'])),
            (
                ['--companion', 'a', r'C:\a', '--companion', 'b', r'C:\b'],
                ([('a', r'C:\a'), ('b', r'C:\b')], []),
            ),
            (
                ['--companion', 'local.json', guestJSON, '--', '-VerifyOnly'],
                ([('local.json', guestJSON)], ['-VerifyOnly']),
            ),
        ):
            with self.subTest(arguments=arguments):
                parsed = self.module.ParsePSfileArgs(arguments)
                self.assertEqual(parsed, expected)
        for malformed in (
            ['--companion', 'local.json'],
            ['--companion', 'a', 'b', 'stray'],
            ['--companion', 'a', 'b', '--companion', 'c'],
        ):
            with self.subTest(malformed=malformed):
                with self.assertRaises(ValueError) as raised:
                    self.module.ParsePSfileArgs(malformed)
                self.assertEqual(str(raised.exception), companionUsage)

    def test_Main_ExecCrashLaunchFailureIsNotReportedAsDisconnect(self):
        refusal = 'fixture launch refused'
        replies = {'guest-exec': [f'error: {refusal}']}
        fakeOC = self.UseOC(FakeOC(replies=replies))
        argv = ['bridge--host-guest.py', 'exec-crash', inertExe]
        with self.CaptureOutput() as (stdout, _):
            self.assertRaisesRegex(
                RuntimeError,
                refusal,
                self.module.Main,
                argv,
                explicitTarget,
            )
        self.assertEqual(stdout.getvalue(), '')
        self.assertEqual(fakeOC.ExecuteNames(), ['guest-exec'])

    def test_Main_ExecCrashWithoutCrashInWindowExits124(self):
        fakeOC = self.UseOC(FakeOC(replies={
            'guest-exec': [{'pid': 42}],
            'guest-exec-status': [{'exited': False}],
        }))
        environ = dict(explicitTarget, BSOD_TRIGGER_CONFIRM_TIMEOUT='3')
        outcome = self.RunMain('exec-crash', inertExe, environ=environ)
        self.assertEqual(
            outcome,
            (124, '', 'crash command remained observable for 3s\n'),
        )
        expected = ['guest-exec'] + (['guest-exec-status'] * 3)
        self.assertEqual(fakeOC.ExecuteNames(), expected)

    def test_Main_ExecCrashUnresolvableTargetFailsBeforeLaunch(self):
        fakeOC = self.UseOC(FakeOC(vmiRows=[]))
        outcome = self.RunMain('exec-crash', inertExe)
        self.assertEqual(outcome, (1, '', noVMIError))
        self.assertEqual(fakeOC.AgentCalls(), [])

    def test_Main_ExecCrashInvalidConfirmTimeoutNeverLaunches(self):
        environ = {'BSOD_TRIGGER_CONFIRM_TIMEOUT': 'soon'}
        sendCommand = self.PatchAgent('SendCommand')
        with self.assertRaises(ValueError):
            self.RunMain('exec-crash', inertExe, environ=environ)
        sendCommand.assert_not_called()

    def test_SendCommand_TransportFailuresBecomeRuntimeError(self):
        guestAgent = self.module.GuestAgent(environ=explicitTarget)
        pingCommand = {'execute': 'guest-ping'}
        for (reply, expected) in (
            (
                subprocess.TimeoutExpired('oc', 15),
                'oc exec timed out after 15s',
            ),
            (
                OSError('fixture: no oc client'),
                'oc exec failed: fixture: no oc client',
            ),
            (
                'error: fixture virsh failure',
                r'virsh failed \(timeout=10\): error: fixture virsh failure',
            ),
            (RawStdout('not json'), 'invalid response from virsh: not json'),
            (RawStdout('{"error": {}}'), 'invalid response from virsh'),
        ):
            with self.subTest(expected=expected):
                self.UseOC(FakeOC(replies={'guest-ping': [reply]}))
                with self.assertRaisesRegex(RuntimeError, expected):
                    guestAgent.SendCommand(pingCommand, timeout=10)
        # A status poll that hangs after an acknowledged launch is the crash
        # signal, not an error.
        hang = subprocess.TimeoutExpired('oc', 10)
        self.UseOC(FakeOC(replies={
            'guest-exec': [{'pid': 42}],
            'guest-exec-status': [hang],
        }))
        self.assertEqual(
            guestAgent.GuestExecCrash(inertExe, [], pollTimeout=3),
            {
                'pid': 42,
                'disconnected': True,
                'message': f'oc exec timed out after 10s: {hang}',
            },
        )

    def test_Main_UsageErrorsAndUnknownCommandsNeverCallOC(self):
        (status, stdout, _) = self.RunMain()
        self.assertEqual((status, stdout), (2, f'{self.module.__doc__}\n'))
        for usage in (
            'ping',
            'exec <program>',
            'exec-crash <program>',
            'put <localPath> <guestPath>',
            'psfile <local.ps1>',
        ):
            self.assertIn(f'bridge--host-guest.py {usage}', stdout)
        putUsage = 'put requires a local path and a guest path\n'
        malformedPSfile = ['psfile', 'script.ps1', '--companion', 'local.json']
        for (cliArgs, expectedStdout, expectedStderr) in (
            (['get', r'C:\remote', 'local'], 'unknown cmd get\n', ''),
            (['exec-nowait', 'fixture.exe'], 'unknown cmd exec-nowait\n', ''),
            (['bogus'], 'unknown cmd bogus\n', ''),
            (['exec'], '', 'exec requires a program\n'),
            (['exec-crash'], '', 'exec-crash requires a program\n'),
            (['psfile'], '', 'psfile requires a local PowerShell file\n'),
            (['put'], '', putUsage),
            (['put', 'local-only'], '', putUsage),
            (malformedPSfile, '', f'{companionUsage}\n'),
        ):
            with self.subTest(cliArgs=cliArgs):
                outcome = self.RunMain(*cliArgs)
                self.assertEqual(outcome, (2, expectedStdout, expectedStderr))

    def test_ResolveTarget_ExplicitTargetNeedsNoLookups(self):
        fakeOC = self.UseOC(FakeOC(replies={'guest-ping': [{}]}))
        environ = dict(explicitTarget, BSOD_DET__DOM__NAME='custom-domain')
        (status, stdout, _) = self.RunMain('ping', environ=environ)
        self.assertEqual((status, stdout), (0, '{}\n'))
        self.assertEqual(fakeOC.Lookups(), [])
        self.assertEqual(
            fakeOC.AgentCalls(),
            [('ns-a', 'pod-a', 'custom-domain', 'guest-ping')],
        )

    def test_SendCommand_ExecSelectsComputeContainerBeforeCommand(self):
        fakeOC = self.UseOC(FakeOC(replies={'guest-ping': [{}]}))
        (status, stdout, _) = self.RunMain('ping', environ=explicitTarget)
        self.assertEqual((status, stdout), (0, '{}\n'))
        self.assertEqual(fakeOC.calls, [[
            'oc', '-n', 'ns-a', '--request-timeout=10s',
            'exec', 'pod-a', '-c', 'compute', '--',
            'virsh', 'qemu-agent-command', '--timeout', '10', 'ns-a_vm-a',
            '{"execute": "guest-ping"}',
        ]])

    def test_ResolveTarget_ResolvesOncePerInstance(self):
        podA = 'virt-launcher-vm-a-abcde'
        fakeOC = self.UseOC(FakeOC(
            pods=['virt-launcher-vm-a2-xyz', podA],
            replies={'guest-ping': [{}]},
        ))
        guestAgent = self.module.GuestAgent(ns='ns-a', vmName='vm-a')
        guestAgent.SendCommand({'execute': 'guest-ping'})
        guestAgent.SendCommand({'execute': 'guest-ping'})
        self.assertEqual(fakeOC.Lookups(), [['get', 'ns-a', 'pod']])
        agentCall = ('ns-a', podA, 'ns-a_vm-a', 'guest-ping')
        self.assertEqual(fakeOC.AgentCalls(), [agentCall, agentCall])

    def test_ResolveTarget_InstancesAndInvocationsDoNotShareTargetState(self):
        podA = 'virt-launcher-vm-a-abcde'
        podB = 'virt-launcher-vm-b-fghij'
        fakeOC = self.UseOC(FakeOC(
            pods=[podA, podB],
            replies={'guest-ping': [{}]},
        ))
        agentA = self.module.GuestAgent(ns='ns-a', vmName='vm-a')
        agentB = self.module.GuestAgent(ns='ns-b', vmName='vm-b')
        self.assertEqual(agentA.ResolveTarget().podName, podA)
        self.assertEqual(agentB.ResolveTarget().podName, podB)
        self.assertEqual(
            agentA.ResolveTarget(),
            ('ns-a', 'vm-a', podA, 'ns-a_vm-a'),
        )
        for (namespace, vmName) in (('ns-a', 'vm-a'), ('ns-b', 'vm-b')):
            environ = {
                'BSOD_DET__NS': namespace,
                'BSOD_DET__VM__NAME': vmName,
            }
            (status, stdout, _) = self.RunMain('ping', environ=environ)
            self.assertEqual((status, stdout), (0, '{}\n'))
        self.assertEqual(
            [agentCall[:3] for agentCall in fakeOC.AgentCalls()],
            [('ns-a', podA, 'ns-a_vm-a'), ('ns-b', podB, 'ns-b_vm-b')],
        )

    def test_GuestAgent_OnlyOmittedFieldsFallBackToEnvironment(self):
        self.SetAmbientTarget(ambientTarget)
        fromEnv = ('ns-env', 'vm-env', 'pod-env', 'dom-env')
        explicitFields = {
            'ns': 'ns-x',
            'vmName': 'vm-x',
            'podName': 'pod-x',
            'domName': 'dom-x',
        }
        for (kwargs, expected) in (
            ({}, fromEnv),
            ({'ns': None, 'domName': None}, fromEnv),
            ({'ns': 'foo'}, ('foo', 'vm-env', 'pod-env', 'dom-env')),
            ({'ns': '', 'podName': ''}, ('', 'vm-env', '', 'dom-env')),
            (explicitFields, ('ns-x', 'vm-x', 'pod-x', 'dom-x')),
            ({'environ': {}}, ('', '', '', '')),
            ({'ns': 'foo', 'environ': {}}, ('foo', '', '', '')),
            ({'environ': explicitTarget}, ('ns-a', 'vm-a', 'pod-a', '')),
            (
                {'vmName': 'vm-x', 'environ': explicitTarget},
                ('ns-a', 'vm-x', 'pod-a', ''),
            ),
        ):
            with self.subTest(kwargs=kwargs):
                guestAgent = self.module.GuestAgent(**kwargs)
                fields = (
                    guestAgent.ns,
                    guestAgent.vmName,
                    guestAgent.podName,
                    guestAgent.domName,
                )
                self.assertEqual(fields, expected)
                # Construction never resolves the target (setUp() blocks
                # every subprocess call).
                self.assertIsNone(guestAgent.target)

    def test_GuestAgent_EnvironIsKeywordOnly(self):
        with self.assertRaises(TypeError):
            self.module.GuestAgent('ns-x', 'vm-x', 'pod-x', 'dom-x', {})

    def test_GuestAgent_ReadsOSEnvironAtConstructionNotResolution(self):
        fakeOC = self.UseOC(FakeOC())
        guestAgent = self.module.GuestAgent()
        self.SetAmbientTarget(ambientTarget)
        self.assertEqual(self.module.GuestAgent().ns, 'ns-env')
        self.assertEqual(guestAgent.ns, '')
        self.assertEqual(fakeOC.calls, [])
        # The instance keeps its construction-time (empty) target, so it
        # falls back to cluster-wide discovery instead of the later values.
        with self.assertRaisesRegex(
            self.module.TargetError,
            'no VirtualMachineInstance found',
        ):
            guestAgent.ResolveTarget()
        self.assertEqual(fakeOC.Lookups(), [['get', '', 'vmi']])
        self.assertIn('-A', fakeOC.calls[0])

    def test_ResolveTarget_PartialInputKeepsExistingPrecedence(self):
        podD = 'virt-launcher-vm-d-abcde'
        podA = 'virt-launcher-vm-a-abcde'
        fakeOC = self.UseOC(FakeOC(pods=[podD, podA]))
        # Pins existing precedence, not a consistency check: an explicit
        # Namespace beats the environment domain's, which still supplies the
        # VM and is kept as is.
        domainOnly = {'BSOD_DET__DOM__NAME': 'ns-d_vm-d'}
        self.assertEqual(
            self.Resolve(ns='foo', environ=domainOnly),
            ('foo', 'vm-d', podD, 'ns-d_vm-d'),
        )
        self.assertEqual(fakeOC.Lookups(), [['get', 'foo', 'pod']])
        fakeOC.calls.clear()
        # An explicit blank Namespace ignores BSOD_DET__NS and is derived
        # from the domain like an unset one.
        self.assertEqual(
            self.Resolve(
                ns='',
                podName='pod-x',
                environ=dict(domainOnly, BSOD_DET__NS='ns-env'),
            ),
            ('ns-d', 'vm-d', 'pod-x', 'ns-d_vm-d'),
        )
        self.assertEqual(fakeOC.calls, [])
        # An explicit Pod needs no lookup; an explicit blank Pod is looked up
        # instead of taken from the environment.
        self.assertEqual(
            self.Resolve(podName='pod-x', environ=explicitTarget),
            ('ns-a', 'vm-a', 'pod-x', 'ns-a_vm-a'),
        )
        self.assertEqual(fakeOC.calls, [])
        self.assertEqual(
            self.Resolve(podName='', environ=explicitTarget),
            ('ns-a', 'vm-a', podA, 'ns-a_vm-a'),
        )
        self.assertEqual(fakeOC.Lookups(), [['get', 'ns-a', 'pod']])

    def test_Main_BuildsGuestAgentFromItsEnvironMappingOnly(self):
        self.SetAmbientTarget(ambientTarget)
        fakeOC = self.UseOC(FakeOC(replies={'guest-ping': [{}]}))
        (status, stdout, _) = self.RunMain('ping', environ=explicitTarget)
        self.assertEqual((status, stdout), (0, '{}\n'))
        self.assertEqual(
            fakeOC.AgentCalls(),
            [('ns-a', 'pod-a', 'ns-a_vm-a', 'guest-ping')],
        )
        fakeOC.calls.clear()
        # An empty mapping is authoritative: the ambient target is not used.
        self.assertEqual(self.RunMain('ping'), (1, '', noVMIError))
        self.assertEqual(fakeOC.Lookups(), [['get', '', 'vmi']])
        self.assertEqual(fakeOC.AgentCalls(), [])

    def test_ResolveTarget_DerivationRules(self):
        podV = 'virt-launcher-vm-v-abcde'
        fakeOC = self.UseOC(FakeOC(pods=[podV], vmiRows=['ns-v vm-v']))
        targetError = self.module.TargetError
        self.assertEqual(
            self.Resolve(podName='pod-d', domName='ns-d_vm-d'),
            ('ns-d', 'vm-d', 'pod-d', 'ns-d_vm-d'),
        )
        self.assertEqual(fakeOC.calls, [])
        with self.assertRaises(targetError) as raised:
            self.Resolve(vmName='vm-v')
        self.assertEqual(str(raised.exception), (
            'Namespace unknown; set BSOD_DET__NS '
            '(or BSOD_DET__DOM__NAME=<ns>_<vm>).'
        ))
        self.assertEqual(fakeOC.calls, [])
        self.assertEqual(self.Resolve(), ('ns-v', 'vm-v', podV, 'ns-v_vm-v'))
        self.assertIn('-A', fakeOC.calls[0])
        fakeOC.calls.clear()
        self.assertEqual(
            self.Resolve(ns='ns-v'),
            ('ns-v', 'vm-v', podV, 'ns-v_vm-v'),
        )
        self.assertEqual(fakeOC.calls[0][2:6], ['get', 'vmi', '-n', 'ns-v'])
        # A domain name without '_' is used as is and names neither part.
        self.assertEqual(
            self.Resolve(domName='custom-domain'),
            ('ns-v', 'vm-v', podV, 'custom-domain'),
        )
        fakeOC.vmiRows = ['ns-v vm-v', 'ns-w vm-w']
        with self.assertRaises(targetError) as raised:
            self.Resolve()
        self.assertEqual(str(raised.exception), (
            'multiple VMs found -- set BSOD_DET__VM__NAME'
            ' (and BSOD_DET__NS):\n  ns-v vm-v\n  ns-w vm-w'
        ))
        with self.assertRaises(targetError) as raised:
            self.Resolve(ns='ns-v', vmName='vm-z')
        self.assertEqual(
            str(raised.exception),
            'No running virt-launcher pod for VM `vm-z` in ns `ns-v`.',
        )

    def test_ResolveTarget_VMIQueryPutsScopeAfterResourceType(self):
        podV = 'virt-launcher-vm-v-abcde'
        vmiFormat = (
            'jsonpath={range .items[*]}'
            '{.metadata.namespace} {.metadata.name}{"\\n"}{end}'
        )
        targetError = self.module.TargetError
        for (target, vmiScope) in (
            ({}, ['-A']),
            ({'ns': 'ns-v'}, ['-n', 'ns-v']),
        ):
            vmiQuery = [
                'oc', '--request-timeout=20s',
                'get', 'vmi', *vmiScope, '-o', vmiFormat,
            ]
            with self.subTest(vmiScope=vmiScope):
                fakeOC = self.UseOC(FakeOC(pods=[podV]))
                for (vmiRows, failure) in (
                    ([], 'no VirtualMachineInstance found'),
                    (['ns-v vm-v', 'ns-v vm-w'], 'multiple VMs found'),
                ):
                    fakeOC.vmiRows = vmiRows
                    with self.assertRaisesRegex(targetError, failure):
                        self.Resolve(**target)
                fakeOC.vmiRows = ['ns-v vm-v']
                self.assertEqual(
                    self.Resolve(**target),
                    ('ns-v', 'vm-v', podV, 'ns-v_vm-v'),
                )
                self.assertEqual(fakeOC.calls, [vmiQuery] * 3 + [[
                    'oc', '--request-timeout=20s',
                    'get', '-n', 'ns-v', 'pod', '-o', 'name',
                ]])

    def test_GuestExec_StatusErrorsRetryUntilTheLastTenSeconds(self):
        guestAgent = self.module.GuestAgent()
        exited = {'exited': True, 'exitcode': 0, 'out-data': B64('ok')}
        replies = [{'pid': 5}, RuntimeError('blip'), {'exited': False}, exited]
        sendCommand = self.PatchAgent('SendCommand', side_effect=replies)
        result = guestAgent.GuestExec('fixture.exe', ['/fixture-arg'])
        self.assertEqual(
            result,
            {'pid': 5, 'exitcode': 0, 'stdout': 'ok', 'stderr': ''},
        )
        launch = {
            'execute': 'guest-exec',
            'arguments': {
                'path': 'fixture.exe',
                'arg': ['/fixture-arg'],
                'capture-output': True,
            },
        }
        self.assertEqual(
            sendCommand.call_args_list[0],
            mock.call(launch, timeout=300),
        )
        sendCommand.side_effect = [{'pid': 6}, RuntimeError('blip')]
        lastPollError = 'guest-exec timed out waiting for pid 6: blip'
        with self.assertRaisesRegex(RuntimeError, lastPollError):
            guestAgent.GuestExec('fixture.exe', [], pollTimeout=10)
        sendCommand.side_effect = [{'pid': 7}] + ([{'exited': False}] * 3)
        result = guestAgent.GuestExec('fixture.exe', [], pollTimeout=9)
        self.assertEqual(
            result,
            {'pid': 7, 'timeout': True, 'message': 'waited 9s without exit'},
        )

    def test_GuestExec_DefaultPollWindowIs600Seconds(self):
        replies = [{'pid': 8}] + ([{'exited': False}] * 200)
        self.PatchAgent('SendCommand', side_effect=replies)
        result = self.module.GuestAgent().GuestExec('fixture.exe', [])
        self.assertEqual(result['message'], 'waited 600s without exit')
        self.assertEqual(self.clock.now, 1600.0)

    def test_PrintExecResult_RelaysOutputTimeoutAndMissingExitCode(self):
        noExitCode = 'guest command did not report an exit code\n'
        for (result, expected) in (
            (
                {'exitcode': 0, 'stdout': 'out\n', 'stderr': 'err'},
                (0, 'out\n', 'err\n'),
            ),
            ({'exitcode': 3, 'stdout': 'two\n\n'}, (3, 'two\n\n', '')),
            ({'exitcode': 0, 'stdout': 'crlf\r\n'}, (0, 'crlf\r\n', '')),
            (
                {'pid': 1, 'timeout': True, 'message': 'fixture window'},
                (124, '', 'fixture window\n'),
            ),
            ({'pid': 1, 'stdout': 'partial'}, (125, 'partial\n', noExitCode)),
        ):
            with self.subTest(result=result):
                with self.CaptureOutput() as (stdout, stderr):
                    status = self.module.PrintExecResult(result)
                outcome = (status, stdout.getvalue(), stderr.getvalue())
                self.assertEqual(outcome, expected)

    def test_GuestPut_ChunksUploadAndAlwaysAttemptsClose(self):
        guestPath = r'C:\Temp\payload.bin'
        # 65792 bytes: one full 64 KiB chunk plus a remainder.
        payload = bytes(range(256)) * 257
        fakeOC = self.UseOC(FakeOC(replies={
            'guest-file-open': [1000],
            'guest-file-write': [FullWriteReply],
            'guest-file-close': [{}],
        }))
        guestAgent = self.module.GuestAgent(environ=explicitTarget)
        openMock = self.PatchOpen(payload)
        with self.CaptureOutput() as (_, stderr):
            fileSize = guestAgent.GuestPut('payload.bin', guestPath)
        self.assertEqual(fileSize, len(payload))
        openMock.assert_called_once_with('payload.bin', 'rb')
        self.assertEqual(
            stderr.getvalue(),
            f'Wrote 65792 bytes -> {guestPath} (0 MB)\n',
        )
        self.assertEqual(fakeOC.ExecuteNames(), [
            'guest-file-open',
            'guest-file-write',
            'guest-file-write',
            'guest-file-close',
        ])
        self.assertEqual(
            fakeOC.Arguments('guest-file-open'),
            [{'path': guestPath, 'mode': 'wb'}],
        )
        chunks = [
            base64.b64decode(write['buf-b64'])
            for write in fakeOC.Arguments('guest-file-write')
        ]
        self.assertEqual([len(chunk) for chunk in chunks], [65536, 256])
        self.assertEqual(b''.join(chunks), payload)
        handles = {
            arguments['handle']
            for execute in ('guest-file-write', 'guest-file-close')
            for arguments in fakeOC.Arguments(execute)
        }
        self.assertEqual(handles, {1000})
        fakeOC.calls.clear()
        openMock = self.PatchOpen(b'')
        with self.CaptureOutput():
            self.assertEqual(guestAgent.GuestPut('empty.bin', guestPath), 0)
        openMock.assert_called_once_with('empty.bin', 'rb')
        self.assertEqual(
            fakeOC.ExecuteNames(),
            ['guest-file-open', 'guest-file-close'],
        )
        fakeOC.calls.clear()
        fakeOC.replies['guest-file-write'] = ['error: fixture write failed']
        openMock = self.PatchOpen(payload)
        with self.CaptureOutput():
            self.assertRaisesRegex(
                RuntimeError,
                'fixture write failed',
                guestAgent.GuestPut,
                'payload.bin',
                guestPath,
            )
        openMock.assert_called_once_with('payload.bin', 'rb')
        self.assertEqual(
            fakeOC.ExecuteNames(),
            ['guest-file-open', 'guest-file-write', 'guest-file-close'],
        )

    def test_GuestPut_LogsProgressEvery50MiB(self):
        fileSize = (50 * 1024 * 1024) + 1
        self.PatchOpen(bytes(fileSize))
        sendCommand = self.PatchAgent('SendCommand', return_value=1000)
        guestAgent = self.module.GuestAgent()
        with self.CaptureOutput() as (_, stderr):
            uploaded = guestAgent.GuestPut('big.bin', r'C:\Temp\big.bin')
        self.assertEqual(uploaded, fileSize)
        self.assertEqual(stderr.getvalue(), (
            '  Uploaded 50 MB...\n'
            'Wrote 52428801 bytes -> C:\\Temp\\big.bin (50 MB)\n'
        ))
        # One open, 801 writes (800 full chunks and one byte), one close.
        self.assertEqual(sendCommand.call_count, 803)

    def test_Main_PSfileUploadsToWindowsTempThenRunsScript(self):
        scriptGuest = r'C:\Windows\Temp\configure-dumps.ps1'
        dataGuest = r'C:\Windows\Temp\crash-control.json'
        agent = mock.Mock()
        agent.GuestPut.return_value = 3
        agent.GuestExec.return_value = {'exitcode': 0}
        self.PatchAgent('GuestPut', new=agent.GuestPut)
        self.PatchAgent('GuestExec', new=agent.GuestExec)
        (status, _, stderr) = self.RunMain(
            'psfile',
            'scripts/configure-dumps.ps1',
            '--companion',
            'crash-control.json',
            dataGuest,
            '--',
            '-VerifyOnly',
        )
        self.assertEqual(status, 0)
        self.assertEqual(agent.mock_calls, [
            mock.call.GuestPut('scripts/configure-dumps.ps1', scriptGuest),
            mock.call.GuestPut('crash-control.json', dataGuest),
            mock.call.GuestExec('powershell.exe', [
                '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', scriptGuest, '-VerifyOnly',
            ]),
        ])
        self.assertIn(f'uploaded 3 bytes -> {scriptGuest}', stderr)

    def test_BridgeScript_ClassAnnotationsLoadOnPython39(self):
        '''
        Without postponed annotations, Python 3.9-3.13 evaluate a method's
        annotations before its class name exists.
        '''
        tree = ast.parse((HOST / 'bridge--host-guest.py').read_text())
        postponed = any(
            (
                isinstance(node, ast.ImportFrom) and
                (node.module == '__future__') and
                ('annotations' in {alias.name for alias in node.names})
            )
            for node in tree.body
        )
        for classNode in tree.body:
            if not isinstance(classNode, ast.ClassDef): continue
            for method in classNode.body:
                if not isinstance(method, ast.FunctionDef): continue
                arguments = method.args
                annotations = [method.returns] + [
                    argument.annotation
                    for argument in (arguments.args + arguments.kwonlyargs)
                ]
                names = {
                    node.id
                    for annotation in annotations if annotation
                    for node in ast.walk(annotation)
                    if isinstance(node, ast.Name)
                }
                loadable = (postponed or (classNode.name not in names))
                with self.subTest(method=f'{classNode.name}.{method.name}'):
                    self.assertTrue(loadable)

    def test_BridgeScript_HoldsNoMutableStateAndHintsEvaluate(self):
        # Unpatched copy: setUp() swaps this test's `subprocess` and `time`.
        module = self.LoadModule()
        kinds = (inspect.ismodule, inspect.isclass, inspect.isfunction)
        for (name, value) in vars(module).items():
            # Names imported from `typing` (e.g. the Optional special form)
            #   are immutable type-hint constructs.
            if (
                name.startswith('__') or
                (value is __future__.annotations) or
                (getattr(typing, name, object()) is value)
            ):
                continue
            with self.subTest(name=name):
                self.assertTrue(any(isKind(value) for isKind in kinds))
        # Annotations stay evaluable at runtime on the oldest supported Python
        # (3.9): no PEP 604 `X | None`.
        namespaces = (vars(module), vars(module.GuestAgent))
        callables = [
            value
            for namespace in namespaces
            for value in namespace.values()
            if inspect.isfunction(value)
        ]
        callables += [module.GuestTarget]
        for annotated in callables:
            with self.subTest(callable=annotated.__qualname__):
                typing.get_type_hints(annotated, vars(module))


if __name__ == "__main__":
    unittest.main()
