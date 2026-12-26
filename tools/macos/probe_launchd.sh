#!/bin/bash
# Facts about launchd on this Mac that the macOS port's design depends on.
# Runs on a throwaway CI runner (passwordless sudo). Every check prints
# PROBE <name>: <result>; nothing here is assumed, each is tried for real.
# Not for a sysop's Mac: it creates a user and a system service.
set -u
LABEL=anetbbs-probe
PLIST=/Library/LaunchDaemons/$LABEL.plist
USER_NAME=_anetbbsprobe
LOGDIR=/Library/Logs/anetbbs-probe
WORK=/usr/local/anetbbs-probe
PY="$(brew --prefix python@3.12)/bin/python3.12"
say() { echo "PROBE $1: $2"; }

sw_vers; uname -m

# 1. A hidden service account, as the installer would make it.
uid=$(dscl . -list /Users UniqueID | awk '{print $2}' | sort -n | awk '$1>=200 && $1<400' | tail -1)
uid=$(( ${uid:-300} + 1 )); [ $uid -lt 300 ] && uid=300
sudo dscl . -create /Groups/$USER_NAME PrimaryGroupID $uid
sudo dscl . -create /Users/$USER_NAME UniqueID $uid
sudo dscl . -create /Users/$USER_NAME PrimaryGroupID $uid
sudo dscl . -create /Users/$USER_NAME UserShell /usr/bin/false
sudo dscl . -create /Users/$USER_NAME NFSHomeDirectory /var/empty
sudo dscl . -create /Users/$USER_NAME IsHidden 1
sudo dscl . -create /Users/$USER_NAME RealName "ANetBBS probe"
say user "$(id $USER_NAME 2>&1)"

# 2. A program in a folder the service account can read.
sudo mkdir -p "$WORK" "$LOGDIR"
sudo tee "$WORK/serve.py" >/dev/null <<'EOF'
import os, socket, sys, time
print('started pid', os.getpid(), 'uid', os.getuid(), flush=True)
print('to stderr', file=sys.stderr, flush=True)
ok = []
for port in (23, 2323):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(('0.0.0.0', port)); s.listen(5); ok.append(s); print('bound', port, flush=True)
    except OSError as e:
        print('bind', port, 'failed', e, flush=True)
for addr in ('127.0.0.1',):
    s = socket.socket()
    try:
        s.bind((addr, 21)); s.listen(5); ok.append(s); print('bound', addr, 21, flush=True)
    except OSError as e:
        print('bind', addr, 21, 'failed', e, flush=True)
print('PATH', os.environ.get('PATH'), flush=True)
while True:
    time.sleep(1)
    print('tick', time.time(), flush=True)
EOF
sudo chmod 755 "$WORK"; sudo chmod 644 "$WORK/serve.py"

sudo tee "$PLIST" >/dev/null <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>-u</string><string>$WORK/serve.py</string></array>
  <key>UserName</key><string>$USER_NAME</string>
  <key>GroupName</key><string>$USER_NAME</string>
  <key>WorkingDirectory</key><string>$WORK</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>StandardOutPath</key><string>$LOGDIR/probe.log</string>
  <key>StandardErrorPath</key><string>$LOGDIR/probe.log</string>
</dict></plist>
EOF
sudo chown root:wheel "$PLIST"; sudo chmod 644 "$PLIST"
say plutil "$(plutil -lint "$PLIST")"
sudo launchctl bootstrap system "$PLIST"; say bootstrap_rc $?
sleep 4
state() { launchctl print system/$LABEL 2>/dev/null | grep -E '^\s*(state|pid|last exit code|runs) =' | tr -s '\t ' ' ' | tr '\n' ';'; }
say root_owned_logdir "$(state)"
# First run 2026-12-22: with the log folder owned by root the job never
# started (last exit code 78 EX_CONFIG, no log file). Check whether giving
# the folder to the service account is what fixes it.
if [ ! -e "$LOGDIR/probe.log" ]; then
  sudo chown $USER_NAME:$USER_NAME "$LOGDIR"
  sudo launchctl kickstart -k system/$LABEL; sleep 4
  say service_owned_logdir "$(state)"
fi

# 3. Who owns the log, and what the program saw.
say log_owner "$(ls -l $LOGDIR/probe.log)"
say log_dir_owner "$(ls -ld $LOGDIR)"
echo "--- log"; sudo cat $LOGDIR/probe.log; echo "--- end log"
say low_port_23 "$(grep -c 'bound 23$' $LOGDIR/probe.log) (1 = a non-root account bound 0.0.0.0:23)"
say low_port_21_loopback "$(grep -c 'bound 127.0.0.1 21' $LOGDIR/probe.log) (1 = bound 127.0.0.1:21)"

# 4. Can a normal (non-root) account read the service state?
out=$(launchctl print system/$LABEL 2>&1); rc=$?
say print_nonroot_rc "$rc"
pid=$(echo "$out" | awk '/^\tpid = /{print $3; exit}')
say print_nonroot_pid "${pid:-none}"
echo "$out" | grep -E '^\s*(state|pid|last exit code|runs|program|username) =' | sed 's/^/  /'
say ps_owner "$(ps -o user=,pid=,command= -p ${pid:-1} 2>&1)"
say ps_ppid "$(ps -o ppid= -p ${pid:-1} 2>&1 | tr -d ' ')"

# 5. KeepAlive after kill -9.
if [ -n "$pid" ]; then
  sudo kill -9 "$pid"; sleep 8
  newpid=$(launchctl print system/$LABEL 2>/dev/null | awk '/^\tpid = /{print $3; exit}')
  say keepalive_after_kill "old=$pid new=${newpid:-none}"
fi

# 6. kickstart -k (restart) as the only privileged verb.
before=$(launchctl print system/$LABEL 2>/dev/null | awk '/^\tpid = /{print $3; exit}')
sudo launchctl kickstart -k system/$LABEL; say kickstart_rc $?
sleep 3
after=$(launchctl print system/$LABEL 2>/dev/null | awk '/^\tpid = /{print $3; exit}')
say kickstart_restart "before=$before after=$after"

# 7. A narrow sudoers rule for the service account: can it restart
#    itself with sudo -n and nothing else?
sudo tee /etc/sudoers.d/anetbbsprobe >/dev/null <<EOF
$USER_NAME ALL=(root) NOPASSWD: /bin/launchctl kickstart -k system/$LABEL
EOF
sudo chmod 440 /etc/sudoers.d/anetbbsprobe
say visudo "$(sudo visudo -cf /etc/sudoers.d/anetbbsprobe 2>&1)"
say sudo_allowed "$(sudo -u $USER_NAME sudo -n /bin/launchctl kickstart -k system/$LABEL >/dev/null 2>&1; echo rc=$?)"
say sudo_denied "$(sudo -u $USER_NAME sudo -n /bin/launchctl bootout system/$LABEL >/dev/null 2>&1; echo rc=$?)"
say sudo_list "$(sudo -u $USER_NAME sudo -n -l 2>&1 | tail -2 | tr '\n' ' ')"

# 8. Service account and Homebrew: can it run brew's tools?
say brew_prefix "$(brew --prefix)"
say svc_node "$(sudo -u $USER_NAME "$(brew --prefix)/bin/node" --version 2>&1)"
say svc_python "$(sudo -u $USER_NAME "$PY" -c 'import sys; print(sys.version.split()[0])' 2>&1)"

# 9. newsyslog on macOS (log rotation) and the launchd-held log fd.
say newsyslog "$(ls /etc/newsyslog.d 2>&1 | head -3 | tr '\n' ' ')"
sudo tee /etc/newsyslog.d/anetbbsprobe.conf >/dev/null <<EOF
$LOGDIR/probe.log  $USER_NAME:$USER_NAME  640  3  *  \$D0  N
EOF
sudo newsyslog -F -f /etc/newsyslog.d/anetbbsprobe.conf 2>&1 | tail -2
sudo kill -USR1 "$(launchctl print system/$LABEL | awk '/^\tpid = /{print $3; exit}')" 2>/dev/null
sleep 1
say rotate_files "$(ls -l $LOGDIR | tail -n +2 | awk '{print $1, $3, $5, $9}' | tr '\n' ';')"
sudo launchctl kickstart -k system/$LABEL; sleep 3
say after_rotate_restart "$(sudo tail -n 2 $LOGDIR/probe.log | tr '\n' ' ')"

# 9b. Does launchd open the log in append mode? Then emptying it in place
#     (copy, then truncate) is safe: the next write lands at the new end.
#     Without append mode the next write lands at the old offset, and the
#     file jumps back to (at least) its old size.
sleep 3
_before=$(sudo stat -f %z "$LOGDIR/probe.log")
sudo sh -c ": > '$LOGDIR/probe.log'"
sleep 3
_after=$(sudo stat -f %z "$LOGDIR/probe.log")
say log_truncate "before=$_before after=$_after ($( [ "$_after" -lt "$_before" ] && echo append-mode-ok || echo NOT-append))"

# 10. bootout (stop) and the plist still there.
sudo launchctl bootout system/$LABEL; say bootout_rc $?
sleep 2
say after_bootout "$(launchctl print system/$LABEL >/dev/null 2>&1; echo print_rc=$?)"

# 11. Disk layout and tools the installer would rely on.
say usr_local "$(ls -ld /usr/local 2>&1)"
say tools "flock=$(command -v flock || echo none) gtimeout=$(command -v gtimeout || echo none) sysadminctl=$(command -v sysadminctl || echo none) dscl=$(command -v dscl)"
say perl_setsid "$(/usr/bin/perl -MPOSIX -e 'my $p = fork(); if ($p == 0) { POSIX::setsid(); exec("/bin/sh", "-c", "ps -o pid=,pgid=,sess= -p \$\$ > /tmp/probe_setsid") } waitpid($p, 0); print "rc=$?"' 2>&1; sleep 1; echo " $(cat /tmp/probe_setsid 2>&1) parent_pgid=$(ps -o pgid= -p $$)")"
rm -f /tmp/probe_shlock; shlock -f /tmp/probe_shlock -p $$; _l1=$?; shlock -f /tmp/probe_shlock -p 1; _l2=$?
say shlock "first=$_l1 second=$_l2 (0 then 1 = works) $(command -v shlock)"
say shasum "$(printf abc | shasum -a 256 | cut -d' ' -f1)"
say lsof "$(command -v lsof) $(lsof -nP -Fn -p $$ 2>/dev/null | grep -c '^n')"
say sudoers_includedir "$(sudo grep -n 'includedir' /etc/sudoers)"
say sed_inplace "$(printf 'a\n' > /tmp/sedp && sed -i '' 's/a/b/' /tmp/sedp && cat /tmp/sedp)"
exit 0
