"""Second-audit regressions: fan safety net, cleanup order, real-profile tracking,
instantaneous power source, busctl --auto-start=no, kernel-rejection fallback,
JSON robustness, fan loss after driver reload."""
import json
import os
import socket
import threading
import time
import types
from pathlib import Path

import pytest

from conftest import BASE_REL, build_fake_sysfs, read, wait_for
from test_fancurve import FakeSensors, SmiRecorder, curve, make_engine
from test_ppd_gpu import FakeSystem

NITRO = BASE_REL + "/nitro_sense"
FAN = NITRO + "/fan_speed"
PP = "sys/firmware/acpi/platform_profile"
CHOICES = "low-power quiet balanced balanced-performance performance"


@pytest.fixture
def m(root, damx):
    build_fake_sysfs(root, choices=CHOICES)
    mgr = damx.DAMXManager()
    yield mgr
    mgr.stop_profile_watch()
    mgr.curve_engine.stop()
    mgr.ppd_sync.stop()


# ------------------------------------------------------------- 1a. --reset-fans
@pytest.mark.parametrize("group", ["nitro_sense", "predator_sense"])
def test_reset_fans_writes_auto(root, damx, group, capsys):
    build_fake_sysfs(root, group=group, files={"fan_speed": "30,40\n"})
    assert damx.reset_fans() == 0
    assert read(root, f"{BASE_REL}/{group}/fan_speed") == "0,0\n"
    assert "wrote 0,0" in capsys.readouterr().err


def test_reset_fans_nothing_found(root, damx, capsys):
    build_fake_sysfs(root, module_loaded=False)
    assert damx.reset_fans() == 0
    assert "no fan_speed attribute found" in capsys.readouterr().err


def test_reset_fans_cli_skips_daemon_entirely(root, damx, monkeypatch):
    """Parsed before the root check; never creates a daemon, socket, PID file or thread."""
    build_fake_sysfs(root, files={"fan_speed": "100,100\n"})
    Path(damx.SOCKET_PATH).write_text("live daemon socket")
    Path(damx.PID_FILE).write_text("4242")

    class NoDaemon:
        def __init__(self, *a, **k):
            raise AssertionError("--reset-fans must not construct the daemon")
    monkeypatch.setattr(damx, "DAMXDaemon", NoDaemon)
    monkeypatch.setattr(damx.sys, "argv", ["DAMX-Daemon", "--reset-fans"])
    monkeypatch.setattr(os, "geteuid", lambda: 1000)   # root check comes later
    threads = threading.active_count()
    with pytest.raises(SystemExit) as e:
        damx.main()
    assert e.value.code == 0
    assert read(root, FAN) == "0,0\n"
    assert Path(damx.SOCKET_PATH).read_text() == "live daemon socket"
    assert Path(damx.PID_FILE).read_text() == "4242"
    assert threading.active_count() == threads


def test_reset_fans_write_error_still_exits_zero(root, damx, monkeypatch):
    build_fake_sysfs(root)
    os.remove(Path(root, FAN))
    os.mkdir(Path(root, FAN))           # unwritable "attribute"
    monkeypatch.setattr(damx.sys, "argv", ["DAMX-Daemon", "--reset-fans"])
    with pytest.raises(SystemExit) as e:
        damx.main()
    assert e.value.code == 0


# ------------------------------------------------------------- 1b. start-up safety net
def test_startup_resets_unmanaged_non_auto_fans(m, root):
    Path(root, FAN).write_text("30,30\n")
    m.restore_state("start")
    assert m.ensure_unmanaged_fans_auto() is True
    assert read(root, FAN) == "0,0\n"


def test_startup_reset_when_restore_disabled(root, damx, pers):
    build_fake_sysfs(root, files={"fan_speed": "100,100\n", "version": "x\n"})
    p = Path(root, "var/lib/damx/state.json")
    p.parent.mkdir(parents=True)
    st = pers.default_state()
    st["restore_on_start"] = False
    st["ac"]["fan_mode"] = "max"
    p.write_text(json.dumps(st))
    mgr = damx.DAMXManager()
    mgr.restore_state("start")
    assert mgr.ensure_unmanaged_fans_auto() is True
    assert read(root, FAN) == "0,0\n"


def test_startup_keeps_restored_fan_mode(root, damx, pers):
    build_fake_sysfs(root, files={"fan_speed": "0,0\n"})
    p = Path(root, "var/lib/damx/state.json")
    p.parent.mkdir(parents=True)
    st = pers.default_state()
    st["ac"].update(fan_mode="manual", fan_manual=[30, 40])
    p.write_text(json.dumps(st))
    mgr = damx.DAMXManager()
    mgr.restore_state("start")
    assert mgr.ensure_unmanaged_fans_auto() is False
    assert read(root, FAN) == "30,40\n"


def test_daemon_start_resets_leftover_fans(root, damx, monkeypatch):
    build_fake_sysfs(root, files={"fan_speed": "45,45\n"})
    registered = {}
    monkeypatch.setattr(damx, "signal", types.SimpleNamespace(
        signal=lambda s, h: registered.__setitem__(s, h), SIGTERM=15, SIGINT=2, SIGHUP=1))
    d = damx.DAMXDaemon()
    assert d.setup()
    t = threading.Thread(target=d.run, daemon=True)
    t.start()
    assert wait_for(lambda: len(registered) == 3)
    assert wait_for(lambda: read(root, FAN) == "0,0\n")
    registered[15](15, None)
    t.join(5)


# ------------------------------------------------------------- 1c. engine thread death
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_engine_thread_death_writes_auto(fc, monkeypatch):
    eng, writes = make_engine(fc, FakeSensors(cpu=60, gpu=60))

    def boom(*a, **k):
        raise SystemError("unexpected")
    monkeypatch.setattr(eng, "step", boom)
    eng.start(curve(interval=1))
    assert wait_for(lambda: writes == [(0, 0)])
    assert wait_for(lambda: not eng.active)


def test_engine_clean_stop_does_not_write_auto(fc):
    eng, writes = make_engine(fc, FakeSensors(cpu=60, gpu=60))
    eng.start(curve(interval=1))
    assert wait_for(lambda: writes == [(60, 60)])
    eng.stop()
    time.sleep(0.1)
    assert writes == [(60, 60)]


# ------------------------------------------------------------- 1d. GPU read watchdog
class HangingSensors(FakeSensors):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.hang = threading.Event()
        self.release = threading.Event()

    def gpu_temp(self):
        self.gpu_calls += 1
        if self.hang.is_set():
            self.release.wait(10)
        return self.gpu, False


def test_hung_gpu_read_does_not_freeze_engine(fc):
    s = HangingSensors(cpu=50, gpu=70)
    eng, writes = make_engine(fc, s)
    eng.gpu_read_deadline = 0.2
    eng.step(now=0)
    assert writes == [(40, 80)]
    s.hang.set()
    t0 = time.monotonic()
    eng.step(now=2)
    assert time.monotonic() - t0 < 1.0, "engine blocked on the GPU read"
    assert eng.last["gpu_temp"] is None
    assert eng.last["gpu_percent"] == 80          # max(cpu 40 %, last GPU 80 %)
    calls = s.gpu_calls
    t0 = time.monotonic()
    eng.step(now=4)                                # stuck read still pending: no new read
    assert time.monotonic() - t0 < 0.1 and s.gpu_calls == calls
    s.release.set()
    s.hang.clear()
    time.sleep(0.05)
    eng.step(now=6)
    assert eng.last["gpu_temp"] == 70


def test_gpu_read_failure_awake_uses_max_of_cpu_and_last(fc):
    s = FakeSensors(cpu=50, gpu=70)
    eng, writes = make_engine(fc, s)
    eng.step(now=0)
    s.gpu = None                                   # awake but unreadable
    eng.step(now=2)
    assert eng.last["gpu_percent"] == 80
    s.asleep = True                                # asleep: follows the CPU curve
    eng.step(now=4)
    assert eng.last["gpu_percent"] == 40


def test_nvidia_smi_runs_with_c_locale(root, fc, gp, monkeypatch):
    d = Path(root, "sys/bus/pci/devices/0000:01:00.0")
    (d / "power").mkdir(parents=True)
    (d / "vendor").write_text("0x10de\n")
    (d / "class").write_text("0x030000\n")
    (d / "power/runtime_status").write_text("active\n")
    rec = SmiRecorder()
    monkeypatch.setattr(fc, "subprocess", rec)
    monkeypatch.setattr(fc, "shutil", types.SimpleNamespace(which=lambda n: "/usr/bin/nvidia-smi"))
    fc.TempSensors().gpu_temp()
    assert rec.calls[0][1]["env"]["LC_ALL"] == "C"
    rec2 = SmiRecorder(out="Default Power Limit : 50.00 W\nMax Power Limit : 65.00 W\n")
    monkeypatch.setattr(gp, "subprocess", rec2)
    monkeypatch.setattr(gp, "shutil", types.SimpleNamespace(which=lambda n: "/usr/bin/nvidia-smi"))
    store = types.SimpleNamespace(gpu_power_limits=lambda: {}, set_gpu_power_limits=lambda a, b: True)
    gp.GpuPowerInfo(store)._maybe_read_limits("active")
    assert rec2.calls[0][1]["env"]["LC_ALL"] == "C"


# ------------------------------------------------------------- 2. cleanup order
def test_cleanup_hands_fans_back_first(root, damx):
    build_fake_sysfs(root)
    d = damx.DAMXDaemon()
    assert d.setup()
    order = []
    d.server = types.SimpleNamespace(stop=lambda: order.append("server"))
    d.power_monitor = types.SimpleNamespace(stop_monitoring=lambda: order.append("power"))
    real_shutdown = d.manager.shutdown_fans
    d.manager.shutdown_fans = lambda: (order.append("fans"), real_shutdown())
    d.manager.ppd_sync.stop = lambda: order.append("ppd")
    d.cleanup()
    assert order[0] == "fans" and set(order) == {"fans", "server", "power", "ppd"}


def test_no_fan_writes_after_shutdown(m, root):
    assert m.set_fan_mode("manual", 30, 30)
    m.shutdown_fans()
    assert m.set_fan_mode("max") is False
    assert m.set_fan_speed(50, 50) is False
    assert m.set_thermal_profile("low-power")
    assert read(root, FAN) == "30,30\n"           # nothing re-applied after shutdown


# ------------------------------------------------------------- 3. real profile drives the pause
def test_external_quiet_pauses_and_resumes(m, root, fc):
    assert m.set_fan_mode("manual", 30, 40)
    assert m.check_profile_change() is False      # nothing external yet
    Path(root, PP).write_text("quiet\n")          # e.g. hotkey; driver resets fans
    Path(root, FAN).write_text("0,0\n")
    assert m.fan_control_paused is True           # derived from the real profile at once
    assert m.check_profile_change() is True
    s = m.get_all_settings()
    assert s["fan_control_paused"] is True and s["fan_mode"] == "auto"
    Path(root, PP).write_text("balanced\n")
    assert m.fan_control_paused is False
    assert m.check_profile_change() is True
    assert read(root, FAN) == "30,40\n"


def test_own_profile_change_not_external(m):
    assert m.set_thermal_profile("low-power")
    assert m.check_profile_change() is False


def test_engine_never_writes_in_quiet_before_watch_runs(m, root, fc):
    m.curve_engine.sensors = FakeSensors(cpu=60, gpu=60)
    m.state.set_curve(fc.validate_curve(curve(interval=1)))
    assert m.set_fan_mode("curve")
    assert wait_for(lambda: read(root, FAN) == "60,60\n")
    Path(root, PP).write_text("quiet\n")
    Path(root, FAN).write_text("0,0\n")
    m.curve_engine.request_reassert()
    time.sleep(1.3)
    assert read(root, FAN) == "0,0\n"


def test_profile_watch_thread_handles_external_change(m, root):
    assert m.set_fan_mode("max")
    m.start_profile_watch(interval=0.05)
    Path(root, PP).write_text("quiet\n")
    assert wait_for(lambda: not m.curve_engine.active and m._pause_applied)
    Path(root, FAN).write_text("0,0\n")
    Path(root, PP).write_text("balanced-performance\n")
    assert wait_for(lambda: read(root, FAN) == "100,100\n")
    m.stop_profile_watch()
    assert not m._profile_watch_thread.is_alive()


def test_external_change_notifies_ppd(m, root, pps, gp, monkeypatch, fake_sp):
    fs = FakeSystem()
    monkeypatch.setattr(pps, "subprocess", fs)
    m.ppd_sync.detect()
    Path(root, PP).write_text("low-power\n")
    assert m.check_profile_change()
    assert m.ppd_sync.drain()
    assert fs.active == "power-saver"


# ------------------------------------------------------------- 4. instantaneous power source
def test_user_change_persisted_under_instant_source(m, root, damx, psd):
    det = psd.PowerSourceDetector(m)
    m.power_monitor = det
    det.current_source = True                     # debounced: still AC
    Path(root, "sys/class/power_supply/ACAD/online").write_text("0\n")   # unplugged just now
    srv = damx.DaemonServer(m)
    assert srv.process_command("set_thermal_profile", {"profile": "low-power"})["success"]
    assert m.state.source("battery")["thermal_profile"] == "low-power"
    assert m.state.source("ac")["thermal_profile"] is None


# ------------------------------------------------------------- 5. busctl --auto-start=no
def test_busctl_never_auto_starts_ppd(m, pps, gp, monkeypatch, fake_sp):
    fs = FakeSystem()
    monkeypatch.setattr(pps, "subprocess", fs)
    m.ppd_sync.detect()
    m.ppd_sync.on_acer_profile("low-power")
    assert m.ppd_sync.drain()
    m.ppd_sync.poll()
    busctl = [c for c, _ in fs.calls if os.path.basename(c[0]) == "busctl"]
    assert busctl and all(c[1:3] == ["--system", "--auto-start=no"] for c in busctl)
    assert {c[3] for c in busctl} >= {"get-property", "set-property"}


# ------------------------------------------------------------- 6. kernel rejects the mapped profile
def test_ppd_mapping_walks_fallback_when_kernel_rejects(m, root, pps, gp, monkeypatch, fake_sp):
    fs = FakeSystem()
    monkeypatch.setattr(pps, "subprocess", fs)
    m.ppd_sync.detect()
    real = m.set_thermal_profile

    def kernel(profile):
        if profile in ("balanced-performance",):
            m._set_last_error("Operation not supported (EOPNOTSUPP)")
            return False
        return real(profile)
    monkeypatch.setattr(m, "set_thermal_profile", kernel)
    m.ppd_sync.on_ppd_profile("performance", now=1)       # ac: performance -> balanced-performance
    assert read(root, PP).strip() == "balanced"
    assert m.state.source("ac")["thermal_profile"] == "balanced"


# ------------------------------------------------------------- 7. JSON robustness
@pytest.fixture
def server(m, damx):
    srv = damx.DaemonServer(m)
    t = threading.Thread(target=srv.start, daemon=True)
    t.start()
    assert wait_for(lambda: srv.running and os.path.exists(damx.SOCKET_PATH))
    yield srv
    srv.stop()
    t.join(3)


def _rpc_raw(s, payload):
    s.sendall(payload)
    buf = b""
    while not buf.endswith(b"\n"):
        chunk = s.recv(65536)
        if not chunk:
            break
        buf += chunk
    return json.loads(buf)


@pytest.mark.parametrize("newline", [True, False])
def test_deeply_nested_json_rejected(server, damx, newline):
    payload = b"[" * 30000 + b"]" * 30000 + (b"\n" if newline else b"")
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(5)
        s.connect(damx.SOCKET_PATH)
        assert _rpc_raw(s, payload) == {"success": False, "error": "Invalid JSON format"}
        assert _rpc_raw(s, b'{"command":"ping"}\n')["success"]


def test_unexpected_exception_does_not_kill_connection(server, damx, monkeypatch):
    real = server._handle_message
    calls = []

    def flaky(sock, obj, peer):
        calls.append(1)
        if len(calls) == 1:
            raise KeyError("boom")
        return real(sock, obj, peer)
    monkeypatch.setattr(server, "_handle_message", flaky)
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(5)
        s.connect(damx.SOCKET_PATH)
        r = _rpc_raw(s, b'{"command":"ping"}\n')
        assert r == {"success": False, "error": "Internal error while processing the request"}
        assert _rpc_raw(s, b'{"command":"ping"}\n')["data"]["pong"] is True


# ------------------------------------------------------------- 8. fan_speed lost after reload
def test_reload_without_fan_speed_stops_engine(m, root, fc, fake_sp, caplog):
    m.curve_engine.sensors = FakeSensors(cpu=60, gpu=60)
    m.state.set_curve(fc.validate_curve(curve(interval=1)))
    assert m.set_fan_mode("curve")
    assert wait_for(lambda: read(root, FAN) == "60,60\n")
    orig = fake_sp.run

    def run(cmd, *a, **kw):
        if os.path.basename(cmd[0]) == "modprobe":
            os.remove(Path(root, FAN))             # reloaded driver lacks fan_speed
        return orig(cmd, *a, **kw)
    fake_sp.run = run
    m.reload_driver_and_redetect(("enable_all=1",))
    assert not m.curve_engine.active
    assert m.get_fan_mode() == "unknown"
    assert m.get_all_settings()["fan_mode"] == "unknown"
    caplog.clear()
    assert m._engine_write(50, 50, threading.Event()) is False
    time.sleep(1.2)
    assert not [r for r in caplog.records if "Failed to write" in r.getMessage()]


def test_monitor_pipe_closed_on_restart(m, pps, gp, monkeypatch, fake_sp):
    from test_ppd_gpu import FakeProc
    fs = FakeSystem()
    monkeypatch.setattr(pps, "subprocess", fs)
    procs = []
    fs.popen = lambda cmd: procs.append(FakeProc(b"{broken\n", close=False)) or procs[-1]
    m.ppd_sync.step(now=0, pump_timeout=1)
    assert procs[0].stdout.closed                 # killed after the parse problem
    fs.popen = lambda cmd: procs.append(FakeProc(rc=1)) or procs[-1]
    m.ppd_sync.step(now=10, pump_timeout=1)       # dies on its own
    assert procs[1].stdout.closed
