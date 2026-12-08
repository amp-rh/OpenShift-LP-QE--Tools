# BSOD Detector Kubernetes Specifications

This directory contains reusable Kubernetes manifests for deploying the BSOD detector environment on KubeVirt/OpenShift.

## Files

- **namespace.yaml** — Creates the `bsod-detector` namespace with pod security policies
- **source-dv.yaml** — DataVolume that downloads Windows base image from S3
- **dv.yaml** — DataVolume (CDI) for VM root disk cloning from source
- **vm-spec.yaml** — VirtualMachine specification for Windows crash testing
- **cloudinit-secret.yaml** — Secret holding the cloud-init script (crash-dump registry tweaks, SConfig disable, SSH key injection) referenced by `vm-spec.yaml`

## Prerequisites

- KubeVirt installed on OpenShift cluster
- CDI (Containerized Data Importer) for DataVolume support
- OCS storage available with `ocs-storagecluster-ceph-rbd-virtualization` storage class (or update `STORAGE_CLASS` variable)
- Access to AWS S3 credentials (stored in Bitwarden)
- Namespace: You choose where to deploy (customize `NAMESPACE` variable — does not need to pre-exist)

## Source DataVolume (Base Windows Image)

The `source-dv.yaml` creates a DataVolume that downloads the Windows base image from S3. This is the template from which all VMs are cloned.

**Key points:**
- Downloads QCOW2 from S3 (not pre-existing on the cluster)
- Takes 5-10 minutes to complete (shows as `Succeeded` when ready)
- Once created, can be cloned to any namespace
- S3 URL is parameterized via `${S3_IMAGE_URL}` for flexibility
- Requires AWS S3 credentials in the `s3-credentials` Secret

The source-dv must reach `Ready=True` status before cloning (dv.yaml) can proceed.

## Deployment

### 1. Create S3 credentials Secret

```bash
# Using Bitwarden to retrieve AWS S3 credentials
bw login

# Extract read-write S3 credentials from Bitwarden
AWS_CREDS=$(bw get item "AWS--IAMuser--S3vmImgWin--Chaos" | jq -r '.fields[] | select(.name=="cred.u-ieng--s3--vm-img--windows--rw") | .value | fromjson | "\(.AccKeyId)\n\(.AccKeySecret)"')
AWS_ACCESS_KEY_ID=$(echo "$AWS_CREDS" | head -1)
AWS_SECRET_ACCESS_KEY=$(echo "$AWS_CREDS" | tail -1)

# Create your namespace (customize NAMESPACE from step 2 first)
oc create namespace ${NAMESPACE} 2>/dev/null || true

# Create the S3 credentials secret in your namespace
oc create secret generic s3-credentials \
  -n ${NAMESPACE} \
  --from-literal=accessKey="${AWS_ACCESS_KEY_ID}" \
  --from-literal=secretKey="${AWS_SECRET_ACCESS_KEY}" \
  --dry-run=client -o yaml | oc apply -f -
```

### 2. Set environment variables

**Customize these values for your deployment:**

```bash
# Cluster and namespace configuration (REQUIRED - choose your own namespace)
export NAMESPACE=your-namespace  # e.g., bsod-detector, testing, qa-windows-vms
export VM_NAME=win11-vm

# DataVolume sizing (should be the same unless you want extra clone headroom)
export DV_SIZE=200Gi  # Set this to your desired disk size
export SOURCE_DV=win11-clone-dv
export SOURCE_DV_SIZE=${DV_SIZE}
export STORAGE_SIZE=${DV_SIZE}

# S3 and credentials (REQUIRED - provide your own S3 bucket and image location)
export S3_IMAGE_URL=https://your-org-bucket.s3.your-region.amazonaws.com/windows/win11-25H2-template.qcow2
export S3_SECRET_REF=s3-credentials

# Storage backend
export STORAGE_CLASS=ocs-storagecluster-ceph-rbd-virtualization

# VM compute sizing
export CPU_CORES=8
export CPU_SOCKETS=1
export CPU_THREADS=1
export VM_MEMORY=16Gi

# SSH public key for cloud-init injection (REQUIRED for cloudinit-secret.yaml).
# Built from $HOME so this works for any operator's own key under ~/.ssh, not a hardcoded path.
export SSH_KEY_NAME=openshift-qe  # basename of your private key under ~/.ssh/ (without extension)
export SSH_PUBLIC_KEY="$(ssh-keygen -y -f "${HOME}/.ssh/${SSH_KEY_NAME}.pem")"
```

**Size guidance:**
- Windows 11 base requires ~40-50 GB minimum
- 100-150 GB recommended for crash dumps and test data
- Adjust `DV_SIZE` based on your storage availability and retention needs

**CPU sizing guidance (`CPU_CORES` / `CPU_SOCKETS` / `CPU_THREADS`):**
- Keep `CPU_SOCKETS=1` and `CPU_THREADS=1`, and put your full vCPU count into `CPU_CORES`. Multiple sockets imply a NUMA topology the guest will try to schedule around with no real NUMA hardware backing it, and SMT/thread emulation can make some workloads mis-measure available performance — neither helps a Windows guest here.
- 8 cores (the default) is comfortable for Windows 11 plus the crash-dump/extraction tooling; 4 cores is a workable minimum if cluster CPU is scarce.

**Memory sizing guidance (`VM_MEMORY`):**
- Windows 11 itself needs 4 GB minimum, 8 GB+ for a responsive desktop session.
- Rule of thumb for this pipeline: **~2 GB of RAM per vCPU core** (the default `16Gi` / `8` cores follows this ratio).
- The bigger trade-off is specific to crash-dump capture: a full memory dump is the same size as `VM_MEMORY` — a 16Gi VM produces a ~16GiB dump that then has to be extracted and downloaded (`virtctl vmexport download`) every single run. Larger RAM means a larger, slower, less reliable dump transfer; smaller RAM means faster, more reliable runs at the cost of less realistic memory pressure. Size down if you're hitting download reliability issues and don't need a large working set to reproduce your crash scenario.

### 3. Dry-run (validate before applying)

```bash
envsubst < namespace.yaml | oc apply --dry-run=client -f -
envsubst < source-dv.yaml | oc apply --dry-run=client -f -
envsubst < dv.yaml | oc apply --dry-run=client -f -
envsubst < cloudinit-secret.yaml | oc apply --dry-run=client -f -
envsubst < vm-spec.yaml | oc apply --dry-run=client -f -
```

### 4. Apply resources

```bash
# Apply in order: namespace → source-dv → dv → vm
envsubst < namespace.yaml | oc apply -f -
envsubst < source-dv.yaml | oc apply -f -

# Wait for source DV to import (can take 5-10 minutes)
oc wait --for=condition=Ready=True dv/${SOURCE_DV} -n ${NAMESPACE} --timeout=15m

# Then clone and deploy VM
envsubst < dv.yaml | oc apply -f -
envsubst < cloudinit-secret.yaml | oc apply -f -
envsubst < vm-spec.yaml | oc apply -f -
```

### 5. Verify deployment

```bash
# Check namespace
oc get ns ${NAMESPACE}

# Check DataVolume
oc get dv -n ${NAMESPACE}

# Check VirtualMachine
oc get vm -n ${NAMESPACE}

# Watch source-dv import progress
oc describe dv ${SOURCE_DV} -n ${NAMESPACE}

# Start the VM (once cloning completes)
oc patch vm ${VM_NAME} -n ${NAMESPACE} --type merge -p '{"spec":{"runStrategy":"Always"}}'
```

## Configuration Variables

| Variable | Description | Notes |
|----------|-------------|-------|
| `NAMESPACE` | Kubernetes namespace for all resources | **User-configurable** — e.g., `testing`, `qa-windows`, `bsod-detector` |
| `VM_NAME` | Virtual machine name | Default: `win11-vm` |
| `DV_SIZE` | Disk size (source & clone) | **User-configurable** — Windows 11 needs 100-200 GB |
| `SOURCE_DV` | Source DataVolume name | Default: `win11-clone-dv` |
| `SOURCE_DV_SIZE` | Source DV size | Should match `${DV_SIZE}` |
| `STORAGE_SIZE` | Clone VM disk size | Should match `${DV_SIZE}` |
| `S3_IMAGE_URL` | Windows QCOW2 image URL | Update if using different S3 bucket |
| `S3_SECRET_REF` | S3 credentials Secret name | Default: `s3-credentials` |
| `STORAGE_CLASS` | Kubernetes storage class | Default: `ocs-storagecluster-ceph-rbd-virtualization` |
| `CPU_CORES` | VM vCPU core count | **User-configurable** — Default: `8` |
| `CPU_SOCKETS` | VM CPU socket count | Default: `1` — see CPU sizing guidance below |
| `CPU_THREADS` | VM threads per core | Default: `1` — see CPU sizing guidance below |
| `VM_MEMORY` | VM RAM via `resources.requests.memory` (no hard limit set) | **User-configurable** — Default: `16Gi` — see memory sizing guidance below |
| `SSH_KEY_NAME` | Basename of your private key under `~/.ssh/` | **User-configurable** — e.g., `openshift-qe`, `id_ed25519` |
| `SSH_PUBLIC_KEY` | Public key injected into the guest via cloud-init | Derived from `${HOME}/.ssh/${SSH_KEY_NAME}.pem` — never hardcode a real key in these files |

## VM Features

- **CPU**: 8 cores, 1 socket, 1 thread
- **Memory**: `resources.requests.memory: 16Gi`, no `limits.memory` set (no hard OOM ceiling — KubeVirt computes its own pod overhead on top of the request; see the comment in `vm-spec.yaml`)
- **Storage**: 200 GB virtio block device (size set via `${STORAGE_SIZE}`)
- **Network**: Pod network via masquerade
- **Firmware**: UEFI, Secure Boot disabled (`secureBoot: false`)
- **Crash reporting**: static `panicDevices: [{model: isa}]` so Windows can signal a BSOD to QEMU — declared at boot time, not hot-added, since this is not supported on every cluster's QEMU build/machine type
- **Hypervisor Features**: Hyper-V enlightenments (relaxed, vapic, spinlocks), ACPI
- **Cloud-Init**: Crash dump configuration, registry settings, SConfig disable, SSH key injection

## Credential Management

### SSH Keys

The SSH public key is injected via cloud-init, not a separate `accessCredentials` Secret. `cloudinit-secret.yaml` bakes `${SSH_PUBLIC_KEY}` into the guest's `administrators_authorized_keys` and `Administrator\.ssh\authorized_keys` at first boot (see step 2 above for deriving `SSH_PUBLIC_KEY` from your own key under `~/.ssh/`). Never commit a real public key value into these templates — always leave it as the `${SSH_PUBLIC_KEY}` placeholder.

## Notes

- VM runs in `Manual` mode — start it explicitly with `oc patch` or `oc create vmi`
- Cloud-init runs at first boot to disable AutoReboot and SConfig
- Storage cloning uses OCS CSI snapshots (fast, namespace-local)
- All resources are namespace-scoped — no cluster-wide dependencies
