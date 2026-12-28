#!/bin/sh
#
# rotate_logs.sh LOG_DIR -- trims the ANetBBS service logs on macOS.
#
# Run hourly by the anetbbs-logrotate LaunchDaemon as the service user,
# which owns these logs (launchd opens each service's log as that user).
# A log over 10 MB is copied to NAME.1, emptied in place, and the copy is
# compressed; at most 7 copies (NAME.1.gz .. NAME.7.gz) are kept.
#
# Emptying in place, not renaming, is what keeps this restart-free:
# launchd holds each log open for the service in append mode, so after
# the truncate the next write lands at the new end of the same file.
# (macOS's newsyslog renames instead, and launchd never reopens a log.)
# A few lines written between the copy and the truncate can be lost.

set -u
PATH=/usr/bin:/bin:/usr/sbin:/sbin
umask 027

DIR=${1:-}
[ -n "$DIR" ] && [ -d "$DIR" ] && [ ! -L "$DIR" ] || { echo "usage: $0 LOG_DIR" >&2; exit 2; }
LIMIT=${ANETBBS_LOG_LIMIT:-10485760}
KEEP=7

for f in "$DIR"/*.log; do
    [ -f "$f" ] && [ ! -L "$f" ] || continue
    [ "$(stat -f %u "$f")" = "$(id -u)" ] || continue   # only our own logs
    size=$(stat -f %z "$f") || continue
    [ "$size" -gt "$LIMIT" ] || continue
    i=$KEEP
    rm -f "$f.$i.gz"
    while [ "$i" -gt 1 ]; do
        prev=$((i - 1))
        [ -f "$f.$prev.gz" ] && [ ! -L "$f.$prev.gz" ] && mv -f "$f.$prev.gz" "$f.$i.gz"
        i=$prev
    done
    rm -f "$f.1"
    cp -p "$f" "$f.1" && : > "$f" && gzip -f "$f.1"
done
exit 0
