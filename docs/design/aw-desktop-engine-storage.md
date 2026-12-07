# aw-desktop: install readiness and storage recovery

Scope: AW Desktop's own bundled engine, one VM per workspace, macOS and Windows. Host engines (Docker Desktop, host
Podman) are out of scope and stay deferred (ADR 0001).

## Bridge (loopback, `/desktop/v1`)

- `GET /about` gains an `engine` block: `kind` and `selection_source` ("bundled"), `version`, `api_version`, `rootless`,
  `storage` (`total_bytes`, `free_bytes`, `reclaimable_bytes`), `floor_bytes`, `floor_source` ("default" | "override").
- `GET /engine/preflight`: first failure wins: `engine_unreachable`, `engine_low_space` (free below the floor),
  `engine_pull_failed` (tiny digest-pinned pull, `TEST_PULL_IMAGE`). A successful pull is cached 5 minutes, a failure never.
- `POST /engine/reclaim`: same Origin and JSON guards as `/upgrade`, runs inside the setup slot (409 when busy).

## Reclaim boundaries

`image prune --all --force` on the one workspace's connection. Never volumes, never `--external`, never the machine.
On the bundled engine, an installed but stopped app's image is counted
ACTIVE by `system df` and shows `Containers=1` in `images`, so prune keeps it. Images with no container are removed.
`reclaimable_bytes` is the engine's own figure and is an upper bound, used for display only.

## Floor and the per-workspace override

Default floor 10 GiB (`ENGINE_MIN_FREE_BYTES`). A workspace can RAISE it by writing a number of GiB into
`<dataRoot>/<workspace id>/min-free-gib` (the workspace's own host data dir; deleted with the workspace). Read on every
preflight. A value at or below the default, non-numeric or unreadable is ignored. About reports `floor_source: "override"`.
No UI. Env vars and request parameters were rejected in the design (relaunch stops live
workspaces; a page-supplied floor could weaken the check).

## Numbers (starting values)

- New macOS workspaces: 80 GiB sparse disk (`DARWIN_DEFAULT_DISK_GIB`); existing VMs are not resized.
- Create host free-space check: 25 GiB on macOS (`MIN_FREE_DISK_BYTES_MAC`), 15 GiB on Windows (unchanged).
- Windows: sizes are not enforced under WSL; engine free space is the smaller of the distro's disk and (host drive free + reusable), where reusable = max(0, the workspace's own `ext4.vhdx` size - guest used - 512 MiB overhead). Freeing space inside the disk file never shrinks it, so without that credit the host drive reading cannot move after Free up space. The file is found under the workspace's own home only; zero or several matches means no credit. The 512 MiB constant is a starting value.
- Low-space preflight results carry `free_bytes`, `floor_bytes`, `shortfall_bytes`. The dialog prints free and required at the coarsest precision that makes them differ, plus the shortfall. Free up space reports the measured change and never claims success on a zero change.
