'''
configure--OS.ps1, the golden-image entry point of merged pull requests #60 and #10, and the read-only
validate-crash-settings.ps1, read as text only: nothing here runs PowerShell, so these checks pin the source text, not
its runtime behaviour. configure--OS.ps1's CrashControl values, page-file rule and documented interface must agree
with crash-control.json, which the validator and preflight enforce, so a golden image it prepares passes preflight; the
validator's documented interface must match its code and the result preflight accepts.
'''
import json
import re

import pytest

from bsod_fixture.libs import GUARD_FIXTURES
from bsod_fixture.libs.components import DATA_DIR, GUEST_DIR, HOST_DIR

pytestmark = pytest.mark.usefixtures(*GUARD_FIXTURES)

CONFIGURE_SCRIPT = GUEST_DIR / 'configure--OS.ps1'
VALIDATOR_SCRIPT = GUEST_DIR / 'validate-crash-settings.ps1'
GUEST_README = GUEST_DIR / 'README.md'
CRASH_CONTROL = DATA_DIR / 'crash-control.json'
PREFLIGHT_SCRIPT = HOST_DIR / 'preflight-rhov.sh'
# The page-file size rule both guest scripts implement: physical RAM plus 257 MB, rounded to whole MB.
PAGE_FILE_RULE_RE = re.compile(r'\[math\]::Round\(\(?\(\$memoryBytes \+ 257MB\) / 1MB\)?, 0\)')
# The validator result preflight-rhov.sh accepts (its jq filter): field path -> required JSON literal.
PREFLIGHT_ACCEPTS = {
    'script': '"validate-crash-settings.ps1"', 'action': '"validated"', 'ok': 'true', 'matchesRecommended': 'true',
    'current.AutoReboot': '0', 'pageFile.adequate': 'true',
}


@pytest.fixture(scope='module')
def fxtGuestSources() -> dict:
    '''
    The two guest scripts, the guest README and preflight-rhov.sh as text, and crash-control.json parsed; all
    read-only.
    '''
    return {
        'configure': CONFIGURE_SCRIPT.read_text(encoding='utf-8'),
        'validator': VALIDATOR_SCRIPT.read_text(encoding='utf-8'),
        'readme': GUEST_README.read_text(encoding='utf-8'),
        'control': json.loads(CRASH_CONTROL.read_text(encoding='utf-8')),
        'preflight': PREFLIGHT_SCRIPT.read_text(encoding='utf-8'),
    }


def Block(text: str, pattern: str) -> str:
    '''The text that `pattern` (with one group) captures in `text`; the test fails when it matches nothing.'''
    match = re.search(pattern, text, re.MULTILINE | re.DOTALL)
    assert match, f'no match for {pattern!r}'
    return match.group(1)


def ValidatorResult(validator: str) -> dict[str, str]:
    '''The `$result` table of validate-crash-settings.ps1: field -> PowerShell value expression, in order.'''
    block = Block(validator, r'^\$result = \[ordered\]@\{\n(.*?)^\}')
    return dict(re.findall(r'^ {4}(\w+) +=\s(.+)$', block, re.MULTILINE))


def DocumentedOutput(validator: str) -> str:
    '''The JSON object the validator's comment-based help documents under .OUTPUTS.'''
    return Block(validator, r'One JSON object on stdout:\n {4}\{\n(.*?)\n {4}\}\n')


def CrashSettings(script: str) -> dict[str, tuple[int | str, str]]:
    '''The `$crashSettings` table of configure--OS.ps1: value name -> (value, registry type).'''
    block = re.search(r'^ *\$crashSettings = @\{\n(.*?)^ *\}\n', script, re.MULTILINE | re.DOTALL)
    assert block, 'no $crashSettings table in configure--OS.ps1'
    text = ' '.join(block.group(1).split())
    entries = re.findall(r"(\w+) = @\( ?([0-9]+|'[^']*'), '(\w+)' ?\)", text)
    assert entries and len(entries) == text.count('@('), f'unexpected $crashSettings entries: {text}'
    return {
        name: ((value.strip("'") if value.startswith("'") else int(value)), kind) for (name, value, kind) in entries
    }


def ConcatenatedString(script: str, variable: str) -> str:
    '''The value of `$variable = ('part' + 'part' ...)` in a PowerShell script.'''
    match = re.search(rf'\${variable} = \(\s*((?:\'[^\']*\'\s*\+?\s*)+)\)', script)
    assert match, f'no ${variable} in the script'
    return ''.join(re.findall(r"'([^']*)'", match.group(1)))


def test_ConfigureOs_SetsExactlyTheRecommendedCrashControlValues(fxtGuestSources):
    control = fxtGuestSources['control']
    settings = CrashSettings(fxtGuestSources['configure'])
    recommended = control['recommended']
    assert {name: value for (name, (value, _kind)) in settings.items()} == recommended['values']
    # The dump type it sets is the recommended one, so validate-crash-settings.ps1 compares against the same value.
    dumpType = control['crashDumpTypes'][recommended['crashDumpType']]
    assert settings['CrashDumpEnabled'][0] == dumpType['CrashDumpEnabled']
    # Registry types as the validator derives them: a string is ExpandString, a number DWord.
    assert "if ($value -is [string]) { 'ExpandString' } else { 'DWord' }" in fxtGuestSources['validator']
    assert {name: kind for (name, (_value, kind)) in settings.items()} == {
        name: ('ExpandString' if isinstance(value, str) else 'DWord') for (name, value) in recommended['values'].items()
    }


def test_ConfigureOs_UsesTheRegistryKeysAndPageFileRuleOfCrashControl(fxtGuestSources):
    (configure, validator, control) = (fxtGuestSources['configure'], fxtGuestSources['validator'],
                                       fxtGuestSources['control'])
    assert f"$cc = '{control['registryPath']}'" in configure
    assert ConcatenatedString(configure, 'mmKey') == control['pageFile']['path']
    assert f"GetValue('{control['pageFile']['value']}'" in configure
    assert f"-Name '{control['pageFile']['value']}'" in configure
    # The validator reads the same keys from crash-control.json and sizes the page file by the same rule.
    assert '$cfg.registryPath' in validator and '$cfg.pageFile.path $cfg.pageFile.value' in validator
    assert PAGE_FILE_RULE_RE.search(configure) and PAGE_FILE_RULE_RE.search(validator)
    assert 'RAM plus 257 MB' in control['pageFile']['notes']


def test_ConfigureOs_RemovesEveryValueCrashControlRequiresAbsent(fxtGuestSources):
    absentValues = fxtGuestSources['control']['recommended']['absentValues']
    assert absentValues
    for name in absentValues:
        assert re.search(rf'Remove-ItemProperty `\s+-Path \$cc `\s+-Name {name} `', fxtGuestSources['configure']), name


def test_ConfigureOs_ExposesTheDocumentedTaskBitsAndResult(fxtGuestSources):
    (configure, readme) = (fxtGuestSources['configure'], fxtGuestSources['readme'])
    assert 'param([int]$task = 0x00)' in configure
    assert '$wantDrivers =  ($task -band 0x01) -ne 0' in configure
    assert '$wantAgent   =  ($task -band 0x02) -ne 0' in configure
    assert '`-task` is an integer bit map (default `0x00`)' in readme
    assert re.search(r'^\| `0x01` +\| Install the `viostor`', readme, re.MULTILINE)
    assert re.search(r'^\| `0x02` +\| Install `guest-agent', readme, re.MULTILINE)
    # One JSON result line with the documented fields, and exit status 1 when a step failed.
    result = re.search(r'Write-Host \(@\{\n(.*?)\n\s*\} \| ConvertTo-Json -Compress\)', configure, re.DOTALL)
    assert result and re.findall(r'^\s*(\w+)\s+=', result.group(1), re.MULTILINE) == ['success', 'needReboot', 'note']
    assert configure.rstrip().endswith('if (-not $success) {exit 1}')
    for field in ('success', 'needReboot', 'note'):
        assert re.search(rf'^\| `{field}` +\|', readme, re.MULTILINE), field


def test_ConfigureOs_NeverRestartsWindows(fxtGuestSources):
    # needReboot only reports a needed restart; the operator restarts and runs the script again.
    assert 'The script never restarts Windows.' in fxtGuestSources['readme']
    restartRe = re.compile(r'Restart-Computer|Stop-Computer|shutdown(\.exe)?\s', re.IGNORECASE)
    assert not restartRe.search(fxtGuestSources['configure'])


@pytest.mark.parametrize('source', ['configure', 'validator'])
def test_GuestScripts_AreAsciiOnly(fxtGuestSources, source):
    # Windows PowerShell 5.1 reads a script without a byte order mark in the system's ANSI code page, so only ASCII
    #   text means the same on every guest (a byte order mark is not ASCII either).
    assert fxtGuestSources[source].isascii()


def test_Validator_DocumentsExactlyItsParametersAndResultFields(fxtGuestSources):
    validator = fxtGuestSources['validator']
    # Two string parameters, as documented; no switch, so there is no repair, staging or other optional action.
    parameters = re.findall(r'\[(\w+)\]\$(\w+)', Block(validator, r'^param\(\n(.*?)^\)'))
    assert parameters == [('string', 'dumpType'), ('string', 'dataFile')]
    assert re.findall(r'^\.PARAMETER (\w+)$', validator, re.MULTILINE) == ['dumpType', 'dataFile']
    # The result it builds has the documented fields, in the documented order, including those of pageFile.
    (result, documented) = (ValidatorResult(validator), DocumentedOutput(validator))
    assert list(result) == re.findall(r'^ {6}"(\w+)":', documented, re.MULTILINE)
    assert re.findall(r'(\w+) = ', Block(result['pageFile'], r'\[ordered\]@\{ (.*) \}')) == re.findall(
        r'"(\w+)":', Block(documented, r'"pageFile": \{ (.*) \}'))


def test_Validator_ResultCarriesTheValuesPreflightAccepts(fxtGuestSources):
    (validator, control) = (fxtGuestSources['validator'], fxtGuestSources['control'])
    jqFilter = Block(fxtGuestSources['preflight'], r"jq -e '(\.script == .*?)' <<<\"\$\{validation\}\"")
    assert dict(re.findall(r'\.([\w.]+) == ("[^"]*"|true|false|[0-9]+)', jqFilter)) == PREFLIGHT_ACCEPTS
    result = ValidatorResult(validator)
    assert (result['script'], result['action'], result['ok']) == ("'validate-crash-settings.ps1'", "'validated'",
                                                                  '$true')
    assert result['matchesRecommended'] == '($mismatches.Count -eq 0)'
    # current holds the live value of every desired value, and AutoReboot is desired as 0, the value preflight needs.
    assert result['current'] == '$current'
    assert '$current[$name] = $actual' in Block(validator, r'^foreach \(\$name in \$desired\.Keys\) \{\n(.*?)^\}')
    assert control['recommended']['values']['AutoReboot'] == 0
    assert 'adequate = $isPfAdequate' in result['pageFile']


def test_Validator_ReportsTheDocumentedIssuesAndFailureShape(fxtGuestSources):
    validator = fxtGuestSources['validator']
    documented = DocumentedOutput(validator)
    issueChain = Block(validator, r'^ +\$issue = if (.*?)^ +if \(\$issue\)')
    emitted = re.findall(r"issue = '([^']+)'", validator) + re.findall(r"\{ '([^']+)' \}", issueChain)
    assert sorted(emitted) == sorted(Block(documented, r'"issue": "([^"]+)"').split('|'))
    # Failure: the documented shape, exit code 2 for an unknown dump type and no other exit, so a settings mismatch
    #   is reported in the JSON only.
    helpText = Block(validator, r'^<#\n(.*?)^#>$')
    code = validator.split('\n#>\n', 1)[1]
    failure = Block(code, r'^function Fail .*?\[ordered\]@\{ (.*?) \}')
    assert re.findall(r'(\w+) = ', failure) == re.findall(r'"(\w+)":', Block(helpText, r'On failure: \{ (.*?) \}'))
    assert re.search(r'with exit code\s+2 \(unknown dump type\)', helpText)
    assert re.findall(r'\bFail "([A-Za-z ]+)[^"]*" ([0-9]+)', code) == [('Unknown dump type ', '2')]
    assert re.findall(r'\bexit\b[^\n]*', code) == ['exit $exitCode']
    assert re.search(r'A settings mismatch is reported in the JSON, not\s+through the exit code\.', helpText)


def test_PageFilePolicy_ConfigureWritesTheFixedEntryTheValidatorAccepts(fxtGuestSources):
    (configure, validator) = (fxtGuestSources['configure'], fxtGuestSources['validator'])
    notes = fxtGuestSources['control']['pageFile']['notes']
    # The documented policy: one fixed C: page file, both sizes at least RAM plus 257 MB; system-managed fails it.
    for phrase in ('a fixed C:\\pagefile.sys with both size fields set to guest physical RAM plus 257 MB',
                   ('PagingFiles must contain a C: entry in the form <path> <initialMB> <maxMB>, with both sizes at '
                    'least guest physical RAM plus 257 MB'), 'Missing and system-managed page files do not meet'):
        assert phrase in notes, phrase
    # configure--OS.ps1 sizes the page file by the rule, turns off system management and writes that single entry on
    #   the system drive (C: on the golden image), never below the rule's size and never shrinking a larger one.
    for line in ('$pfSzMB = Get-PageFileSizeMB $ramBytes', 'if (Set-FixedPagefile $pfSzMB)',
                 '$pfPath = "${env:SystemDrive}\\pagefile.sys"', '$initMB = $sizeMB', '$maxMB = $sizeMB',
                 '$initMB = [math]::Max($sizeMB, [int64]$Matches[1])',
                 '$maxMB = [math]::Max($initMB, [int64]$Matches[2])',
                 '$want = "$pfPath $initMB $maxMB"', '-Property @{AutomaticManagedPagefile = $false}'):
        assert line in configure, line
    assert re.search(r"-Name 'PagingFiles' `\s+-Type 'MultiString' `\s+-Value @\(\$want\)", configure)
    # The validator accepts only a C: entry whose first two sizes both reach the rule's size, and no entry at all
    #   when the RAM size is unknown; system-managed entries (no sizes, or 0 0) therefore fail.
    assert '$requiredMB = Get-PagefileSizeMB $ramBytes' in validator
    assert 'if ($null -eq $requiredMB) { return $false }' in validator
    assert ("$entry -like 'C:\\*' -and $sizes.Count -ge 2 -and [int64]$sizes[0] -ge $requiredMB -and "
            '[int64]$sizes[1] -ge $requiredMB') in validator
