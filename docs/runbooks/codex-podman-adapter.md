# Runbook: Install, diagnose, and remove the Linux Codex Podman adapter

Use this runbook when an operator needs to install the Linux x86_64 Podman
Codex adapter, verify its state, or remove it.

## Before you start

- Read [ADR-0076](../adr/0076-linux-podman-codex-adapter.md) and
  [ADR-0075](../adr/0075-podman-codex-isolation-backend.md) for context. ADR-0076
  covers the Linux adapter. ADR-0075 covers the macOS adapter and is a
  separate track.
- Confirm that the host is bare-metal Linux `x86_64` with Podman available.
  The installed host `codex` binary is the source of truth. There is no pinned
  Codex version.
- The real container lifecycle — guest image load, container create, start,
  attach, and destroy — is **not yet verified** on this host. Until the
  Slice D real-host e2e lands, do not advertise the adapter as real-host
  verified. Do not use the adapter for mandatory enforcement.
- The adapter stays optional. An operator selects it by explicit
  configuration. A stock installation stays closed.

## Layout

| Path | Role |
| ---- | ---- |
| `hephaestus/automation/codex_adapter_installer.py` | Installer, diagnostics, and removal. |
| `hephaestus/automation/codex_adapter_release_catalog_linux.json` | Canonical Linux release catalog (sha256-pinned by the installer). |
| `packages/hephaestus_codex_podman_adapter/` | Self-contained adapter wheel. |
| `~/.config/odysseus/install-state/` (per the confined store) | Install-state records, active/prior records, and journal. |

## Install

```bash
cd packages/hephaestus_codex_podman_adapter
python3 -m build --wheel --outdir <dir>
```

Then call the installer through its public API. Do not rebuild the wheel
by hand.

```python
from pathlib import Path
from hephaestus.automation.codex_adapter_installer import install_adapter

result = install_adapter(
    wheel_path=Path("<wheel>"),
    install_root=Path("<install-root>"),
    command=("codex",),
)
```

Install refuses an unsupported platform, a missing Podman executable, or a
wheel that does not match the catalog. A failed install leaves no active
record and removes the candidate tree and lock.

## Diagnose

```python
from pathlib import Path
from hephaestus.automation.codex_adapter_installer import diagnose_install

report = diagnose_install(Path("<install-root>"))
```

The report is read-only. It names the active release, its manifest digest,
and the install root.

## Remove

```python
from pathlib import Path
from hephaestus.automation.codex_adapter_installer import remove_install

removed = remove_install(Path("<install-root>"))
```

Removal journals the removal and deletes the prior active record. The
extracted tree, deployment lock, and wheel are preserved as evidence. Do
not remove the extracted tree or the lock manually.

## Troubleshoot

- `ADMISSION refused` — confirm the host is `linux/x86_64` and `podman` is on
  the approved PATH. Confirm the lock was rebuilt after the wheel changed.
- `installer refused the wheel` — confirm the wheel filename and tag set
  exactly match `codex_adapter_release_catalog_linux.json`. Any change to the
  wheel requires a catalog identity change and a rebuild.
- `admission refused the executable` — confirm the measured executable is
  regular, non-symlink, and executable. Confirm the lock records its current
  sha256.
- `container lifecycle unavailable` — Podman is missing or not in the approved
  PATH. Re-verify the host before continuing. Do not bypass the admission
  gate.

## Verify the result

After a successful install, run the installer tests and the admission tests.
Record the release ID, the lock digest, and the installer command output in
the related issue. Do not record credentials, private environment values, or
the contents of the installed-tree manifest.
