"""Watches Echo VR on a Steam Frame while you play and keeps everything needed to explain a
crash: a continuous logcat from Echo's Lepton container, the SteamOS journal, and every few
seconds Echo's memory, CPU and thread count plus the headset's free memory and temperatures.
When Echo's process goes away it beeps, notes the time, and saves what the patcher's Save logs
saves (Lepton's kept logs, the crash dump and where it crashed, SteamVR's logs) next to them.

    python tools/crash_watch.py                      # the headset adb already sees (USB-C)
    python tools/crash_watch.py --ssh steamos@192.168.1.50    # over Wi-Fi, through SSH

Over Wi-Fi use --ssh, not Wi-Fi adb: the Frame's Wi-Fi adb (port 5555) lands inside a Lepton
(Android) container, which dies with Echo, while SSH (Developer Mode) is SteamOS itself, like
adb over USB, so the crash dump and Lepton's kept logs can still be fetched after a crash. It
needs a key the Frame accepts (BatchMode: no password prompts); --ssh-key picks one, default
~/.ssh/echoframe_ed25519 if it exists.

Leave it running, start Echo, play until it crashes; it keeps watching for the next run.
Ctrl+C stops it. Output: Documents\\EchoFrame\\crash-watch\\<date-time>\\
  logcat.txt   everything logged in Echo's container (main, system, crash buffers)
  journal.txt  SteamOS's journal (kernel: out-of-memory kills, GPU faults; SteamVR's lines)
  stats.csv    one row every --interval seconds
  events.txt   Echo starting and stopping, adb dropping
  crash-N.txt  (+ crash-N-crash.dmp) what Save logs collects, for each time Echo died

The logs can hold your community-server login (some Echo builds print it): check before sharing.
"""
import argparse
import csv
import datetime
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "patcher"))
import device  # noqa: E402  (patcher/device.py)

PKG = device.PACKAGE
CTR = device.LEPTON_CONTAINER   # shell expression: lepton-steamlaunch-<instance.id>

# One round trip per sample. key=value lines.
SAMPLE = "; ".join([
    f"C={CTR}",
    "R=$(podman inspect -f '{{.State.Running}}' $C 2>/dev/null)",
    "echo ctr=${R:-none}",
    "if [ \"$R\" = true ]; then podman exec $C sh -c 'PATH=$PATH:/system/bin; P=$(pidof " + PKG + " | cut -d\" \" -f1); "
    "echo pid=$P; [ -n \"$P\" ] || exit 0; "
    "grep -E \"^(VmRSS|VmSwap|VmSize|Threads):\" /proc/$P/status | tr -d \" \\t\" | sed \"s/:/=/; s/kB$//\"; "
    "echo cputicks=$(($(cut -d\" \" -f14 /proc/$P/stat) + $(cut -d\" \" -f15 /proc/$P/stat))); "
    "echo fds=$(ls /proc/$P/fd 2>/dev/null | wc -l)' 2>/dev/null; fi",
    "awk '/^(MemTotal|MemAvailable|SwapTotal|SwapFree):/ {sub(\":\",\"\",$1); print $1\"=\"$2}' /proc/meminfo",
    "echo load=$(cut -d' ' -f1 /proc/loadavg)",
    # hottest thermal zone (milli-degrees) and its name
    "T=0; N=-; for z in /sys/class/thermal/thermal_zone*; do t=$(cat $z/temp 2>/dev/null) || continue; "
    "[ \"${t:-0}\" -gt \"$T\" ] 2>/dev/null && T=$t && N=$(cat $z/type); done; echo temp=$T; echo tempzone=$N",
    "echo battery=$(cat /sys/class/power_supply/*/capacity 2>/dev/null | head -1)",
])
# The newest crash dump's name, to tell a crash (a new dump) from a clean exit (none).
NEWEST_DUMP = "; ".join([
    f"S=$HOME/.local/share/Steam; ID=$(cat {device.LEPTON}/{PKG}/instance.id 2>/dev/null)",
    f"C=$S/steamapps/compatdata/$ID/internal/{PKG}/files/_temp/crashes",
    "podman unshare sh -c 'ls -t \"$0\"/*.dmp 2>/dev/null | head -1' \"$C\"",
])
FIELDS = ["time", "ctr", "pid", "VmRSS", "VmSwap", "VmSize", "Threads", "fds", "cpu%", "MemAvailable", "MemTotal",
          "SwapFree", "SwapTotal", "load", "temp", "tempzone", "battery"]
TICKS = 100   # USER_HZ


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Stream(threading.Thread):
    """Runs a command on the headset and appends its output to a file, restarting it when it
    ends (adb dropped, Echo's container stopped). `cmd` is a function of the last line seen,
    so a restart can pick up where it left off."""

    def __init__(self, w, name, path, cmd, ready=lambda: True):
        super().__init__(daemon=True)
        self.w, self.name, self.path, self.cmd, self.ready = w, name, path, cmd, ready
        self.last, self.proc, self.stop = None, None, False

    def run(self):
        with open(self.path, "a", encoding="utf-8", errors="replace") as f:
            while not self.stop:
                if not (self.w.serial and self.ready()):
                    time.sleep(2)
                    continue
                self.proc = device.shell_stream(self.w.adb, self.w.serial, self.cmd(self.last))
                n = 0
                for line in self.proc.stdout:
                    f.write(line)
                    n += 1
                    if line.strip():
                        self.last = line
                    if n % 50 == 0:
                        f.flush()
                f.flush()
                self.proc.wait()
                if not self.stop:
                    f.write(f"----- {now()} {self.name} stream ended, restarting -----\n")
                    time.sleep(3)

    def close(self):
        self.stop = True
        if self.proc and self.proc.poll() is None:
            self.proc.kill()


def use_ssh(target, key):
    """Sends the patcher's headset commands (device.run / device.shell_stream) over SSH to
    SteamOS instead of through adb: `adb -s X shell <cmd>` becomes `ssh <target> <cmd>`."""
    import shutil
    import subprocess
    exe = shutil.which("ssh") or r"C:\Windows\System32\OpenSSH\ssh.exe"
    base = [exe, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=3", "-o", "StrictHostKeyChecking=accept-new"]
    if key:
        base += ["-i", key, "-o", "IdentitiesOnly=yes"]
    base.append(target)

    def run(adb, *args, timeout=120):
        if args[:1] == ("devices",):
            return 0, f"List of devices attached\n{target}\tdevice model:Steam_Frame"
        if args[:1] == ("connect",):
            return 0, f"connected to {target}"
        if len(args) >= 4 and args[0] == "-s" and args[2] == "shell":
            try:
                p = subprocess.run(base + [" ".join(args[3:])], capture_output=True, text=True, timeout=timeout,
                                   stdin=subprocess.DEVNULL, creationflags=device.NO_WINDOW,
                                   encoding="utf-8", errors="replace")
            except subprocess.TimeoutExpired:
                return 124, "ssh: timed out"
            return p.returncode, (p.stdout + p.stderr).strip()
        return 1, f"(not over ssh: adb {' '.join(args)})"

    def shell_stream(adb, serial, cmd):
        return subprocess.Popen(base + [cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                                bufsize=1, creationflags=device.NO_WINDOW)

    device.run, device.shell_stream = run, shell_stream


def logcat_cmd(last):
    since = ""
    if last and len(last) > 18 and last[2] == "-" and last[5] == " ":   # threadtime: "12-05 22:11:03.123 ..."
        since = f"-T '{last[:18]}' "
    return (f"C={CTR}; podman exec $C sh -c \"PATH=\\$PATH:/system/bin; exec logcat -v threadtime "
            f"-b main,system,crash {since}\" 2>&1")


def journal_cmd(last):
    return ("journalctl -f -n 50 -o short-precise 2>&1 & journalctl --user -f -n 0 -o short-precise 2>&1 & wait")


class Watch:
    def __init__(self, args):
        self.args = args
        if args.ssh:
            key = args.ssh_key or os.path.join(os.path.expanduser("~"), ".ssh", "echoframe_ed25519")
            use_ssh(args.ssh, key if os.path.isfile(key) else None)
            self.adb = "ssh"
        else:
            self.adb = device.find_adb() or device.download_adb()
        self.serial = None
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.out = os.path.join(os.path.expanduser("~"), "Documents", "EchoFrame", "crash-watch", stamp)
        os.makedirs(self.out, exist_ok=True)
        self.running = False      # Echo's process was seen alive
        self.gone = 0             # samples in a row without it
        self.crashes = 0
        self.prev_ticks = None
        self.ctr_up = False
        self.dump_before = None   # the newest crash dump when Echo started

    def newest_dump(self):
        code, out = device.shell(self.adb, self.serial, NEWEST_DUMP, timeout=60)
        out = out.strip()
        return out if out.endswith(".dmp") else ""

    def event(self, text):
        line = f"{now()}  {text}"
        print(line, flush=True)
        with open(os.path.join(self.out, "events.txt"), "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def find_headset(self):
        if self.args.ssh:
            code, out = device.shell(self.adb, self.args.ssh, "echo ok", timeout=20)
            if out.strip() != "ok":
                print(f"ssh {self.args.ssh}: {out.strip().splitlines()[-1] if out.strip() else 'no answer'}", flush=True)
                return None
            return self.args.ssh if device.frame_info(self.adb, self.args.ssh) else None
        if self.args.connect:
            device.connect(self.adb, self.args.connect)
        for serial, model, state in device.devices(self.adb):
            if state == "device" and (not self.args.connect or serial.startswith(self.args.connect.split(":")[0])):
                if device.frame_info(self.adb, serial):
                    return serial
        return None

    def sample(self):
        code, out = device.shell(self.adb, self.serial, SAMPLE, timeout=30)
        if code != 0 and "ctr=" not in out:
            return None
        row = {"time": now()}
        for line in out.splitlines():
            k, _, v = line.strip().partition("=")
            if k:
                row[k] = v
        ticks = row.pop("cputicks", None)
        if ticks and ticks.isdigit():
            t = (time.monotonic(), int(ticks))
            if self.prev_ticks:
                dt = t[0] - self.prev_ticks[0]
                row["cpu%"] = f"{100 * (t[1] - self.prev_ticks[1]) / TICKS / dt:.0f}" if dt > 0 else ""
            self.prev_ticks = t
        else:
            self.prev_ticks = None
        return row

    def on_gone(self, row):
        self.crashes += 1
        n = self.crashes
        state = "its container stopped" if row.get("ctr") != "true" else "its container is still up"
        self.event(f"Echo's process is gone ({state}). Saving crash-{n}.txt ...")
        if sys.platform == "win32":
            import winsound
            for _ in range(3):
                winsound.MessageBeep(winsound.MB_ICONHAND)
                time.sleep(0.4)
        time.sleep(8)   # let the crash handler finish writing its dump, Lepton stop the container
        path = os.path.join(self.out, f"crash-{n}.txt")
        try:
            if self.dump_before is not None and self.newest_dump() == self.dump_before:
                self.event("no new crash dump: Echo exited (closed, or killed without crashing); "
                           f"crash-{n}.txt's dump is an older one")
            lines = device.save_logs(self.adb, self.serial, path)
            if row.get("ctr") == "true":   # save_logs fetches the dump only once the container has stopped
                extra = device.frame_crash_dump(self.adb, self.serial, path)
                with open(path, "a", encoding="utf-8") as f:
                    f.write("\n=== Echo's newest crash dump\n" + "\n".join(extra) + "\n")
            self.event(f"saved {path} ({lines} lines)")
            self.summarize(path)
        except Exception as e:   # keep watching whatever happens
            self.event(f"couldn't save the crash logs: {e!r}")

    def summarize(self, path):
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
        i = text.find("=== Echo's newest crash dump")
        if i >= 0:
            print("\n".join(text[i:].splitlines()[1:6]), flush=True)

    def run(self):
        print(f"Logs go to {self.out}", flush=True)
        while not self.serial:
            self.serial = self.find_headset()
            if not self.serial:
                print("No Steam Frame reachable yet (" + ("is the Frame awake, on this Wi-Fi, in Developer Mode?"
                      if self.args.ssh else "plug in USB-C, or use --ssh steamos@<ip>") + "); retrying...", flush=True)
                time.sleep(5)
        self.event(f"watching Steam Frame {self.serial}")
        streams = [Stream(self, "logcat", os.path.join(self.out, "logcat.txt"), logcat_cmd, lambda: self.ctr_up),
                   Stream(self, "journal", os.path.join(self.out, "journal.txt"), journal_cmd)]
        for s in streams:
            s.start()
        with open(os.path.join(self.out, "stats.csv"), "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, FIELDS, extrasaction="ignore")
            w.writeheader()
            last_print = 0
            try:
                while True:
                    t0 = time.monotonic()
                    row = self.sample()
                    if row is None:
                        self.event("adb didn't answer; reconnecting")
                        self.serial = None
                        while not self.serial:
                            time.sleep(3)
                            self.serial = self.find_headset()
                        self.event(f"back on {self.serial}")
                        continue
                    self.ctr_up = row.get("ctr") == "true"
                    w.writerow(row)
                    f.flush()
                    alive = bool(row.get("pid"))
                    if alive and not self.running:
                        self.running, self.gone = True, 0
                        self.event(f"Echo is running (pid {row['pid']})")
                        self.dump_before = self.newest_dump()
                    elif alive:
                        self.gone = 0
                    elif self.running:
                        self.gone += 1
                        if self.gone >= 2:
                            self.running = False
                            self.on_gone(row)
                    if alive and time.monotonic() - last_print > 30:
                        last_print = time.monotonic()
                        print(f"{row['time']}  Echo RSS {int(row.get('VmRSS') or 0) // 1024} MB, "
                              f"threads {row.get('Threads')}, cpu {row.get('cpu%', '?')}%, "
                              f"free {int(row.get('MemAvailable') or 0) // 1024} MB, "
                              f"{int(row.get('temp') or 0) / 1000:.0f} C ({row.get('tempzone')})", flush=True)
                    time.sleep(max(0.0, self.args.interval - (time.monotonic() - t0)))
            except KeyboardInterrupt:
                self.event("stopped")
            finally:
                for s in streams:
                    s.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--connect", help="a Wi-Fi adb address (ip:port); over Wi-Fi prefer --ssh")
    ap.add_argument("--ssh", help="watch over SSH instead of adb: steamos@<the Frame's IP>")
    ap.add_argument("--ssh-key", help="private key for --ssh (default ~/.ssh/echoframe_ed25519)")
    ap.add_argument("--interval", type=float, default=5, help="seconds between samples (default 5)")
    Watch(ap.parse_args()).run()


if __name__ == "__main__":
    main()
