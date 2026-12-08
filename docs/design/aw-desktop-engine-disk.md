# aw-desktop: engine disk size (macOS)

Each local workspace runs in its own Podman machine whose disk is a sparse file,
so the size is a ceiling, not an up-front cost. New macOS workspaces are created
with `DARWIN_DEFAULT_DISK_GIB` (80 GiB, `src/main/enginePlatform.ts`); machines
created by v0.1.21 and earlier are 40 GiB and are never resized automatically.
Windows uses one shared WSL2 VM and ignores the setting. There is no UI or
environment knob for the creation size yet: change the constant, or pass
`machine.diskGiB` to the runtime.

The low-storage notice appears when the machine has less than 10 GiB free
(`ENGINE_MIN_FREE_BYTES`). On a 40 GiB machine the core image, a Kali app
(about 12.6 GB) and code-server leave about 13 GiB, so it trips quickly.

Prefer the in-app Grow disk control (next section). It takes the larger of the
saved setting and the raw image size as the size to grow from, so a half-done
resize cannot be truncated.

If you must grow by hand (it can only grow, and must be stopped; quit AW Desktop
first), run podman with the same environment AW Desktop gives it, not your shell's
(`podmanEnv` in `src/main/localRuntime.ts`, `env` in `src/main/enginePlatform.ts`).
Inheriting `XDG_CONFIG_HOME` can make `machine list` omit the workspace machine.
`<id>` is the workspace folder under `~/.awd/`, and `podman` is the one bundled in
the app at `Contents/Resources/engine/bin/podman`:

```bash
ENGINE=/Applications/AW\ Desktop.app/Contents/Resources/engine   # adjust to your install
H=~/.awd/<id>/home
pm() { env -i HOME="$H" TMPDIR="${TMPDIR:-/tmp}" PATH="$ENGINE/bin:/usr/bin:/bin" \
  CONTAINERS_MACHINE_PROVIDER=libkrun CONTAINERS_HELPER_BINARY_DIR="$ENGINE/bin" \
  "$ENGINE/bin/podman" "$@"; }
pm machine list                                      # note the name and DISK SIZE
# BOTH sizes must be below the target. A failed resize can leave the raw image
# larger than the saved setting; setting a smaller size then truncates it (data loss).
find "$H" -name 'aw-<id>*.raw' -exec ls -lh {} +     # apparent size of the raw image
# Only continue if the target (GiB) is larger than DISK SIZE and the raw image size.
pm machine stop aw-<id>
pm machine set --disk-size 80 aw-<id>
pm machine start aw-<id>
pm machine ssh aw-<id> df -h /var                    # the filesystem grows on boot
```

`CONTAINERS_MACHINE_PROVIDER` follows the CPU (`provider` in
`src/main/enginePlatform.ts`): `libkrun` on Apple Silicon, `applehv` on Intel.

Data is kept: only the virtual disk's ceiling changes. The host volume must
have room for what the VM actually uses, not for the full size.

## Grow the disk from the app

Settings > About has a Grow disk control (macOS). It calls the local bridge, which
`LocalRuntime.growDisk` (`src/main/localRuntime.ts`) and `DiskGrower`
(`src/main/diskGrow.ts`) serve:

- `GET /desktop/v1/engine/disk` returns `{current_gib, host_free_bytes, options_gib, max_gib, status}`.
  `options_gib` holds only sizes above the current disk that the host can hold.
  `status.state` is `idle`, `running` (with `phase`: `stopping`, `starting`), `done` or `failed` (with `message`).
- `POST /desktop/v1/engine/disk` with `{"disk_gib": 120, "confirm": true}` (loopback Origin and JSON type,
  like `/engine/reclaim`). It answers `202` and works in the background; `400` with a reason when the size is refused;
  `409` when another operation (start, upgrade, remove, reclaim, another grow) holds the setup slot.

The grow only ever grows. It is refused, before anything is stopped, when the size is not larger than the current
one (a disk cannot shrink; "current" is the larger of the saved setting and the real size of the machine's `.raw` image, so a half-done resize can never be cut back), is above 2048 GiB, the current size cannot be read, or the host volume has less free
space than the growth plus a 10 GiB reserve (`DISK_GROW_HOST_RESERVE_BYTES`). Then it stops the workspace containers and the
machine, runs `podman machine set --disk-size N aw-<id>`, re-reads the size to confirm, and starts the workspace
again, also after a failure. CoreOS extends the filesystem on that boot, so no data is rewritten. The workspace page
is down for roughly 1 to 3 minutes; the bridge keeps answering, so the page can show progress. Windows is refused
(`unsupported`): WSL2 has no per-workspace disk size.
