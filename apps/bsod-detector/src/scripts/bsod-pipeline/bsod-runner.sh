#!/usr/bin/env bash
typeset useMsg=''; read -rd '' useMsg 0<<'useMsg-EOF'
RHOV BSOD pipeline for an explicitly disposable test VM:
preflight -> [intentional: stage NotMyFault, clear old dumps] -> watcher armed -> [intentional: inject] -> offline extraction.
The watcher runs with `--no-restart`, so a successful run leaves the VM Stopped. This script never starts it.

Usage:
    bsod-runner.sh --mode intentional <crashType>
    bsod-runner.sh --mode watch

Where:
    --mode      intentional  Crash the VM on purpose with NotMyFault <crashType>.
                watch        Wait for a natural crash. NotMyFault is not staged or run and existing
                             guest crash dumps are not deleted.
                Prompted for when omitted on a terminal. Required otherwise.
    crashType   NotMyFault crash type, 0x01 - 0x09. Intentional mode only, no default.

Environment:
    BSOD_DET__NS, BSOD_DET__VM__NAME         Target VM (required).
    BSOD_DET__CONFIRM_TARGET                 Must equal BSOD_DET__VM__NAME (intentional mode only).
    BSOD_DET__EVIDENCE__DIR                  Evidence directory (default: ~/bsod-evidence).
                                              A plain writable directory is enough -- it no longer
                                              has to be a dedicated mount.
    BSOD_DET__EVIDENCE__MIN_FREE_GIB (20)     Preflight free-space floor for BSOD_DET__EVIDENCE__DIR.
    BSOD_EVIDENCE_VOLUME_KIND, BSOD_DET__EVIDENCE__STORAGE_ID, BSOD_DET__MEMORY__DUMP_PVC,
    BSOD_DET__SNAPSHOT__CLASS, BSOD_DET__RECOVERY__IMAGE,
    BSOD_DET__READY__TIMEOUT (300), BSOD_DET__PREFLIGHT__TIMEOUT (1800)  Optional overrides.
    The watcher's own settings (e.g. BSOD_DET__ARMED__TIMEOUT, default 3600) still apply.
useMsg-EOF
set -euxo pipefail; shopt -s inherit_errexit
umask 077

typeset scrDir=''; scrDir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
typeset scrName="${BASH_SOURCE[0]##*/}"
typeset appDir="${scrDir}/../../.."
typeset mode='' crashType='' watcherPid=''
typeset vm="${BSOD_DET__VM__NAME:-}" ns="${BSOD_DET__NS:-}"
typeset evidenceRoot="${BSOD_DET__EVIDENCE__DIR:-${HOME}/bsod-evidence}"
typeset evidenceKind="${BSOD_EVIDENCE_VOLUME_KIND:-pvc}"
typeset evidenceId="${BSOD_DET__EVIDENCE__STORAGE_ID:-shared-bsod-evidence}"
typeset memoryPvc="${BSOD_DET__MEMORY__DUMP_PVC:-${vm}-memdump}"
typeset snapClass="${BSOD_DET__SNAPSHOT__CLASS:-ocs-storagecluster-rbdplugin-snapclass}"
typeset recoveryImage="${BSOD_DET__RECOVERY__IMAGE:-quay.io/konveyor/oadp-vmfr-access:latest}"
# Strip digest pin (@sha256:...) — always use the tag so a stale digest doesn't block the pipeline.
recoveryImage="${recoveryImage%%@*}"
typeset readyTimeout="${BSOD_DET__READY__TIMEOUT:-300}"
typeset preflightTimeout="${BSOD_DET__PREFLIGHT__TIMEOUT:-1800}"
typeset nmfGuest='C:\Temp\nmf\notmyfaultc64.exe'

# `set +x` keeps xtrace from printing the usage text a second time.
function Usage () { set +x; echo "${scrName%.sh}: ${1:?}" 1>&2; echo "${useMsg}" 1>&2; exit 2; }
function Die () { echo "${scrName%.sh}: ERROR: ${1:?}" 1>&2; exit "${2:-1}"; }
function RunTimed () { typeset sec="${1:?}"; shift; timeout --signal=TERM --kill-after=5 "${sec}" "$@"; }
function GuestPs () { typeset sec="${1:?}"; shift; RunTimed "${sec}" "${guestAgent[@]}" exec powershell.exe -NoProfile -Command "$@"; }
# Searches the four canonical source directories instead of hardcoding which one a file lives in --
# resilient to files moving between guest/host/bsod-pipeline/data (this repo has already reorganized
# more than once: guest-agent.py -> bridge--host-guest.py, watch-crash.sh -> bsod-watcher.sh).
function FindFile () {
    typeset name="${1:?}"; shift
    typeset -a hits=()
    while IFS= read -r -d '' hit; do hits+=("${hit}"); done < <(
        find "${appDir}/src/scripts/guest" "${appDir}/src/scripts/host" "${appDir}/src/scripts/bsod-pipeline" "${appDir}/src/data" \
            -maxdepth 1 -name "${name}" -print0 2>/dev/null
    )
    case "${#hits[@]}" in
        1) printf '%s\n' "${hits[0]}" ;;
        0) Die "required file not found under guest/host/bsod-pipeline/data: ${name}" ;;
        *) Die "ambiguous file name present in more than one directory: ${name} (${hits[*]})" ;;
    esac
}
typeset -a guestAgent=(python3 "$(FindFile bridge--host-guest.py)")
[ -z "${BSOD_DET__GUEST_AGENT__BIN:-}" ] || guestAgent=("${BSOD_DET__GUEST_AGENT__BIN}")
typeset preflightBin=''; preflightBin="$(FindFile preflight-rhov.sh)"
typeset watcherBin=''; watcherBin="$(FindFile bsod-watcher.sh)"

# Lower-case SHA-256 of the guest's NotMyFault copy; empty when it is absent or the guest agent fails.
function GuestNmfHash () {
    typeset hash=''
    hash="$(GuestPs 30 "(Get-FileHash -Algorithm SHA256 -LiteralPath '${nmfGuest}' -ErrorAction SilentlyContinue).Hash")" ||
        hash=''
    hash="${hash//[[:space:]]/}"
    echo "${hash,,}"

    true
}

# Stops a still-running watcher (it removes only its own temporary state). Never deletes evidence.
function Cleanup () {
    [ -z "${watcherPid}" ] || { kill "${watcherPid}" || true; wait "${watcherPid}" || true; }

    true
}
trap Cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

while (($#)); do
    case "${1}" in
      (--mode)      (($# >= 2)) || Usage '--mode needs a value'; mode="${2}"; shift 2;;
      (-h|--help)   set +x; echo "${useMsg}"; exit 0;;
      (-*)          Usage "unknown option: ${1}";;
      (*)
        [ -z "${crashType}" ] || Usage "unexpected argument: ${1}"
        crashType="${1}"; shift
        ;;
    esac
done

# Ask only on a terminal. A non-interactive caller must choose, so nothing is ever injected by default.
[ -n "${mode}" ] || ! [ -t 0 ] || read -rp 'Mode (intentional|watch): ' mode || true
case "${mode}" in
  (intentional)
    [ -n "${crashType}" ] || ! [ -t 0 ] || read -rp 'NotMyFault crash type (0x01 - 0x09): ' crashType || true
    case "${crashType}" in
      (0x0[1-9]) ;;
      ('') Usage 'a crash type is required with --mode intentional (no default: it crashes the VM)';;
      (*)  Usage "unsupported NotMyFault crash type '${crashType}' (supported: 0x01 - 0x09)";;
    esac
    ;;
  (watch) [ -z "${crashType}" ] || Usage 'a crash type is only valid with --mode intentional';;
  ('')    Usage '--mode intentional|watch is required';;
  (*)     Usage "unsupported mode '${mode}' (supported: intentional, watch)";;
esac

[[ -n "${vm}" && -n "${ns}" ]] || Die 'BSOD_DET__VM__NAME and BSOD_DET__NS must identify the disposable RHOV test VM'
[[ "${readyTimeout}" =~ ^[1-9][0-9]*$ && "${preflightTimeout}" =~ ^[1-9][0-9]*$ ]] ||
    Die 'BSOD_DET__READY__TIMEOUT and BSOD_DET__PREFLIGHT__TIMEOUT must be positive integers'
if [ "${mode}" = intentional ]; then
    # The target location is not authorization: the operator must name the VM again.
    [ "${BSOD_DET__CONFIRM_TARGET:-}" = "${vm}" ] ||
        Die "BSOD_DET__CONFIRM_TARGET must be set to '${vm}' to authorize crashing this VM (got: '${BSOD_DET__CONFIRM_TARGET:-<unset>}')"
    # notmyfaultc64.exe is downloaded on the guest by validate-crash-settings.ps1 -- see
    # --require-trigger below, which is only passed in intentional mode. No local copy required.
fi

typeset runId=''; runId="$(date -u +%Y%m%dT%H%M%SZ)-${mode}-$$-${RANDOM}"
typeset outDir="${evidenceRoot}/${runId}"
typeset metadataFile="${outDir}/recovery-metadata.json" readyFile="${outDir}/watcher-ready"
typeset -a commonArgs=(
    --ns "${ns}" --vm "${vm}" --out "${outDir}" --metadata "${metadataFile}" --run-id "${runId}"
    --evidence-mount "${evidenceRoot}" --evidence-volume-kind "${evidenceKind}" --evidence-storage-id "${evidenceId}"
    --snap-class "${snapClass}" --recovery-image "${recoveryImage}" --memory-dump-pvc "${memoryPvc}"
)
# evidenceRoot no longer has to pre-exist as a dedicated mount (see preflight-rhov.sh's
# evidence-storage phase), but plain `mkdir "${outDir}"` still needs its parent to exist first.
mkdir -p "${evidenceRoot}" || Die "cannot create evidence directory ${evidenceRoot}"
mkdir "${outDir}" || Die "cannot create unique run directory ${outDir}"

# Same preflight for both modes, but only intentional mode needs --require-trigger: that's what
# makes the validator stage NotMyFault (validate-crash-settings.ps1 -stageNotMyFault). Without it
# NotMyFault is never downloaded, and the GuestNmfHash check below would always fail on a VM that
# never had it uploaded by some other means.
typeset -a preflightArgs=("${commonArgs[@]}")
[ "${mode}" = intentional ] && preflightArgs+=(--require-trigger)
RunTimed "${preflightTimeout}" "${preflightBin}" "${preflightArgs[@]}"
typeset pod='' dom=''
pod="$(jq -er .launcherPod "${metadataFile}")"
dom="$(jq -er .domain "${metadataFile}")"
export BSOD_DET__POD__NAME="${pod}"

# Best effort: hot-add a panic device so the BSOD is reported to QEMU instead of a hard reset. The
# QEMU device name for device_add is derived from whatever panicDevices[].model the VM spec actually
# declares, rather than hardcoding pvpanic-pci -- that specific device does not exist on every
# cluster's QEMU build (map: isa -> pvpanic, pvpanic -> pvpanic-pci; hyperv has no device_add
# equivalent at all, since it's a CPU/hypervisor crash-notifier feature, not a discrete device).
# panicDevices is already declared statically in the VM spec, so this hot-add is pure redundancy
# where it already applies (and a guaranteed no-op where ISA-bus hotplug is unsupported, e.g. Q35) --
# kept best-effort/non-fatal for clusters where it might actually help.
typeset panicModel='' panicQemuDevice=''
panicModel="$(RunTimed 15 oc --request-timeout=10s -n "${ns}" get vm "${vm}" \
    -o jsonpath='{.spec.template.spec.domain.devices.panicDevices[0].model}' 2>/dev/null)" || panicModel=''
case "${panicModel}" in
  (isa)     panicQemuDevice='pvpanic' ;;
  (pvpanic) panicQemuDevice='pvpanic-pci' ;;
  (hyperv)  panicQemuDevice='' ;;
  (*)       panicQemuDevice='pvpanic-pci' ;;
esac
[ -z "${panicQemuDevice}" ] ||
    RunTimed 30 oc --request-timeout=25s -n "${ns}" exec "${pod}" -- \
        virsh qemu-monitor-command "${dom}" --hmp "device_add ${panicQemuDevice},id=pvpanic0" 1> /dev/null ||
    : 'WARN: pvpanic hot-add failed (non-fatal -- panicDevices is already declared statically in the VM spec)'

# Best effort: set on_crash=preserve on the ALREADY-RUNNING domain via `virsh set-lifecycle-action
# --live`, not `virsh define` (which only ever updates the persistent/inactive XML -- it never
# affects a domain that's already running, since the live QEMU instance keeps using whatever
# on_crash value was active at its own boot time). Verified: `--live --config` updates both the
# live and persistent XML in one call, confirmed via `virsh dumpxml` / `virsh dumpxml --inactive`.
RunTimed 30 oc --request-timeout=25s -n "${ns}" exec "${pod}" -- \
    virsh set-lifecycle-action "${dom}" crash preserve --live --config 1> /dev/null ||
    : 'WARN: on_crash=preserve patch failed (non-fatal, evidence capture may be limited)'

# Pre-crash fallback copies; the VMI spec stays readable even if the launcher Pod fails after the BSOD.
RunTimed 30 oc --request-timeout=25s -n "${ns}" exec "${pod}" -- virsh dumpxml "${dom}" 1> "${outDir}/pre-bsod-domain.xml" ||
    rm -f "${outDir}/pre-bsod-domain.xml"
RunTimed 15 oc --request-timeout=10s -n "${ns}" get "vmi/${vm}" -o json 1> "${outDir}/vmi-spec.json" ||
    rm -f "${outDir}/vmi-spec.json"

if [ "${mode}" = intentional ]; then
    # Verify notmyfaultc64.exe is present on the guest (staged by validate-crash-settings.ps1
    # -stageNotMyFault during preflight, via --require-trigger above).
    [ -n "$(GuestNmfHash)" ] || Die "notmyfaultc64.exe not found on guest — validate-crash-settings.ps1 -stageNotMyFault may have failed"

    # Clear old dumps so any dump found after the crash belongs to this run, then prove the guest is clean.
    typeset cleanState=''
    cleanState="$(GuestPs 60 \
        "Remove-Item 'C:\Windows\MEMORY.DMP' -Force -ErrorAction SilentlyContinue; Remove-Item 'C:\Windows\Minidump\*.dmp' -Force -ErrorAction SilentlyContinue; [ordered]@{memory=(Test-Path 'C:\Windows\MEMORY.DMP');minidumpCount=@(Get-ChildItem 'C:\Windows\Minidump\*.dmp' -ErrorAction SilentlyContinue).Count}|ConvertTo-Json -Compress")"
    jq -e '.memory == false and .minidumpCount == 0' 0<<<"${cleanState}" 1> /dev/null ||
        Die "guest dump cleanup could not be proven: ${cleanState}"
fi

# Armed timeout: default 3600s for intentional; watch mode prompts interactively or requires explicit value in CI.
if [ "${mode}" = watch ] && [ -z "${BSOD_DET__ARMED__TIMEOUT:-}" ]; then
    if [ -t 0 ]; then
        typeset armedInput=''
        read -rp "Watch timeout in seconds (press Enter for default 3600s = 1 hour): " armedInput
        export BSOD_DET__ARMED__TIMEOUT="${armedInput:-3600}"
    else
        Die 'watch mode in CI requires BSOD_DET__ARMED__TIMEOUT to be set explicitly'
    fi
else
    export BSOD_DET__ARMED__TIMEOUT="${BSOD_DET__ARMED__TIMEOUT:-3600}"
fi
echo "bsod-runner: watcher armed timeout = ${BSOD_DET__ARMED__TIMEOUT}s"
typeset -a watchArgs=("${commonArgs[@]}" --recovery-image "${recoveryImage}" --ready-file "${readyFile}" --no-restart)
[ "${mode}" = watch ] || watchArgs+=(--intentional)
bash "${watcherBin}" "${watchArgs[@]}" &
watcherPid=$!

typeset -i es=0 readyDeadline=$((SECONDS + readyTimeout))
until [[ -s "${readyFile}" && "$(<"${readyFile}")" == "${runId}" ]]; do
    if ! kill -0 "${watcherPid}"; then
        wait "${watcherPid}" || es=$?
        watcherPid=''
        Die "watcher exited (status ${es}) before publishing readiness; inspect ${outDir}" $((es ? es : 1))
    fi
    ((SECONDS < readyDeadline)) || Die "watcher readiness timed out after ${readyTimeout}s"
    sleep 1
done

printf '%s: watcher armed for %s/%s (run %s).\n' "${scrName%.sh}" "${ns}" "${vm}" "${runId}"
if [ "${mode}" = intentional ]; then
    printf 'Triggering NotMyFault crash %s.\n' "${crashType}"
    # Returns once the guest agent confirms the process started or the guest disconnects.
    RunTimed 90 "${guestAgent[@]}" exec-crash "${nmfGuest}" /accepteula /crash "${crashType}" 1> /dev/null ||
        Die 'intentional guest crash command exited nonzero or did not disconnect as expected' $?
else
    printf '%s\n' 'Trigger the BSOD in the VM now. Evidence is captured automatically if it happens' \
        'before the watcher deadline (BSOD_DET__ARMED__TIMEOUT, default 3600s).'
fi

wait "${watcherPid}" || es=$?
watcherPid=''
((es == 0)) || Die "watcher/recovery pipeline failed with status ${es}; inspect ${outDir}" "${es}"
jq -e --arg run "${runId}" '.ok == true and .runId == $run' "${outDir}/evidence-summary.json" 1> /dev/null ||
    Die 'current-run evidence summary is absent or reports failure'

# The watcher stopped the VM before the offline extraction and, with `--no-restart`, must have left it so.
typeset vmStatus=''
vmStatus="$(oc --request-timeout=30s -n "${ns}" get "vm/${vm}" -o jsonpath='{.status.printableStatus}')"
[ "${vmStatus}" = Stopped ] || Die "VM ${ns}/${vm} is '${vmStatus}' after extraction, expected Stopped"

printf '%s: evidence verified in %s; VM %s/%s left Stopped.\n' "${scrName%.sh}" "${outDir}" "${ns}" "${vm}"

true
