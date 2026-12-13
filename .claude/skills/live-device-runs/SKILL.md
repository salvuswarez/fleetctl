---
name: live-device-runs
description: Drive fleetctl against real hardware from a checkout that has no config/ — probe a device, capture or deploy a profile, and inspect artifacts in the SMB store. Use when verifying a pack against a live device, reproducing a hardware-only bug, or checking what a build actually contains.
---

# Live device runs

The unit suite never touches hardware, and a fresh checkout has no `config/`,
so the CLI cannot resolve an inventory or an artifact store. This skill is how
to reach a real device anyway: construct the pieces by hand and call the
**shipped** code path, so a live run exercises what production runs.

Throwaway scripts go in `.claude/temp/` (gitignored). Anything that proves
reusable belongs back in this skill, under `scripts/` — see below. That
directory is **tracked**, so a script moving out of `.claude/temp/` must lose
every real device id, address and credential on the way: take them as
arguments.

## The rule these runs exist to enforce

A green suite proves the code does what its fixtures say. It cannot prove the
fixtures match the device. Every hardware bug found so far was a command that
did not exist or a flag that was not accepted, silently swallowed by
`exec_ok`:

| Found | Symptom |
|---|---|
| `hostname` absent on SteamOS | exit 127, the `name` fact silently vanished |
| `flatpak info --show-version` unsupported | no output, an installed app read as absent |

So: **when a live run reports something absent, run the raw command over the
transport before touching the parser.**

## Credentials

Never in the transcript, never as a literal. Put them in the gitignored `.env`
at the repo root and resolve at the edge:

```python
from fleetctl.core.config.dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[2] / ".env")
password = os.environ["FLEETCTL_DECK_PASS"]
```

Check presence by **key name only** — never print a value:

```python
keys = [l.split("=", 1)[0].strip() for l in env.read_text().splitlines() if "=" in l]
print("set:", "FLEETCTL_DECK_PASS" in keys)
```

## Connecting over SSH

`SshTransport` uses `RejectPolicy`, so an unknown host key fails by design.
Verify the fingerprint against the device once, then pin it:

```bash
# on the device
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

```python
import paramiko
from fleetctl.packs.posix.transport import SshSettings, SshTransport

known = Path(os.path.expanduser("~")) / ".fleetctl" / "known_hosts"
transport = SshTransport(address, SshSettings(user="deck", password=password, known_hosts=known))
transport.connect()
```

Pin a verified key with `paramiko.HostKeys(...).add(...)` then `.save()`.

**Reading the failure mode matters** — the three states mean different things:

| Symptom | Meaning |
|---|---|
| Ping fails | Off, or off the network |
| Ping OK, port 22 **refused** | Awake, `sshd` not running |
| Ping OK, port 22 **times out** | Asleep / wifi power-save — **retry** |

`SshTransport.connect()` has no retry, so the first call after idle can fail
with nothing broken.

## Building a step context by hand

Device steps need a `DeviceStepContext`; build steps need a
`TransformStepContext` and carry no transport by design:

```python
from fleetctl.core.operations.registry import OperationRegistry
from fleetctl.core.workflow.step import TransformStepContext

handle = OperationRegistry().start("adhoc", "kodi.build", "local")
context = TransformStepContext(transforms=KodiApp("deck").transforms, artifacts=store, config={}, handle=handle, workspace=work)
result = build(context)
```

Call the real step function. Reimplementing what it does is how a live run
ends up proving something other than the shipped path.

## Reaching the SMB artifact store

```python
from fleetctl.core.artifacts.smb import SmbArtifactStore, SmbSettings

store = SmbArtifactStore(SmbSettings(
    host=os.environ["SMB_HOST"], share=os.environ["SMB_SHARE"],
    root=os.environ.get("SMB_BACKUP_DIR", "fleetctl"),
    user=os.environ["SMB_USER"], password=os.environ["SMB_PASS"],
))
store.list("builds"); store.latest("builds"); store.get(ref, local)
```

A trailing `socket aborted by peer (WSAESHUTDOWN), treating as EOF` on
teardown is normal and not a failure.

## Verifying an archive before trusting it

**Always, before any deploy or as a rollback.** A truncated archive opens
fine and fails only at the end — an interrupted build produced a 129MB file
that looked plausible next to a 342MB real one:

```bash
uv run python .claude/skills/live-device-runs/scripts/verify_archive.py <archive> [--list-elf]
```

It reads every member to the end (truncation surfaces only there), then counts the ELF binaries by
machine type from the header — ARM32, AArch64, x86-64, x86 — because the filename does not say what a
build contains. Exit 1 means truncated: delete the archive; do not deploy it.

## Capturing as a rollback

Before anything destructive, pull the device's current state — and pass
`exclude=()`. The default capture excludes **prune the live profile** before
archiving:

```python
manager.snapshot(state_spec(exclude=()), destination)
```

Keep it outside `.claude/temp/` so a cleanup cannot eat it:
`~/.fleetctl/rollback/<device>_<date>.tar.gz`.

## Effect classes still apply

A live script is not exempt. Reads pass `Effect.READ`; anything that writes is
`MUTATING`; anything that replaces or deletes is `DESTRUCTIVE`. A read-only
probe whose commands are unlabelled is indistinguishable from a change in the
audit trail.

## Scripts that earned their keep

Run from the repo root, so `config/` and `.env` resolve:

| Script | Answers |
|---|---|
| `scripts/shield_abi_probe.py <address>` | Does `ShieldPack.probe` claim this box off real `getprop`? What ABI is the hardware vs the installed Kodi, is the profile root reachable, and which addons carry binaries? All `Effect.READ`. |
| `scripts/verify_archive.py <archive>` | Does this build or rollback archive read to the end, and which architectures are its binaries? Local and read-only; no device. |
| `scripts/shield_deploy_readiness.py <device-id>` | Is the *installed Kodi process* 32- or 64-bit, and is the state root actually writable? Reads the device from the gitignored inventory. |

Traps these encode, worth keeping even if the scripts rot:

- **Both pin `KEY_DIR` to `~/.fleetctl/keys`** to match `cli/bootstrap.py`. A
  script with its own key directory presents a *different ADB identity*, and
  the authorization you tapped on-screen does not carry over.
- **Pass `tools_dir` too** (`~/.fleetctl/tools`, as `cli/bootstrap.py` does). Without
  it a Fire OS 5 box never gets its busybox, so the first upload is refused on the
  netcat port. Copy the full settings mapping the composition root builds, not just
  the key directory.
- **Never substring-match a path against `ls` output** to test existence — the
  failure message *contains* the path, so the probe reads as success when it
  failed. Echo a sentinel (`&& echo FLEETCTL_OK`) instead.

## What a live run has caught that the unit suite cannot

Every one of these was green in the fake-backed tests and wrong on hardware.

- **`exec_ok` returns `""` on failure**, so "the command does not exist" and
  "the fact is genuinely absent" are the same observation. It bit twice in one
  SteamOS session: `hostname` is not installed (exit 127 — read the name with
  `uname -n`, which is POSIX and was already being called), and
  `flatpak info --show-version` prints nothing on the Flatpak SteamOS ships —
  so an installed Kodi reported as not installed. Parse a command's *normal*
  output over a convenience flag, and prefer POSIX-guaranteed binaries in any
  probe sweeping hosts of unknown provenance.
- **Never script a test double from an assumed CLI.** Script it from output
  actually observed on the hardware — that is the only thing that would have
  caught either of the above.
- **"Responds to ping" is not "reachable".** A Steam Deck's wifi powersave
  drops TCP while ICMP keeps answering, so a device can look alive and refuse
  every connection.
- **A stored address is a lease, not an identity.** Re-run discovery rather
  than hand-editing an IP, and verify with a live probe before capturing or
  deploying.

## The live Home Assistant instance

Production fleetctl runs inside Home Assistant as the `fleetctl` integration. When a Fleet Ops panel
operation fails, or you need the audit trail, forensics, or to release a new tag to it, read
`home-assistant.md` first.

## Related

- `.claude/skills/adb-device-ops/SKILL.md` — the same territory for ADB.
- `.claude/skills/pack-authoring/SKILL.md` — where findings become pack data.
- `.claude/skills/build-stages/SKILL.md` — what the Deck run settled.
