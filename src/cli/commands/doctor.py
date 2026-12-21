"""``aw-workspace-cli doctor`` — what is silently degraded right now.

``status`` answers "is the server up and how many components are running",
which a workspace can pass while being badly broken: CLIs present but
non-functional, an app whose entire frontend was refused, an MCP gateway
serving none of an app's tools. All three happened on 2026-08-12 and none of
them appeared anywhere a human or an agent would look — only in a container
log, repeated every heal pass, seen by no one.

So this command exists to be run BEFORE concluding that something is fine,
by a person or by an agent. It exits non-zero when anything is degraded, so
it also works as a check in a script.
"""
from __future__ import annotations

import argparse
import json

import httpx

from src.cli import local_client

COMMAND = "doctor"
DESCRIPTION = "Report anything silently degraded (CLIs, permissions, MCP tools)"


def run(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="aw-workspace-cli doctor", description=DESCRIPTION,
    )
    parser.add_argument("--json", action="store_true", help="Print the raw payload")
    ns = parser.parse_args(args)

    try:
        status, body = local_client.request_with_retry(
            "GET", "/api/apps/-/doctor", timeout=60.0)
    except httpx.HTTPError as exc:
        print(f"error: the workspace server did not answer "
              f"({local_client.describe_error(exc)}) — it may be overloaded or down. "
              f"Try again, or check: aw-workspace-cli status")
        return 2
    if status != 200:
        print(f"error: could not reach the workspace API ({status}): {body}")
        return 2

    report = body if isinstance(body, dict) else json.loads(body)
    if ns.json:
        print(json.dumps(report, indent=2))
        return 0 if report.get("ok") else 1

    problems = 0
    problems += _system_clis(report.get("system_clis") or {})
    problems += _permissions(report.get("permissions") or [])
    problems += _app_checks(report.get("app_checks") or [])
    _autostart(report.get("autostart") or [])
    problems += _autostart_not_running(report.get("autostart_not_running") or [])
    problems += _pending_migrations(report.get("pending_migrations") or [])
    problems += _knowledge_mirrors(report.get("knowledge_mirrors") or [])
    problems += _emulated_apps(report.get("emulated_apps") or [])
    problems += _image_fallback_apps(report.get("image_fallback_apps") or [])
    problems += _limits_not_enforced(report.get("limits_not_enforced_apps") or [])
    problems += _activation_audit(report.get("activation_audit") or {})
    _host_power(report.get("host_power") or {})
    problems += _remote_mounts(report.get("remote_mounts") or {})
    problems += _mcp(report.get("mcp") or {})
    problems += _redis(report.get("redis") or {})
    problems += _vault(report.get("vault") or {})
    problems += _state_facade(report.get("state_facade") or {})
    problems += _remote_host_postgres_backup(report.get("remote_host_postgres_backup") or {})
    problems += _claude_config(report.get("claude_config") or {})

    print()
    if problems:
        print(f"{problems} problem(s) found — see above.")
        return 1
    print("No silent degradation found.")
    return 0


def _system_clis(section: dict) -> int:
    total = section.get("total", 0)
    unhealthy = section.get("unhealthy") or []
    print()
    print(f"System CLIs — {total - len(unhealthy)}/{total} healthy")
    for row in unhealthy:
        # The reason matters more than the name: "not on PATH" is a missing
        # install, while a failing verify is the case a `which` check misses.
        print(f"  ✗ {row['cli']:<12} ({row['app']}) {row.get('reason', '')}")
        if row.get("path"):
            print(f"      present at {row['path']} but not working")
        if row.get("heal_failures"):
            if row.get("heal_gave_up"):
                print(f"      self-heal GAVE UP after {row['heal_failures']} failed attempts: "
                      f"{row.get('last_heal_error') or 'unknown error'} "
                      f"— restart the owning app to retry")
            else:
                print(f"      self-heal has failed {row['heal_failures']}x: "
                      f"{row.get('last_heal_error') or 'unknown error'}")
    return len(unhealthy)


def _permissions(rows: list) -> int:
    if not rows:
        print()
        print("Permissions — every loaded app got what its manifest asked for")
        return 0
    print()
    print("Permissions — refused capabilities")
    for row in rows:
        print(f"  ✗ {row['app']}: {', '.join(row['refused'])}")
        print(f"      {row.get('reason', '')}")
        if "ui:code" in row.get("refused", []):
            # Worth calling out by name: this is the one whose symptom looks
            # nothing like its cause — the window chrome still draws.
            print("      ui:code refused means this app contributes NO frontend: "
                  "no window body, no nav row, no titlebar actions")
    return len(rows)


def _app_checks(rows: list) -> int:
    """Self-checks the installed apps declared (``contributes.doctor``).

    Core cannot know what "degraded" means for an app it was never built
    against — an app whose test dependencies were never provisioned looks
    perfectly installed from out here. So the app answers for itself, and this
    just renders the answer.
    """
    if not rows:
        return 0
    print()
    bad = [r for r in rows if not r.get("ok")]
    if not bad:
        print(f"App self-checks — {len(rows)} passing "
              f"({', '.join(sorted({r['app'] for r in rows}))})")
        return 0
    print(f"App self-checks — {len(bad)} of {len(rows)} reporting a problem")
    for row in bad:
        detail = row.get("detail")
        if isinstance(detail, dict):
            pending = detail.get("pending") or []
            summary = (f"{len(pending)} pending: {', '.join(map(str, pending[:6]))}"
                       + ("…" if len(pending) > 6 else "")) if pending else "not ok"
        else:
            summary = str(detail)
        print(f"  ✗ {row['app']}: {row['label']} — {summary}")
    return len(bad)


def _pending_migrations(rows: list) -> int:
    """Loaded apps whose ``_app_migrations`` ledger is behind their
    manifest's migrations dir — the signature a swallowed migration
    failure used to leave behind (``_apply_migrations`` now raises
    instead), so this should normally be empty."""
    if not rows:
        print()
        print("Migrations — every loaded app's ledger is up to date")
        return 0
    print()
    print(f"Migrations — {len(rows)} app(s) behind their migrations dir")
    for row in rows:
        pending = row.get("pending") or []
        print(f"  ✗ {row['app']}: {len(pending)} pending — {', '.join(pending)}")
    return len(rows)


def _knowledge_mirrors(rows: list) -> int:
    """Loaded apps whose declared ``contributes.knowledge`` mirror is
    missing or stale — see ``_knowledge_mirror_problems`` in
    ``src/apps/routes.py``. On 2026-11-08 every one of the ~10 declared
    mirrors vanished for ~23h with zero signal; this is the row that would
    have caught it."""
    if not rows:
        print()
        print("Knowledge mirrors — every declared contributes.knowledge mirror "
              "is present and current")
        return 0
    print()
    print(f"Knowledge mirrors — {len(rows)} app(s) with a missing or stale mirror")
    for row in rows:
        print(f"  ✗ {row['app']}: {row.get('reason', 'unknown')}")
    return len(rows)


def _activation_audit(section: dict) -> int:
    """The activation audit's own two self-check signals — both already
    folded into the JSON payload's top-level ``ok``, but (until now) never
    printed or counted here, so a human/agent running the TEXT form of this
    very command (the one `AGENTS.md` tells every agent to run first) could
    see "No silent degradation found." while the JSON `ok` was already
    False. ``stale``: the audit itself stopped running (design doc §A.2).
    ``repair_circuits_open``: I1 gave up repairing a required app after
    repeated failures — see ``repair_circuit_rows`` in
    ``src/apps/activation_audit.py``."""
    stale = section.get("stale")
    circuits = section.get("repair_circuits_open") or []
    if not stale and not circuits:
        print()
        print("Activation audit — running and no repair circuit is open")
        return 0
    print()
    print("Activation audit — problem(s) found")
    if stale:
        age = section.get("last_run_age_s")
        print(f"  ✗ stale — last ran {age:.0f}s ago" if age is not None
              else "  ✗ stale — has never run")
    for row in circuits:
        print(f"  ✗ {row['app']}: I1 repair circuit open after "
              f"{row.get('consecutive_failures')} consecutive failures — "
              f"{row.get('last_error', 'unknown')}")
    return (1 if stale else 0) + len(circuits)


def _emulated_apps(rows: list) -> int:
    """Running Tier-2 containers whose image architecture doesn't match the
    engine's own — see ``_emulated_apps`` in ``src/apps/routes.py``. Counted
    as a real problem: auto-falling back to an emulated pull is deliberate,
    but running several times slower with nothing on the box saying why is
    this workspace's named failure mode."""
    if not rows:
        print()
        print("Emulated apps — every running Tier-2 container matches the host architecture")
        return 0
    print()
    print(f"Emulated apps — {len(rows)} app(s) running under emulation")
    for row in rows:
        print(f"  ✗ {row['app']} ({row.get('image', '?')}, {row.get('image_arch', '?')}): "
              f"{row.get('detail', '')}")
    return len(rows)


def _image_fallback_apps(rows: list) -> int:
    """Apps running their declared mutable image because ``repo:v<version>`` was never published."""
    if not rows:
        return 0
    print()
    print(f"Image fallback — {len(rows)} app(s) not running their versioned image")
    for row in rows:
        print(f"  ✗ {row['app']} ({row.get('image', '?')}): {row.get('detail', '')}")
    return len(rows)


def _limits_not_enforced(rows: list) -> int:
    """Apps running without the memory/cpu/pids limits they were meant to run with (declared, or the engine default)."""
    if not rows:
        return 0
    print()
    print(f"Resource limits — {len(rows)} app(s) running UNLIMITED: the container "
          f"engine cannot enforce them")
    for row in rows:
        print(f"  ✗ {row['app']}: no {'/'.join(row.get('limits') or [])} limit")
    print("      the engine lacks cgroup controller delegation (e.g. a Windows "
          "bundled engine started before the cgroup fix); update/restart the engine")
    return len(rows)


def _autostart(rows: list) -> None:
    """Apps this workspace will not bring up on its own.

    Not counted as a problem — switching an app off is legitimate. It is
    printed because ``auto_start`` is stored per-workspace and reads nowhere
    else: after a boot the app is just absent, indistinguishable from one that
    crashed, while its manifest still says it defaults to on.
    """
    print()
    if not rows:
        print("Auto-start — every managed app comes up with the workspace")
        return
    print(f"Auto-start — {len(rows)} app(s) will NOT start on boot")
    for row in rows:
        print(f"  ○ {row['app']:<14} auto_start is off ({row.get('tier', '?')}) "
              f"— someone has to start it by hand, every time")
    print("      turn one back on in Apps › <app> › Settings › Auto-start, or")
    print("      POST /api/apps/<slug>/config {\"config\": {\"auto_start\": true}}")


def _autostart_not_running(rows: list) -> int:
    """The inverse of ``_autostart`` — apps configured ON that are actually
    OFF right now. Recurred silently (undetected by this command) at least
    15 times across three apps between 2026-09-06 and 2026-09-29, always
    discovered instead via ``aw-workspace-cli status``'s COMPONENTS table
    and fixed by a manual restart. Counted as a real problem."""
    if not rows:
        return 0
    print()
    print(f"Auto-start — {len(rows)} app(s) configured ON but NOT running")
    for row in rows:
        print(f"  ✗ {row['app']:<14} auto_start is on ({row.get('tier', '?')}) "
              f"but {row['component']} is off right now")
        # The supervisor's own verdict, when it has one (src/apps/services.py):
        # "backing_off" means recovery is already in flight and this line will
        # clear itself; "gave_up" means it will NOT, and no amount of waiting
        # changes that — only a restart, a reinstall or a config save does.
        #
        # Below those two, the question is whether this is DELIBERATE, and the
        # only field that answers it is `desired` — the supervisor's intent.
        # This used to read it off `state == "stopped"`, i.e. off the mere
        # absence of a crash, and so announced "deliberately stopped" for a
        # service whose start had been silently lost (2026-10-11, a dead
        # `proxy:proxy-server` after a core restart — the one tool that catches
        # silent degradation here, telling the operator the outage was on
        # purpose). A `desired == "running"` service that is not running was
        # stopped by nobody. Say that, loudly.
        state = row.get("state")
        desired = row.get("desired")
        if state == "backing_off":
            print("      the supervisor is retrying this with backoff — recheck in a minute")
        elif state == "gave_up":
            print(f"      the supervisor GAVE UP on it ({row.get('reason') or 'unknown'}) "
                  f"— it will not retry until you restart it")
        elif desired == "running":
            print("      ✗ BROKEN, NOT deliberate: the supervisor still wants this "
                  "RUNNING (desired=running) and nobody stopped it")
            print("        its start was lost, or whatever was running it died with "
                  "no worker left to notice — restart it and read the logs")
        elif desired == "stopped" and row.get("supervised_here"):
            print("      deliberately stopped (not a crash) — nothing will restart it")
        elif desired == "stopped":
            # `desired` lives in the memory of whichever worker ran the
            # process, and at AW_WORKSPACE_WORKERS=5 this answer came from one
            # of the four that did not (see `supervised_here` in
            # src/apps/services.py's status()). Its "stopped" is an untouched
            # default, not a record — so do not dress it up as intent.
            print("      not running on ANY worker, and the worker that answered has "
                  "never run it, so it cannot say whether that was deliberate")
            print("        treat it as off-and-unexplained, not as switched off "
                  "(desired-state is per-worker today — design §A)")
        if row.get("last_error"):
            print(f"      exit {row.get('last_exit_code')}: {row['last_error']}")
    print("      restart it: aw-workspace-cli restart <app>, then find out why it stopped")
    return len(rows)


def _host_power(section: dict) -> None:
    """Elevated host access — what this machine granted, and who is using it.

    Not counted as a problem: an app that asked for a grant this host does not
    offer fails to LOAD, so it shows up under refused permissions or simply
    isn't running. What this adds is the part that is otherwise invisible from
    inside the workspace — that the machine is carrying an elevated grant at
    all, and whether anything still needs it.
    """
    offers = section.get("host_offers") or []
    print()
    print(f"Host power — {section.get('summary', 'unknown')}")
    if not offers:
        print("      no app on this workspace can reach a host device")
    for row in section.get("unmet_optional") or []:
        print(f"  • {row['app']}: optional {row['grant']} unavailable")
    for row in section.get("apps") or []:
        print(f"  • {row['app']}: {', '.join(row['grants'])}")
    unused = section.get("unused") or []
    if unused:
        # A grant outliving the app that needed it is the residue case: the
        # machine stays elevated and nothing on it reads as different.
        print(f"  ! granted but unused by any loaded app: {', '.join(unused)}")
        print("      drop it from --host-power on the host if nothing needs it")
    if "privileged" in offers:
        print("  ! this host runs app containers WITHOUT isolation (--privileged)")


def _remote_mounts(section: dict) -> int:
    """Remote-folder publishing: shared root + dead mounts. Silent when no
    installed app publishes folders (nothing to report)."""
    mounters = section.get("mounters") or []
    if not mounters:
        return 0
    print()
    print(f"Remote folders — publisher(s): {', '.join(mounters)}")
    if section.get("supported"):
        print(f"      shared root ready: {section.get('root')}")
    else:
        print(f"  ! unsupported: {section.get('reason')}")
    for row in section.get("stale") or []:
        print(f"  ✗ dead mount {row['path']} ({row['error']}) — unmount it from the mounter app")
    # Counted only when the host DID grant fuse (see remote_mounts.status):
    # an app merely sitting Unsupported is information, not a fault.
    return len(section.get("problems") or [])


def _mcp(section: dict) -> int:
    apps = section.get("apps_contributing_tools") or []
    print()
    print(f"MCP — {len(apps)} app(s) contributing tools: {', '.join(apps) or '(none)'}")
    reachable = section.get("reachable")
    if reachable is None:
        print("      mcp-gateway app is not installed — nothing to check")
        return 0
    if not reachable:
        print(f"  ✗ gateway unreachable: {section.get('note', '')}")
        return 1
    tools = section.get("tools", 0)
    upstreams = section.get("local_upstreams") or []
    print(f"      gateway reachable — {tools} tool(s) across {len(upstreams)} upstream(s)")
    # Named before the degraded verdict below, so the profile that is 404ing
    # is in the output even if another finding wins the summary note. An agent
    # scoped to a profile the gateway never heard of starts with zero tools and
    # says nothing about it.
    for row in section.get("dead_profiles") or []:
        print(f"  ✗ gateway profile {row['profile']!r} is referenced by "
              f"{row['app']} but NOT served — /mcp/{row['profile']} answers 404 "
              "and that agent runs with zero tools")
    # A tool can ship, deploy green and pass CI while the gateway keeps
    # serving the tool list it cached before that app was updated — invisible
    # to every live session at once, and indistinguishable from the
    # session-cache lesson from inside a session. This is the only place that
    # skew is reported. See card mcp-gateway:reload-diff-ignores-app-version.
    if section.get("upstream_app_versions") is None:
        print("      upstream app versions: unknown — gateway predates "
              "upstream_app_versions reporting (pre-0.37.0)")
    for row in section.get("stale_upstreams") or []:
        print(f"  ✗ gateway dialed {row['server']} at {row['dialed']} but "
              f"{row['installed']} is installed"
              + (f" ({row['app']})" if row.get("app") else "")
              + " — tools invisible until re-dial")
    warm_redis = section.get("warm_redis")
    if warm_redis is None:
        print("      warm-token Redis: unknown — gateway predates warm_redis reporting (pre-0.27.0)")
    elif warm_redis.get("ok"):
        print(f"      warm-token Redis: ok (source={warm_redis.get('source')})")
    else:
        print(f"  ✗ warm-token Redis: NOT ok (source={warm_redis.get('source')}, "
              f"reachable={warm_redis.get('reachable')}) — schedule_wakeup/ask_human/"
              "mark_flow_done/supervise/callbacks will fail for warm sessions")
    if section.get("degraded"):
        print(f"  ✗ {section.get('note', 'gateway is serving zero tools')}")
        return 1
    print("      an upstream the gateway failed to connect to serves zero tools")
    print("      until a reload; the runtime re-checks every 60s")
    return 0


def _redis(section: dict) -> int:
    print()
    if not section:
        print("Redis (redis_coord) — no report from the server")
        return 0
    url = section.get("url", "?")
    problems = _apps_changed_broadcast(section.get("broadcast"))
    problems += _service_relay_down(section.get("service_relay"))
    if section.get("reachable"):
        print(f"Redis (redis_coord) — reachable at {url}")
        return problems
    print(f"Redis (redis_coord) — ✗ unreachable at {url}")
    print(f"      {section.get('note', '')}")
    return problems + 1


def _apps_changed_broadcast(row: dict | None) -> int:
    """The ``apps:changed`` fan-out, as seen by the worker that answered.

    A real problem, unlike the ``reachable`` line above it: this is the
    transport every app install, removal and config save uses to reach the
    other workers, and when it is down that worker serves app config from
    before the last save — the 1-in-5 stale reads of card 3fc5bf3b. PING
    answering proves the server is up, not that this process is subscribed to
    it, which is why the two are reported separately."""
    if not row:
        return 0
    print(f"  ✗ apps:changed fan-out DOWN on the answering worker "
          f"— {row.get('reason', 'unknown')}")
    if row.get("last_error"):
        print(f"      {row['last_error']}")
    print("      the floor still holds: /api/apps/* re-reads config off the")
    print("      .generation token, so saved config is not served stale — but")
    print("      an idle worker (e.g. the watchdog leader) stays behind until")
    print("      it serves a request. Check this Redis and restart core if it")
    print("      does not clear itself.")
    return 1


def _service_relay_down(row: dict | None) -> int:
    """``src/apps/service_relay.py``'s own relay, as seen by the worker that
    answered. A DIFFERENT ``RedisBroadcaster`` instance from the ``apps:changed``
    one above — a dead or stuck relay here means a manual service
    start/stop/restart/logs request landing on this worker cannot reach the
    worker that actually owns the process, and silently falls back to a safe
    local no-op instead of doing what was asked (card 4045bf3b-9510-814a)."""
    if not row:
        return 0
    print(f"  ✗ service-command relay DOWN on the answering worker "
          f"— {row.get('reason', 'unknown')}")
    if row.get("last_error"):
        print(f"      {row['last_error']}")
    print("      a restart/stop/start/logs request for a service owned by")
    print("      this worker will silently no-op instead of acting — check")
    print("      this Redis and restart core if it does not clear itself.")
    return 1


def _state_facade(section: dict) -> int:
    """``ctx.state`` (app-shared-state-facade.md). Not folded into ``ok``
    (see the server-side note) — same posture as ``redis`` above, for the
    same reason: zero migrated consumers today. A bypass hit DOES count as
    a problem — it's a real violation of the capability boundary, not a
    dead end waiting for a consumer."""
    print()
    if not section:
        print("ctx.state facade — no report from the server")
        return 0
    if section.get("degraded"):
        print(f"ctx.state facade — ✗ kv/broadcast DEGRADED since {section.get('since')}")
    else:
        print("ctx.state facade — kv/broadcast ok (lease is flock-backed, no degrade mode)")
    bypass = section.get("bypass") or []
    if not bypass:
        return 0
    print(f"  ✗ {len(bypass)} file(s) importing redis_coord directly, bypassing ctx.state:")
    for row in bypass:
        print(f"      {row['app']}: {row['file']}")
    return len(bypass)


def _vault(section: dict) -> int:
    """The secret store, which until 2026-10-03 nothing reported on at all.

    Every vault operation workspace-wide 500'd for hours that day while this
    command printed "No silent degradation found" — see
    ``src/apps/routes.py``'s ``_vault_status`` for the full account. The
    consequence worth naming in the output is the one that stays invisible:
    the key-push self-heal loops that re-assert production credentials every
    300s just log a failed tick, so the vault being dead reads as nothing
    anywhere.
    """
    print()
    if not section:
        print("Vault (secrets) — no report from the server")
        return 0
    if not section.get("configured"):
        print("Vault (secrets) — not configured")
        print(f"      {section.get('note', '')}")
        return 0
    if section.get("reachable"):
        print(f"Vault (secrets) — reachable, {section.get('secrets', '?')} secret(s)")
        return 0
    print("Vault (secrets) — ✗ UNREACHABLE")
    print(f"      {section.get('note', '')}")
    print(f"      at {section.get('url', '?')}")
    print("      every credential an agent, app or scheduled task reads comes")
    print("      through here; the key-push self-heal loops fail silently")
    return 1


def _remote_host_postgres_backup(section: dict) -> int:
    """Dead-man's switch for the nightly aw-remote-host-postgres backup
    (docs/design/aw-remote-host-postgres-backup.md §6 step 7).

    aw-stack's ``backup-remote-host`` GHA job writes the status file this
    reads ONLY after a full restore-verify passes and the artifact uploads.
    A red GHA run already shows up on its own; this exists for the mode a
    red run can't — the job silently stopped being scheduled at all.
    """
    print()
    if not section:
        print("Backup (aw-remote-host-postgres) — no report from the server")
        return 0
    if not section.get("present"):
        print("Backup (aw-remote-host-postgres) — ✗ NO VERIFIED BACKUP HAS EVER RUN")
        print(f"      {section.get('reason', '')}")
        return 1
    if section.get("stale"):
        print(f"Backup (aw-remote-host-postgres) — ✗ STALE "
              f"(last verified {section.get('age_hours', '?')}h ago, slot={section.get('slot')})")
        print(f"      {section.get('reason', '')}")
        return 1
    print(f"Backup (aw-remote-host-postgres) — verified {section.get('age_hours', '?')}h ago "
          f"(slot={section.get('slot')})")
    return 0


def _claude_config(section: dict) -> int:
    """~/.claude.json parse check. Read-only: it names the newest valid
    backup, it never restores one (a restore would race the live writers)."""
    print()
    if not section:
        print("Claude config (~/.claude.json) — no report from the server")
        return 0
    if not section.get("present"):
        print("Claude config (~/.claude.json) — absent (not an error)")
        return 0
    if section.get("corrupt"):
        print(f"Claude config ({section.get('path', '~/.claude.json')}) — ✗ DOES NOT PARSE")
        print(f"      {section.get('reason', '')}")
        backup = section.get("newest_valid_backup")
        if backup:
            print(f"      newest valid backup: {backup}")
        else:
            print("      no valid backup exists in ~/.claude/backups")
        return 1
    print(f"Claude config ({section.get('path', '~/.claude.json')}) — parses")
    return 0
