#!/usr/bin/env bash
# Pre-provisions into the IMAGE what the profile's apps would install at runtime.
#
# Usage: bake.sh <profile>    (called by the Dockerfile, as root, before USER)
#
# Reads image/baked.json — see the comments there for the rule that decides
# what can and cannot be baked. This script is only the executor; the policy
# lives in the JSON, which is the point: changing the image contents (or
# creating a new profile for a workspace template) means editing data, not
# shell.
#
# Why a script and not an inline RUN in the Dockerfile: a profile is a LIST
# of apps, and each app brings packages, third-party repositories and
# non-apt installers. Expressing that in a Dockerfile would give an
# unreadable ladder of conditional RUNs, and would make "build image X with
# apps A, B, C" a Dockerfile edit instead of a build-arg.
set -euo pipefail

PROFILE="${1:?usage: bake.sh <profile>}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANIFEST="$HERE/baked.json"

# python3 and not jq: the base is python:3.12-slim, so python3 is guaranteed
# and jq would be an extra package in the image just to read a build file.
read_manifest() { python3 -c "
import json, sys
m = json.load(open('$MANIFEST'))
print(json.dumps(m$1))
"; }

apps=$(python3 -c "
import json
m = json.load(open('$MANIFEST'))
p = m['profiles'].get('$PROFILE')
if p is None:
    raise SystemExit('unknown profile: $PROFILE — known: ' + ', '.join(m['profiles']))
missing = [a for a in p if a not in m['apps']]
if missing:
    raise SystemExit('profile $PROFILE lists apps with no entry in \"apps\": ' + ', '.join(missing))
print(' '.join(p))
")

echo "bake: profile '$PROFILE' -> $apps"

export DEBIAN_FRONTEND=noninteractive

# ---- third-party repositories, once each, before any install ----
repos=$(python3 -c "
import json
m = json.load(open('$MANIFEST'))
seen = []
for a in '$apps'.split():
    r = m['apps'][a].get('apt_repo')
    if r and r not in seen:
        seen.append(r)
print(' '.join(seen))
")

if [ -n "${repos// /}" ]; then
  apt-get update -qq
  apt-get install -y --no-install-recommends ca-certificates curl gpg apt-transport-https
  for r in $repos; do
    eval "$(python3 -c "
import json, shlex
m = json.load(open('$MANIFEST'))['apt_repos']['$r']
for k in ('key_url','keyring','list','repo'):
    print(f'{k.upper()}={shlex.quote(m[k])}')
print('ARMORED=' + ('1' if m['key_is_armored'] else '0'))
")"
    echo "bake: apt repo '$r'"
    install -d -m 0755 "$(dirname "$KEYRING")"
    # GitHub's key is already binary; Google's is ASCII-armored and needs
    # --dearmor. Getting this wrong only shows up as "NO_PUBKEY" on the next
    # apt-get update, which is far enough away to be confusing.
    if [ "$ARMORED" = "1" ]; then
      curl -fsSL "$KEY_URL" | gpg --dearmor | tee "$KEYRING" >/dev/null
    else
      curl -fsSL "$KEY_URL" -o "$KEYRING"
    fi
    chmod go+r "$KEYRING"
    echo "deb [arch=$(dpkg --print-architecture) signed-by=$KEYRING] $REPO" > "$LIST"
  done
fi

# ---- apt packages, in a single install so dependencies resolve at once ----
packages=$(python3 -c "
import json
m = json.load(open('$MANIFEST'))
out = []
for a in '$apps'.split():
    out += m['apps'][a].get('apt', [])
print(' '.join(out))
")

if [ -n "${packages// /}" ]; then
  echo "bake: apt -> $packages"
  apt-get update -qq
  # shellcheck disable=SC2086 — package list, word splitting is intentional
  apt-get install -y --no-install-recommends $packages
fi

# ---- non-apt installers ---------------------------------------------------
installers=$(python3 -c "
import json
m = json.load(open('$MANIFEST'))
out = [m['apps'][a]['installer'] for a in '$apps'.split() if 'installer' in m['apps'][a]]
print(' '.join(out))
")

for i in $installers; do
  case "$i" in
    awscli-v2)
      # The SAME --bin-dir/--install-dir that aw-app-aws/scripts/install_aws.sh
      # uses. Installing elsewhere would make the `command -v aws` guard fail
      # and the installer run anyway — the bake would become dead weight.
      echo "bake: awscli v2"
      arch="$(uname -m)"; [ "$arch" = "arm64" ] && arch="aarch64"
      tmp="$(mktemp -d)"
      curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-${arch}.zip" -o "$tmp/awscliv2.zip"
      python3 -m zipfile -e "$tmp/awscliv2.zip" "$tmp"
      chmod +x "$tmp/aws/install" "$tmp/aws/dist/aws" 2>/dev/null || true
      "$tmp/aws/install" --bin-dir /usr/local/bin --install-dir /usr/local/aws-cli --update
      rm -rf "$tmp"
      ;;
    *)
      echo "bake: unknown installer '$i'" >&2
      exit 1
      ;;
  esac
done

rm -rf /var/lib/apt/lists/*
echo "bake: profile '$PROFILE' done"
