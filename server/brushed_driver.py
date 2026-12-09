"""
brushed_driver.py — Brushed DC motor drivers for the MCC app (MOD Drv "Brushed" type)

First supported drive: Dimension Engineering Sabertooth 2x32 over its USB virtual
COM port, Plain Text Serial protocol ("M1: 205\\r\\n", "M2: get\\r\\n").

Mirrors stepper_driver.py / vfd_driver.py so the server treats all three drive
families the same way (config-driven, code-defined drive profiles, a manager that
owns controllers + background serial workers, in-memory snapshots for the acq
loop). The one structural difference: a Sabertooth carries TWO motor channels on
ONE serial port, so the serial port is owned by a *bus* object and each instance
(a named motor the expressions / widgets address) is a *channel* on a bus. Two
instances may share a port when they use different channels of the same drive;
one worker thread per bus serializes all I/O for both channels.

Speed is commanded in PERCENT of full output (-100..100, sign = direction).
"""
from __future__ import annotations

__version__ = "1.0.1"
__updated__ = "2026-12-09"  # 1.0.1: file names resolve through self.names (active job files, russ 12/9). 1.0.0: first cut (russ 11/30: 'put this into the main MVR system for assignment ... add Brushed ... deal with motor 1 or 2 on the same com port'). Sabertooth 2x32 plain-text over USB, shared-port bus with per-channel instances, software enable gate + max% clamp + slew, zero-on-connect / zero-on-stop (the Sabertooth has NO serial timeout by default: a set command persists forever), command-not-taken diagnostic (DIP mode / e-stop) from the duty readback.

import json
import queue as _queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

try:
    import serial  # pyserial
    HAVE_SERIAL = True
except Exception:  # pragma: no cover
    serial = None
    HAVE_SERIAL = False


class BrushedError(Exception):
    pass


class BrushedCommError(BrushedError):
    pass


# ---------------------------------------------------------------------------
#  Drive profiles (code-defined, chosen by drive_key) — like STEPPER_PROFILES
# ---------------------------------------------------------------------------
@dataclass
class BrushedProfile:
    key: str
    label: str
    channels: int = 2            # motor channels on one serial port
    full_scale: int = 2047       # raw command for 100 %
    default_baud: int = 9600     # ignored by USB CDC, kept for TTL serial use
    protocol: str = "sabertooth_text"
    notes: str = ""


SABERTOOTH_2X32 = BrushedProfile(
    key="sabertooth2x32",
    label="Sabertooth 2x32 (USB plain text)",
    channels=2, full_scale=2047, default_baud=9600,
    notes=("DIP for USB control: 1 ON, 2 OFF, 4 ON, 5 ON (USB commands). "
           "3 ON = power supply / OFF = battery. 6 ON = no e-stop; 6 OFF = A1/A2 at "
           "5 V enable M1/M2. Reads work in every mode; SET commands are ignored "
           "unless the board is in USB (or Serial) mode."))

BRUSHED_PROFILES = {SABERTOOTH_2X32.key: SABERTOOTH_2X32}   # drive_key -> profile


# ---------------------------------------------------------------------------
#  Motor config (library entry) — parallels StepperConfig
# ---------------------------------------------------------------------------
@dataclass
class BrushedConfig:
    name: str = "Brushed motor"
    max_pct: float = 100.0       # clamp on |speed| (percent of full output)
    slew_pct_s: float = 0.0      # software ramp (percent per second); 0 = step
    reverse: bool = False        # flip the sign so + = the machine's forward


def _config_from_cfg(d: dict) -> BrushedConfig:
    if not d:
        return BrushedConfig()
    return BrushedConfig(
        name=str(d.get("name", "Brushed motor")),
        max_pct=max(0.0, min(100.0, float(d.get("max_pct", 100.0)))),
        slew_pct_s=max(0.0, float(d.get("slew_pct_s", 0.0) or 0.0)),
        reverse=bool(d.get("reverse", False)),
    )


BRUSH_REPLY_TIMEOUT = 0.25   # s to wait for a plain-text reply line
BRUSH_RECONNECT_S = 2.0      # s between reconnect attempts after a comm loss
BRUSH_MISMATCH_S = 1.5       # s a non-zero command may read back as ~0 before we flag it
BRUSH_MISMATCH_PCT = 3.0     # |cmd - duty| beyond this (percent) counts as "not taken"

_BRUSH_CMD_ALIASES = {
    "RUN": "ENABLE", "DISABLE": "DISABLE", "PCT": "SPEED", "DUTY": "SPEED",
    "POWER": "SPEED", "PERCENT": "SPEED", "VELOCITY": "SPEED", "VEL": "SPEED",
}


# ---------------------------------------------------------------------------
#  Bus: one serial port, plain-text Sabertooth protocol, serialized by a lock
# ---------------------------------------------------------------------------
class SabertoothBus:
    """Owns the serial port of one Sabertooth 2x32 and speaks Plain Text Serial.
    Every transaction is serialized by _io_lock, so the bus worker and any direct
    caller (probe at build time) can never interleave on the wire."""

    def __init__(self, profile: BrushedProfile, port: str, baud: Optional[int] = None,
                 timeout: float = BRUSH_REPLY_TIMEOUT):
        self.profile = profile
        self.port = port
        self.baud = int(baud or profile.default_baud)
        self.timeout = float(timeout)
        self.log_io = False
        self._ser = None
        self._io_lock = threading.RLock()

    # -- connection -------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self._ser is not None

    def connect(self) -> bool:
        if not HAVE_SERIAL:
            raise BrushedCommError("pyserial not installed")
        with self._io_lock:
            self.disconnect()
            try:
                self._ser = serial.Serial(self.port, self.baud, timeout=self.timeout,
                                          write_timeout=1.0)
                time.sleep(0.05)
                try:
                    self._ser.reset_input_buffer()
                except Exception:
                    pass
                return True
            except Exception as e:
                self._ser = None
                raise BrushedCommError(f"open {self.port} failed: {e}")

    def disconnect(self):
        with self._io_lock:
            if self._ser is not None:
                try:
                    self._ser.close()
                except Exception:
                    pass
            self._ser = None

    # -- wire -------------------------------------------------------------
    def _send(self, line: str):
        if self._ser is None:
            raise BrushedCommError("port not open")
        try:
            self._ser.write((line + "\r\n").encode("ascii"))
            if self.log_io:
                print(f"[BRUSH {self.port}] TX {line}", flush=True)
        except Exception as e:
            raise BrushedCommError(f"write failed: {e}")

    def command(self, line: str):
        """Send a SET command (no reply expected)."""
        with self._io_lock:
            self._send(line)

    def query(self, line: str) -> str:
        """Send a GET command and return the reply line (stripped)."""
        with self._io_lock:
            if self._ser is None:
                raise BrushedCommError("port not open")
            try:
                self._ser.reset_input_buffer()
            except Exception:
                pass
            self._send(line)
            try:
                raw = self._ser.readline()
            except Exception as e:
                raise BrushedCommError(f"read failed: {e}")
            if not raw:
                raise BrushedCommError(f"no reply to '{line}'")
            txt = raw.decode("ascii", "replace").strip()
            if self.log_io:
                print(f"[BRUSH {self.port}] RX {txt}", flush=True)
            return txt

    @staticmethod
    def _num(reply: str, letter: str = "") -> float:
        """'M2: 205' -> 205 ; 'M1:B240' (letter 'B') -> 240."""
        if ":" not in reply:
            raise BrushedCommError(f"bad reply '{reply}'")
        body = reply.split(":", 1)[1].strip()
        if letter:
            if not body.upper().startswith(letter):
                raise BrushedCommError(f"bad reply '{reply}' (wanted {letter})")
            body = body[len(letter):]
        try:
            return float(body)
        except ValueError:
            raise BrushedCommError(f"bad reply '{reply}'")

    # -- Sabertooth plain-text commands -------------------------------------
    def set_motor(self, ch: int, raw: int):
        fs = self.profile.full_scale
        raw = max(-fs, min(fs, int(round(raw))))
        self.command(f"M{int(ch)}: {raw}")

    def get_duty(self, ch: int) -> float:
        return self._num(self.query(f"M{int(ch)}: get"))

    def get_battery_v(self) -> float:
        return self._num(self.query("M1: getb"), "B") / 10.0

    def get_current_a(self, ch: int) -> float:
        return self._num(self.query(f"M{int(ch)}: getc"), "C") / 10.0

    def get_temp_c(self, ch: int) -> float:
        return self._num(self.query(f"M{int(ch)}: gett"), "T")

    def probe(self) -> bool:
        """True if a Sabertooth answers a battery query on this port."""
        try:
            self.get_battery_v()
            return True
        except Exception:
            return False


# ---------------------------------------------------------------------------
#  Channel: one named motor (an instance) on a bus
# ---------------------------------------------------------------------------
class BrushedChannel:
    """One motor channel of a drive. Holds the software enable gate, the max%
    clamp, the reverse flag and the slew limiter; the bus worker calls service()
    every cycle to push the (ramped) output to the drive."""

    def __init__(self, name: str, bus: SabertoothBus, channel: int,
                 config: Optional[BrushedConfig] = None):
        self.name = name
        self.bus = bus
        self.channel = int(channel)
        self.config = config or BrushedConfig()
        self.enabled = False          # software gate: disabled = output held at 0
        self.target_pct = 0.0         # requested speed (already clamped)
        self.out_pct = 0.0            # ramped output actually commanded
        self._sent_raw: Optional[int] = None
        self._last_write_fault: Optional[str] = None
        self._mismatch_since: Optional[float] = None
        self._wq: "_queue.Queue" = _queue.Queue(maxsize=256)
        self._overflow = 0
        self._snapshot: dict = {}
        self._snap_lock = threading.Lock()
        self._slow: dict = {}         # last temp read (slow cadence)

    # -- queued API (called from the acq loop / REST; never touches serial) --
    def request_command(self, cmd: str, value: float) -> bool:
        try:
            self._wq.put_nowait(("c", str(cmd).upper(), float(value)))
            return True
        except _queue.Full:
            self._overflow += 1
            return False

    def request_write(self, token: str, value: float, save=False, verify=None) -> bool:
        try:
            self._wq.put_nowait(("w", str(token), float(value)))
            return True
        except _queue.Full:
            self._overflow += 1
            return False

    def snapshot(self) -> dict:
        with self._snap_lock:
            return dict(self._snapshot)

    # -- worker-side ---------------------------------------------------------
    def _raw_for(self, pct: float) -> int:
        fs = self.bus.profile.full_scale
        sign = -1.0 if self.config.reverse else 1.0
        return int(round(sign * pct / 100.0 * fs))

    def _apply(self, kind: str, a: str, b: float):
        if kind == "w":
            # raw plain-text destination write, e.g. token "R" -> "R2: value"
            # (ramp) or "Q" -> "Q2: value" (freewheel). Unknown tokens ignored.
            tok = a.strip().lstrip(".").upper()
            if tok in ("R", "RAMP"):
                self.bus.command(f"R{self.channel}: {int(round(b))}")
            elif tok in ("Q", "FREEWHEEL"):
                self.bus.command(f"Q{self.channel}: {int(round(b))}")
            return
        c = _BRUSH_CMD_ALIASES.get(a.strip().upper(), a.strip().upper())
        mx = self.config.max_pct
        if c == "ENABLE":
            if b >= 1.0:
                self.enabled = True
            else:
                self.enabled = False
                self.out_pct = 0.0      # disable drops the output NOW, no ramp
        elif c == "DISABLE":
            if b >= 1.0:
                self.enabled = False
                self.out_pct = 0.0
        elif c == "SPEED":
            self.target_pct = max(-mx, min(mx, float(b)))
        elif c == "RAW":
            pct = float(b) / float(self.bus.profile.full_scale) * 100.0
            self.target_pct = max(-mx, min(mx, pct))
        elif c == "STOP":
            # level-safe: an expression writing "BRUSH:x.STOP" = cond stops only
            # while cond is true -- the 1 -> 0 edge must NOT stop again.
            if b >= 1.0:
                self.target_pct = 0.0
                self.out_pct = 0.0      # stop is immediate, no ramp
        elif c == "SHUTDOWN":
            if b >= 1.0:
                self.bus.command(f"M{self.channel}: shutdown")
        elif c == "STARTUP":
            if b >= 1.0:
                self.bus.command(f"M{self.channel}: startup")
        else:
            raise BrushedError(f"unknown command '{a}'")

    def drain(self):
        while True:
            try:
                kind, a, b = self._wq.get_nowait()
            except _queue.Empty:
                return
            try:
                self._apply(kind, a, b)
                self._last_write_fault = None
            except Exception as e:
                self._last_write_fault = str(e)

    def service(self, dt: float, force: bool = False):
        """Ramp toward the gated target and send the output if it changed."""
        want = self.target_pct if self.enabled else 0.0
        slew = self.config.slew_pct_s
        if slew > 0.0 and self.enabled and want != self.out_pct:
            step = slew * max(dt, 0.0)
            delta = want - self.out_pct
            self.out_pct = want if abs(delta) <= step else self.out_pct + (step if delta > 0 else -step)
        else:
            self.out_pct = want
        raw = self._raw_for(self.out_pct)
        if force or raw != self._sent_raw:
            self.bus.set_motor(self.channel, raw)
            self._sent_raw = raw

    def zero(self):
        """Force the drive output to 0 right now (connect / stop / shutdown)."""
        self.target_pct = 0.0
        self.out_pct = 0.0
        self.enabled = False
        self.bus.set_motor(self.channel, 0)
        self._sent_raw = 0

    def poll(self, battery_v: Optional[float], slow: bool) -> dict:
        fs = float(self.bus.profile.full_scale)
        sign = -1.0 if self.config.reverse else 1.0
        duty_raw = self.bus.get_duty(self.channel)
        cur = self.bus.get_current_a(self.channel)
        if slow:
            try:
                self._slow["temp_c"] = self.bus.get_temp_c(self.channel)
            except Exception:
                pass
        duty_pct = sign * duty_raw / fs * 100.0
        # "command not taken": a non-zero command that keeps reading back ~0 means
        # the board is not obeying USB sets (wrong DIP mode, e-stop, shutdown).
        now = time.time()
        fault_text = ""
        if abs(self.out_pct) >= BRUSH_MISMATCH_PCT and abs(duty_pct - self.out_pct) > max(BRUSH_MISMATCH_PCT, 0.5 * abs(self.out_pct)):
            if self._mismatch_since is None:
                self._mismatch_since = now
            elif now - self._mismatch_since >= BRUSH_MISMATCH_S:
                fault_text = ("command not taken - check DIP (USB: 1 ON, 2 OFF, 4 ON, 5 ON) "
                              "and e-stop (6 OFF needs A%d at 5 V)" % self.channel)
        else:
            self._mismatch_since = None
        return {
            "ok": True,
            "channel": self.channel,
            "port": self.bus.port,
            "enabled": bool(self.enabled),
            "running": abs(duty_pct) >= 0.5,
            "target_pct": round(self.target_pct, 2),
            "cmd_pct": round(self.out_pct, 2),
            "duty_pct": round(duty_pct, 2),
            "duty_raw": duty_raw,
            "current_a": cur,
            "battery_v": battery_v,
            "temp_c": self._slow.get("temp_c"),
            "fault": bool(fault_text),
            "fault_text": fault_text,
            "write_fault": self._last_write_fault,
        }

    def publish(self, snap: dict):
        with self._snap_lock:
            prev = self._snapshot or {}
            for k, pv in prev.items():           # carry last-good across a missed read
                if k in ("ok", "error") or pv is None:
                    continue
                if snap.get(k) is None:
                    snap[k] = pv
            self._snapshot = snap


# ---------------------------------------------------------------------------
#  Bus worker: one thread per serial port, serves every channel on it
# ---------------------------------------------------------------------------
class BrushedBusWorker:
    def __init__(self, bus: SabertoothBus, channels: List[BrushedChannel],
                 poll_period: float = 0.1):
        self.bus = bus
        self.channels = list(channels)
        self.poll_period = max(0.02, float(poll_period))
        self._stop = threading.Event()
        self._thread = None
        self._cycle = 0
        self._battery_v: Optional[float] = None
        self._last_t = None
        self._down_since: Optional[float] = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"brushed-bus-{self.bus.port}", daemon=True)
        self._thread.start()

    def stop(self, join_timeout: float = 2.0):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=join_timeout)
        # SAFETY: the Sabertooth keeps its last command forever (no serial timeout
        # by default) -- never leave a motor running behind a stopped worker.
        for ch in self.channels:
            try:
                ch.zero()
            except Exception:
                pass

    def _fail(self, err: str):
        for ch in self.channels:
            ch.publish({"ok": False, "error": err, "channel": ch.channel,
                        "port": self.bus.port, "enabled": bool(ch.enabled),
                        "write_fault": ch._last_write_fault})

    def _run(self):
        while not self._stop.is_set():
            t0 = time.time()
            dt = (t0 - self._last_t) if self._last_t else self.poll_period
            self._last_t = t0
            try:
                if not self.bus.connected:
                    # comm was lost: retry the port, then RE-ASSERT every output so
                    # the drive and our state agree again.
                    if self._down_since and (t0 - self._down_since) < BRUSH_RECONNECT_S:
                        raise BrushedCommError("port down")
                    self._down_since = t0
                    self.bus.connect()
                    for ch in self.channels:
                        ch.drain()
                        ch.service(dt, force=True)
                    self._down_since = None
                self._cycle += 1
                slow = (self._cycle % 10) == 1
                if slow:
                    try:
                        self._battery_v = self.bus.get_battery_v()
                    except Exception:
                        pass
                for ch in self.channels:
                    ch.drain()                    # commands first -> responsive
                    ch.service(dt)
                    ch.publish(ch.poll(self._battery_v, slow))
            except Exception as e:
                self._fail(str(e))
                if self.bus.connected and isinstance(e, BrushedCommError) and "no reply" not in str(e):
                    self.bus.disconnect()         # hard I/O error -> reopen next pass
                    self._down_since = time.time()
            rem = self.poll_period - (time.time() - t0)
            if rem > 0:
                self._stop.wait(rem)


class _InstanceHandle:
    """Per-instance facade stored in BrushedManager.workers[name] so server code
    written for the VFD/stepper managers (`name in mgr.workers`, .snapshot())
    works unchanged even though several instances share one bus worker."""

    def __init__(self, channel: BrushedChannel, bus_worker: BrushedBusWorker):
        self.channel = channel
        self.bus_worker = bus_worker

    def request_command(self, cmd: str, value: float) -> bool:
        return self.channel.request_command(cmd, value)

    def request_write(self, token: str, value: float, save=False, verify=None) -> bool:
        return self.channel.request_write(token, value, save=save, verify=verify)

    def snapshot(self) -> dict:
        return self.channel.snapshot()


# ---------------------------------------------------------------------------
#  Manager — mirrors StepperManager, plus port sharing
# ---------------------------------------------------------------------------
class BrushedManager:
    """Loads brushed_motors.json / brushed_instances.json and owns one
    SabertoothBus per serial port plus one BrushedChannel per included instance
    (keyed by instance name). Instances on the same port must use the same drive
    model and different channels."""

    def __init__(self, cfg_dir, names=None):
        self.cfg_dir = Path(cfg_dir)
        self.names: dict = dict(names or {})   # legacy file name -> active job file name
        self.configs: dict = {}        # key -> motor config dict
        self.instances: list = []
        self.buses: Dict[str, SabertoothBus] = {}       # port -> bus
        self.controllers: Dict[str, BrushedChannel] = {}  # name -> channel
        self.workers: Dict[str, _InstanceHandle] = {}     # name -> facade
        self._bus_workers: Dict[str, BrushedBusWorker] = {}

    def load_files(self):
        def _read(name, default):
            p = self.cfg_dir / self.names.get(name, name)
            if not p.exists():
                return default
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return default
        cfgs = _read("brushed_motors.json", {"configs": []})
        inst = _read("brushed_instances.json", {"instances": []})
        self.configs = {x["key"]: x for x in cfgs.get("configs", []) if "key" in x}
        self.instances = inst.get("instances", [])

    def disconnect_all(self):
        self.stop_workers()
        for ch in self.controllers.values():     # no worker was running: still zero
            try:
                if ch.bus.connected:
                    ch.zero()
            except Exception:
                pass
        for b in self.buses.values():
            try:
                b.disconnect()
            except Exception:
                pass
        self.buses = {}
        self.controllers = {}

    def build(self, connect: bool = True, do_setup: bool = True):
        """(Re)build buses + channels from the included instances.
        Returns list of (name, ok, error)."""
        self.disconnect_all()
        results = []
        used = {}        # port -> {channel: name}
        port_drive = {}  # port -> drive_key
        port_err = {}    # port -> connect error (reported for every instance on it)
        for inst in self.instances:
            if not inst.get("include"):
                continue
            name = inst.get("name", "Brushed")
            port = inst.get("port", "COM1")
            dkey = (inst.get("drive_key") or "").lower()
            try:
                profile = BRUSHED_PROFILES.get(dkey)
                if profile is None:
                    raise BrushedError(f"drive_key '{inst.get('drive_key')}' not found")
                ch_no = int(inst.get("channel", 1) or 1)
                if not (1 <= ch_no <= profile.channels):
                    raise BrushedError(f"channel {ch_no} out of range (1..{profile.channels})")
                if name in self.controllers:
                    raise BrushedError(f"duplicate instance name '{name}'")
                if port in port_drive and port_drive[port] != dkey:
                    raise BrushedError(f"port {port} already used by a different drive model")
                if ch_no in used.get(port, {}):
                    raise BrushedError(f"{port} motor {ch_no} already used by '{used[port][ch_no]}'")
                if port in port_err:
                    raise BrushedError(port_err[port])
                bus = self.buses.get(port)
                if bus is None:
                    bus = SabertoothBus(profile, port, baud=inst.get("baud"))
                    bus.log_io = bool(inst.get("io_log", False))
                    if connect:
                        try:
                            bus.connect()
                            if not bus.probe():
                                bus.disconnect()
                                raise BrushedCommError(f"no reply from drive on {port}")
                        except Exception as ce:
                            port_err[port] = str(ce)
                            print("[BRUSH %s] connect FAILED on %s: %s" % (name, port, ce), flush=True)
                            raise
                        print("[BRUSH %s] CONNECTED %s on %s -- drive answered"
                              % (name, profile.label, port), flush=True)
                    self.buses[port] = bus
                    port_drive[port] = dkey
                elif inst.get("io_log"):
                    bus.log_io = True
                config = _config_from_cfg(self.configs.get(inst.get("config_key"), {}))
                ch = BrushedChannel(name, bus, ch_no, config)
                if connect and do_setup:
                    # Known state: the board may still hold a command from a previous
                    # server run (no serial timeout) -> start every channel at 0.
                    try:
                        ch.zero()
                    except Exception as ze:
                        print("[BRUSH %s] zero-on-connect warning: %s" % (name, ze), flush=True)
                used.setdefault(port, {})[ch_no] = name
                self.controllers[name] = ch
                results.append((name, True, None))
            except Exception as e:
                results.append((name, False, str(e)))
        return results

    def get(self, name):
        return self.controllers.get(name)

    def start_workers(self, poll_period: float = 0.1):
        self.stop_workers()
        by_port: Dict[str, List[BrushedChannel]] = {}
        for ch in self.controllers.values():
            by_port.setdefault(ch.bus.port, []).append(ch)
        for port, chans in by_port.items():
            rates = []
            for ch in chans:
                inst = next((i for i in self.instances if i.get("name") == ch.name), {})
                pr = inst.get("poll_rate_ms", None)
                if pr is not None:
                    rates.append(float(pr) / 1000.0)
            period = min(rates) if rates else poll_period
            bw = BrushedBusWorker(self.buses[port], chans, poll_period=period)
            self._bus_workers[port] = bw
            for ch in chans:
                self.workers[ch.name] = _InstanceHandle(ch, bw)
            bw.start()

    def stop_workers(self):
        for bw in self._bus_workers.values():
            try:
                bw.stop()
            except Exception:
                pass
        self._bus_workers = {}
        self.workers = {}

    def set_watch_all(self, tokens_by_drive: dict):
        return   # no pollable parameter table on this drive family

    def request_command(self, name: str, cmd: str, value: float) -> bool:
        w = self.workers.get(name)
        return w.request_command(cmd, value) if w else False

    def request_write(self, name: str, token: str, value: float,
                      save=False, verify=None) -> bool:
        w = self.workers.get(name)
        return w.request_write(token, value, save=save, verify=verify) if w else False

    def snapshot_all(self) -> dict:
        return {name: w.snapshot() for name, w in self.workers.items()}
