#!/usr/bin/env bash
# Receives one build of the claude-tg-bot product page and makes it live on vhworx.com.
#
# It is the forced command of the deploy key of the `ccbot-site` user (deploy/SERVER.md): the GitHub
# workflow runs `ssh ccbot-site@host "deploy <sha>" < site.tar.gz`; sshd runs this script whatever the
# client asked for, the requested command arrives in SSH_ORIGINAL_COMMAND and the tarball on stdin.
#
# Steps, any failure stops with a non-zero exit and leaves the live site as it was:
#   1. read at most MAX_BYTES of stdin;
#   2. check every entry: plain files and directories only, no absolute paths, no "..", only the
#      names this build makes (claude-tg-bot/, <lang>/claude-tg-bot/, sitemap-claude-tg-bot.xml,
#      nginx/vhworx-mount.conf), unpacked size capped;
#   3. unpack into releases/<UTC timestamp, nanoseconds>;
#   4. nginx rules changed → `nginx-apply` installs them (it tests, reloads and restores the old
#      file itself on failure). This runs BEFORE the switch: the rules point at `current`, never at a
#      release, so new rules work with the old files (at worst a brand-new address 404s for the
#      seconds until step 5), and a refused rule stops the deploy with old rules + old files intact.
#      Switching first would leave new files under old rules after a refusal and need a rollback;
#   5. switch `current` atomically (a new symlink renamed over the old one);
#   6. keep the newest KEEP releases;
#   7. tell the hub (a JSON file in SPOOL_DIR, when that directory exists).
#
# Overrides (tests only; `restrict` in authorized_keys gives an ssh client no way to set them):
# SITE_ROOT SPOOL_DIR MAX_BYTES MAX_UNPACKED KEEP NGINX_APPLY NGINX_TARGET SYSLOG=0

set -euo pipefail
umask 022

PRODUCT="claude-tg-bot"
SITE_ROOT="${SITE_ROOT:-/var/www/sites/$PRODUCT}"
SPOOL_DIR="${SPOOL_DIR:-/var/spool/vhworx-hub}"
MAX_BYTES="${MAX_BYTES:-20971520}"        # 20 MiB compressed
MAX_UNPACKED="${MAX_UNPACKED:-209715200}" # 200 MiB unpacked
KEEP="${KEEP:-10}"
NGINX_APPLY="${NGINX_APPLY:-sudo -n /usr/local/bin/nginx-apply}"
NGINX_TARGET="${NGINX_TARGET:-/etc/nginx/vhworx-mounts/$PRODUCT.conf}"
SYSLOG="${SYSLOG:-1}"
NGINX_FILE="nginx/vhworx-mount.conf"

log() {
    echo "$PRODUCT deploy: $*" >&2
    if [ "$SYSLOG" = "1" ]; then logger -t "$PRODUCT-deploy" -- "$*" 2>/dev/null || true; fi
}
fail() {
    log "FAILED: $*"
    exit 1
}

work=""
release=""
# shellcheck disable=SC2329  # called by the EXIT trap
cleanup() {
    local code=$?
    [ -n "$work" ] && rm -rf "$work"
    if [ "$code" -ne 0 ] && [ -n "$release" ] && [ -d "$release" ]; then rm -rf "$release"; fi
}
trap cleanup EXIT

# ── the command ──────────────────────────────────────────────────────────────
cmd="${SSH_ORIGINAL_COMMAND:-}"
if [[ "$cmd" =~ ^deploy\ ([0-9a-f]{7,40})$ ]]; then
    sha="${BASH_REMATCH[1]}"
else
    fail "unexpected command '${cmd:0:80}' (want: deploy <git sha>)"
fi

[ -d "$SITE_ROOT" ] || fail "$SITE_ROOT does not exist"
mkdir -p "$SITE_ROOT/releases"

# One deploy at a time.
exec 9>"$SITE_ROOT/.deploy.lock"
flock -w 120 9 || fail "another deploy holds the lock"

# ── 1. read ──────────────────────────────────────────────────────────────────
work="$(mktemp -d "$SITE_ROOT/.incoming.XXXXXX")"
tarball="$work/site.tar.gz"
head -c "$((MAX_BYTES + 1))" >"$tarball"
size="$(stat -c %s "$tarball")"
[ "$size" -gt 0 ] || fail "empty upload"
[ "$size" -le "$MAX_BYTES" ] || fail "upload is larger than $MAX_BYTES bytes"

# ── 2. check ─────────────────────────────────────────────────────────────────
tar -tzf "$tarball" >"$work/names" 2>/dev/null || fail "not a gzip tar archive"
tar -tvzf "$tarball" >"$work/listing" 2>/dev/null || fail "not a gzip tar archive"
[ "$(wc -l <"$work/names")" -eq "$(wc -l <"$work/listing")" ] || fail "unreadable entry names"

# Entry types: '-' file, 'd' directory. Links, devices and fifos are refused.
if awk 'substr($1, 1, 1) != "-" && substr($1, 1, 1) != "d" { bad = 1 } END { exit !bad }' "$work/listing"; then
    fail "archive holds an entry that is not a plain file or directory"
fi
unpacked="$(awk '{ s += $3 } END { printf "%d", s }' "$work/listing")"
[ "$unpacked" -le "$MAX_UNPACKED" ] || fail "unpacked size $unpacked is larger than $MAX_UNPACKED"

lang_re='^[a-z]{2}$'
has_index=0
has_nginx=0
while IFS= read -r name; do
    path="${name#./}"
    path="${path%/}"
    [ -z "$path" ] && continue                                   # "./" itself
    [[ "$name" =~ ^[A-Za-z0-9._/-]+$ ]] || fail "unexpected characters in '$name'"
    [[ "$name" != /* ]] || fail "absolute path '$name'"
    case "/$path/" in */../* | */./*) fail "path '$name' leaves the release" ;; esac
    IFS=/ read -r top second _ <<<"$path"
    case "$top" in
        "$PRODUCT") ;;
        "sitemap-$PRODUCT.xml") [ "$path" = "$top" ] || fail "unexpected '$name'" ;;
        nginx) [ "$path" = nginx ] || [ "$path" = "$NGINX_FILE" ] || fail "unexpected '$name'" ;;
        *)
            [[ "$top" =~ $lang_re ]] && [ "$top" != en ] || fail "unexpected top-level name '$top'"
            [ -z "$second" ] || [ "$second" = "$PRODUCT" ] || fail "unexpected '$name'"
            ;;
    esac
    [ "$path" = "$PRODUCT/index.html" ] && has_index=1
    [ "$path" = "$NGINX_FILE" ] && has_nginx=1
done <"$work/names"
[ "$has_index" -eq 1 ] || fail "$PRODUCT/index.html is missing"
[ "$has_nginx" -eq 1 ] || fail "$NGINX_FILE is missing"

# ── 3. unpack ────────────────────────────────────────────────────────────────
stamp="$(date -u +%Y%m%dT%H%M%S.%NZ)" # fixed width: names sort by time
release="$SITE_ROOT/releases/$stamp"
n=1
while [ -e "$release" ]; do release="$SITE_ROOT/releases/$stamp-$n"; n=$((n + 1)); done
mkdir "$release"
tar -xzf "$tarball" -C "$release" --no-same-owner --no-same-permissions --delay-directory-restore \
    || fail "unpacking failed"
chmod -R u=rwX,go=rX "$release"

# ── 4. nginx rules ───────────────────────────────────────────────────────────
if cmp -s "$release/$NGINX_FILE" "$NGINX_TARGET"; then
    log "nginx rules unchanged"
else
    log "nginx rules changed, applying"
    # shellcheck disable=SC2086  # NGINX_APPLY is a command with arguments
    $NGINX_APPLY "$release/$NGINX_FILE" "$NGINX_TARGET" || fail "nginx-apply refused the new rules"
fi

# ── 5. switch ────────────────────────────────────────────────────────────────
ln -sfn "releases/$(basename "$release")" "$SITE_ROOT/.current.new"
mv -Tf "$SITE_ROOT/.current.new" "$SITE_ROOT/current"
live="$(basename "$release")"
release="" # live now: never removed by the exit trap
log "live: $live (sha $sha)"

# ── 6. prune ─────────────────────────────────────────────────────────────────
mapfile -t all < <(find "$SITE_ROOT/releases" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort)
excess=$((${#all[@]} - KEEP))
for ((i = 0; i < excess; i++)); do
    [ "${all[$i]}" = "$live" ] && continue
    rm -rf "${SITE_ROOT:?}/releases/${all[$i]}"
done

# ── 7. tell the hub ──────────────────────────────────────────────────────────
if [ -d "$SPOOL_DIR" ]; then
    at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    note="$SPOOL_DIR/$PRODUCT-$stamp.json"
    if ! { printf '{"product": "%s", "sha": "%s", "at": "%s"}\n' "$PRODUCT" "$sha" "$at" >"$note.tmp" \
        && chmod 0644 "$note.tmp" && mv -f "$note.tmp" "$note"; }; then
        fail "site is live, but the hub was not told ($note)"
    fi
    log "hub told: $(basename "$note")"
fi
exit 0
