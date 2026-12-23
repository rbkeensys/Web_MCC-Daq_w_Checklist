# server/server.py
# Python 3.10+

import asyncio, json, math, time, os, sys

# ----------------------------- crash dump hook ----------------------------
# Installed as the very FIRST thing so module-import-time crashes don't
# silently kill a frozen PyInstaller EXE. Without this, any exception that
# escapes the main script (including one raised by an `import x` line near
# the top of this file) causes the bootloader to close the console window
# without giving the user a chance to read the error message.
#
# The hook does three things:
#   1. Writes the traceback to mcc_startup.log next to the EXE.
#   2. Writes the traceback to sys.__stderr__ (the original stderr).
#   3. If running as a frozen EXE, calls input() so the console window
#      stays open until the user reads the error.
def _crash_excepthook(exc_type, exc_value, exc_tb):
    import traceback as _tb
    try:
        # Use original stderr in case anything has been redirected.
        target = sys.__stderr__ or sys.stderr
        if target is not None:
            target.write("\n========== MCC-Hub unhandled exception ==========\n")
            _tb.print_exception(exc_type, exc_value, exc_tb, file=target)
            target.write("=================================================\n")
            try: target.flush()
            except Exception: pass
    except Exception:
        pass
    try:
        with open("mcc_startup.log", "a", encoding="utf-8") as f:
            f.write("\n========== MCC-Hub unhandled exception ==========\n")
            _tb.print_exception(exc_type, exc_value, exc_tb, file=f)
            f.write("=================================================\n")
    except Exception:
        pass
    # Pause in frozen mode so the user can read the error.
    if getattr(sys, 'frozen', False):
        try:
            tgt = sys.__stdout__ or sys.stdout
            if tgt is not None:
                tgt.write("\n[ Crash — Press Enter to close (see mcc_startup.log) ]\n")
                tgt.flush()
            try:
                input()
            except EOFError:
                pass
        except Exception:
            pass

sys.excepthook = _crash_excepthook

# ------------------- Windows proactor noise suppression -------------------
# On Windows, asyncio Proactor transports raise
#     ConnectionResetError: [WinError 10054]
# inside _call_connection_lost whenever a peer (a browser tab) drops its
# TCP connection abruptly: page refresh, tab close, machine sleep. The
# connection is already dead and fully cleaned up; the exception fires in
# a loop callback where no application code can catch it, so asyncio
# prints a traceback to stderr. One per refresh, pure noise -- and since
# the console fd-capture mirrors stderr into the browser console widget,
# it pollutes that too. We wrap that ONE callback and swallow ONLY
# ConnectionResetError; every other exception still surfaces normally.
if sys.platform == "win32":
    try:
        from asyncio.proactor_events import _ProactorBasePipeTransport
        _orig_call_connection_lost = _ProactorBasePipeTransport._call_connection_lost

        def _quiet_call_connection_lost(self, exc):
            try:
                _orig_call_connection_lost(self, exc)
            except ConnectionResetError:
                pass   # peer already gone -- nothing to do, nothing to report

        _ProactorBasePipeTransport._call_connection_lost = _quiet_call_connection_lost
    except Exception:
        pass   # internals moved in some future Python -- noise returns, harmless


from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from mcc_bridge import MCCBridge, AIFrame
from mcc_bridge import BRIDGE_VERSION, HAVE_MCCULW, HAVE_ULDAQ
from pid_core import PIDManager
from filters import OnePoleLPFBank
from logger import SessionLogger
from app_models import (
    AppConfig, get_all_analogs, get_all_digital_outputs,
    get_all_analog_outputs, get_all_thermocouples, get_all_counters,
    migrate_config_to_board_centric, migrate_counters_to_ctr, pad_board_channels,
    PIDFile, ScriptFile, MotorFile, default_config
)
from motor_controller import MotorManager, list_serial_ports
try:
    from vfd_driver import VFDManager
    _HAVE_VFD = True
except Exception as _vfd_err:
    VFDManager = None
    _HAVE_VFD = False
    print(f"[MCC-Hub] vfd_driver unavailable: {_vfd_err}")
from logic_elements import LEManager
from math_ops import MathOpManager, MathOpFile
from app_models import LEFile, LogicElementCfg
from expr_manager import ExpressionManager
from expr_engine import global_vars as expr_global_vars
import logging, os, math

# Version tracking - all in one place
__version__ = "2.13.56"

__updated__ = "2026-12-23"  # 2.13.56: ENGINE DOs RE-ASSERTED EVERY 2 s (russ 12/23 'I can see mist (DO7) is being triggered, the indicator on the ui is not showing it operating' -- the mist relay sat ON for the whole run while the engine commanded OFF): expression DO writes were on-change only, so any write that bypassed the engine cache (UI DO button / script step / API) or a pin that lost its latch was never corrected. Every DO_REASSERT_S the cache is cleared so each engine-written toggle DO is re-sent with its commanded value (PWM channels already re-write every period). A manual DO button on an engine-owned channel now lasts at most 2 s -- use the expression's release switch (e.g. mistManual <= -1.5) to hand a channel to a button. 2.13.55: CITRIC MEMORY + OUTPUT RE-SEND (russ 12/22): static.citricIn (cleaner may be in the system) persists in config/citricState.json and is re-stamped before every tick, so an interrupted clean survives a restart/recompile; the expressions clear it through citricClr, the operator through POST /api/clean/citric (drained by hand). DO on-change cache is dropped when mcc.do_gen moves (E-1608 reconnected / safe-init). Prev 2.13.54: HARDWARE HEALTH (russ 12/18: a start ran with the VFD serial link dead, then a power cycle came up with the E-1608/E-TC network down -- "hard do not run conditions ... a pop-up ... or restart the interfaces ... periodically checking when running"): GET /api/hw/health (DAQs, VFD serial links, gear-pump drives, Pico, radar -> ok + plain-language problems[]), POST /api/hw/reconnect (drop + rediscover failing DAQ handles, reopen dead VFD ports, then report), statics daqOK/daqWho stamped every tick for the Interlocks start hold / daqLinkErr trip, /api/diag hw_ok. Pairs with mcc_bridge 2.7.0 (read health + dead-handle drop -> auto rediscovery) and vfd_driver 1.3.0 (no stale carry-forward on a dead link, serial reopen every 5 s). 2.13.53: 2.13.53: AUTO-RESTART = FULL STOP -> RUN (russ 12/11 pm 'make auto restarts do a full stop and run'): an expression setting static.sysRestartReq=1 drops buttonVars.runSystem to 0, waits until the engine is back in IDLE (static runSystem 0, mvrPhase 0, >= 1 s), then presses Run again -- the full start sequence (cold-start temperature checks, purge/prime, warm-up). A Stop POSTed by anyone in between, or shutdown/emptying, cancels the pending Run; gives up after 20 s. 2.13.52: DEMIST TOTAL (russ 12/11 'keep a total of demist accumulation integrated from the demist flow meter ... a dialog in the main menu to say we have emptied the 5 gallon demist canister ... a popup warning when we get close to 5 gallons ... offboard dump ... watch the total demisted and reset when desired'): static demistTotalL (integrated by the GearPumps expression) persists in demistTotal.json with the machine-totals drop guard (a statics reset restores it); the canister settings demistCanEn/demistCanL/demistCanWarnL live there too and are pushed back after any statics reset. GET /api/demist, POST /api/demist/settings, POST /api/demist/reset (logs the emptied volume to a history list). NORMAL-STOP HOOK: an expression setting static.sysStopReq=1 drops buttonVars.runSystem to 0 (= a Stop press) and clears the request -- used by the output-tank-full switch ('not really an error but a nominal stop condition'). 2.13.51: JOB EXPORT/IMPORT + RUN IN (russ 12/9 'when I click save as for the job it doesn't bring up a file dialog ... add export and import' / 'Run In:MCC_WEB_UNI ... just the directory above config'): GET /api/active_files/export_job[?job=] = one bundle file (sheet + every file's content) for the PC; POST /api/active_files/import_job {bundle, job, overwrite} writes it back into config (renamed for the new job name, never over a file the running job uses, 409 + list before replacing anything else) and records the sheet; GET /api/active_files adds runIn (app folder name). 2.13.50: JOB SHEETS (russ 12/9 'I switched a lot to not_used and it just comes back turned on ... Save as ... save under the current job name'): save_job now writes job_<NAME>.json recording every role's file or null = NOT USED, and only COPIES a role's file to <stem>_<NAME>.json when it is a shared fixed-name file or another job's file (custom names like motor_mixer.json are kept as-is); saving over an existing job is allowed; the pointer remembers the current job. POST /api/active_files/current_job records which job a whole-job switch loaded. 2.13.49: JOB FILES -- NOT USED + RENAME + SAVE-AS (russ 12/9 'switching to "not used" so that I don't copy a file into a job I don't want ... rename the file ... motor_mixer.json' / 'mod_drv just has "save" so does scales so I couldn't even change the name'): a role can be NOT USED (pointer null): it runs with its empty default (no radar/drives/scales...), is skipped by save-as-job, and a plain editor Save for it is refused (409) until a real file is picked; its path points into config/_unused/ which is wiped at every launch. PUT ?file=__unused__ turns a role off (and applies the empty body). GET /api/active_files/empty/{role} gives that empty body. POST /api/active_files/rename {role,from,to} renames one of a role's files on disk (name must keep the role prefix, no overwrite); the pointer follows if it was active. Job-file refusals answer {ok:false,error,detail} so every editor shows the reason. Pairs with app.js 2.1.160, active_files 1.2.0. 2.13.48: SAVE CURRENT SETUP AS A JOB (russ 12/9 'MOD Drives and RADAR ... I don't use any of that on the mix rig, but I use a scale ... it needs to be loaded with that local file'): POST /api/active_files/save_job {job} writes EVERY role (config, expressions, pid, scales, motors, pico, radar, logic, math, script, vfd/stepper/brushed libraries+instances) to <stem>_<JOB>.json from what is running now (a role with no file gets its live/empty default, so e.g. the MIX job explicitly has NO radar/drive instances) and makes them all active -- a job is then a COMPLETE set and a whole-job switch moves every role, so one rig's radar/drives/scales can no longer leak into the other. 2.13.47: ACTIVE JOB FILES (russ 12/9 'I need it to use the last one loaded, so I can load config_MIX or config_MVR and expressions_MIX or expressions_MVR'): every job-specific config role (config, expressions, pid, scales, script, motors, pico, radar, logic, math, vfd/stepper/brushed libraries+instances) resolves through server/active_files.py + the machine-local pointer config/active_files.json instead of a fixed name. Every role PUT takes ?file=<name>.json: the body is written to THAT file, which becomes the role's active file (every later Save writes back to it, every launch opens it). GET /api/active_files lists roles/active/candidates/job suffixes for the Job Files panel. No pointer = the old fixed names. An expressions save that SWITCHES files never takes the identical-content short-circuit (the running DLL came from the other file). Pairs with app.js 2.1.158, expr_to_cpp 3.9.1 (pid_file=), vfd/stepper/brushed driver names map. Prev 2.13.46: CHART BACKFILL (russ 12/3 'F5 loses the running charts... keep the data on the pi and serve the current trace buffer'): POST /api/history serves the ACTIVE session CSV's recent samples (tail-read backward, stride-decimated, selector->column mapping via the logger's name_for; gvar_/bvar_/friendly ai-tc-do-expr/pid<i>_out/scale<i>; ctr/dopin/math return null) + t0_wall (log start) so every browser seeds the SAME traces on the LOG's clock -- F5/phone no longer restart traces; 'start a new log' stays the only way to zero. Logger's 1 MB buffer is flushed before the read. Pairs with app.js 2.1.157. Prev 2.13.45: BRUSHED DC DRIVES (russ 11/30: 'put this into the main MVR system for assignment ... add Brushed ... deal with motor 1 or 2 on the same com port'): new server/brushed_driver.py (Sabertooth 2x32 plain text over USB; one serial BUS per port shared by per-channel instances, one worker thread per bus) wired as a third drive family beside VFD and Stepper -- BrushedManager at boot, brushed_motors.json / brushed_instances.json, REST /api/brushed/{drives,configs,instances,status} + /api/brushed/{name}/{enable,disable,speed,stop}, expression token "BRUSH:Name.SPEED" = pct (-100..100) / .ENABLE / .STOP and status reads .SPEED/.CURRENT/.VOLTAGE/.TEMP/.ENABLED/.RUNNING/.FAULT through the existing vfd_in[]/vfd_out[] arrays tagged manager='brushed' (NO DLL signature change), "brushed" in signal_state and the tick frame. Outputs are zeroed on connect, rebuild and shutdown because the Sabertooth has no serial timeout. Pairs with expr_engine 2.8.0, expr_to_cpp 3.9.0, app.js 2.1.145. Prev 2.13.44: RADAR LEVEL (russ 11/17: 80GHz Modbus radar goes on the rig; level calibration next): new server/radar_level.py 1.0.0 polls the transmitter (slave 1, 9600 N81, FC03 reg 0x0000 = distance mm) on its own thread and stamps BY NAME into expression statics -- radarDistMM (last GOOD distance; a lost-echo 3000 clamp is HELD OVER, never published), radarAgeS (s since last good), radarOK (fresh+valid flag) -- right after the Pico stamp, so dashboard/charts/CSV get them for free. mm->mL calibration (radarZeroMM/radarMlPerMM/radarRefML) and the LEVEL SOURCE SELECT (levelSrcSel: 0 = tank-gauge reed stick AI6 decode, 1 = radar) live in SensorMux/Setpoints, visible and live-tunable. Config config/radar_level.json (GET/PUT /api/radar, GET /api/radar/status, GET /api/radar/ports); set the port by-id on the Pi (other RS485 adapters: stepper 38400, VFD -- generic FTDI/CH340 VIDs can't be told apart; "auto" probes with one harmless FC03 read, bench only). /api/diag carries a radar block. Pairs with app.js 2.1.131 (Radar editor) + expressions radar statics. Prev 2.13.43: PICO PULSE COUNTERS (russ 11/16: four flow meters, the E-1608 has one counter): new server/pico_counter.py 1.0.0 keeps the MCC-CTR4 Pico (pi_port/pico_ctr4, hard-IRQ counting) open on USB serial, polls it at pollMs, and turns the monotonic totals into hz (delta/window, 1/period at low flow, 0 when the Pico reports stale), rate = (hz+hzOffset)*60/pulsesPerUnit (SMWF-0420A: 3000 p/L, +3 Hz) and a reboot-proof total; values are STAMPED BY NAME into expression statics (rateStatic/totalStatic) right after the E-TC DIN stamp -- no DLL-signature change, and dashboard/charts/CSV gvar_ columns get them for free. Config per machine in config/pico_counters.json (GET/PUT /api/pico, GET /api/pico/status, GET /api/pico/ports, POST /api/pico/zero {ch?}); /api/diag carries a pico block; shutdown stops the thread. Pairs with app.js 2.1.130 (Counters editor) + expressions picoRate0..3/picoTotal0..3. Prev 2.13.42: BAROMETER ON THE DASHBOARD + 10 s CADENCE (russ 11/16, sensor live at 0x76): _baro_task now reads every _BARO_PERIOD_S=10 s (was 2 s) and stamps THREE statics each pass -- atmPressRef (EMA, alpha 0.3 => ~30 s settle; a weather front moving the whole rig is followed within a minute), plus NEW baroPsi (latest raw reading) and baroTempC (sensor temperature) for staticvar dashboard widgets (expressions Setpoints declares them; a tree without them just skips the stamp). Sensor-lost threshold rescaled to the new period (30 misses = 5 min). Pairs with app.js 2.1.128 (Zero dialog: Barometer panel with one-click balance of the vessel PTs to baro psia and all TCs to baro degC). Prev 2.13.41: BMP388/390 LIVE BAROMETER (russ 11/11: 'the ambient reading this start was way too low so we can't use the rig's transducers' -- BMP388 on the Pi's I2C arrives Monday). New server/bmp388.py driver (Bosch floating-point compensation, probe 0x77/0x76 on /dev/i2c-1); _baro_task polls 0.5 Hz, slow-EMAs, sanity-bands 13..16 psia, and stamps atmPressRef continuously; machineSite persistence unchanged. No sensor = silent no-op (operator prompt / Set Ambient in charge). /api/diag carries baro_chip/psi/temp/err. Pairs with expressions d7795c8 (auto capture removed) + UI 2.1.126 (mandatory run-start ambient prompt). Prev 2.13.40: MACHINE SITE restore-race fix (both windows): (a) recompile swaps call _site_reseed() immediately; (b) _machine_site_task polls at 2s for its first ~90s because acquisition start re-inits the DLL statics AFTER the boot _load_machine_site(), wiping the reference until the first poll (journal 11/5: loaded 12:47:11, restored 12:48:11). -- a recompile (expression/PID/scales save) resets statics to file defaults, zeroing atmPressRef, and only the 60s _machine_site_task would restore it. If RUN started inside that window (russ 11/5: Save -> RUN 6s later) the expressions' provisional run-start capture legitimately fired on the SEALED rig (vent closed, residual pressure 14.58 vs the barometer-set 14.386) and the task then SAVED the bad value as a 'weather change', clobbering the Set Ambient reference. Every cpp_backend swap now calls _site_reseed() immediately, so the persisted site reference is back in the statics before the next tick and the provisional window (atmPressRef<=0) can never open on a recompile. Prev 2.13.39: MACHINE SITE persistence -- the MVR static atmPressRef (the measured atmospheric reference the blower suction floor is relative to, captured by BlowerControl during a long idle) now survives restarts and recompiles in config/machineSite.json: loaded into the static at boot, saved whenever it changes (ANY direction -- weather and altitude are legitimate, so no monotonic guard), restored only if a statics reset zeroes it. Russ 11/4: 'the rig is taken to Denver ... it reads the atmospheric press ... and changes the floor to that Denver value -- it adapts to its environment'. Prev 2.13.38: WS hello carries the active log-SESSION name (self-healing session badge). The one-shot {"type":"session"} broadcast fires at acq start, which since 2.13.35 acq-at-boot happens with ZERO clients connected -- any browser joining later never learned the session name and the top-bar badge next to the versions strip showed blank (visible only as a reconnect race; russ 10/27 "did something disappear off the top menu bar"). Pairs with app.js 2.1.117. Prev 2.13.37: WS LATEST-FRAME-WINS senders + dopin[] (russ 10/6: indicators lagged the DO bits by seconds). broadcast() previously awaited send_text per client inline: one slow link (Cloudflare tunnel, busy kiosk) backpressured the whole fan-out and stale tick frames queued in transport buffers -- the UI matched the logic, just seconds late, drifting later. Now each client gets a sender task + tiny mailbox: tick frames REPLACE the pending one (only the freshest is ever in flight; a slow link shows fresh data at whatever rate it can carry), non-tick messages (hello/disk_alert/check_event/cl_host/console) queue in order and are never dropped; broadcast() just fills mailboxes (no awaits -- acq tick jitter from WS fan-out is gone). _ws_send_to routes through the same mailbox. Plus dopin[]: tick frame carries the ACTUAL logical pin state for PWM DOs (mcc_bridge 2.6.7 pwm_pin_states; non-PWM channels mirror do[]) so charts/indicators can plot the real valve/heater switching (app.js 2.1.116 'pin' signal kind) instead of the duty. Pairs with app.js 2.1.116 (tick coalescing client-side too). Prev 2.13.36: viewer bundle carries chart series COLORS (app.js 2.1.114 collects; bokeh_viewer 1.1.0 renders with the app-chart colors + legend). Prev 2.13.35: ACQ AT BOOT -- acquisition no longer waits for the first browser connection (headless restarts sat with open hardware, no ticks, no control eval and a 0-byte log until a UI happened to connect: 9/4, 9/11 x2). Safe: restarts land IDLE + DO safe-init; WS-connect start kept as fallback. Prev 2.13.34: LOCAL VIEWER -- the Viewer button opens the log viewer on the CLICKING computer: POST /api/log_viewer/launch {bundle_only:true} just writes the scales bundle; the browser then invokes the mccviewer: protocol (register once per computer with tools/register_viewer_protocol.bat) whose handler server/viewer_local_launch.py downloads the active-or-newest session over the /api/logs endpoints (sessions now report the ACTIVE session too; new GET /api/logs/viewer_scales) and runs log_viewer.py locally. Rig-screen launch stays available (menu entry, no bundle_only). Prev 2.13.33: log-viewer RIG DISPLAY ATTACH -- the systemd service has no display env, so the Tk viewer died with "no $DISPLAY" (russ 9/11). On Linux the launch now borrows the kiosk session's Xauthority (sudo cp to an mvr-owned copy) and sets DISPLAY=:0, so the viewer opens on the rig touchscreen. Prev 2.13.32: POST /api/totals/reset -- legitimate lifetime-totals reset: archives to machineTotals_<date>_<time>.json then zeroes guard baseline + statics + file together (no server stop needed; the monotonic guard accepts it because its own reference updates). Pairs with app.js 2.1.109 Reset Totals button. Prev 2.13.31: SD/DISK SPACE GUARD -- logs volume checked 1/min; >=90% broadcasts {type:disk_alert} to every browser (and in the WS hello) forcing a decision on any one computer: download closed sessions (GET /api/logs/sessions + /api/logs/download/{session}/{fname}) then delete, or POST /api/logs/prune (oldest-first to target_pct 85, {all:true} = every closed session; the ACTIVE session is never touched). Space recovery clears the modal on ALL watchers. Born of 9/7: a 14GB full-rate log filled the card, the logger died mid-run. Pairs with app.js 2.1.108. Prev 2.13.30: SHARED CHECKLIST LIBRARY -- config/checklists/ (GET /api/checklists list + GET/PUT/DELETE /api/checklists/{name}, text in JSON {"text"}); any browser that loads a checklist .txt locally auto-publishes it, every other computer pulls it with one click (checklist_widget 1.20.0 Shared button) -- no more hand-copying the file between computers. GETs open, PUT/DELETE control-only via the mutating-verb middleware. Prev 2.13.28: SHARED LAYOUT LIBRARY -- named layouts in config/layouts/ (GET /api/layouts list + GET/PUT/DELETE /api/layouts/{name}); any visitor incl. view-only can browse+load (GETs are open, applying is local), publish/delete stay control-only via the existing mutating-verb middleware. Last-used localStorage + first-time default unchanged. Pairs with app.js 2.1.105 (Layouts menu). Prev 2.13.27: POST /api/server/restart (config-page button) -- detached sudo systemctl restart. Prev 2.13.26: MACHINE LIFETIME TOTALS -- energyKWh/energyProdL persist in config/machineTotals.json (loaded at boot, saved 1/min atomically); monotonic guard restores on any statics wipe; only editing the file (server stopped) resets. Pairs with PowerMeter resetEnergyCalcs neutered. Prev 2.13.25: OWNER_EMAILS baked in (russ@keensystems.com) -- unconditional control, immune to config/list accidents. Prev 2.13.24: CONTROL ALLOWLIST (config controlUsers): when non-empty, only those Access identities control -- everyone else who authenticates is view-only automatically (pair with an Access policy of Everyone + one-time PIN for a public view-only dashboard). Prev 2.13.23: VIEW-ONLY accounts (config viewOnlyUsers, matched against Cf-Access-Authenticated-User-Email -- 403 on mutating /api calls + readonly flag in WS hello) and SERVER DEFAULT LAYOUT (GET/PUT /api/layout/default; fresh browsers apply it automatically). Prev 2.13.22: corrupt expression libs are QUARANTINED on load failure (renamed .corrupt -> staleness check recompiles) instead of silently running the python evaluator forever. Prev 2.13.21: SYSTEMD WATCHDOG (Type=notify/WatchdogSec=30): pet only while acq ticks advance and DO writes are not stuck failing (bridge 2.6.4 streak) -- crash, hang, or wedged handles all trigger restart; BOOT-TIME hardware safe-init opens the DAQs and drives all DOs OFF at server start (no client needed -- an unattended reboot could otherwise leave the E-1608 heater DO latched from before). Prev 2.13.20: SAFETY -- acquisition runs headless once started (no cancel on zero clients), open() made idempotent (bridge 2.6.3), and acq-loop shutdown drives all DOs OFF. Root-caused from the 7/24 400C superheat runaway: browser bounce -> task cancel with outputs frozen -> re-open on live uldaq handles -> every write "Invalid device handle" for 5 min. Prev 2.13.19: have_hw flag (mcculw OR uldaq) in WS hello + /api/diag -- on the Pi HAVE_MCCULW is False so hwReady never latched and DO buttons sat in the not-connected color forever. Prev 2.13.18: /api/ui/keyboard now toggles the NATIVE squeekboard via DBus SetVisible (any seat user) -- wvkbd retired; squeekboard was innocent all along (it rendered BEHIND the compositor-fullscreen kiosk; the --app-window kiosk fixed the layering). Prev 2.13.17: POST /api/ui/keyboard -- toggles wvkbd (SIGRTMIN via sudo pkill) on the rig display for the keyboardless kiosk; pairs with app.js 2.1.93 top-bar OSK button. wvkbd chosen over squeekboard (which never rendered on labwc despite full protocol support). Prev 2.13.16: POST /api/ui/close -- closes the kiosk chromium on the server machine (pkill scoped to localhost:8000 cmdlines; Linux only) so a keyboardless rig display has an on-screen exit. Pairs with app.js 2.1.92 Close UI button. Prev 2.13.15: LATE-HARDWARE RETRY in acq_loop -- configured DAQs missing at open() are re-discovered every ~10s off-thread (mcc_bridge 2.6.1 reopen_missing): power the boards up AFTER the server and they get picked up live (E-1608 DO safe-init + counter clears, E-TC DIN config included). Prev 2.13.14: ECO LOGGING mode -- config.json logMode "eco" decimates session logging to logHz (default 1 Hz) with daily-rotated files (session_YYYYMMDD.csv) and logRetainDays pruning; logMode "full" (default) keeps the historical every-tick single-file behavior. For self-hosted rigs (Raspberry Pi on SD/limited storage). Pairs with logger.py 2.4.0 + app_models 2.5.0 + app.js Logging section in the config editor. Prev 2.13.13: config.json participates in DLL staleness -- the compiled DLL binds channel NAMES to slot numbers at compile time, so a config rename/swap requires a recompile even with identical expressions (rig 7/24: demister channel swap left the running DLL reading the pulled-high flood input as DemisterWater -> phantom wet). Boot should_recompile now compares CFG_PATH too, and the 2.13.11 no-change save short-circuit refuses to skip when config.json is newer than the loaded DLL. Prev 2.13.12: RASPBERRY PI / LINUX PORT -- DLL_EXT (.dll on nt, .so elsewhere) generalizes every versioned-lib glob/name; compile_cpp grows a posix g++ branch (-O2 -shared -fPIC -> .so); expr_to_cpp 3.8.2 emits a portable EXPORT macro (#ifdef _WIN32); mcc_bridge 2.6.0 adds full E-1608 uldaq parity (Ethernet discovery by product name, AI/AO/DO/CTR) so the same tree runs on a Pi 4B; FreeLibrary already self-gated (hasattr windll). Deployment kit in pi_port/ (install.sh, systemd unit, bench_daq_test.py, PI_SETUP.md). Windows behavior byte-identical -- all new paths guarded by os.name / HAVE_ULDAQ. Prev 2.13.11: NO-CHANGE expression save short-circuit -- PUT /api/expressions compares the incoming body to the on-disk expressions.json (canonical JSON) and, when identical with a compiled backend in control, returns {ok,unchanged,version} WITHOUT recompiling: the Expr version no longer ticks up on a no-op Save, and the live statics (learned feedBaseLpm, energy totals, user-tweaked setpoints) survive instead of resetting to file defaults. Prev 2.13.10: /api/diag carries expr_dll (DLL_VERSION, the versioned-DLL compile counter seeded from the highest expressions_vN.dll at boot and incremented on every successful save/compile) so the UI versions strip shows "Expr N"; pairs with app.js 2.1.84. Prev 2.13.9: /api/logs/close accepts {reset_t0} -> the new session logs RELATIVE time (SessionLogger t_zero, t column starts ~0; embedded check events shifted to match). Pairs with app.js 2.1.83 (chart clock reset). Prev 2.13.8: /api/logs/close accepts {name} -- the new session directory takes the given name (sanitized to [A-Za-z0-9_-], 64 chars; empty -> timestamp convention; existing name -> timestamp appended). Pairs with app.js 2.1.82 (Start New Log name prompt). Prev 2.13.7: POST /api/zero_tc -- zero/balance THERMOCOUPLE offsets like zero_ai: average the offset-applied readings (2Hz off-thread via asyncio.to_thread so the event loop + acq cadence are not disturbed), set offset -= (avg - balance_to_value), persist config. Positional indices over get_all_thermocouples (enabled boards), NaN (open-circuit) samples skipped. Pairs with app.js 2.1.80 (TCs in the Zero dialog). Prev 2.13.6: INSTALLED-TARGET FIX -- boot no longer drops to the python expression engine when the recompile fails: it loads the newest existing DLL instead (warning logged). On PyInstaller targets with no MSVC the staleness signal is usually a LIE (onefile extraction scrambles bundled mtimes so expressions.json looks newer than the DLL it was built with); the shipped DLL + its matching expr_metadata.json are self-consistent. Pairs with build_installer.bat/installer.spec/installer.py now shipping compiled/. Prev 2.13.5: expression save ALWAYS attempts the C++ recompile -- the old gate (USE_CPP or cpp_backend) meant one failed compile dropped the app to python and every later save SKIPPED the compile (no recovery without a server restart). A successful compile now swaps back to C++ automatically; put_pid/put_scales reload-failure paths KEEP the old DLL in control instead of nulling the backend. Prev 2.13.4: SAFETY -- expression save/recompile no longer stops the control. PUT /api/expressions now compiles the NEW versioned DLL while the OLD backend keeps ticking, then swaps the pointer atomically and frees the old DLL 2s later on a daemon thread (in-flight ticks finish on the old object). The old order (disable backend -> FreeLibrary -> compile -> reload) dropped control for the whole MSVC compile: python fallback ran the new expressions with fresh statics (all-relays-on burp), PWM DO lines froze mid-cycle (active-low board = heaters POWERED), and FreeLibrary on in-use code intermittently killed the acquisition thread (control dead until manual restart, relays stuck). Failure paths now KEEP the previous DLL in control and return ok:false instead of falling back to python. Same compile-first pattern put_pid/put_scales already used. Prev 2.13.3: PID values reach expressions -- pid_vals is now STRIDE 4 per loop [out,err,pv,sp] built with the CORRECT telemetry keys (was tel.get('output'), a key that does not exist -> all zeros). Pairs with expr_to_cpp 3.8.0 ("PID:Name" + .OUT/.ERR/.PV/.SP). Prev 2.13.2: DOReq/BuzzStart active_high Optional[bool]=None -> bridge derives the channel Invert (buttons/boot send logical only); pad_board_channels at boot + GET/PUT /api/config so all physical pins always show. Prev 2.13.1: DO INVERT honored -- expression DO writes call set_do without a hardcoded active_high so the channel's configured `invert` (DigitalOutCfg) applies; pairs with mcc_bridge 2.5.0 (pwm_step + logical-OFF safe state at open). Prev 2.13.0: E-TC DIGITAL INPUTS -- mcc.read_etc_dins() (DIO bits as inputs, mcculw d_bit_in / uldaq dio.d_bit_in) read at the TC cadence and stamped into their named static vars before evaluate(), so a High-Level float switch muxes as static.dinEvapHigh -> yEvapHigh. Pairs with app_models 2.4.0 + mcc_bridge 2.4.0. Prev 2.12.2: GET/PUT /api/config now run the counter migration, so the UI sees + persists the first-class CTR structure (legacy counter-on-AI moved to board.counters[], AI slot kept as spare) instead of showing the counter as an analog. Prev 2.12.1: FIX stale-DLL load -- should_recompile_cpp_expressions() now compares expressions/pid/scales + the base DLL + metadata against the LATEST VERSIONED DLL the loader actually picks (was comparing only the base, so a manually-rebuilt base masked a stale high-numbered versioned DLL -> the app loaded a DLL whose statics mismatched the current metadata). Also seed DLL_VERSION from the highest existing versioned DLL so a rebuild increments ABOVE it. Prev 2.12.0: SYSTEM-TIME for expression timing -- the server stamps the monotonic clock (ms) into static.sysMs each tick (both backends, before evaluate) so expressions compute their REAL delta-time (static.dtReal) from it instead of the nominal tick period (timeIncSec). Accurate timers/integrals/windows; sim stays simSpeed-accelerated (dtReal*simSpeed). Also: CTR first-class counter input (ctr[] in the 19-arg DLL, read_counters, "CTR:Name"), tick frame carries "ctr". Prev 2.11.10: DRIVE WRITE RATE-LIMIT -- continuous setpoints (VFD RPM/HZ, stepper VELOCITY) now deadband + rate-limit per drive.token at wall-clock time (_DRIVE_MIN_INTERVAL 0.25s, _DRIVE_DEADBAND) in _apply_vfd_write. The blower/feed PI output dithers every tick (3992->3990->3987...), and the on-change dedup only matched EXACT values, so a fresh Modbus command was queued at the 100-160Hz tick rate (worse in sim accel) -> the worker queue overflowed (request_command False -> "NOT delivered" spam) and the serial bus lagged badly. Now negligible changes are skipped and a meaningful change is sent at most ~4x/sec per drive; discrete commands (ENABLE/DIR/STOP/...) are NOT rate-limited. Wall-clock timing so sim time-acceleration doesn't change the send rate. _drive_write_time cache cleared on rebuild. 2.11.9: SIM DRY-RUN -- when simEnable=1 and simDriveHW=0 (default), the real relays/heaters/valves (DO/AO PWM), VFD and stepper are NOT actuated (pwm_step skipped, set_do/set_ao/set_pwm_duty gated, _apply_vfd_write early-returns); do[]/ao[] still reflect commands for the UI and the sim reads the command statics, so the closed loop is unaffected. simDriveHW=1 = hardware-in-the-loop. 2.11.8: frame do[] always carries the raw commanded value (PWM duty), so PWM heater indicators read on at ANY partial duty -- previously a partial duty (0.84/0.5) was thresholded to 0 unless the hardware PWM dict existed (is_pwm), which it doesn't when no E-1608 is open (simulating) -> heater indicators looked off below full duty. 2.11.7: session CSV header now uses friendly channel/expression names (EvapPress, MakeupHtr, FeedTemp, MakeupControl, ...) instead of ai0/ao0/do0/tc0/expr0 -- _collect_log_col_names() feeds SessionLogger(col_names=...). 2.11.6: POST /api/stepper/{name}/zero_position (drive widget Reset zeroes the step count). 2.11.5: stepper re-trigger safety in _apply_vfd_write -- a stepper STOP/disable now drops the cached VELOCITY so a re-run re-sends + re-fires the move instead of being deduped (a stepper velocity is a trigger, not a held register). Pairs with FeedwaterControl rewritten to velocity-as-level. 2.11.4: drive-write robustness -- _apply_vfd_write warns ONCE when an expression drive command isn't delivered (worker not running), and _clear_drive_write_cache('stepper') drops stale on-change history on stepper rebuild so a re-connected drive actually gets re-sent the commands that start it (fixes 'expression runs but stepper does nothing, no debug'). 2.11.3: manual stepper control endpoints POST /api/stepper/{name}/{enable,disable,velocity,stop,alarm_reset} for the unified drive widget -- queued via step_mgr.request_command (serialized on the worker thread, not the request thread). 2.11.2: /api/stepper/instances PUT now normalizes build() (name,ok,error) tuples to {name,ok,error} dicts, matching /api/vfd/instances, so the MOD Drv editor reads results uniformly. 2.11.1: FREEZE FIX -- broadcast() now scrubs NaN/Inf via clean_for_json + json.dumps(allow_nan=False). The tick frame's static_vars field (built post-scrub from the C++ backend, line ~1850) shipped raw NaN for any unfilled MVR static (superheatIn/deltaT/evapTsat init to NaN); default allow_nan=True emitted a bare `NaN` token -> browser JSON.parse rejected the whole frame -> charts froze. Same NaN reached the static-var PUT endpoint as np.float64(nan) in old_value -> 500. Both return sites now clean_for_json'd. 2.11.0: PWM-mode DOs -- pwm_step() each tick; expression DO writes route by mcc.is_pwm (set_pwm_duty as 0..1 duty) else threshold (val>=1.0). 2.10.0: stepper REST endpoints (/api/stepper/{drives,configs,instances,status}) for the MOD Drv editor (stepper library + units, mirrors /api/vfd/*). 2.9.0: STEP: stepper-drive support wired (approach B; reuses vfd_in[]/vfd_out[] with a manager='stepper' tag, NO DLL signature change). StepperManager built/polled alongside vfd_mgr; _vfd_in_vals/_apply_vfd_write route by manager; signal_state + tick frame carry a "stepper" snapshot. 2.8.35: VFD watch/poll list is now refreshed on expression recompile (previously only at boot + VFD-instance save), so a VFD param or #register read newly added to an expression starts polling immediately instead of silently reading 0 until restart. 2.8.34: VFD status-prop ".TORQUE" (also .TQ/.NM) added -- maps to snapshot output_torque (GK3000 0x5006); use the dot-prop form "VFD:Name".TORQUE like .VOLTAGE/.CURRENT/.POWER (the b0.nn keypad form is NOT a 0xF0xx param and does not translate). 2.8.33: startup VFD comms check + idempotent init -- build(do_setup=False) then vfd_mgr.check_drives() probes each drive (identify/verify Modbus reply) and re-applies documented setup params via read-before-write (no EEPROM hammer); GET /api/vfd/health exposes per-drive status for a UI popup; discover_vfd_params no longer lists command tokens (ENABLE/DIR/...) as watch params. 2.8.32: semantic VFD command write-targets in expressions -- "VFD:Name.ENABLE"=1/0, ".RPM"=rpm, ".HZ"=hz, ".DIR"=0/1 (also DIRECTION/REVERSE/STOP/FAULT_RESET) route via vfd_mgr.request_command() -> worker -> controller.enable/disable/set_rpm/set_frequency/set_direction (same logic as the REST buttons), on-change. Raw #regs/params still go to request_write. Both C++ and Python eval paths share _apply_vfd_write(). No DLL-signature change (reuses vfd_out[]); recompile to emit the new command metadata. 2.8.31: VFD comm-speed change -- POST /api/vfd/{name}/baud calls vfd_mgr.change_baud() (stops worker, finds current baud by scan if needed, writes the baud param at the current speed, reopens the PC port at the target, verifies, reverts on failure) and persists baud into vfd_instances.json. Python fallback path now also drains expr_mgr.last_vfd_writes -> request_write (matches the C++ branch). 2.8.30: expression-driven VFD reads/writes wired (approach B) -- vfd_in[] filled from snapshot per cpp_backend.vfd_read_refs and passed to evaluate(); cpp_results['vfd_writes'] drained to vfd_mgr.request_write() on-change (raw #regs skip read-back verify); set_watch_all(discover_vfd_params(expressions.json)) after start_workers at boot + instance rebuild so param/#addr reads get polled. Requires the 18-arg DLL (delete stale compiled/expressions.dll). 2.8.29: VFD serial moved entirely onto per-drive worker threads -- start_workers() is called after build and after instance rebuild; the acquisition loop and the /api/vfd/status endpoint now read snapshot_all() (in-memory, no serial) instead of status_all(), so RS-485 latency no longer stalls the 50 Hz acq/control loop (fixes the periodic stutter that tracked the dongle TX/RX LEDs). REST command endpoints still call the controller directly -- safe because every transaction is serialized by VFDController._io_lock. stop_workers() on shutdown. 2.8.28: VFD support -- new vfd_driver.VFDManager loads three JSON libraries (vfd_drives.json protocol+serial per drive model, vfd_motors.json nameplates, vfd_instances.json binding drive+motor+port) and builds a controller per included instance. REST: GET/PUT /api/vfd/{drives,motors,instances} (+rebuild on instance save), GET /api/vfd/status, POST /api/vfd/{name}/{enable,disable,rpm,direction,fault_reset}. 2.8.27: checklist host arbitration -- one browser can host its checklist for all others (claim/respond/cancel/release endpoints + WS cl_host messages). Live hosts are asked to relinquish (30s expiry denies); disconnected hosts are replaced instantly and hosting auto-releases when the host browser drops. WS hello now carries a per-connection client_id. 2.8.26: silenced the benign Windows-only ConnectionResetError [WinError 10054] tracebacks that the asyncio Proactor transport prints whenever a browser drops its connection (refresh/close/sleep). Only that specific error in that one cleanup callback is swallowed; all other exceptions surface as before. 2.8.25: optional HTTPS — if CFG_DIR/ssl/cert.pem + key.pem exist (e.g. generated with mkcert), uvicorn serves TLS automatically; removes the browser "Not secure" warning and makes remote origins proper secure contexts. 2.8.24: layout endpoints hardened + instrumented — PUT mkdirs the config dir, writes atomically, and returns {ok:false,error} instead of a bare 500; both GET and PUT print one console line per request so a broken remote layout-sync is diagnosable from the server window. 2.8.23: WS clients now receive a {type:hello} message with hardware status on every (re)connect, so button colorization no longer depends on a single boot-time /api/diag fetch that could fail transiently and stick a client in the un-connected look forever. 2.8.22: check events now relay over the WebSocket to ALL clients (type=check_event) -- checklist on one computer marks charts on every computer. New /api/check_events/uncheck removes the event from the logger accumulator and relays the removal. 2.8.21: launch bundle now includes names + charted lists alongside scales (single _viewer_scales.json). 2.8.20: /api/log_viewer/launch now accepts a "scales" map from the browser ({csvCol:{scale,offset,label}}), writes it to LOGS_DIR/_viewer_scales.json, and passes --scales to the viewer so it can render data with the in-app charts' display scale/offset. 2.8.19: POST /api/log_viewer/launch spawns the standalone log_viewer.py app (huge-file chart viewer). New chk.json merge tool: GET /api/chk_merge/candidates lists sessions with chk.json + their embed status; POST /api/chk_merge/{session} streams the events into the CSV's chk_events column with sanity checks (identical = no-op, different = requires force, event times outside CSV range = requires force, active session = refused). Merge is a streaming copy + atomic os.replace, so memory stays flat on multi-GB files.
import csv  # used by the chk-merge helpers below
SERVER_VERSION = __version__  # Versioned DLL files for hot-reload during critical tests!

# ============================ console capture =============================
# A bounded in-memory buffer of recent stdout/stderr lines, populated by a
# pair of background reader threads that drain the OS file descriptors 1
# and 2 (after we redirect them onto internal pipes — see
# _install_console_fd_capture below). The browser's console widget reads
# the buffer via /api/console/snapshot and the live WS stream.
#
# fd-level capture (vs a Python sys.stdout wrapper) is important because
# it catches output from EVERYTHING that writes to those file descriptors:
# Python print(), uvicorn logging, AND C-runtime printf() — the latter is
# how the compiled expression DLL emits its print() output.
#
# Lines are stored as (seq, stream_label, text) tuples; `seq` is a
# monotonic counter so clients can request "everything after sequence N"
# on reconnect. The buffer is capped at CONSOLE_BUF_MAX entries; older
# lines are evicted.
import threading
from collections import deque

CONSOLE_BUF_MAX = 1000      # ~last 1000 lines retained — plenty for casual scrollback
_console_buf: "deque[tuple]" = deque(maxlen=CONSOLE_BUF_MAX)
_console_seq: int = 0
_console_lock = threading.Lock()
# Highest sequence already broadcast to clients. The acq loop only sends
# lines with seq > this counter, so re-sending is avoided.
_console_last_bcast_seq: int = 0

def _console_append(label: str, line: str):
    """Thread-safe push of a single line into the buffer. Used by the
    background reader threads that drain the OS pipes."""
    global _console_seq
    with _console_lock:
        _console_seq += 1
        _console_buf.append((_console_seq, label, line))

# ----- OS-fd-level capture ------------------------------------------------
# A simple Python tee on sys.stdout/sys.stderr would miss anything that
# writes directly to file descriptors 1 and 2 — most importantly, printf()
# calls from the compiled C++ expression DLL. We capture at the fd level
# instead by dup2-ing pipes onto fd 1 and 2, then running a background
# reader thread that:
#   1) appends each complete line to _console_buf, and
#   2) writes everything back out to the ORIGINAL saved fds so the user's
#      terminal/PyCharm output is unchanged.
#
# This catches: Python print(), uvicorn logging, C runtime printf() from
# the DLL, any subprocess child output inherited on these fds, etc.
#
# Caveats:
#   * Buffering: applications expect line buffering on a terminal but
#     block buffering on a pipe. We force flushing on the Python side and
#     accept that C runtime prints may pool until the C side flushes. The
#     expr_print.cpp_printf_call() helper already appends fflush(stdout)
#     to keep expression prints prompt.
#   * Windows: os.pipe() and os.dup2() work for fds 1/2. The pipe ends
#     are inheritable by default on POSIX but not on Windows; the
#     duplicated fds 1/2 are visible to C extensions either way.

def _install_console_fd_capture():
    """Redirect OS fd 1 (stdout) and fd 2 (stderr) into background reader
    threads, while preserving the original output so the terminal still
    sees everything.

    On Windows, the existing sys.stdout / sys.stderr are TextIOWrappers
    that use WriteConsoleW on the underlying console handle. If we just
    swap fd 1 to a pipe and leave the wrapper alone, the wrapper will
    keep calling WriteConsoleW on what's now a pipe fd, raising
    "OSError: [WinError 1] Incorrect function". So we must replace the
    wrappers themselves with fresh ones built for a pipe.

    The safe order to do this (cribbed from the well-known gist
    https://gist.github.com/natedileas/8eb31dc03b76183c0211cdde57791005):
      1. Duplicate fd 1 / fd 2 to save the originals (terminal handles).
      2. Flush + close the current sys.stdout / sys.stderr — this closes
         BOTH the wrapper and its underlying fd, freeing fd 1 / fd 2.
      3. Create pipes; dup2 the pipe write-ends onto the freed fd 1/2.
      4. Build fresh TextIOWrapper objects around the new fd 1/2 and
         assign them to sys.stdout / sys.stderr.
      5. Spawn reader threads on the pipe read-ends; they echo back to
         the saved originals so the terminal display is unchanged.

    On any failure the function raises and the caller treats capture as
    optional — the server still runs without it.
    """
    import io

    # ---- 1. Save originals so we can still write to the actual terminal.
    # FROZEN-APP FALLBACK (2.13.29): a PyInstaller exe launched without a
    # usable console (spawned by the windowed installer/launcher with
    # CREATE_NO_WINDOW, some shortcut configurations, service contexts) has
    # INVALID std handles -- os.dup(1) raises, the whole install aborted,
    # and the web console widget silently got nothing (the compiled-vs-
    # PyCharm "prints don't show" mystery). There is no terminal to echo to
    # in that case, so echo to devnull and carry on: the PIPES are what
    # feed the browser console, and dup2 CREATES fd 1/2 if they don't exist.
    try:
        saved_out = os.dup(1)
    except OSError:
        saved_out = os.open(os.devnull, os.O_WRONLY)
    try:
        saved_err = os.dup(2)
    except OSError:
        try:
            saved_err = os.open(os.devnull, os.O_WRONLY)
        except OSError:
            os.close(saved_out)
            raise

    # ---- 2. Flush + close current sys.stdout / sys.stderr.
    # The .close() closes the underlying fd too (releasing fd 1 / 2 for
    # reuse by step 3). This is the critical step — without it, the old
    # wrapper keeps referencing a (now-pipe) fd and tries to use console
    # APIs on it, raising "Incorrect function" on the next print.
    for stream_name in ('stdout', 'stderr'):
        s = getattr(sys, stream_name, None)
        if s is None:
            continue
        try: s.flush()
        except Exception: pass
        try: s.close()
        except Exception: pass

    # ---- 3. Create pipes; redirect fd 1 / fd 2 to the pipe write-ends.
    r_out, w_out = os.pipe()
    r_err, w_err = os.pipe()
    # After close() above, fd 1 / 2 are free. dup2 puts the pipe write-end
    # there. (dup2 also closes the destination fd if it's still open, so
    # this is robust even if some weird code path skipped the close.)
    os.dup2(w_out, 1)
    os.dup2(w_err, 2)
    os.close(w_out)
    os.close(w_err)

    # ---- 4. Build fresh sys.stdout / sys.stderr around the new fds.
    # closefd=False means the wrapper does NOT own fd 1 / fd 2; closing
    # the wrapper won't close the pipe. We want the reader thread to
    # control pipe lifetime, not the wrappers.
    try:
        sys.stdout = io.TextIOWrapper(
            io.BufferedWriter(io.FileIO(1, mode='w', closefd=False)),
            encoding='utf-8', errors='replace',
            line_buffering=True, write_through=True,
        )
    except Exception:
        # If we can't build a new wrapper, leave sys.stdout as None and
        # hope nothing tries to use it. Better than leaving the broken
        # old wrapper in place.
        sys.stdout = None
    try:
        sys.stderr = io.TextIOWrapper(
            io.BufferedWriter(io.FileIO(2, mode='w', closefd=False)),
            encoding='utf-8', errors='replace',
            line_buffering=True, write_through=True,
        )
    except Exception:
        sys.stderr = None

    def _reader(read_fd, label, saved_fd):
        """Background thread: read from the pipe, echo to the saved
        terminal fd, append each line to the buffer."""
        # Use os.fdopen so we get a proper Python file object that
        # handles encoding and line splitting for us.
        try:
            f = os.fdopen(read_fd, 'r', buffering=1, encoding='utf-8', errors='replace')
        except Exception:
            return
        partial = ''
        while True:
            try:
                # readline() blocks until a newline or EOF. EOF (empty
                # string) means the write end was closed (shutdown).
                chunk = f.readline()
                if not chunk:
                    break
                # Echo to the original terminal so the user's normal
                # output stream is preserved.
                try:
                    os.write(saved_fd, chunk.encode('utf-8', errors='replace'))
                except Exception:
                    pass
                # Split into complete lines. readline() returns one line
                # at a time including the trailing \n, but we may also
                # get a partial last line on EOF — handle that.
                text = partial + chunk
                if text.endswith('\n'):
                    lines = text[:-1].split('\n')
                    partial = ''
                else:
                    *lines, partial = text.split('\n')
                for line in lines:
                    _console_append(label, line)
            except Exception:
                # Never let a capture error kill the thread. If something
                # really pathological happens, the loop continues; worst
                # case we lose one line.
                continue

    threading.Thread(target=_reader, args=(r_out, 'stdout', saved_out),
                     daemon=True, name='console-stdout-reader').start()
    threading.Thread(target=_reader, args=(r_err, 'stderr', saved_err),
                     daemon=True, name='console-stderr-reader').start()
    return (saved_out, saved_err)

# Install the capture immediately, before any other module imports — we
# want every print and every printf, from startup onward, to be visible.
# Capture is a nice-to-have, not a requirement: if anything goes wrong
# (PyInstaller frozen mode quirks, restricted fd environment, etc.) we
# print the failure to whatever stderr we still have and continue without
# capture. The server itself runs fine; the console widget just won't
# show any output.
_CONSOLE_CAPTURE_OK = False
_CONSOLE_CAPTURE_ERR = ""
try:
    _install_console_fd_capture()
    _CONSOLE_CAPTURE_OK = True
    print(f"[MCC-Hub] Console fd-capture installed; buffer={CONSOLE_BUF_MAX} lines. (Includes DLL printf output.)")
except Exception as _cap_err:
    _CONSOLE_CAPTURE_ERR = repr(_cap_err)
    # Use sys.__stderr__ which is the *original* stderr — survives even
    # if sys.stderr has been mucked with above.
    try:
        (sys.__stderr__ or sys.stderr).write(
            f"[MCC-Hub] WARNING: console fd-capture failed ({_cap_err!r}); "
            f"server will run without console widget data.\n"
        )
    except Exception:
        pass

def _console_snapshot(since_seq: int = 0, limit: int = CONSOLE_BUF_MAX):
    """Return up to `limit` console lines with sequence > since_seq.
    Returns a list of (seq, stream_label, text) tuples in chronological
    order. Thread-safe.
    """
    with _console_lock:
        # The deque is in insertion order; just filter and copy.
        out = [t for t in _console_buf if t[0] > since_seq]
    return out[-limit:] if len(out) > limit else out

# ============================ end console capture =========================

# DLL versioning for hot-reload
DLL_VERSION = 0
DLL_EXT = ".dll" if os.name == "nt" else ".so"   # Pi/Linux port: versioned libs are .so, loaded by the same ctypes.CDLL path
CURRENT_DLL_PATH = None

MCC_TICK_LOG = os.environ.get("MCC_TICK_LOG", "1") == "1"  # print 1 line per second
MCC_DUMP_FIRST = int(os.environ.get("MCC_DUMP_FIRST", "5")) # dump first N ticks fully

# Detect if running as PyInstaller executable
if getattr(sys, 'frozen', False):
    # Running as compiled exe - use exe directory
    ROOT = Path(sys.executable).resolve().parent
else:
    # Running as Python script - use project root
    ROOT = Path(__file__).resolve().parent.parent

# Config/web/logs are in ROOT when frozen, ROOT/server when not
if getattr(sys, 'frozen', False):
    CFG_DIR = ROOT / "config"
    WEB_DIR = ROOT / "web"
    LOGS_DIR = ROOT / "logs"
else:
    CFG_DIR = ROOT / "server/config"
    WEB_DIR = ROOT / "web"
    LOGS_DIR = ROOT / "server" / "logs"

LOGS_DIR.mkdir(parents=True, exist_ok=True)

# env toggles (all optional)
LOG_TICKS = os.environ.get("MCC_TICK_LOG", "0") == "0"          # per-second tick print
LOG_EVERY = max(1, int(os.environ.get("MCC_LOG_EVERY", "1")))   # write CSV every N ticks
BROADCAST_EVERY = max(1, int(os.environ.get("MCC_BROADCAST_EVERY", "2")))  # WS send every N ticks

logging.basicConfig(
    level=os.environ.get("MCC_LOGLEVEL", "INFO"),
    format="%(message)s"
)
log = logging.getLogger("mcc")


print(f"[MCC-Hub] Python {sys.version.split()[0]} on {sys.platform}")
print(f"[MCC-Hub] Server version {__version__} (updated: {__updated__})")
print(f"[MCC-Hub] ROOT={ROOT}")
print(f"[MCC-Hub] CFG_DIR={CFG_DIR} exists={CFG_DIR.exists()}")
print(f"[MCC-Hub] WEB_DIR={WEB_DIR} exists={WEB_DIR.exists()}")
print(f"[MCC-Hub] LOGS_DIR={LOGS_DIR} exists={LOGS_DIR.exists()}")

# 2.13.47: ACTIVE JOB FILES -- each config role resolves through the pointer
# config/active_files.json (missing = the legacy fixed names).
from active_files import ActiveFiles, ROLES as ACTIVE_ROLES
active_files = ActiveFiles(CFG_DIR)
active_files.reset_unused_dir()   # not-used roles always launch from empty defaults
for _r in ACTIVE_ROLES:
    if active_files.is_unused(_r):
        print(f"[MCC-Hub] active {_r} file: NOT USED")
    elif active_files.name(_r) != ACTIVE_ROLES[_r][0]:
        print(f"[MCC-Hub] active {_r} file: {active_files.name(_r)}")

def _drive_names(*roles):
    """legacy file name -> active file name, for the drive managers."""
    return {ACTIVE_ROLES[r][0]: active_files.name(r) for r in roles}
_VFD_ROLES = ("vfd_drives", "vfd_motors", "vfd_instances")
_STEP_ROLES = ("stepper_configs", "stepper_instances")
_BRUSH_ROLES = ("brushed_motors", "brushed_instances")

# Ensure web dir so StaticFiles won't explode on first run
if not WEB_DIR.exists():
    WEB_DIR.mkdir(parents=True, exist_ok=True)
    (WEB_DIR/"index.html").write_text("""
<!doctype html><html><body>
<h1>MCC Hub: Web folder was missing</h1>
<p>This placeholder was created automatically. Copy the /web files here and refresh.</p>
</body></html>
""")

def clean_for_json(obj):
    """
    Recursively scrub NaN / Inf out of a value tree so it can be passed to
    json.dumps (which rejects them by default and would otherwise crash the
    HTTP response). NaN and Inf become None (→ JSON null on the wire).

    Handles:
      - Python float (NaN/Inf → None)
      - numpy scalars (numpy.float64 etc. — these are float subclasses, so
        the isinstance(float) check covers them)
      - dict / list / tuple (recursed)
      - everything else passed through unchanged

    This used to be a nested function inside the WS telemetry loop. It now
    lives at module scope so REST endpoints that return expression-derived
    values (locals, static vars, syntax-check results) can use it too — any
    one of those can produce NaN if a user expression does 0/0 etc.
    """
    if isinstance(obj, float):
        return None if not math.isfinite(obj) else obj
    if isinstance(obj, list):
        return [clean_for_json(item) for item in obj]
    if isinstance(obj, tuple):
        return [clean_for_json(item) for item in obj]
    if isinstance(obj, dict):
        return {k: clean_for_json(v) for k, v in obj.items()}
    return obj


app = FastAPI()

# ---- VIEW-ONLY accounts (2.13.23): Cloudflare Access identities that may WATCH
# but not control. Access injects Cf-Access-Authenticated-User-Email on every
# request through the tunnel; local/kiosk connections have no header and are
# never restricted. Enforcement is SERVER-side (403 on mutating /api calls);
# the UI additionally hides its controls via the WS hello "readonly" flag.
# OWNER identities (russ 7/27): ALWAYS full control, baked into code -- no
# config edit, emptied list, or UI accident can ever lock the owner out.
OWNER_EMAILS = {"russ@keensystems.com"}

def _is_view_only(headers) -> bool:
    try:
        email = (headers.get("cf-access-authenticated-user-email") or "").strip().lower()
        if not email:
            return False            # local/LAN (no tunnel identity): never restricted
        if email in OWNER_EMAILS:
            return False            # owner: unconditional control
        view = [str(x).strip().lower() for x in (getattr(app_cfg, "viewOnlyUsers", None) or [])]
        if email in view:
            return True
        ctl = [str(x).strip().lower() for x in (getattr(app_cfg, "controlUsers", None) or [])]
        if ctl:
            # CONTROL ALLOWLIST mode (2.13.24, russ): with any entries present,
            # ONLY those identities may control -- every other authenticated
            # visitor (Access policy set to Everyone + one-time PIN) is
            # automatically view-only. Public dashboard, private controls.
            return email not in ctl
        return False
    except Exception:
        return False

@app.middleware("http")
async def _view_only_guard(request, call_next):
    if request.method in ("POST", "PUT", "DELETE", "PATCH") and request.url.path.startswith("/api"):
        if _is_view_only(request.headers):
            from starlette.responses import JSONResponse
            return JSONResponse({"ok": False, "error": "view-only account"}, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def _no_cache(request, call_next):
    resp = await call_next(request)
    # disable caching for our UI assets and APIs
    if request.url.path in (
        "/", "/index.html", "/app.js", "/styles.css", "/popout.html",
        "/checklist_widget.js", "/checklist_editor.js",
    ) or request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"]
)

# NEW: serve config.json the old way so the existing Config editor works
app.mount("/config", StaticFiles(directory=CFG_DIR), name="config")
#app.mount("/web", StaticFiles(directory=WEB_DIR), name="web")


# ---- Layout save/load ----
LAYOUT_PATH = CFG_DIR / "layout.json"

# diag endpoint MUST be after `app = FastAPI()` (and after MCCBridge import)
@app.get("/api/diag")
def api_diag():
    # Safely pull board numbers if available
    cfg = getattr(mcc, "cfg", None)
    b1608 = getattr(getattr(cfg, "board1608", None), "boardNum", None)
    betc  = getattr(getattr(cfg, "boardetc",  None), "boardNum", None)

    return {
        "server": SERVER_VERSION,
        "bridge": BRIDGE_VERSION,
        "expr_dll": DLL_VERSION,   # expressions compile counter (expressions_vN.dll) -- shown as "Expr N" in the UI versions strip
        "have_mcculw": bool(HAVE_MCCULW),
            "have_hw": bool(HAVE_MCCULW or HAVE_ULDAQ),
        "have_uldaq": bool(HAVE_ULDAQ),
        "console_capture": bool(_CONSOLE_CAPTURE_OK),       # 2.13.29: False = expression prints can't reach the web console; see console_capture_err
        "console_capture_err": _CONSOLE_CAPTURE_ERR,
        "board1608": b1608,
        "boardetc": betc,
        "baro_chip": _baro.get("chip"),   # 2.13.41: BMP388/390 live barometer (None = not fitted)
        "baro_psi": _baro.get("psi"),
        "baro_temp": _baro.get("temp"),
        "baro_err": _baro.get("err"),
        "pico": pico_mgr.brief(),          # 2.13.43: Pico MCC-CTR4 pulse counters (enabled/connected/port/err)
        "radar": radar_mgr.brief(),        # 2.13.44: radar level transmitter (enabled/connected/port/err/dist_mm)
        "hw_ok": _hw_health().get("ok"),   # 2.13.54: every interface answering (details: /api/hw/health)
    }

# ---------- HARDWARE HEALTH (2.13.54, russ 12/18) ----------
def _static_val(name, default=None):
    try:
        if cpp_backend is not None:
            _i = cpp_backend.staticvar_map.get(name)
            if _i is not None:
                return float(cpp_backend.static_vars[_i])
    except Exception:
        pass
    return default

def _hw_health():
    """Every interface the rig needs to run: DAQs (network), VFD links (serial
    Modbus), brushed gear-pump drives, Pico counters, radar. problems[] holds a
    plain sentence per dead interface; ok = none."""
    problems = []
    try:
        daqs = mcc.hw_status()
    except Exception as e:
        daqs = []; problems.append(f"DAQ status unavailable: {e}")
    for d in daqs:
        if not d["ok"]:
            problems.append(f"{d['kind']} #{d['board']} (Ethernet DAQ) not answering: {d.get('err') or 'down'}")
    vfd = {}
    try:
        if vfd_mgr is not None:
            vfd = vfd_mgr.link_status_all()
    except Exception as e:
        problems.append(f"VFD status unavailable: {e}")
    for n, st in vfd.items():
        if not st.get("link_ok"):
            problems.append(f"VFD '{n}' (serial {st.get('port')}) not answering"
                            + (f" for {st['link_age_s']:.0f} s" if st.get("link_age_s") is not None else "")
                            + (f" -- {st['err']}" if st.get("err") else ""))
    brushed = {}
    try:
        for n, snap in (_brush_status_cache or {}).items():
            ok = bool((snap or {}).get("ok"))
            brushed[n] = {"ok": ok, "err": (snap or {}).get("error")}
            if not ok:
                problems.append(f"Gear-pump drive '{n}' (serial) not answering")
    except Exception:
        pass
    pico = None; radar = None
    try:
        pico = pico_mgr.brief()
        if pico and pico.get("enabled") and not pico.get("connected"):
            problems.append(f"Pico flow counter not connected ({pico.get('err') or pico.get('port')})")
    except Exception:
        pass
    try:
        radar = radar_mgr.brief()
        if radar and radar.get("enabled") and not radar.get("connected"):
            problems.append(f"Radar level not connected ({radar.get('err') or radar.get('port')})")
    except Exception:
        pass
    sim = (_static_val("simEnable", 0.0) or 0.0) >= 0.5
    return {"ok": not problems, "sim": sim, "problems": problems, "daq": daqs,
            "vfd": vfd, "brushed": brushed, "pico": pico, "radar": radar}

@app.get("/api/hw/health")
def api_hw_health():
    return _hw_health()

@app.post("/api/hw/reconnect")
async def api_hw_reconnect():
    """Try to bring dead interfaces back WITHOUT a restart: drop failing DAQ
    handles and rediscover them (fresh Ethernet discovery + DO safe-init), and
    reopen every dead VFD serial port. Waits for the result, then reports."""
    dropped = []; reopened = []; vfd = []
    try:
        dropped = mcc.drop_unhealthy()
    except Exception as e:
        print(f"[HW] drop_unhealthy failed: {e}")
    try:
        if mcc.missing_hardware():
            await asyncio.to_thread(mcc.reopen_missing)
    except Exception as e:
        print(f"[HW] reopen_missing failed: {e}")
    try:
        if vfd_mgr is not None:
            vfd = vfd_mgr.reopen_dead()
    except Exception as e:
        print(f"[HW] VFD reopen failed: {e}")
    if vfd:
        await asyncio.sleep(3.0)   # let the worker reopen + get a reply
    else:
        await asyncio.sleep(1.0)   # a few acq ticks so read health reflects the new handles
    h = _hw_health()
    h["dropped"] = dropped; h["vfd_reopened"] = vfd
    print(f"[HW] manual reconnect: dropped {dropped}, VFD reopen {vfd} -> ok={h['ok']} {h['problems']}")
    return h

@app.post("/api/ui/keyboard")
def api_ui_keyboard():
    """Toggle the on-screen keyboard (wvkbd) on THIS machine's display --
    the rig kiosk has no physical keyboard. wvkbd toggles on SIGRTMIN;
    signaled via sudo because the seat session runs as a different user.
    Linux only; harmless no-op elsewhere."""
    if os.name == "nt":
        return {"ok": False, "error": "OSK toggle is a Linux/Pi feature"}
    try:
        import subprocess
        # Toggle the NATIVE squeekboard (Pi OS session keyboard) via its DBus
        # SetVisible, whichever seat user owns it. Requires passwordless sudo
        # for the service user (install setup provides it).
        script = r"""
for d in /run/user/*; do
  u=$(stat -c %U "$d")
  v=$(sudo -n -u "$u" env XDG_RUNTIME_DIR="$d" DBUS_SESSION_BUS_ADDRESS="unix:path=$d/bus"       busctl --user get-property sm.puri.OSK0 /sm/puri/OSK0 sm.puri.OSK0 Visible 2>/dev/null | awk '{print $2}')
  [ -z "$v" ] && continue
  nv=true; [ "$v" = "true" ] && nv=false
  sudo -n -u "$u" env XDG_RUNTIME_DIR="$d" DBUS_SESSION_BUS_ADDRESS="unix:path=$d/bus"       busctl --user call sm.puri.OSK0 /sm/puri/OSK0 sm.puri.OSK0 SetVisible b $nv >/dev/null 2>&1       && echo "toggled:$u:$nv" && exit 0
done
echo no-squeekboard
"""
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=8)
        out = (r.stdout or "").strip()
        return {"ok": out.startswith("toggled"), "result": out}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/ui/close")
def api_ui_close():
    """Close the kiosk browser ON THIS MACHINE (russ 7/24: keyboardless rig
    display needs an on-screen exit). Scoped to chromium processes whose
    command line references localhost:8000 so other browsers (e.g. the
    borrowed Pi's Bambu chromium) survive. No-op on Windows dev boxes."""
    if os.name == "nt":
        return {"ok": False, "error": "kiosk close is a Linux/Pi feature"}
    try:
        import subprocess
        r = subprocess.run(["pkill", "-f", "chromium.*localhost:8000"],
                           capture_output=True, timeout=5)
        return {"ok": True, "killed": (r.returncode == 0)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/version")
def get_version():
    """Get version info for all components"""
    try:
        import expr_engine
        import expr_manager
        expr_engine_ver = getattr(expr_engine, '__version__', 'unknown')
        expr_manager_ver = getattr(expr_manager, '__version__', 'unknown')
    except:
        expr_engine_ver = 'not loaded'
        expr_manager_ver = 'not loaded'
    
    return {
        "server": __version__,
        "updated": __updated__,
        "bridge": BRIDGE_VERSION,
        "expr_engine": expr_engine_ver,
        "expr_manager": expr_manager_ver,
        "python": sys.version.split()[0],
        "platform": sys.platform
    }

@app.get("/api/console/snapshot")
def get_console_snapshot(since: int = 0, limit: int = CONSOLE_BUF_MAX):
    """Return buffered stdout/stderr lines for the console widget.

    Newly-mounted console widgets call this to populate themselves with
    history; the WS push only delivers lines that arrive AFTER mount.
    """
    snap = _console_snapshot(since_seq=since, limit=limit)
    return {
        "lines": snap,                # [[seq, stream_label, text], ...]
        "latest": _console_seq,       # so client knows where to resume
    }

@app.post("/api/console/test")
def post_console_test():
    """Force a few diagnostic prints so the console widget can verify the
    live WS stream is delivering. Hit by the widget's "Test" button.

    We print to BOTH stdout and stderr so the user can see the red stderr
    styling at the same time as the regular stdout color.
    """
    import datetime as _dt
    ts = _dt.datetime.now().strftime("%H:%M:%S.%f")[:-3]
    print(f"[CONSOLE-TEST] stdout ping @ {ts}")
    print(f"[CONSOLE-TEST] stderr ping @ {ts}", file=sys.stderr)
    return {"ok": True, "ts": ts}

@app.get("/api/layout")
def get_layout():
    """Serve the shared layout. Prints a console line per request so the
    layout-sync chain is diagnosable from the server window: if a remote
    machine's auto-load isn't working, this line tells you whether the
    request arrived and what was served."""
    try:
        if LAYOUT_PATH.exists():
            obj = json.loads(LAYOUT_PATH.read_text(encoding="utf-8"))
            n = len(obj.get("pages", []) or [])
            print(f"[MCC-Hub] GET /api/layout -> {n} page(s) from {LAYOUT_PATH}")
            return obj
        print(f"[MCC-Hub] GET /api/layout -> NO FILE at {LAYOUT_PATH}")
    except Exception as e:
        print(f"[MCC-Hub] GET /api/layout FAILED: {e}")
    return {"version": "v1", "pages": []}

@app.put("/api/layout")
def put_layout(body: dict):
    """Store the shared layout. Hardened: ensures the config directory
    exists (a frozen-EXE install can be missing it), writes atomically
    (temp file + os.replace, so a crash mid-write can't truncate the
    layout), and reports failure as JSON instead of an opaque 500."""
    try:
        LAYOUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = LAYOUT_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(body, indent=2), encoding="utf-8")
        os.replace(tmp, LAYOUT_PATH)
        n = len(body.get("pages", []) or [])
        print(f"[MCC-Hub] PUT /api/layout -> wrote {n} page(s) to {LAYOUT_PATH}")
        return {"ok": True, "pages": n, "path": str(LAYOUT_PATH)}
    except Exception as e:
        print(f"[MCC-Hub] PUT /api/layout FAILED: {e}")
        return {"ok": False, "error": str(e)}


# ---- Serve index and assets explicitly so /ws is not intercepted ----
from fastapi.responses import FileResponse, HTMLResponse

@app.get("/", response_class=HTMLResponse)
def _root():
    return (WEB_DIR / "index.html").read_text(encoding="utf-8")

@app.get("/index.html", response_class=HTMLResponse)
def _root_index():
    # Serve the same file for /index.html as for /
    return (WEB_DIR / "index.html").read_text(encoding="utf-8")

@app.get("/app.js")
def _app_js():
    return FileResponse(str(WEB_DIR / "app.js"))

@app.get("/styles.css")
def _styles_css():
    return FileResponse(str(WEB_DIR / "styles.css"))

@app.get("/popout.html", response_class=HTMLResponse)
def _popout_html():
    """
    The popout window template. Renders a single widget chromeless and
    full-bleed, using ?popout=<id> to identify which widget belongs to it.
    See app.js POPOUT_ID detection for the rest of the flow.
    """
    return (WEB_DIR / "popout.html").read_text(encoding="utf-8")

@app.get("/checklist_widget.js")
def _checklist_widget():
    return FileResponse(str(WEB_DIR / "checklist_widget.js"))

@app.get("/api/default_checklist")
def get_default_checklist():
    """Try to serve checklist.txt from the working directory or web dir."""
    from fastapi.responses import PlainTextResponse
    import os
    candidates = [
        Path(os.getcwd()) / "checklist.txt",
        WEB_DIR / "checklist.txt",
        ROOT / "checklist.txt",
    ]
    for p in candidates:
        if p.exists():
            return PlainTextResponse(p.read_text(encoding="utf-8", errors="replace"))
    return PlainTextResponse("", status_code=404)

@app.get("/checklist_editor.js")
def _checklist_editor():
    return FileResponse(str(WEB_DIR / "checklist_editor.js"))

@app.get("/EXPRESSION_REFERENCE.md")
def _expression_reference():
    ref_file = WEB_DIR / "EXPRESSION_REFERENCE.md"
    if ref_file.exists():
        return FileResponse(str(ref_file), media_type="text/markdown")
    # Fallback if file doesn't exist
    return {"error": "EXPRESSION_REFERENCE.md not found in web directory"}

@app.get("/favicon.ico")
def _favicon():
    ico = WEB_DIR / "favicon.ico"
    if ico.exists():
        return FileResponse(str(ico))
    # harmless fallback
    return FileResponse(str(WEB_DIR / "index.html"))

# ---------- Models ----------
class RateReq(BaseModel):
    hz: float

class DOReq(BaseModel):
    index: int
    state: bool
    # None (default) = LOGICAL state; the channel's configured `invert` sets the pin
    # polarity in the bridge. Only legacy/explicit callers (checklist NO/NC) send a value.
    active_high: Optional[bool] = None

class BuzzReq(BaseModel):
    index: int
    hz: float
    active_high: Optional[bool] = None

class AOReq(BaseModel):
    index: int
    volts: float

# ---------- Load config/PID/script ----------
CFG_PATH    = active_files.path("config")
PID_PATH    = active_files.path("pid")
SCRIPT_PATH = active_files.path("script")
SCALES_PATH = active_files.path("scales")
EXPR_PATH   = active_files.path("expressions")
VFD_DRIVES_PATH    = active_files.path("vfd_drives")
VFD_MOTORS_PATH    = active_files.path("vfd_motors")
VFD_INSTANCES_PATH = active_files.path("vfd_instances")

# VFD manager (config-driven; loads the three JSON libraries and builds a
# controller per included instance). Built lazily after the app starts.
vfd_mgr = None
if _HAVE_VFD:
    try:
        vfd_mgr = VFDManager(CFG_DIR, names=_drive_names(*_VFD_ROLES))
        vfd_mgr.load_files()
        vfd_mgr.build(connect=True, do_setup=False)
        print(f"[MCC-Hub] VFD instances built: {len(vfd_mgr.controllers)}")
        # Verify Modbus comms (identify each drive) + idempotently initialize its
        # documented setup params (read-before-write -> EEPROM only written when a
        # value actually differs). Runs before the workers start.
        try:
            for _h in vfd_mgr.check_drives(do_setup=True):
                if _h.get("comms_ok"):
                    print(f"[MCC-Hub] VFD '{_h['name']}' OK on {_h.get('port')} ({_h.get('drive')})")
                else:
                    print(f"[MCC-Hub] *** VFD '{_h['name']}' COMMS FAILED: {_h.get('error')}")
        except Exception as _e:
            print(f"[MCC-Hub] VFD comms check failed: {_e}")
        # Serial I/O now runs ONLY on per-drive worker threads. The acq loop
        # reads snapshot_all() (in-memory) and never touches the RS-485 port,
        # so serial latency cannot stall the 50 Hz acquisition/control loop.
        vfd_mgr.start_workers()
        print(f"[MCC-Hub] VFD workers started: {len(getattr(vfd_mgr, 'workers', {}))}")
        try:
            import json as _json
            from vfd_driver import discover_vfd_params
            _exprs = _json.load(open(str(EXPR_PATH))).get("expressions", [])
            vfd_mgr.set_watch_all(discover_vfd_params(_exprs))
            print(f"[MCC-Hub] VFD watch list set for {len(_exprs)} expressions")
        except Exception as _e:
            print(f"[MCC-Hub] VFD watch-list setup failed: {_e}")
    except Exception as _e:
        print(f"[MCC-Hub] VFD manager init failed: {_e}")

# Stepper-drive manager (Modbus PR-mode; e.g. DM556RS feedwater pump). Mirrors
# vfd_mgr: config-driven, one controller + worker per included instance.
step_mgr = None
try:
    from stepper_driver import StepperManager
    step_mgr = StepperManager(CFG_DIR, names=_drive_names(*_STEP_ROLES))
    step_mgr.load_files()
    step_mgr.build(connect=True, do_setup=True)
    step_mgr.start_workers()
    print(f"[MCC-Hub] Stepper instances built: {len(step_mgr.controllers)}; "
          f"workers: {len(getattr(step_mgr, 'workers', {}))}")
except Exception as _e:
    print(f"[MCC-Hub] Stepper manager init failed: {_e}")

# Brushed-DC drive manager (e.g. Sabertooth 2x32 over USB plain text). Same shape
# as step_mgr, but several instances (motor 1 / motor 2) may share one serial
# port: the manager runs one worker per PORT and exposes one handle per instance.
brushed_mgr = None
try:
    from brushed_driver import BrushedManager
    brushed_mgr = BrushedManager(CFG_DIR, names=_drive_names(*_BRUSH_ROLES))
    brushed_mgr.load_files()
    brushed_mgr.build(connect=True, do_setup=True)
    brushed_mgr.start_workers()
    print(f"[MCC-Hub] Brushed instances built: {len(brushed_mgr.controllers)}; "
          f"workers: {len(getattr(brushed_mgr, 'workers', {}))}")
except Exception as _e:
    print(f"[MCC-Hub] Brushed manager init failed: {_e}")

# VFD status is polled on a slower cadence than the acq loop (serial is slow);
# the most recent decoded status per instance is cached here and folded into
# both the tick frame (for the widget) and the expression signal_state.
_vfd_status_cache = {}
_step_status_cache = {}   # latest stepper snapshot per instance (for STEP: reads)
_brush_status_cache = {}  # latest brushed-drive snapshot per instance (for BRUSH: reads)

# Brushed status props -> live snapshot keys (parallels _STEP_PROP_KEY)
_BRUSH_PROP_KEY = {'SPEED':'duty_pct','PCT':'duty_pct','DUTY':'duty_pct','POWER':'duty_pct',
 'CMD':'cmd_pct','TARGET':'target_pct','RAW':'duty_raw','CURRENT':'current_a','AMPS':'current_a',
 'I':'current_a','VOLTAGE':'battery_v','V':'battery_v','BATTERY':'battery_v','BUS':'battery_v',
 'TEMP':'temp_c','TEMPERATURE':'temp_c','ENABLED':'enabled','RUNNING':'running',
 'FAULT':'fault','ALARM':'fault','OK':'ok','WRITEFAULT':'__wf__'}

# Stepper status props -> live snapshot keys (parallels _VFD_PROP_KEY)
_STEP_PROP_KEY = {'VEL':'velocity','RPM':'velocity','SPEED':'velocity','POS':'position',
 'POSITION':'position','RUNNING':'running','ENABLED':'enabled','COMPLETE':'cmd_complete',
 'DONE':'cmd_complete','PATHCOMPLETE':'path_complete','HOMED':'homing_complete',
 'ALARM':'alarm','FAULT':'alarm','FAULTCODE':'alarm','WRITEFAULT':'__wf__'}

# --- VFD expression read mapping (approach B): status props -> live snapshot keys ---
_VFD_PROP_KEY = {'RPM':'rpm','HZ':'output_hz','FREQ':'output_hz','CURRENT':'output_current_a',
 'AMPS':'output_current_a','I':'output_current_a','VOLTAGE':'output_voltage_v','V':'output_voltage_v',
 'BUS':'bus_voltage_v','BUSV':'bus_voltage_v','DC':'bus_voltage_v','POWER':'output_power_w','W':'output_power_w',
 'TEMP':'drive_temp_c','TEMPERATURE':'drive_temp_c','ENABLED':'enabled','RUNNING':'enabled',
 'TORQUE':'output_torque','TQ':'output_torque','NM':'output_torque',
 'REVERSE':'__rev__','REV':'__rev__','FAULT':'faulted','FAULTCODE':'fault_code','WRITEFAULT':'__wf__',
 'OK':'link_ok','LINK':'link_ok'}
_last_vfd_write = {}   # (manager, drive, token) -> last value sent (on-change gating)
_drive_write_warned = {}   # same key -> True once we've warned a command went nowhere
_drive_write_time = {}   # same key -> monotonic time of last send (rate limiting)
# Continuous setpoints (RPM/HZ/VELOCITY) come out of the control loop at the tick
# rate (100-160 Hz, and the PI output dithers every tick), but a Modbus drive can
# only take a few commands/sec -- so we RATE-LIMIT + DEADBAND these per drive.token
# at wall-clock time: skip negligible changes, and send a meaningful change at most
# once per _DRIVE_MIN_INTERVAL. Discrete commands (ENABLE/DIR/STOP/...) are NOT
# rate-limited -- they're rare and important. Wall-clock timing means sim time
# acceleration doesn't change the serial send rate.
_DRIVE_RATELIMIT_TOKENS = {'RPM', 'HZ', 'VELOCITY', 'SPEED', 'PCT', 'DUTY', 'POWER'}
_DRIVE_MIN_INTERVAL = 0.25   # s; ~4 setpoint updates/sec per drive.token
_DRIVE_DEADBAND = {'RPM': 5.0, 'HZ': 0.5, 'VELOCITY': 2.0, 'SPEED': 0.2, 'PCT': 0.2, 'DUTY': 0.2, 'POWER': 0.2}

def _clear_drive_write_cache(manager=None):
    """Drop on-change history so the next expression write is RE-SENT to the
    drive. Called when a manager (re)builds its workers: the controllers are
    fresh (drive may have been power-cycled / re-homed) but _last_vfd_write
    still thinks the old values are in effect, which would suppress the
    commands that actually start the drive. manager=None clears everything."""
    for k in [k for k in _last_vfd_write if manager is None or k[0] == manager]:
        _last_vfd_write.pop(k, None)
        _drive_write_warned.pop(k, None)
        _drive_write_time.pop(k, None)
def _vfd_in_vals(backend, cache, step_cache=None, brush_cache=None):
    """Build vfd_in[] (ordered per backend.vfd_read_refs) from the in-memory snapshots.
    Refs tagged manager='stepper' / 'brushed' resolve from that family's snapshot;
    others are VFD."""
    out = []
    for r in (getattr(backend, 'vfd_read_refs', None) or []):
        if r.get('manager') == 'brushed':
            snap = (brush_cache or {}).get(r['drive'], {}) or {}
            if r['kind'] == 'status':
                key = _BRUSH_PROP_KEY.get(str(r['token']).upper())
                if key == '__wf__':  v = 1.0 if snap.get('write_fault') else 0.0
                elif key is None:    v = 0.0
                else:
                    raw = snap.get(key)
                    v = (1.0 if raw else 0.0) if isinstance(raw, bool) else (float(raw) if raw is not None else 0.0)
            else:
                raw = snap.get(r['token'])
                try: v = float(raw) if raw is not None else 0.0
                except (TypeError, ValueError): v = 0.0
            out.append(v)
            continue
        if r.get('manager') == 'stepper':
            snap = (step_cache or {}).get(r['drive'], {}) or {}
            if r['kind'] == 'status':
                key = _STEP_PROP_KEY.get(str(r['token']).upper())
                if key == '__wf__':  v = 1.0 if snap.get('write_fault') else 0.0
                elif key is None:    v = 0.0
                else:
                    raw = snap.get(key)
                    v = (1.0 if raw else 0.0) if isinstance(raw, bool) else (float(raw) if raw is not None else 0.0)
            else:
                raw = snap.get(r['token'])
                try: v = float(raw) if raw is not None else 0.0
                except (TypeError, ValueError): v = 0.0
            out.append(v)
            continue
        snap = (cache or {}).get(r['drive'], {}) or {}
        if r['kind'] == 'status':
            key = _VFD_PROP_KEY.get(str(r['token']).upper())
            if key == '__rev__':   v = 1.0 if snap.get('direction') == 'reverse' else 0.0
            elif key == '__wf__':  v = 1.0 if snap.get('write_fault') else 0.0
            elif key is None:      v = 0.0
            else:
                raw = snap.get(key)
                v = (1.0 if raw else 0.0) if isinstance(raw, bool) else (float(raw) if raw is not None else 0.0)
        else:
            raw = snap.get(r['token'])
            try: v = float(raw) if raw is not None else 0.0
            except (TypeError, ValueError): v = 0.0
        out.append(v)
    return out

_sim_dry_run = False   # set each tick: True = simulating with HW actuation suppressed

def _sim_dry_active() -> bool:
    """True when simEnable=1 AND simDriveHW=0 -> simulate the plant but DON'T
    drive the real relays/heaters/valves/VFD/stepper. Safe because the sim loop
    reads the command STATICS (makeupDuty, blowerRpmSet, ...), not the hardware,
    so the closed loop is unaffected. simDriveHW=1 = hardware-in-the-loop."""
    try:
        sm = cpp_backend.staticvar_map
        sv = cpp_backend.static_vars
        en = float(sv[sm['simEnable']]) if 'simEnable' in sm else 0.0
        drv = float(sv[sm['simDriveHW']]) if 'simDriveHW' in sm else 0.0
        return en >= 0.5 and drv < 0.5
    except Exception:
        return False

def _apply_vfd_write(w):
    """Route one expression drive write to the right manager's worker, on-change.
    manager='stepper' -> step_mgr; 'brushed' -> brushed_mgr; else vfd_mgr.
    kind=='cmd' -> request_command; else request_write (param/#reg)."""
    if _sim_dry_run:
        return   # dry simulation -> don't command the real VFD / stepper / brushed drive
    _m = w.get('manager')
    mgr = step_mgr if _m == 'stepper' else (brushed_mgr if _m == 'brushed' else vfd_mgr)
    if mgr is None:
        return
    k = (w.get('manager', 'vfd'), w.get('drive'), w.get('token'))
    _tok_u = str(w.get('token', '')).upper()
    if w.get('kind') == 'cmd' and _tok_u in _DRIVE_RATELIMIT_TOKENS:
        # Continuous setpoint: deadband vs the last SENT value + min interval, so
        # the fast/dithering control loop doesn't flood the slow Modbus bus.
        last = _last_vfd_write.get(k)
        if last is not None:
            try:
                if abs(float(w.get('value')) - float(last)) < _DRIVE_DEADBAND.get(_tok_u, 0.0):
                    return   # negligible change -- skip
            except (TypeError, ValueError):
                pass
            if (time.monotonic() - _drive_write_time.get(k, 0.0)) < _DRIVE_MIN_INTERVAL:
                return   # too soon since last send -- the latest value goes next window
    elif _last_vfd_write.get(k) == w.get('value'):
        return
    if w.get('kind') == 'cmd':
        ok = mgr.request_command(w['drive'], w.get('cmd') or w['token'], w['value'])
    else:
        vfy = False if str(w.get('token','')).startswith('#') else None
        ok = mgr.request_write(w['drive'], w['token'], w['value'], verify=vfy)
    if ok:
        _last_vfd_write[k] = w['value']
        _drive_write_time[k] = time.monotonic()
        _drive_write_warned.pop(k, None)
        # Stepper re-trigger safety: a stepper VELOCITY is a TRIGGER (re-runs the
        # PR move), not a held register like a VFD speed. When the drive is
        # stopped -- STOP, or ENABLE=0 (disable) -- drop the cached VELOCITY so
        # the next velocity command (even an identical rpm) is re-sent and
        # re-fires the move instead of being deduped away. ENABLE is written as
        # a level every tick, so this fires reliably on each stop.
        if w.get('manager') == 'stepper':
            _tok = str(w.get('token', '')).upper()
            if _tok == 'STOP' or (_tok == 'ENABLE' and float(w.get('value') or 0) < 1.0):
                _last_vfd_write.pop(('stepper', w.get('drive'), 'VELOCITY'), None)
    elif k not in _drive_write_warned:
        # Command went nowhere -- almost always the drive's worker isn't running
        # (instance not included, or it failed to connect at startup). Warn ONCE
        # per drive.token so an expression silently failing to move the drive is
        # visible instead of a mystery. Clears + re-warns if it recurs after a
        # successful send.
        _drive_write_warned[k] = True
        print(f"[DRIVE] {k[0]}:{k[1]}.{k[2]} = {w.get('value')} NOT delivered "
              f"-- is '{k[1]}' included + connected? (check startup connect line)",
              flush=True)
_vfd_poll_every = 10          # poll once per this many acq ticks
_vfd_poll_ctr = 0

if not CFG_PATH.exists():
    CFG_DIR.mkdir(parents=True, exist_ok=True)
    CFG_PATH.write_text(json.dumps(default_config(), indent=2))
if not PID_PATH.exists():
    PID_PATH.write_text(json.dumps({"loops": []}, indent=2))
if not SCRIPT_PATH.exists():
    SCRIPT_PATH.write_text(json.dumps({"events": []}, indent=2))
if not SCALES_PATH.exists():
    SCALES_PATH.write_text(json.dumps({"scales": []}, indent=2))

# ---- Pydantic v2-friendly loader with legacy script.json migration ----
from typing import Type

def _load_json_model(path: Path, model_cls: Type[BaseModel]):
    try:
        txt = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        txt = "{}"
    # First try fast path (JSON text)
    try:
        return model_cls.model_validate_json(txt)
    except Exception:
        pass
    # Fallback: parse into Python, fix legacy shapes, then validate
    try:
        data = json.loads(txt) if txt.strip() else {}
    except Exception as e:
        print(f"[MCC-Hub] JSON load failed for {path.name}: {e}; using defaults")
        data = {}
    # Legacy script.json was a top-level list -> wrap into {"events": [...]} and rewrite
    if model_cls.__name__ == "ScriptFile" and isinstance(data, list):
        print("[MCC-Hub] Migrating legacy script.json (list) -> {events:[...]}")
        data = {"events": data}
        try:
            path.write_text(json.dumps(data, indent=2))
        except Exception:
            pass
    try:
        return model_cls.model_validate(data)
    except Exception as e:
        print(f"[MCC-Hub] Validation failed for {path.name}: {e}; using defaults")
        # Minimal safe defaults per model
        if model_cls.__name__ == "AppConfig":
            return AppConfig.model_validate(default_config())
        if model_cls.__name__ == "PIDFile":
            return PIDFile.model_validate({"loops": []})
        if model_cls.__name__ == "ScriptFile":
            return ScriptFile.model_validate({"events": []})
        if model_cls.__name__ == "MotorFile":
            return MotorFile.model_validate({"motors": []})
        return model_cls.model_validate({})

app_cfg = _load_json_model(CFG_PATH, AppConfig)
print(f"[DEBUG] BEFORE migration: boards1608={app_cfg.boards1608 is not None}, board1608={app_cfg.board1608 is not None}")
app_cfg = migrate_config_to_board_centric(app_cfg)  # Auto-migrate old configs
app_cfg = migrate_counters_to_ctr(app_cfg)          # Auto-migrate legacy counter-AI -> first-class CTR
app_cfg = pad_board_channels(app_cfg)               # Pad to physical channel counts (8 DO etc.) so all pins show
print(f"[DEBUG] AFTER migration: boards1608={app_cfg.boards1608 is not None}, num_boards={len(app_cfg.boards1608) if app_cfg.boards1608 else 0}")
print(f"[DEBUG] After migration: {len(get_all_analogs(app_cfg))} AI channels, {len(get_all_thermocouples(app_cfg))} TC channels")
if app_cfg.boards1608:
    for i, board in enumerate(app_cfg.boards1608):
        print(f"[DEBUG] E-1608 board {i}: boardNum={board.boardNum}, enabled={board.enabled}, AI={len(board.analogs)}, DO={len(board.digitalOutputs)}, AO={len(board.analogOutputs)}")
pid_file = _load_json_model(PID_PATH, PIDFile)
script_file = _load_json_model(SCRIPT_PATH, ScriptFile)
MOTOR_PATH = active_files.path("motors")
motor_file = _load_json_model(MOTOR_PATH, MotorFile)
print("[MCC-Hub] Loaded config / pid / script / motor")

mcc = MCCBridge()
bridge = mcc  # alias for older handlers that still say 'bridge'

pid_mgr = PIDManager()
pid_mgr.load(pid_file)

motor_mgr = MotorManager()

# ---------- Serial Scale Manager ----------
import threading, re

class SerialScaleManager:
    """
    Reads weight values from serial scales via COM port (real or virtual,
    e.g. Moxa NPort in Real COM mode).  Each scale runs a background thread
    that opens the COM port with pyserial and parses ASCII weight lines.

    Supported formats:
        "   1234.5 g"           → 1234.5
        "ST,GS,+001234.5g"      → 1234.5  (Ruishan RD5002 stable/gross)
        "US,GS,+001234.5g"      → 1234.5  (unstable)
        "+001234.5"             → 1234.5
    """

    def __init__(self):
        self._scales: list[dict] = []
        self._values: list[float] = []
        self._threads: list[threading.Thread] = []
        self._stop_events: list[threading.Event] = []

    def load(self, path: Path):
        data = json.loads(path.read_text()) if path.exists() else {}
        self._scales = data.get("scales", [])
        self._restart_all()

    def save(self, path: Path):
        path.write_text(json.dumps({"scales": self._scales}, indent=2))

    def get_config(self) -> dict:
        return {"scales": self._scales}

    def set_config(self, data: dict, path: Path):
        self._scales = data.get("scales", [])
        self._restart_all()
        self.save(path)

    def get_values(self) -> list[float]:
        """Return offset-applied (tared) scale values for telemetry consumers.
        offset semantics: displayed = raw + offset (so a tare to target T from
        raw R produces offset = T - R; future raw X displays as X + offset)."""
        out = []
        for i, raw in enumerate(self._values):
            cfg = self._scales[i] if i < len(self._scales) else {}
            try:
                off = float(cfg.get("offset", 0.0))
            except (TypeError, ValueError):
                off = 0.0
            out.append(raw + off)
        return out

    def get_raw_values(self) -> list[float]:
        """Return un-tared raw values (used by the tare endpoint to compute
        new offsets without feedback)."""
        return list(self._values)

    def set_offsets(self, offsets: dict[int, float], path: Path):
        """Update offset on selected scale indices and persist scales.json.
        Does not restart reader threads (offset is applied at read-out, not
        in the serial reader itself)."""
        for idx, val in offsets.items():
            if 0 <= idx < len(self._scales):
                self._scales[idx]["offset"] = float(val)
        self.save(path)

    def _restart_all(self):
        for ev in self._stop_events:
            ev.set()
        for t in self._threads:
            t.join(timeout=2)
        self._threads = []
        self._stop_events = []
        self._values = [0.0] * len(self._scales)
        for i, cfg in enumerate(self._scales):
            ev = threading.Event()
            self._stop_events.append(ev)
            t = threading.Thread(target=self._reader, args=(i, cfg, ev), daemon=True)
            self._threads.append(t)
            if cfg.get("enabled", True):
                t.start()

    def _reader(self, idx: int, cfg: dict, stop: threading.Event):
        try:
            import serial
        except ImportError:
            print(f"[Scale{idx}] pyserial not installed — run: pip install pyserial")
            return

        port     = cfg.get("port", "COM1")
        baud     = int(cfg.get("baud", 9600))
        bytesize = int(cfg.get("bytesize", 8))
        parity   = cfg.get("parity", "N")
        stopbits = float(cfg.get("stopbits", 1))
        reconnect_delay = 3.0

        print(f"[Scale{idx}] Reader started: {port} {baud} {bytesize}{parity}{int(stopbits)}")
        while not stop.is_set():
            ser = None
            try:
                # Build Serial object without opening immediately so we can set
                # exclusive=False before open() — required for Moxa virtual COM ports
                # On Windows, use \\.\COMx device path to avoid Moxa driver quirks
                import sys as _sys
                port_path = port
                if _sys.platform == 'win32' and re.match(r'^COM\d+$', port, re.I):
                    port_path = f'\\\\.\\{port}'

                ser = serial.Serial()
                ser.port     = port_path
                ser.baudrate = baud
                ser.bytesize = bytesize
                ser.parity   = parity
                ser.stopbits = stopbits
                ser.timeout  = 1.0
                ser.rtscts   = False
                ser.dsrdtr   = False
                ser.xonxoff  = False
                ser.open()
                print(f"[Scale{idx}] Opened {port}")
                buf = ""
                while not stop.is_set():
                    # Read pattern: drain whatever's in the OS serial buffer
                    # immediately (no waiting), and only block on a 1-byte read
                    # when nothing is available. The previous ser.read(256) call
                    # would wait for either 256 bytes OR the 1-second timeout,
                    # and a 9 Hz scale at 9 bytes/line takes ~3 s to fill 256 b
                    # — so reads were timing out and lines were being processed
                    # in big bursts where intermediate values get overwritten in
                    # _values[idx] before the broadcast loop sees them. Hence
                    # the user-visible 2-3 Hz instead of the actual 9 Hz.
                    n_avail = ser.in_waiting
                    if n_avail > 0:
                        chunk = ser.read(n_avail).decode("ascii", errors="replace")
                    else:
                        chunk = ser.read(1).decode("ascii", errors="replace")
                    if not chunk:
                        continue
                    buf += chunk
                    while "\n" in buf or "\r" in buf:
                        line, buf = re.split(r"[\r\n]+", buf, maxsplit=1)
                        v = self._parse_line(line)
                        if v is not None:
                            self._values[idx] = v
            except Exception as e:
                print(f"[Scale{idx}] Error on {port}: {e}")
            finally:
                if ser and ser.is_open:
                    try: ser.close()
                    except: pass
            if not stop.is_set():
                stop.wait(reconnect_delay)
        print(f"[Scale{idx}] Reader stopped")

    @staticmethod
    def _parse_line(line: str) -> float | None:
        """Extract numeric weight value from a scale ASCII line."""
        # Strip Ruishan/Mettler-Toledo status prefix: "ST,GS," "US,NT," etc.
        line = re.sub(r'^[A-Z]{2},[A-Z]{2},', '', line.strip())
        m = re.search(r'[+-]?\d+\.?\d*', line)
        if m:
            try:
                return float(m.group())
            except ValueError:
                pass
        return None

scale_mgr = SerialScaleManager()
scale_mgr.load(SCALES_PATH)

# 2.13.43: Pico MCC-CTR4 pulse counters (flow meters). One poller thread; the
# acq loop stamps each channel's rate/total into the named statics before
# every evaluate() (same path as the E-TC digital inputs).
import pico_counter as _pico
PICO_PATH = active_files.path("pico")
pico_mgr = _pico.PicoCounterManager()
pico_mgr.load(PICO_PATH)

# 2.13.44: 80GHz Modbus radar level transmitter. One poller thread; the acq
# loop stamps radarDistMM/radarAgeS/radarOK before every evaluate(); the
# mm->mL calibration + source select (radar vs tank-gauge stick) live in
# SensorMux so they are visible and live-tunable.
import radar_level as _radar
RADAR_PATH = active_files.path("radar")
radar_mgr = _radar.RadarLevelManager()
radar_mgr.load(RADAR_PATH)

# Logic Elements
le_mgr = LEManager()
LE_PATH = active_files.path("logic")

def load_le():
    global le_mgr
    if LE_PATH.exists():
        try:
            data = json.loads(LE_PATH.read_text())
            le_mgr.load(data)
            log.info(f"[LE] Loaded {len(le_mgr.elements)} logic elements")
        except Exception as e:
            log.error(f"[LE] Failed to load: {e}")
            le_mgr = LEManager()
    else:
        log.info("[LE] No logic_elements.json found, creating default")
        LE_PATH.write_text(json.dumps({"elements": []}, indent=2))

load_le()

# Math Operators
math_mgr = MathOpManager()
MATH_PATH = active_files.path("math")

def load_math():
    global math_mgr
    if MATH_PATH.exists():
        try:
            data = json.loads(MATH_PATH.read_text())
            math_file = MathOpFile.model_validate(data)
            math_mgr.load(math_file)
            log.info(f"[MathOps] Loaded {len(math_mgr.operators)} math operators")
        except Exception as e:
            log.error(f"[MathOps] Failed to load: {e}")
            import traceback
            traceback.print_exc()
            math_mgr = MathOpManager()
    else:
        log.info("[MathOps] No math_operators.json found, creating default")
        MATH_PATH.write_text(json.dumps({"operators": []}, indent=2))

# Expression Manager
expr_mgr = ExpressionManager(filepath=str(EXPR_PATH))
log.info(f"[EXPR] Loaded {len(expr_mgr.expressions)} expressions")

# ============================================================================
# C++ EXPRESSION AUTO-COMPILATION
# ============================================================================
import subprocess

def should_recompile_cpp_expressions():
    """Check if C++ expressions need recompilation. Compares against the DLL that
    will actually be LOADED -- the latest VERSIONED one (highest number) -- AND the
    base DLL + metadata, so a manually-rebuilt base or a fresher metadata can't be
    masked by a stale high-numbered versioned DLL (which would mismatch the metadata)."""
    expr_json = EXPR_PATH
    cpp_file = Path("compiled/expressions.cpp")

    if not expr_json.exists():
        return False

    if not cpp_file.exists():
        log.info("[CPP-EXPR] C++ source not found, will generate")
        return True

    # The loader picks the highest-numbered versioned DLL; compare against THAT.
    _compiled = Path("compiled")
    _vers = list(_compiled.glob(f"expressions_v*{DLL_EXT}")) if _compiled.exists() else []
    try:
        dll_file = max(_vers, key=lambda p: int(p.stem.split('_v')[1])) if _vers else Path(f"compiled/expressions{DLL_EXT}")
    except Exception:
        dll_file = Path(f"compiled/expressions{DLL_EXT}")

    if not dll_file.exists():
        log.info("[CPP-EXPR] DLL not found, will compile")
        return True

    dll_mtime = dll_file.stat().st_mtime
    # Recompile if expressions / pid / scales OR the freshly-built base DLL / metadata
    # are newer than the versioned DLL we'd load.
    for ref in (expr_json, PID_PATH, SCALES_PATH, CFG_PATH,
                Path(f"compiled/expressions{DLL_EXT}"), Path("compiled/expr_metadata.json")):
        try:
            if ref.exists() and ref.stat().st_mtime > dll_mtime:
                log.info(f"[CPP-EXPR] {ref.name} newer than loaded DLL ({dll_file.name}), will recompile")
                return True
        except Exception:
            pass

    return False

def compile_cpp_expressions(dll_name: str = "compiled/expressions.dll"):
    """Generate C++ code and compile to versioned DLL"""
    global DLL_VERSION, CURRENT_DLL_PATH
    
    try:
        # Increment DLL version for hot-reload
        DLL_VERSION += 1
        versioned_dll = f"compiled/expressions_v{DLL_VERSION}{DLL_EXT}"
        
        log.info("[CPP-EXPR] ========== COMPILING EXPRESSIONS ==========")
        log.info(f"[CPP-EXPR] Target: {versioned_dll}")
        log.info("[CPP-EXPR] Generating C++ code from expressions...")
        
        try:
            import expr_to_cpp
            success = expr_to_cpp.compile_all_expressions(
                str(EXPR_PATH),
                str(CFG_PATH),
                "compiled",
                scales_file=str(SCALES_PATH),
                pid_file=str(PID_PATH)
            )
            
            if not success:
                log.error("[CPP-EXPR] Failed to generate C++ code")
                DLL_VERSION -= 1  # Revert version
                return False
            
            log.info("[CPP-EXPR] ✓ C++ code generated")
            
        except Exception as e:
            log.error(f"[CPP-EXPR] Error generating C++ code: {e}")
            DLL_VERSION -= 1  # Revert version
            import traceback
            traceback.print_exc()
            return False
        
        # Compile using compile_cpp module
        log.info("[CPP-EXPR] Compiling C++ to DLL...")
        import compile_cpp
        success = compile_cpp.compile_expressions(versioned_dll)
        
        if not success:
            log.error("[CPP-EXPR] Compilation failed")
            DLL_VERSION -= 1  # Revert version
            return False
        
        # Load new DLL first
        new_dll_path = versioned_dll
        log.info(f"[CPP-EXPR] Loading new DLL: {new_dll_path}")
        
        # Store old DLL path for cleanup
        old_dll_path = CURRENT_DLL_PATH
        
        # Update current DLL path BEFORE deleting old one
        CURRENT_DLL_PATH = versioned_dll
        
        # Now delete old DLL (after new one is set as current)
        if old_dll_path and old_dll_path != new_dll_path and Path(old_dll_path).exists():
            try:
                Path(old_dll_path).unlink()
                log.info(f"[CPP-EXPR] ✓ Deleted old DLL: {old_dll_path}")
            except Exception as e:
                log.warning(f"[CPP-EXPR] Could not delete old DLL: {e}")
        
        log.info(f"[CPP-EXPR] ✓ Compilation complete: {versioned_dll}")
        log.info("[CPP-EXPR] ========== COMPILATION COMPLETE ==========")
        return True
        
    except Exception as e:
        log.error(f"[CPP-EXPR] Unexpected error: {e}")
        import traceback
        traceback.print_exc()
        DLL_VERSION -= 1  # Revert version on error
        return False

def load_cpp_backend(dll_path: str = "compiled/expressions.dll"):
    """Try to load the C++ expression backend"""
    try:
        from cpp_expr_backend import CPPExpressionBackend
        backend = CPPExpressionBackend(dll_path=dll_path)
        
        if backend:
            log.info(f"[CPP-EXPR] ✓ C++ expression backend loaded from {dll_path}")
            log.info(f"[CPP-EXPR] ✓ Loaded metadata: {backend.num_expressions} expressions")
            return backend
        else:
            log.info("[CPP-EXPR] C++ backend not available, using Python")
            return None
            
    except Exception as e:
        log.warning(f"[CPP-EXPR] Could not load C++ backend: {e}")
        # QUARANTINE a corrupt lib (7/27: a kill-mid-compile left a 0-byte .so;
        # every boot after "loaded" it, failed, and silently ran the PYTHON
        # evaluator -- half-working control, phases advancing but seeds/drive
        # routing wrong). Move the corpse aside so the staleness check triggers
        # a fresh compile on the next pass instead of repeating the fallback.
        try:
            import os as _os
            if _os.path.exists(dll_path) and _os.path.getsize(dll_path) < 10000:
                _os.replace(dll_path, dll_path + ".corrupt")
                log.error(f"[CPP-EXPR] QUARANTINED short/corrupt lib {dll_path} -- will recompile")
        except Exception as _qe:
            log.warning(f"[CPP-EXPR] quarantine failed: {_qe}")
        return None


def _session_logger_opts():
    """Logging-mode kwargs for SessionLogger from config.json (2.13.14):
    logMode 'eco' -> decimate to logHz + daily rotation + retention pruning
    (self-hosted rigs / Raspberry Pi on SD storage); 'full' (default) ->
    every tick into one session.csv, exactly the historical behavior."""
    try:
        with open(CFG_PATH, encoding="utf-8") as _f:
            _c = json.load(_f)
    except Exception:
        return {}
    if str(_c.get("logMode") or "full").lower() != "eco":
        return {}
    hz = float(_c.get("logHz") or 1.0)
    return {"min_interval": 1.0 / max(0.1, hz), "rotate_daily": True,
            "retain_days": int(_c.get("logRetainDays") or 30)}


def _collect_known_log_columns() -> list:
    """
    Harvest every gvar_/bvar_ column name the logger should know about
    BEFORE any frame arrives, so they're folded into the header at finalise
    time and the slow rewrite path never has to fire for them.

    Sources (whichever are populated at call time — works for both C++ and
    Python backends):
      * cpp_backend.staticvar_map   (compiled static var names)
      * cpp_backend.buttonvar_map   (button var names exposed to C++)
      * expr_global_vars.list_all() (Python evaluator's runtime statics)

    Returns:
        list of column names in stable, deduplicated order.
    """
    cols = []
    seen = set()

    def _add(prefix, names):
        for n in names:
            c = f"{prefix}{n}"
            if c not in seen:
                seen.add(c)
                cols.append(c)

    # From the C++ backend (most authoritative — generated by the codegen
    # from the actual expression source).
    try:
        if cpp_backend is not None:
            if hasattr(cpp_backend, 'staticvar_map'):
                _add("gvar_", cpp_backend.staticvar_map.keys())
            if hasattr(cpp_backend, 'buttonvar_map'):
                _add("bvar_", cpp_backend.buttonvar_map.keys())
    except Exception as e:
        log.debug(f"[LOG-COLS] cpp_backend harvest failed: {e}")

    # From the Python evaluator's runtime statics (covers any statics
    # discovered after a Python-path eval ran but before C++ caught up).
    try:
        py_globals = expr_global_vars.list_all() or {}
        _add("gvar_", py_globals.keys())
    except Exception as e:
        log.debug(f"[LOG-COLS] python globals harvest failed: {e}")

    return cols


def _collect_log_col_names() -> dict:
    """Friendly names for the ai/ao/do/tc/expr CSV columns so the log header
    reads 'EvapPress','MakeupHtr','MakeupControl',... instead of ai0/do0/expr5.
    Best-effort: any source that errors just leaves those columns generic."""
    names = {}
    for key, getter in (("ai", get_all_analogs), ("ao", get_all_analog_outputs),
                        ("do", get_all_digital_outputs), ("tc", get_all_thermocouples)):
        try:
            names[key] = [getattr(c, "name", "") for c in getter(app_cfg)]
        except Exception:
            pass
    try:
        names["expr"] = [e.name for e in expr_mgr.expressions]
    except Exception:
        pass
    return names

# Auto-compile if needed.
# Seed DLL_VERSION from the highest existing versioned DLL so a rebuild increments
# ABOVE it -- the new DLL becomes the highest-numbered one the loader picks, instead
# of overwriting a low number and leaving a stale high-N DLL to be loaded.
try:
    _vp = list(Path("compiled").glob(f"expressions_v*{DLL_EXT}"))
    if _vp:
        DLL_VERSION = max(int(p.stem.split('_v')[1]) for p in _vp)
except Exception:
    pass
cpp_backend = None
if should_recompile_cpp_expressions():
    if compile_cpp_expressions():
        # Load the versioned DLL we just compiled
        cpp_backend = load_cpp_backend(CURRENT_DLL_PATH if CURRENT_DLL_PATH else "compiled/expressions.dll")
    else:
        # 2.13.6: compile FAILED (typically an installed target machine with no
        # MSVC). A shipped/previous DLL is still vastly better than the python
        # fallback -- and on installed targets the 'stale' signal is usually a
        # LIE (PyInstaller onefile extraction scrambles the bundled files'
        # mtimes, making expressions.json look newer than the DLL it was built
        # with). Load the newest DLL we can find; its bundled expr_metadata.json
        # matches it, so the pair is self-consistent.
        log.warning("[CPP-EXPR] Recompile failed/unavailable -- loading the existing DLL anyway "
                    "(if expressions.json truly changed since it was built, re-save on a machine with MSVC)")
        _cdir = Path("compiled")
        _dlls = list(_cdir.glob(f"expressions_v*{DLL_EXT}")) if _cdir.exists() else []
        if _dlls:
            _latest = max(_dlls, key=lambda p: int(p.stem.split('_v')[1]))
            CURRENT_DLL_PATH = str(_latest)
            DLL_VERSION = int(_latest.stem.split('_v')[1])
            cpp_backend = load_cpp_backend(CURRENT_DLL_PATH)
        else:
            cpp_backend = load_cpp_backend("compiled/expressions.dll")
else:
    # Find the latest versioned DLL
    compiled_dir = Path("compiled")
    if compiled_dir.exists():
        dll_files = list(compiled_dir.glob(f"expressions_v*{DLL_EXT}"))
        if dll_files:
            # Get highest version number
            latest_dll = max(dll_files, key=lambda p: int(p.stem.split('_v')[1]))
            CURRENT_DLL_PATH = str(latest_dll)
            DLL_VERSION = int(latest_dll.stem.split('_v')[1])
            cpp_backend = load_cpp_backend(CURRENT_DLL_PATH)
            log.info(f"[CPP-EXPR] Using existing DLL: {CURRENT_DLL_PATH}")
        else:
            # No versioned DLL, try old format
            cpp_backend = load_cpp_backend("compiled/expressions.dll")
    else:
        cpp_backend = load_cpp_backend("compiled/expressions.dll")

USE_CPP_EXPRESSIONS = cpp_backend is not None

if USE_CPP_EXPRESSIONS:
    log.info("[CPP-EXPR] ✓✓✓ USING C++ EXPRESSIONS (50-500× faster!) ✓✓✓")
else:
    log.info("[EXPR] Using Python expression evaluator")
# ============================================================================

# Button variables storage (synchronized from frontend)
button_vars: Dict[str, float] = {}
# 2.13.56: engine-written toggle DOs are re-sent this often (s) even when unchanged.
DO_REASSERT_S = 2.0
# AUTO-RESTART (2.13.53): pending re-press of Run after an expression-requested Stop.
_AUTO_RESTART = {"pending": False, "t": 0.0}

load_math()

# AO Enable Gate Tracking
# Track desired values separately from what's actually written to hardware
ao_desired_values = [0.0, 0.0]  # Desired voltage for each AO
ao_last_gate_state = [True, True]  # Track if gate was enabled last tick

# Initialize motors from config
for idx, motor_cfg in enumerate(motor_file.motors):
    if motor_cfg.include:
        motor_mgr.add_motor(idx, motor_cfg.model_dump())

# Filters per AI ch (configured by config.json -> analogs[i].cutoffHz)
lpf = OnePoleLPFBank()
# Filters per TC ch (configured by config.json -> thermocouples[i].cutoffHz)
lpf_tc = OnePoleLPFBank()

ws_clients: List[WebSocket] = []

# ---- PER-CLIENT SENDERS, LATEST-FRAME-WINS (2.13.37, russ 10/6: indicators
# lagged the DO bits by seconds). broadcast() used to await send_text per
# client inline: one slow link (Cloudflare tunnel, busy kiosk browser)
# backpressured the fan-out and stale tick frames piled up in transport
# buffers -- the UI matched the logic, just late, drifting later. Each client
# now has a mailbox + pump task: a new tick frame REPLACES the pending one
# (only the freshest is ever in flight), while non-tick messages (hello,
# disk_alert, check_event, cl_host, console) queue in order, never dropped.
_ws_tx: dict = {}   # WebSocket -> {"tick": str|None, "q": deque, "ev": asyncio.Event, "task": Task}

async def _ws_tx_pump(ws: "WebSocket", st: dict):
    """Drain one client's mailbox: ordered messages first, then the freshest
    tick frame. Any send failure ends the pump; the endpoint's receive loop
    sees the disconnect and does the cleanup."""
    try:
        while True:
            await st["ev"].wait()
            st["ev"].clear()
            while st["q"]:
                await ws.send_text(st["q"].popleft())
            t = st["tick"]
            st["tick"] = None
            if t is not None:
                await ws.send_text(t)
    except Exception:
        pass  # dead link -- endpoint finally{} removes the client

# ---- SYSTEMD WATCHDOG (Pi): the unit runs Type=notify + WatchdogSec. We pet
# systemd ONLY while the control loop is provably healthy: ticks advancing and
# DO writes not stuck failing (wedged-handle signature). A crash, a hung loop,
# or a dead hardware path all starve the watchdog -> systemd restarts us ->
# boot-time safe-init drives every DO OFF. No-op off-systemd (no NOTIFY_SOCKET).
acq_tick_count = 0

def _sd_notify(msg: str):
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    try:
        import socket as _sk
        if addr.startswith("@"):
            addr = chr(0) + addr[1:]
        _s = _sk.socket(_sk.AF_UNIX, _sk.SOCK_DGRAM)
        _s.sendto(msg.encode(), addr)
        _s.close()
    except Exception:
        pass

# ---- MACHINE LIFETIME TOTALS (russ 7/28): energyKWh + energyProdL persist in
# machineTotals.json -- loaded into the statics at boot, saved once a minute
# (atomic tmp+rename; trivial SD wear). These are MONOTONIC odometers: only
# EDITING THE FILE (server stopped) legitimately resets them, so any observed
# drop (statics reset from an expression save, button, etc.) is treated as
# illegitimate and the saved values are RESTORED instead of overwritten.
MACHINE_TOTALS_KEYS = ("energyKWh", "energyProdL")

def _totals_backend_get():
    try:
        if cpp_backend and hasattr(cpp_backend, "staticvar_map"):
            out = {}
            for k in MACHINE_TOTALS_KEYS:
                i = cpp_backend.staticvar_map.get(k)
                if i is None:
                    return None
                v = float(cpp_backend.static_vars[i])
                out[k] = v if v == v else 0.0   # NaN guard
            return out
    except Exception:
        pass
    return None

def _totals_backend_set(vals):
    try:
        if cpp_backend and hasattr(cpp_backend, "staticvar_map"):
            for k in MACHINE_TOTALS_KEYS:
                i = cpp_backend.staticvar_map.get(k)
                if i is not None:
                    cpp_backend.static_vars[i] = float(vals.get(k, 0.0))
            return True
    except Exception as e:
        print(f"[TOTALS] backend set failed: {e}")
    return False

_machine_totals = {k: 0.0 for k in MACHINE_TOTALS_KEYS}

def _load_machine_totals():
    global _machine_totals
    p = CFG_DIR / "machineTotals.json"
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            _machine_totals = {k: float(d.get(k, 0.0)) for k in MACHINE_TOTALS_KEYS}
    except Exception as e:
        print(f"[TOTALS] load failed (starting from zero): {e}")
    if _totals_backend_set(_machine_totals):
        print("[TOTALS] lifetime totals loaded: " +
              ", ".join(f"{k}={_machine_totals[k]:.4f}" for k in MACHINE_TOTALS_KEYS))

def _save_machine_totals():
    p = CFG_DIR / "machineTotals.json"
    tmp = CFG_DIR / "machineTotals.json.tmp"
    body = dict(_machine_totals)
    body["note"] = "MACHINE LIFETIME totals -- edit ONLY with the server stopped to reset"
    tmp.write_text(json.dumps(body, indent=2))
    os.replace(str(tmp), str(p))

async def _machine_totals_task():
    global _machine_totals
    while True:
        await asyncio.sleep(60)
        cur = _totals_backend_get()
        if cur is None:
            continue
        dropped = any(cur[k] < _machine_totals[k] - 0.0005 for k in MACHINE_TOTALS_KEYS)
        if dropped:
            # statics were reset out from under us -- restore, never persist a wipe
            _totals_backend_set(_machine_totals)
            print("[TOTALS] statics reset detected -- lifetime totals RESTORED")
            continue
        changed = any(abs(cur[k] - _machine_totals[k]) > 0.0005 for k in MACHINE_TOTALS_KEYS)
        if changed:
            _machine_totals = cur
            try:
                _save_machine_totals()
            except Exception as e:
                print(f"[TOTALS] save failed: {e}")

# ---- DEMIST TOTAL (russ 12/11): demistTotalL is integrated by the GearPumps
# expression from the demist meter (picoRate1). It must survive restarts and
# statics resets (expression save/recompile), so it persists in demistTotal.json
# with the same drop guard as the lifetime odometers: an observed drop that did
# not come through /api/demist/reset is a reset of the statics -> RESTORE. The
# canister settings are owned by the Demist canister dialog and pushed back into
# the statics whenever they differ (e.g. Setpoints re-init after a recompile).
DEMIST_TOTAL_KEY = "demistTotalL"
DEMIST_SETTING_KEYS = ("demistCanEn", "demistCanL", "demistCanWarnL")
_DEMIST_DEFAULTS = {"demistCanEn": 1.0, "demistCanL": 18.9, "demistCanWarnL": 17.0}
_demist = {"demistTotalL": 0.0, **_DEMIST_DEFAULTS, "history": []}

def _statics_get(keys):
    try:
        if cpp_backend and hasattr(cpp_backend, "staticvar_map"):
            out = {}
            for k in keys:
                i = cpp_backend.staticvar_map.get(k)
                if i is None:
                    return None
                v = float(cpp_backend.static_vars[i])
                out[k] = v if v == v else 0.0
            return out
    except Exception:
        pass
    return None

def _statics_set(vals):
    try:
        if cpp_backend and hasattr(cpp_backend, "staticvar_map"):
            ok = True
            for k, v in vals.items():
                i = cpp_backend.staticvar_map.get(k)
                if i is None:
                    ok = False
                    continue
                cpp_backend.static_vars[i] = float(v)
            return ok
    except Exception as e:
        print(f"[DEMIST] statics set failed: {e}")
    return False

def _demist_push_all():
    return _statics_set({k: _demist[k] for k in (DEMIST_TOTAL_KEY,) + DEMIST_SETTING_KEYS})

def _load_demist():
    p = CFG_DIR / "demistTotal.json"
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            _demist[DEMIST_TOTAL_KEY] = float(d.get(DEMIST_TOTAL_KEY, 0.0))
            for k in DEMIST_SETTING_KEYS:
                _demist[k] = float(d.get(k, _DEMIST_DEFAULTS[k]))
            _demist["history"] = list(d.get("history", []))[-50:]
    except Exception as e:
        print(f"[DEMIST] load failed (starting from zero): {e}")
    if _demist_push_all():
        print(f"[DEMIST] total loaded: {_demist[DEMIST_TOTAL_KEY]:.3f} L "
              f"(canister {'ON' if _demist['demistCanEn'] >= 0.5 else 'off'}, "
              f"{_demist['demistCanL']:.1f} L, warn {_demist['demistCanWarnL']:.1f} L)")

def _save_demist():
    p = CFG_DIR / "demistTotal.json"
    tmp = CFG_DIR / "demistTotal.json.tmp"
    body = {k: _demist[k] for k in (DEMIST_TOTAL_KEY,) + DEMIST_SETTING_KEYS}
    body["history"] = _demist["history"][-50:]
    body["note"] = "demist total (L) + canister settings -- managed by Menu > Demist canister"
    tmp.write_text(json.dumps(body, indent=2))
    os.replace(str(tmp), str(p))

async def _demist_task():
    while True:
        await asyncio.sleep(15)
        cur = _statics_get((DEMIST_TOTAL_KEY,) + DEMIST_SETTING_KEYS)
        if cur is None:
            continue
        if cur[DEMIST_TOTAL_KEY] < _demist[DEMIST_TOTAL_KEY] - 0.001:
            _demist_push_all()
            print("[DEMIST] statics reset detected -- demist total + settings RESTORED")
            continue
        if any(abs(cur[k] - _demist[k]) > 1e-6 for k in DEMIST_SETTING_KEYS):
            _statics_set({k: _demist[k] for k in DEMIST_SETTING_KEYS})
        if abs(cur[DEMIST_TOTAL_KEY] - _demist[DEMIST_TOTAL_KEY]) > 0.0005:
            _demist[DEMIST_TOTAL_KEY] = cur[DEMIST_TOTAL_KEY]
            try:
                _save_demist()
            except Exception as e:
                print(f"[DEMIST] save failed: {e}")

def _demist_view():
    live = _statics_get((DEMIST_TOTAL_KEY,))
    tot = live[DEMIST_TOTAL_KEY] if live else _demist[DEMIST_TOTAL_KEY]
    return {"ok": True, "totalL": tot, "totalGal": tot / 3.785411784,
            "settings": {k: _demist[k] for k in DEMIST_SETTING_KEYS},
            "history": _demist["history"][-20:], "live": live is not None}

# ---- CITRIC IN THE SYSTEM (russ 12/22): an interrupted clean used to forget that
# cleaner was still inside, and the next DRAIN or Run purge pumped it into the
# feedwater. CleaningMode sets static.citricIn from FILL on and raises citricClr when
# RETURN has proven the pot empty. The server owns the memory: saved on every change,
# re-stamped before every tick (a restart or recompile re-inits the statics to 0).
_citric = {"in": False, "since": None}

def _citric_path():
    return CFG_DIR / "citricState.json"

def _save_citric():
    p = _citric_path()
    tmp = CFG_DIR / "citricState.json.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"in": _citric["in"], "since": _citric["since"],
                       "note": "1 = citric may be in the system -- managed by CleaningMode"}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(str(tmp), str(p))
    except Exception as e:
        print(f"[CLEAN] citric state SAVE FAILED: {e}")

def _load_citric():
    p = _citric_path()
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            _citric["in"] = bool(d["in"])
            _citric["since"] = d.get("since")
    except Exception as e:
        _citric["in"] = True    # unreadable: assume the unsafe case, the operator can clear it
        print(f"[CLEAN] citric state unreadable ({e}) -- assuming citric IS in the system")
    if _citric["in"]:
        print(f"[CLEAN] CITRIC MAY BE IN THE SYSTEM (since {_citric['since']}) -- Run blocked until it is returned")

def _citric_set(v):
    if _citric["in"] == bool(v):
        return
    _citric["in"] = bool(v)
    _citric["since"] = time.strftime("%Y-%m-%d %H:%M:%S") if v else None
    _save_citric()
    print(f"[CLEAN] citric in the system: {'YES' if v else 'no (cleared)'}")

def _citric_before_tick(dry):
    if _citric["in"] and not dry:
        _statics_set({"citricIn": 1.0})

def _citric_after_tick(dry):
    cur = _statics_get(("citricIn", "citricClr"))
    if cur is None or dry:
        return
    if cur["citricClr"] >= 0.5:
        _statics_set({"citricClr": 0.0, "citricIn": 0.0})
        _citric_set(False)
    elif cur["citricIn"] >= 0.5:
        _citric_set(True)

@app.get("/api/clean/citric")
def citric_get():
    return {"ok": True, "in": _citric["in"], "since": _citric["since"]}

@app.post("/api/clean/citric")
async def citric_clear(request: Request):
    """Operator override {"in": 0}: the cleaner was drained by hand."""
    try:
        want = float((await request.json()).get("in", 1))
    except Exception:
        want = 1.0
    if want >= 0.5:
        return JSONResponse({"ok": False, "error": "only {in: 0} is accepted"}, status_code=400)
    cur = _statics_get(("cleanState",))
    if cur and 2 <= cur["cleanState"] <= 4:
        return JSONResponse({"ok": False, "error": "cleaning is running -- stop it first"}, status_code=409)
    _statics_set({"citricIn": 0.0, "citricClr": 0.0})
    _citric_set(False)
    return citric_get()

@app.get("/api/demist")
def demist_get():
    return _demist_view()

@app.post("/api/demist/settings")
async def demist_settings(request: Request):
    d = await request.json()
    try:
        en = 1.0 if float(d.get("demistCanEn", _demist["demistCanEn"])) >= 0.5 else 0.0
        cap = float(d.get("demistCanL", _demist["demistCanL"]))
        warn = float(d.get("demistCanWarnL", _demist["demistCanWarnL"]))
    except Exception:
        return JSONResponse({"ok": False, "error": "numbers only"}, status_code=400)
    if not (0.5 <= cap <= 2000) or not (0 < warn <= cap):
        return JSONResponse({"ok": False, "error": "need 0.5 <= capacity <= 2000 L and 0 < warning <= capacity"},
                            status_code=400)
    _demist.update(demistCanEn=en, demistCanL=cap, demistCanWarnL=warn)
    _statics_set({k: _demist[k] for k in DEMIST_SETTING_KEYS})
    _save_demist()
    print(f"[DEMIST] settings: canister {'ON' if en else 'off'}, {cap:.2f} L, warn {warn:.2f} L")
    return _demist_view()

@app.post("/api/demist/reset")
async def demist_reset(request: Request):
    """Canister emptied (or offboard total reset): log the volume, zero the total."""
    try:
        d = await request.json()
    except Exception:
        d = {}
    reason = str(d.get("reason") or "reset")[:40]
    import time as _t
    live = _statics_get((DEMIST_TOTAL_KEY,))
    prev = max(_demist[DEMIST_TOTAL_KEY], live[DEMIST_TOTAL_KEY] if live else 0.0)
    _demist["history"].append({"t": _t.strftime("%Y-%m-%d %H:%M:%S"), "totalL": round(prev, 3),
                               "reason": reason})
    _demist["history"] = _demist["history"][-50:]
    _demist[DEMIST_TOTAL_KEY] = 0.0
    _statics_set({DEMIST_TOTAL_KEY: 0.0})
    _save_demist()
    print(f"[DEMIST] RESET ({reason}) at {prev:.3f} L")
    return {**_demist_view(), "previousL": prev}

# ---- MACHINE SITE (russ 11/4): the measured ATMOSPHERIC reference the MVR
# suction floor is relative to (static atmPressRef, captured by BlowerControl
# during a long idle, provisionally at the first-ever run start). Not an
# odometer -- it legitimately moves with weather and altitude -- so no
# monotonic guard: load at boot, save on any change, restore only when a
# statics reset (recompile) zeroes it (a real capture is never 0).
MACHINE_SITE_KEYS = ("atmPressRef",)
_machine_site = {k: 0.0 for k in MACHINE_SITE_KEYS}

def _site_backend_get():
    try:
        if cpp_backend and hasattr(cpp_backend, "staticvar_map"):
            out = {}
            for k in MACHINE_SITE_KEYS:
                i = cpp_backend.staticvar_map.get(k)
                if i is None:
                    return None
                v = float(cpp_backend.static_vars[i])
                out[k] = v if v == v else 0.0
            return out
    except Exception:
        pass
    return None

def _site_backend_set(vals):
    try:
        if cpp_backend and hasattr(cpp_backend, "staticvar_map"):
            for k in MACHINE_SITE_KEYS:
                i = cpp_backend.staticvar_map.get(k)
                if i is not None and float(vals.get(k, 0.0)) > 0:
                    cpp_backend.static_vars[i] = float(vals.get(k, 0.0))
            return True
    except Exception as e:
        print(f"[SITE] backend set failed: {e}")
    return False

def _load_machine_site():
    global _machine_site
    p = CFG_DIR / "machineSite.json"
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            _machine_site = {k: float(d.get(k, 0.0)) for k in MACHINE_SITE_KEYS}
    except Exception as e:
        print(f"[SITE] load failed (no site reference yet): {e}")
    if any(_machine_site[k] > 0 for k in MACHINE_SITE_KEYS) and _site_backend_set(_machine_site):
        print("[SITE] site reference loaded: " +
              ", ".join(f"{k}={_machine_site[k]:.3f}" for k in MACHINE_SITE_KEYS))

def _save_machine_site():
    p = CFG_DIR / "machineSite.json"
    tmp = CFG_DIR / "machineSite.json.tmp"
    body = dict(_machine_site)
    body["note"] = ("MACHINE SITE -- measured atmospheric reference (psia as the EvapPress channel reads it); "
                    "re-measured on every long idle. Delete this file to fall back to evapPressMin.")
    tmp.write_text(json.dumps(body, indent=2))
    os.replace(str(tmp), str(p))

def _site_reseed():
    """Put the persisted site reference back into the statics RIGHT AFTER a
    backend swap (recompile resets statics to file defaults -> atmPressRef 0).
    Closes the 11/5 race: RUN pressed inside the 60s poll window let the
    provisional run-start capture grab the sealed rig's residual pressure and
    the poll then persisted it over the operator's Set Ambient value."""
    if any(_machine_site[k] > 0 for k in MACHINE_SITE_KEYS) and _site_backend_set(_machine_site):
        print("[SITE] site reference re-seeded after backend swap: " +
              ", ".join(f"{k}={_machine_site[k]:.3f}" for k in MACHINE_SITE_KEYS))

async def _machine_site_task():
    global _machine_site
    # FAST polls for the first ~90s: the boot-time _load_machine_site() lands
    # BEFORE acquisition start, which re-inits the DLL statics and WIPES the
    # reference (journal 11/5: loaded 12:47:11, statics reset restored only at
    # the first 60s poll 12:48:11) -- a RUN pressed in that minute re-opens the
    # provisional-capture race. 2s polls close it; steady state stays 60s.
    n = 0
    while True:
        await asyncio.sleep(2 if n < 45 else 60)
        n += 1
        cur = _site_backend_get()
        if cur is None:
            continue
        if any(cur[k] <= 0 < _machine_site[k] for k in MACHINE_SITE_KEYS):
            _site_backend_set(_machine_site)      # statics reset zeroed it -> restore the measured value
            print("[SITE] statics reset detected -- site reference RESTORED")
            continue
        if any(abs(cur[k] - _machine_site[k]) > 0.001 for k in MACHINE_SITE_KEYS):
            _machine_site = cur
            try:
                _save_machine_site()
                print("[SITE] site reference saved: " +
                      ", ".join(f"{k}={cur[k]:.3f}" for k in MACHINE_SITE_KEYS))
            except Exception as e:
                print(f"[SITE] save failed: {e}")

# ---- BAROMETER (russ 11/11): a Bosch BMP388/390 on the Pi's I2C bus
# (/dev/i2c-1, addr 0x77/0x76) replaces the retired in-vessel atmospheric
# capture -- the vessel could never be its own barometer through a trap-prone
# vent line. When the sensor is present and healthy its reading (slow EMA) is
# stamped into the atmPressRef static continuously; the machineSite task then
# persists changes exactly as before. No sensor = silent no-op and the
# operator-entered reference (mandatory run-start prompt / Set Ambient) stays
# in charge. Readings outside 13..16 psia are treated as a broken sensor and
# never touch the reference.
# 2.13.42: cadence 10 s (russ 11/16: "read the sensor every 10s and update the
# barometric reference ... in case weather brings in a front"); raw reading and
# sensor temperature also land in the baroPsi / baroTempC statics for the dashboard.
_BARO_PERIOD_S = 10.0
_BARO_EMA_ALPHA = 0.3          # per sample at 10 s -> ~30 s time constant
_BARO_LOST_MISSES = 30         # consecutive failed reads before 'sensor lost' (~5 min)
_baro = {"chip": None, "psi": None, "temp": None, "err": None}

def _baro_stamp(name, value):
    """Write a float into a named static if the loaded expression set declares it."""
    try:
        if cpp_backend and hasattr(cpp_backend, "staticvar_map"):
            i = cpp_backend.staticvar_map.get(name)
            if i is not None:
                cpp_backend.static_vars[i] = float(value)
    except Exception:
        pass

async def _baro_task():
    try:
        import bmp388 as _bmp
        dev = await asyncio.to_thread(_bmp.probe)
    except Exception as e:
        _baro["err"] = f"probe failed: {e}"
        print(f"[BARO] probe failed: {e}")
        return
    if dev is None:
        print("[BARO] no BMP388/390 on i2c-1 -- operator-entered atmospheric reference in charge")
        return
    print(f"[BARO] {dev.chip} at 0x{dev.addr:02X} -- live atmospheric reference ACTIVE")
    _baro["chip"] = dev.chip
    ema = None
    bad = 0
    while True:
        await asyncio.sleep(_BARO_PERIOD_S)
        try:
            psi, t = await asyncio.to_thread(dev.read_psi)
        except Exception as e:
            bad += 1
            if bad == 3:
                print(f"[BARO] reads failing: {e}")
            if bad > _BARO_LOST_MISSES:    # ~5 min dead: freeze the last reference, hand back to the operator
                _baro["chip"] = None
                _baro["err"] = f"sensor lost: {e}"
                print("[BARO] sensor LOST -- reference frozen at last value; operator prompt back in charge")
                return
            continue
        bad = 0
        if not (13.0 <= psi <= 16.0):
            _baro["err"] = f"implausible {psi:.3f} psia -- ignored"
            continue
        ema = psi if ema is None else ema + (psi - ema) * _BARO_EMA_ALPHA
        _baro["psi"] = round(ema, 4)
        _baro["temp"] = round(t, 2)
        _baro["err"] = None
        _baro_stamp("atmPressRef", ema)     # the suction-floor reference (smoothed)
        _baro_stamp("baroPsi", psi)         # dashboard: latest raw reading (psia)
        _baro_stamp("baroTempC", t)         # dashboard: sensor temperature (degC)

async def _watchdog_monitor():
    last_ticks = -1
    while True:
        await asyncio.sleep(5)
        healthy = True
        if run_task is not None and not run_task.done():
            healthy = (acq_tick_count != last_ticks)          # loop must advance
            if getattr(mcc, "_do_fail_streak", 0) > 500:      # ~2s of pure write failure
                healthy = False
        last_ticks = acq_tick_count
        if healthy:
            _sd_notify("WATCHDOG=1")
        else:
            print("[WATCHDOG] control loop unhealthy -- withholding pet (systemd will restart us)")
session_logger: Optional[SessionLogger] = None
run_task: Optional[asyncio.Task] = None
# Get acquisition rate from first enabled E-1608 board
acq_rate_hz: float = 100.0  # Default
if app_cfg.boards1608:
    for board in app_cfg.boards1608:
        if board.enabled:
            acq_rate_hz = max(1.0, board.sampleRateHz)
            break
_need_reconfig_filters = False

@app.on_event("startup")
def _on_startup():
    print("[MCC-Hub] FastAPI startup")
    # Print versions for verification
    import app_models
    import mcc_bridge
    print(f"[VERSIONS] server.py: {SERVER_VERSION}")
    print(f"[VERSIONS] app_models.py: {getattr(app_models, '__version__', 'unknown')}")
    print(f"[VERSIONS] mcc_bridge.py: {getattr(mcc_bridge, '__version__', 'unknown')}")

@app.on_event("shutdown")
def _on_shutdown():
    print("[MCC-Hub] FastAPI shutdown")
    try:
        if vfd_mgr: vfd_mgr.stop_workers()
        if step_mgr: step_mgr.stop_workers()
        if brushed_mgr: brushed_mgr.disconnect_all()   # zeroes every channel (no drive-side timeout)
        pico_mgr.stop()
    except Exception: pass
    motor_mgr.disconnect_all()
    print("[MCC-Hub] Motors disconnected")

async def broadcast(msg: dict):
    try:
        # Chokepoint NaN/Inf guard. Some frame fields (notably static_vars,
        # built from the C++ backend after per-field scrubbing) can still hold
        # a non-finite float -- an MVR static like superheatIn/deltaT/evapTsat
        # sits at NaN until an expression fills it. json.dumps defaults to
        # allow_nan=True, which emits a bare `NaN` token; that is invalid JSON,
        # so the browser's JSON.parse rejects the WHOLE frame and the charts
        # freeze. clean_for_json turns NaN/Inf into null, and allow_nan=False
        # makes any straggler raise here (logged + frame dropped) instead of
        # silently poisoning the wire.
        txt = json.dumps(clean_for_json(msg), separators=(",", ":"), allow_nan=False)
    except Exception as e:
        print(f"[WS] JSON serialization failed: {e}")
        print(f"[WS] Message type: {msg.get('type')}")
        import traceback
        traceback.print_exc()
        return
    
    # Fill each client's mailbox and return -- no awaits, so a slow client
    # can never stall the acquisition loop or delay the others. Tick frames
    # replace (latest wins); everything else queues in order.
    is_tick = (msg.get("type") == "tick")
    for ws in list(ws_clients):
        st = _ws_tx.get(ws)
        if st is None:
            continue   # connecting: hello/console snapshot not sent yet
        if is_tick:
            st["tick"] = txt
        else:
            st["q"].append(txt)
        st["ev"].set()

async def acq_loop():
    """
    Main acquisition loop.

    - Samples the hardware at acq_rate_hz (AI).
    - Samples thermocouples at a much lower fixed rate (TC_RATE_HZ).
    - Runs scaling, LPF, and PIDs on every AI sample.
    - Logs every LOG_EVERY samples.
    - Broadcasts to the browser at a lower fixed UI rate (~TARGET_UI_HZ),
      regardless of acq_rate_hz, to avoid overloading the websocket/JS.
    """
    global session_logger, _need_reconfig_filters, _vfd_poll_ctr, _vfd_status_cache, _step_status_cache, _brush_status_cache

    # Target UI update rate (for charts/widgets)
    TARGET_UI_HZ = 25.0
    # Max TC read rate; TCs are slow, don't hammer them every AI sample
    TC_RATE_HZ = 10.0

    ticks = 0
    log_ctr = 0
    bcast_ctr = 0
    # LATE-HARDWARE RETRY (Pi/rig): if configured DAQs were absent at open(),
    # re-run discovery every ~10s off-thread until they appear (mcc_bridge
    # 2.6.1). Off the control thread because the discovery broadcast blocks.
    _hw_retry_last = 0.0
    _hw_retry_pending = False

    print(f"[MCC-Hub] Acquisition loop starting @ {acq_rate_hz} Hz")
    last = time.perf_counter()

    # Prepare filters from config
    all_analogs = get_all_analogs(app_cfg)
    cutoff_list = [a.cutoffHz for a in all_analogs]
    print(f"[DEBUG] Configuring LPF: {len(all_analogs)} channels, cutoffs={cutoff_list}")
    lpf.configure(
        rate_hz=acq_rate_hz,
        cutoff_list=cutoff_list,
    )
    lpf_tc.configure(
        rate_hz=acq_rate_hz,
        cutoff_list=[tc.cutoffHz for tc in get_all_thermocouples(app_cfg)],
    )

    # Start session logging folder
    session_dir = LOGS_DIR / datetime.now().strftime("%Y%m%d_%H%M%S")
    session_dir.mkdir(parents=True, exist_ok=True)
    # Pre-declare gvar_/bvar_ columns from the loaded expression engine so
    # they're in the header from the start — avoids per-variable CSV rewrite
    # warnings when the first frame containing those vars arrives.
    known_cols = _collect_known_log_columns()
    if known_cols:
        log.info(f"[Logger] Pre-declared {len(known_cols)} known columns at startup")
    session_logger = SessionLogger(session_dir, known_columns=known_cols,
                                   col_names=_collect_log_col_names(),
                                   **_session_logger_opts())
    await broadcast({"type": "session", "dir": session_dir.name})
    print(f"[MCC-Hub] Logging to {session_dir}")

    # Start hardware
    try:
        mcc.open(app_cfg)
        print("[MCC-Hub] Hardware open() complete")
        
        # Initialize analog outputs to startup values
        # Set multiple times because hardware may reset to default (often 1V for AO0)
        print("[MCC-Hub] Initializing AOs to startup values...")
        for attempt in range(3):  # Try 3 times
            for i, ao_cfg in enumerate(get_all_analog_outputs(app_cfg)):
                if ao_cfg.include:
                    try:
                        mcc.set_ao(i, ao_cfg.startupV)
                        if attempt == 0:
                            print(f"[MCC-Hub]   AO{i} -> {ao_cfg.startupV}V (startup)")
                    except Exception as e:
                        if attempt == 0:
                            print(f"[MCC-Hub]   AO{i} FAILED: {e}")
            await asyncio.sleep(0.05)  # Small delay between attempts
        
        print("[MCC-Hub] AO initialization complete")
        
    except Exception as e:
        print(f"[MCC-Hub] Hardware open() failed: {e}")

    # TC throttling state
    last_tc_vals: List[float] = []
    last_tc_time = time.perf_counter()
    min_tc_interval = 1.0 / max(1.0, TC_RATE_HZ)
    last_din_vals: dict = {}  # E-TC digital inputs, read at the TC cadence (slow switches)
    
    # PID telemetry from previous cycle (for cascade control)
    last_pid_telemetry: List[Dict] = []
    math_tel: List[Dict] = []  # Math telemetry for current cycle
    last_expr_outputs: List[float] = []  # Expression outputs from previous cycle
    expr_tel: List[Dict] = []  # Expression telemetry for current cycle

    try:
        while True:
            # Pacing from current acquisition rate (responds to /api/acq/rate)
            dt = 1.0 / max(1.0, acq_rate_hz)
            now = time.perf_counter()
            to_sleep = dt - (now - last)
            if to_sleep > 0:
                await asyncio.sleep(to_sleep)
            last = time.perf_counter()

            # Late-hardware retry (see above): cheap flag checks per tick.
            if (not _hw_retry_pending) and (last - _hw_retry_last) > 10.0:
                _hw_retry_last = last
                try:
                    if mcc.missing_hardware():
                        _hw_retry_pending = True
                        def _retry_done(_t):
                            nonlocal _hw_retry_pending
                            _hw_retry_pending = False
                        _t = asyncio.create_task(asyncio.to_thread(mcc.reopen_missing))
                        _t.add_done_callback(_retry_done)
                except Exception:
                    _hw_retry_pending = False

            # Reconfigure LPF if rate changed
            if _need_reconfig_filters:
                lpf.configure(
                    rate_hz=acq_rate_hz,
                    cutoff_list=[a.cutoffHz for a in get_all_analogs(app_cfg)],
                )
                lpf_tc.configure(
                    rate_hz=acq_rate_hz,
                    cutoff_list=[tc.cutoffHz for tc in get_all_thermocouples(app_cfg)],
                )
                _need_reconfig_filters = False
                print(f"[MCC-Hub] Reconfigured LPF for rate {acq_rate_hz} Hz")

            # --- Read AI every tick ---
            try:
                ai_raw = mcc.read_ai_all()
            except Exception as e:
                print(f"[MCC-Hub] AI read failed: {e}")
                ai_raw = [0.0] * 8

            # --- Read TCs at a much lower rate ---
            now_tc = time.perf_counter()
            if now_tc - last_tc_time >= min_tc_interval:
                try:
                    last_tc_vals = mcc.read_tc_all()
                except Exception as e:
                    print(f"[MCC-Hub] TC read failed: {e}")
                    # keep last_tc_vals as-is on failure
                try:
                    last_din_vals = mcc.read_etc_dins()  # E-TC DIO inputs (same slow cadence)
                except Exception:
                    pass
                last_tc_time = now_tc
            
            # Apply offset and LPF to TC values
            tc_vals: List[float] = []
            for i, raw in enumerate(last_tc_vals):
                try:
                    offset = get_all_thermocouples(app_cfg)[i].offset if i < len(get_all_thermocouples(app_cfg)) else 0.0
                    val = raw + offset
                    val = lpf_tc.apply(i, val)
                    tc_vals.append(val)
                except Exception:
                    tc_vals.append(raw)

            # --- Scale + LPF AI values ---
            ai_scaled: List[float] = []
            for i, raw in enumerate(ai_raw):
                try:
                    m = get_all_analogs(app_cfg)[i].slope
                    b = get_all_analogs(app_cfg)[i].offset
                except Exception:
                    m, b = 1.0, 0.0
                y = m * raw + b
                y = lpf.apply(i, y)
                ai_scaled.append(y)

            # --- Hardware counters (CTR) -- a first-class input type, own array (not AI). ---
            # Filled from board.counters[] (rate or rollover-safe total); read in
            # expressions as "CTR:Name". Order == get_all_counters() == ctr[] indices.
            ctr_vals: List[float] = [0.0] * len(get_all_counters(app_cfg))
            try:
                mcc.read_counters(ctr_vals, time.perf_counter())
            except Exception as e:
                print(f"[MCC-Hub] counter read failed: {e}")
            # Dry-run gate: when simulating without hardware-in-the-loop, suppress
            # all physical actuation (relays/heaters/valves/VFD/stepper). do[]/ao[]
            # still reflect the commands for the UI, and the sim reads the command
            # statics, so the closed loop is unaffected.
            _dry = _sim_dry_active()
            globals()['_sim_dry_run'] = _dry   # seen by _apply_vfd_write

            # Drive PWM-mode DOs (software PWM at the tick rate)
            if not _dry:
                try:
                    mcc.pwm_step(time.perf_counter())
                except Exception:
                    pass

            # Get DO/AO snapshot BEFORE PID and LE evaluation
            # (needed for both LE inputs and PID gate checking)
            ao = mcc.get_ao_snapshot()
            do = mcc.get_do_snapshot()

            # --- Math Operators ---
            # Evaluate first so LEs can use math outputs
            # Use previous cycle's PID data (avoids circular dependency)
            math_tel = math_mgr.evaluate_all({
                "ai": ai_scaled,
                "ao": ao,
                "tc": tc_vals,
                "pid": last_pid_telemetry,  # Previous cycle PID data
                "le": []    # LEs haven't been evaluated with math yet
            }, bridge=mcc)

            # --- Logic Elements ---
            # Evaluate AFTER Math but BEFORE PIDs so PIDs can use LE outputs as enable gates
            le_outputs = le_mgr.evaluate_all({
                "ai": ai_scaled,
                "ao": ao,
                "do": do,
                "tc": tc_vals,
                "pid": [],  # PIDs haven't run yet
                "math": math_tel  # Now LEs can use math outputs
            })
            le_tel = le_mgr.get_telemetry()

            # --- PIDs (may drive DO/AO) ---
            # Pass DO/LE/Math/Expr state so PIDs can use them
            # Pass previous cycle's PID and Expr telemetry for inputs/gates
            telemetry = pid_mgr.step(
                ai_vals=ai_scaled,
                tc_vals=tc_vals,
                bridge=mcc,
                do_state=do,
                le_state=le_tel,  # Now has updated LE state with math
                pid_prev=last_pid_telemetry,
                math_outputs=[m.get("output", 0.0) for m in math_tel],
                expr_outputs=last_expr_outputs,  # Previous cycle's expression outputs
                sample_rate_hz=acq_rate_hz
            )
            
            # Store for next cycle
            last_pid_telemetry = telemetry

            # --- Logic Elements (Re-evaluation) ---
            # Re-evaluate LEs after PIDs so LEs can use PID outputs as inputs
            le_outputs = le_mgr.evaluate_all({
                "ai": ai_scaled,
                "ao": ao,
                "do": do,
                "tc": tc_vals,
                "pid": telemetry,
                "math": math_tel  # Keep math available
            })
            le_tel = le_mgr.get_telemetry()

            # --- Expressions ---
            # Evaluate expressions after everything else so they can see all signal states
            try:
                tc_count = len(get_all_thermocouples(app_cfg)) if get_all_thermocouples(app_cfg) else 0
                
                if USE_CPP_EXPRESSIONS and cpp_backend is not None:
                    # Stamp the system monotonic clock (ms) into static.sysMs BEFORE
                    # evaluating, so expressions derive their REAL delta-time from it
                    # (accurate timing, independent of the nominal tick period).
                    try:
                        _ims = cpp_backend.staticvar_map.get('sysMs')
                        if _ims is not None:
                            cpp_backend.static_vars[_ims] = time.perf_counter() * 1000.0
                    except Exception:
                        pass
                    # Stamp E-TC digital inputs (DIO-as-input, e.g. High-Level switch) into
                    # their named static vars, so SensorMux muxes them as real sensors. In
                    # sim mode SensorMux computes the same y-signal from the model, ignoring
                    # this. No-op if no DINs configured or no hardware.
                    try:
                        for _sv, _v in last_din_vals.items():
                            _idx = cpp_backend.staticvar_map.get(_sv)
                            if _idx is not None:
                                cpp_backend.static_vars[_idx] = _v
                    except Exception:
                        pass
                    # 2.13.43: Pico pulse-counter rates/totals -> their named statics
                    # (picoRate0.. / picoTotal0.. by default; no-op when not declared).
                    try:
                        for _sv, _v in pico_mgr.get_static_writes().items():
                            _idx = cpp_backend.staticvar_map.get(_sv)
                            if _idx is not None:
                                cpp_backend.static_vars[_idx] = _v
                    except Exception:
                        pass
                    # 2.13.44: radar level -> radarDistMM/radarAgeS/radarOK
                    try:
                        for _sv, _v in radar_mgr.get_static_writes().items():
                            _idx = cpp_backend.staticvar_map.get(_sv)
                            if _idx is not None:
                                cpp_backend.static_vars[_idx] = _v
                    except Exception:
                        pass
                    # 2.13.54: DAQ health -> daqOK (1 = every enabled E-1608/E-TC answering)
                    # + daqWho (1 = an E-1608 down, 2 = an E-TC down). Interlocks holds the
                    # start / trips on it (daqLinkErr). No-op when the statics aren't declared.
                    try:
                        _dw = float(mcc.daq_who())
                        for _sv, _v in (("daqOK", 1.0 if _dw == 0 else 0.0), ("daqWho", _dw)):
                            _idx = cpp_backend.staticvar_map.get(_sv)
                            if _idx is not None:
                                cpp_backend.static_vars[_idx] = _v
                    except Exception:
                        pass
                    _citric_before_tick(_dry)
                    # Use C++ backend (FAST! 50-500× speedup)
                    cpp_results = cpp_backend.evaluate(
                        ai_vals=ai_scaled,
                        ao_vals=ao,
                        tc_vals=tc_vals,
                        do_vals=do,
                        # STRIDE-4 per loop [out, err, pv, sp] for "PID:Name"(.OUT/.ERR/.PV/.SP).
                        # NB the telemetry key is 'out' (alias 'u') -- the old tel.get('output')
                        # didn't exist, so every PID value entering expressions was 0.
                        pid_vals=[v for tel in telemetry for v in (
                            float(tel.get('out', tel.get('u', 0.0)) or 0.0),
                            float(tel.get('err', 0.0) or 0.0),
                            float(tel.get('pv', 0.0) or 0.0),
                            float(tel.get('sp', (tel.get('pv', 0.0) or 0.0) + (tel.get('err', 0.0) or 0.0)) or 0.0))],
                        button_vars=button_vars,  # CRITICAL: Pass buttonVars!
                        scale_vals=scale_mgr.get_values(),  # Serial scales for "Scale:Foo" refs
                        vfd_in_vals=_vfd_in_vals(cpp_backend, _vfd_status_cache, _step_status_cache, _brush_status_cache),  # VFD + STEP reads (approach B)
                        ctr_vals=ctr_vals  # hardware counters for "CTR:Name" reads
                    )
                    _citric_after_tick(_dry)
                    # NORMAL-STOP HOOK (2.13.52, russ 12/11 output tank full: 'not really an
                    # error but a nominal stop condition ... we just need to stop'): an
                    # expression sets static.sysStopReq = 1 -> drop the Run button exactly as
                    # a Stop press / POST /api/button_vars would, then clear the request.
                    # buttonVars are an INPUT to the expressions (the UI owns them), so this
                    # is the only clean way for the control logic to end a run.
                    try:
                        _sri = cpp_backend.staticvar_map.get("sysStopReq")
                        if _sri is not None and float(cpp_backend.static_vars[_sri]) >= 0.5:
                            cpp_backend.static_vars[_sri] = 0.0
                            if float(button_vars.get("runSystem", 0) or 0) >= 0.5:
                                button_vars["runSystem"] = 0.0
                                print("[STOP] expressions requested a NORMAL STOP (static.sysStopReq) "
                                      "-- runSystem button -> 0")
                    except Exception as _sre:
                        print(f"[STOP] sysStopReq hook failed: {_sre}")
                    # AUTO-RESTART HOOK (2.13.53, russ 12/11 pm 'make auto restarts do a full
                    # stop and run'): static.sysRestartReq = 1 -> Stop now, then press Run
                    # again once the engine has seen the Stop (IDLE) -- the full start
                    # sequence re-checks temperatures, purges/primes and re-arms the warm-up.
                    try:
                        _svm = cpp_backend.staticvar_map
                        _rqi = _svm.get("sysRestartReq")
                        if _rqi is not None and float(cpp_backend.static_vars[_rqi]) >= 0.5:
                            cpp_backend.static_vars[_rqi] = 0.0
                            if float(button_vars.get("runSystem", 0) or 0) >= 0.5:
                                button_vars["runSystem"] = 0.0
                                _AUTO_RESTART["pending"] = True
                                _AUTO_RESTART["t"] = time.monotonic()
                                print("[RESTART] expressions requested an AUTO-RESTART (static.sysRestartReq) "
                                      "-- Stop now, Run again once IDLE")
                        if _AUTO_RESTART["pending"]:
                            _age = time.monotonic() - _AUTO_RESTART["t"]
                            _ph = _svm.get("mvrPhase"); _rs = _svm.get("runSystem")
                            _idle = ((_ph is None or float(cpp_backend.static_vars[_ph]) < 0.5) and
                                     (_rs is None or float(cpp_backend.static_vars[_rs]) < 0.5))
                            if (float(button_vars.get("shutdown", 0) or 0) >= 0.5 or
                                    float(button_vars.get("emptying", 0) or 0) >= 0.5 or
                                    float(button_vars.get("runSystem", 0) or 0) >= 0.5):
                                _AUTO_RESTART["pending"] = False
                                print("[RESTART] auto-restart cancelled (Run/shutdown/emptying changed meanwhile)")
                            elif _age >= 1.0 and _idle:
                                button_vars["runSystem"] = 1.0
                                _AUTO_RESTART["pending"] = False
                                print(f"[RESTART] engine IDLE after {_age:.1f} s -- runSystem button -> 1 (full start)")
                            elif _age > 20.0:
                                _AUTO_RESTART["pending"] = False
                                print("[RESTART] auto-restart ABANDONED -- engine never reached IDLE in 20 s")
                    except Exception as _rre:
                        print(f"[RESTART] sysRestartReq hook failed: {_rre}")
                    
                    # Convert to same format as Python evaluator
                    expr_tel = []
                    for i in range(len(expr_mgr.expressions)):
                        expr_tel.append({
                            'name': expr_mgr.expressions[i].name,
                            'output': cpp_results['results'][i],
                            'enabled': expr_mgr.expressions[i].enabled,
                            'error': None,
                            'locals': cpp_results.get('local_vars_per_expr', {}).get(i, {}),  # Get locals for this expr
                            'hw_writes': cpp_results['hw_writes_per_expr'][i],
                            'branches': {},
                            'executed_lines': [],  # Empty list (not set!) for JSON
                            'do_writes': cpp_results['do_writes'],  # Correct!
                            'ao_writes': cpp_results['ao_writes']   # Correct!
                        })
                    
                    # Apply hardware writes from C++ - only write what changed
                    # Track last DO state to avoid redundant writes
                    if not hasattr(cpp_backend, '_last_do_state'):
                        cpp_backend._last_do_state = {}
                    # 2.13.55: outputs were re-initialized OFF (board reconnected) or a write
                    # failed -> the cache no longer matches the pins, send everything again
                    _dg = getattr(mcc, "do_gen", 0)
                    if getattr(cpp_backend, "_do_gen_seen", None) != _dg:
                        cpp_backend._do_gen_seen = _dg
                        cpp_backend._last_do_state.clear()
                    # 2.13.56 RE-ASSERT (russ 12/23, mist relay stuck ON with the engine at
                    # OFF): on-change writes never corrected a pin changed behind the cache
                    # (UI DO button, script step, lost latch). Re-send every engine-owned
                    # toggle DO every DO_REASSERT_S.
                    _now_ra = time.monotonic()
                    if _now_ra - getattr(cpp_backend, "_do_reassert_t", 0.0) >= DO_REASSERT_S:
                        cpp_backend._do_reassert_t = _now_ra
                        cpp_backend._last_do_state.clear()
                    
                    for ch, val in cpp_results['do_writes'].items():
                        try:
                            # The frame's do[] is for DISPLAY -> always carry the
                            # raw commanded value (PWM duty 0..1, or 0/1 for a
                            # digital DO). Previously a PWM duty was only kept
                            # when the hardware PWM dict existed (is_pwm); with no
                            # E-1608 open (e.g. simulating), is_pwm is False so the
                            # duty was thresholded to 0 unless ==1, making PWM
                            # heater indicators read off at any partial duty.
                            do[ch] = val
                            if _dry:
                                pass   # dry sim: display only, no relay actuation
                            elif mcc.is_pwm(ch):
                                mcc.set_pwm_duty(ch, val)   # val = 0..1 duty (raw)
                            elif cpp_backend._last_do_state.get(ch) != val:
                                mcc.set_do(ch, val >= 1.0)   # channel's configured invert applies (was hardcoded active_high=True)
                                cpp_backend._last_do_state[ch] = val
                        except Exception as e:
                            print(f"[CPP-DO] Failed to write DO{ch}={val}: {e}")
                    
                    for ch, val in cpp_results['ao_writes'].items():
                        try:
                            ao[ch] = val
                            if not _dry:
                                mcc.set_ao(ch, val)   # dry sim -> display only
                        except Exception as e:
                            print(f"[CPP-AO] Failed to write AO{ch}={val}: {e}")

                    # VFD writes (approach B): commands vs registers, on-change
                    for w in cpp_results.get('vfd_writes', []) or []:
                        _apply_vfd_write(w)
                else:
                    # Stamp the system monotonic clock (ms) for accurate expression timing
                    try:
                        from expr_engine import global_vars as _gv
                        _gv['sysMs'] = time.perf_counter() * 1000.0
                    except Exception:
                        pass
                    # Use Python evaluator (slower but always works)
                    expr_tel = expr_mgr.evaluate_all({
                        "ai": ai_scaled,
                        "ao": ao,
                        "do": do,
                        "tc": tc_vals,
                        "ctr": ctr_vals,  # hardware counters (CTR:Name)
                        "pid": telemetry,
                        "math": math_tel,
                        "le": le_tel,
                        "expr": last_expr_outputs,
                        "scales": scale_mgr.get_values(),  # Read-only serial scale values
                        "vfd": _vfd_status_cache,  # live VFD status for "VFD:Name".PROP reads
                        "stepper": _step_status_cache,  # live stepper status for "STEP:Name".PROP reads
                        "brushed": _brush_status_cache,  # live brushed-drive status for "BRUSH:Name".PROP reads
                        "buttonVars": button_vars,
                        "ai_list": [{"name": ch.name} for ch in get_all_analogs(app_cfg)],
                        "ao_list": [{"name": ch.name} for ch in get_all_analog_outputs(app_cfg)],
                        "tc_list": [{"name": ch.name} for ch in get_all_thermocouples(app_cfg)],
                        "ctr_list": [{"name": ch.name} for ch in get_all_counters(app_cfg)],
                        "do_list": [{"name": ch.name} for ch in get_all_digital_outputs(app_cfg)],
                        "pid_list": [{"name": loop.name} for loop in pid_mgr.meta],
                        "math_list": [{"name": op.name} for op in math_mgr.operators],
                        "le_list": [{"name": elem.name} for elem in le_mgr.elements],
                        "expr_list": [{"name": expr.name} for expr in expr_mgr.expressions],
                        "scale_list": [{"name": sc.get("name", f"Scale{i}")}
                                       for i, sc in enumerate(scale_mgr._scales)]
                    }, bridge=mcc, sample_rate_hz=acq_rate_hz)
                    # VFD writes from the Python evaluator (fallback path)
                    for w in getattr(expr_mgr, "last_vfd_writes", []) or []:
                        _apply_vfd_write(w)
                
                # Extract expr outputs for use in PID gates and other systems
                expr_outputs = [e.get("output", 0.0) for e in expr_tel]
                
                # Store for next cycle (PIDs will use these as gates/inputs)
                last_expr_outputs = expr_outputs
                
            except Exception as e:
                print(f"[EXPR] Evaluation error: {e}")
                import traceback
                traceback.print_exc()
                # Keep previous values on error
                expr_outputs = last_expr_outputs if last_expr_outputs else [0.0] * len(expr_mgr.expressions)
            
            # --- Logic Elements (Third pass - can now see expressions) ---
            # Re-evaluate LEs one more time so they can use expression outputs
            le_outputs = le_mgr.evaluate_all({
                "ai": ai_scaled,
                "ao": ao,
                "do": do,
                "tc": tc_vals,
                "pid": telemetry,
                "math": math_tel,
                "expr": expr_outputs  # Now LEs can see current cycle expressions
            })
            le_tel = le_mgr.get_telemetry()

            # --- AO Enable Gating ---
            # Check gates and apply/restore values as needed
            global ao_desired_values, ao_last_gate_state
            
            for i, ao_cfg in enumerate(get_all_analog_outputs(app_cfg)):
                if not ao_cfg.include:
                    continue
                    
                if ao_cfg.enable_gate:
                    # Check the enable signal
                    enable_signal = False
                    
                    if ao_cfg.enable_kind == "do":
                        if ao_cfg.enable_index < len(do):
                            enable_signal = bool(do[ao_cfg.enable_index])
                    elif ao_cfg.enable_kind == "le":
                        if ao_cfg.enable_index < len(le_tel):
                            enable_signal = le_tel[ao_cfg.enable_index].get("output", False)
                    elif ao_cfg.enable_kind == "math":
                        if ao_cfg.enable_index < len(math_tel):
                            enable_signal = math_tel[ao_cfg.enable_index].get("output", 0.0) >= 1.0
                    elif ao_cfg.enable_kind == "expr":
                        if ao_cfg.enable_index < len(expr_outputs):
                            enable_signal = expr_outputs[ao_cfg.enable_index] >= 1.0
                    
                    # Check for state transitions
                    was_enabled = ao_last_gate_state[i] if i < len(ao_last_gate_state) else True
                    
                    if enable_signal and not was_enabled:
                        # Transition: disabled -> enabled
                        # Restore the desired value
                        try:
                            mcc.set_ao(i, ao_desired_values[i])
                        except Exception as e:
                            print(f"[AO] Failed to restore AO{i} to {ao_desired_values[i]}V: {e}")
                    elif not enable_signal and was_enabled:
                        # Transition: enabled -> disabled
                        # Force to 0V
                        try:
                            mcc.set_ao(i, 0.0)
                        except Exception as e:
                            print(f"[AO] Failed to gate AO{i} to 0V: {e}")
                    # If state hasn't changed, don't write (avoid unnecessary traffic)
                    
                    # Update last state
                    if i < len(ao_last_gate_state):
                        ao_last_gate_state[i] = enable_signal

            # --- Motor Controllers ---
            # Update each enabled motor based on its input source
            motor_status = []
            for idx, motor_cfg in enumerate(motor_file.motors):
                if not motor_cfg.enabled or not motor_cfg.include:
                    continue
                
                try:
                    # Get input value
                    input_val = 0.0
                    if motor_cfg.input_source == "ai" and motor_cfg.input_channel < len(ai_scaled):
                        input_val = ai_scaled[motor_cfg.input_channel]
                    elif motor_cfg.input_source == "ao" and motor_cfg.input_channel < len(ao):
                        input_val = ao[motor_cfg.input_channel]
                    elif motor_cfg.input_source == "tc" and motor_cfg.input_channel < len(tc_vals):
                        input_val = tc_vals[motor_cfg.input_channel]
                    elif motor_cfg.input_source == "pid" and motor_cfg.input_channel < len(telemetry):
                        # Get PID U (output) value
                        pid_info = telemetry[motor_cfg.input_channel]
                        # Use lowercase 'u' which is standard in telemetry
                        input_val = pid_info.get('u', 0.0)
                    
                    # Clamp input to input range (bounds checking)
                    input_val = max(motor_cfg.input_min, min(motor_cfg.input_max, input_val))
                    
                    # Calculate RPM: RPM = input * scale + offset
                    # Direct multiplication (no normalization)
                    # Example: input=-240, scale=1000, offset=0 -> RPM=-240000
                    rpm = input_val * motor_cfg.scale_factor + motor_cfg.offset
                    
                    # Update motor
                    success = motor_mgr.set_motor_rpm(idx, rpm, motor_cfg.cw_positive)
                    
                    motor_status.append({
                        "index": idx,
                        "input": input_val,
                        "rpm_cmd": rpm,
                        "success": success
                    })
                except Exception as e:
                    log.error(f"Motor {idx} update failed: {e}")
                    motor_status.append({
                        "index": idx,
                        "input": 0.0,
                        "rpm_cmd": 0.0,
                        "success": False,
                        "error": str(e)
                    })

            # Convert NaN/Infinity to None for JSON serialization
            # clean_for_json is defined at module scope (see top of file) so
            # the same NaN/Inf scrubbing applies to both this WS frame and
            # the REST endpoints that surface expression-derived values.
            # --- VFD status poll (slow cadence; serial is slow) ---
            if vfd_mgr and vfd_mgr.controllers:
                _vfd_poll_ctr += 1
                if _vfd_poll_ctr >= _vfd_poll_every:
                    _vfd_poll_ctr = 0
                    try:
                        _vfd_status_cache = vfd_mgr.snapshot_all()
                    except Exception as _ve:
                        log.debug("VFD poll failed: %s", _ve)

            # Stepper snapshot (in-memory, no serial -> safe every tick)
            if step_mgr and getattr(step_mgr, "controllers", None):
                try:
                    _step_status_cache = step_mgr.snapshot_all()
                except Exception:
                    pass

            # Brushed-drive snapshot (in-memory, no serial -> safe every tick)
            if brushed_mgr and getattr(brushed_mgr, "controllers", None):
                try:
                    _brush_status_cache = brushed_mgr.snapshot_all()
                except Exception:
                    pass

            # dopin[]: the ACTUAL logical pin state (0/1) for PWM channels right
            # now (bridge pwm_pin_states, phase-accurate); non-PWM channels
            # mirror do[]. Lets charts/indicators show the real valve/heater
            # switching instead of the commanded duty (russ 10/6).
            dopin = list(do)
            try:
                for _pch, _pon in mcc.pwm_pin_states(time.perf_counter()).items():
                    if 0 <= _pch < len(dopin):
                        dopin[_pch] = _pon
            except Exception:
                pass

            frame = {
                "type": "tick",
                "t": time.time(),
                "ai": clean_for_json(ai_scaled),
                "ao": clean_for_json(ao),
                "do": do,
                "dopin": dopin,
                "tc": clean_for_json(tc_vals),
                "ctr": clean_for_json(ctr_vals),
                "pid": clean_for_json(telemetry),
                "motors": clean_for_json(motor_status),
                "le": clean_for_json(le_tel),
                "math": clean_for_json(math_tel),
                "expr": clean_for_json(expr_tel),
                "scales": clean_for_json(scale_mgr.get_values()),
                "vfd": clean_for_json(_vfd_status_cache),
                "stepper": clean_for_json(_step_status_cache),
                "brushed": clean_for_json(_brush_status_cache),
                # Global/static variables from expression engine (static.name = ...)
                "global_vars": clean_for_json(expr_global_vars.list_all()),
                # buttonVars synchronized from the frontend
                "button_vars": clean_for_json(dict(button_vars)),
                # Static vars from C++ backend (for runtime editing)
                "static_vars": {}
            }
            
            # Populate static_vars from C++ backend
            if cpp_backend and hasattr(cpp_backend, 'staticvar_map') and hasattr(cpp_backend, 'static_vars'):
                _sv = cpp_backend.static_vars
                for name, index in cpp_backend.staticvar_map.items():
                    if 0 <= index < len(_sv):
                        frame['static_vars'][name] = float(_sv[index])

            ticks += 1
            global acq_tick_count
            acq_tick_count = ticks
            log_ctr += 1
            bcast_ctr += 1

            # --- Logging: at full acq rate (or LOG_EVERY) ---
            if log_ctr >= LOG_EVERY and session_logger is not None:
                # Isolate the logger from the acq loop: hardware data
                # capture is more important than the CSV. If the logger
                # ever raises (transient file lock, disk full, etc.), log
                # the failure and keep acquiring rather than stopping.
                try:
                    session_logger.write(frame)
                except Exception as log_err:
                    print(f"[MCC-Hub] WARNING: session_logger.write() failed: {log_err}")
                    import traceback
                    traceback.print_exc()
                log_ctr = 0

            # --- Websocket broadcast: auto-decimated to ~TARGET_UI_HZ ---
            # Base decimation from env (if you want it coarser)
            env_bcast_every = BROADCAST_EVERY  # usually 1
            # Automatic decimation for UI smoothness
            auto_bcast_every = max(
                1,
                int(round(acq_rate_hz / max(1.0, TARGET_UI_HZ))),
            )
            effective_bcast_every = max(env_bcast_every, auto_bcast_every)

            if bcast_ctr >= effective_bcast_every:
                if ticks <= 5:
                    print(f"[DBG] Broadcasting tick {ticks}, clients={len(ws_clients)}")
                await broadcast(frame)
                bcast_ctr = 0

                # Console: piggyback any new stdout/stderr lines onto the
                # broadcast tick. We track the last sequence we sent so
                # this stays cheap (one int compare) when there's nothing
                # new to ship.
                global _console_last_bcast_seq
                if _console_seq > _console_last_bcast_seq:
                    new_lines = _console_snapshot(since_seq=_console_last_bcast_seq)
                    if new_lines:
                        _console_last_bcast_seq = new_lines[-1][0]
                        await broadcast({
                            "type": "console",
                            "lines": new_lines,    # [[seq, label, text], ...]
                        })

            # Debug for first few ticks
            if ticks <= MCC_DUMP_FIRST:
                try:
                    ai_str = ["%.3f" % v for v in ai_scaled]
                    ao_str = ["%.3f" % v for v in ao]
                    tc_str = [
                        ("%.1f" % v) if v is not None else "nan"
                        for v in (tc_vals or [])
                    ]
                    print(
                        f"[DBG] tick#{ticks} ai={ai_str}  ao={ao_str}  do={do}  tc={tc_str}"
                    )
                except Exception:
                    # Don't let formatting kill the loop
                    pass

    except asyncio.CancelledError:
        pass  # Normal shutdown — WebSocket client disconnected
    except Exception as e:
        print(f"[MCC-Hub] ACQUISITION LOOP ERROR: {e}")
        import traceback
        traceback.print_exc()
    finally:
        print("[MCC-Hub] Acquisition loop stopping")
        # FAIL-SAFE at real shutdown (client count no longer stops this loop):
        # drive every DO to logical OFF so a server stop/restart can never
        # leave a heater baking. Best-effort -- handles may already be gone.
        try:
            for _i in range(len(getattr(mcc, "_do_bits", []) or [])):
                try:
                    mcc.set_do(_i, False)
                except Exception:
                    pass
            print("[MCC-Hub] shutdown fail-safe: all DOs driven OFF")
        except Exception:
            pass



@app.on_event("startup")
async def _boot_safety():
    """READY for systemd, start the watchdog monitor, and SAFE-INIT the DAQ
    hardware IMMEDIATELY (not on first client): after an unattended reboot the
    E-1608 holds its last DO states -- a heater could sit latched ON with no
    browser connected. open() drives every DO to logical OFF (idempotent; the
    acq loop re-opens harmlessly later)."""
    _sd_notify("READY=1")
    asyncio.create_task(_watchdog_monitor())
    _load_machine_totals()
    asyncio.create_task(_machine_totals_task())
    _load_machine_site()
    asyncio.create_task(_machine_site_task())
    _load_demist()
    _load_citric()
    asyncio.create_task(_demist_task())
    asyncio.create_task(_baro_task())
    asyncio.create_task(_disk_guard_task())

    # ACQ AT BOOT (2.13.35): acquisition used to start on the FIRST browser
    # connection -- headless restarts (9/4, 9/11 x2) sat with hardware open
    # but no ticks, no control evaluation, and a 0-byte log until someone
    # happened to open the UI. A rig server should acquire from boot; it is
    # safe because restarts land IDLE (runSystem=0, DO safe-init) so nothing
    # actuates until commanded. The WS-connect start remains as a fallback.
    async def _acq_at_boot():
        global run_task
        await asyncio.sleep(3)   # let hw safe-init settle
        if run_task is None or run_task.done():
            print("[MCC-Hub] starting acquisition at boot (no client needed)")
            run_task = asyncio.create_task(acq_loop())
    asyncio.create_task(_acq_at_boot())
    def _hw_init():
        try:
            mcc.open(app_cfg)
            print("[BOOT] hardware safe-init complete (all DOs OFF)")
        except Exception as e:
            print(f"[BOOT] hardware safe-init failed (retry lives in acq loop): {e}")
    await asyncio.to_thread(_hw_init)

# ---------- ACTIVE JOB FILES (2.13.47) ----------
def _rebind_active_paths():
    """Re-point every role path global (and the managers that hold a path)
    at the current active files. Endpoints read these globals at call time."""
    global CFG_PATH, PID_PATH, SCRIPT_PATH, SCALES_PATH, EXPR_PATH, MOTOR_PATH
    global PICO_PATH, RADAR_PATH, LE_PATH, MATH_PATH
    global VFD_DRIVES_PATH, VFD_MOTORS_PATH, VFD_INSTANCES_PATH
    global STEPPER_CONFIGS_PATH, STEPPER_INSTANCES_PATH
    global BRUSHED_MOTORS_PATH, BRUSHED_INSTANCES_PATH
    CFG_PATH = active_files.path("config")
    PID_PATH = active_files.path("pid")
    SCRIPT_PATH = active_files.path("script")
    SCALES_PATH = active_files.path("scales")
    EXPR_PATH = active_files.path("expressions")
    MOTOR_PATH = active_files.path("motors")
    PICO_PATH = active_files.path("pico")
    RADAR_PATH = active_files.path("radar")
    LE_PATH = active_files.path("logic")
    MATH_PATH = active_files.path("math")
    VFD_DRIVES_PATH = active_files.path("vfd_drives")
    VFD_MOTORS_PATH = active_files.path("vfd_motors")
    VFD_INSTANCES_PATH = active_files.path("vfd_instances")
    STEPPER_CONFIGS_PATH = active_files.path("stepper_configs")
    STEPPER_INSTANCES_PATH = active_files.path("stepper_instances")
    BRUSHED_MOTORS_PATH = active_files.path("brushed_motors")
    BRUSHED_INSTANCES_PATH = active_files.path("brushed_instances")
    expr_mgr.filepath = Path(EXPR_PATH)
    pico_mgr._path = PICO_PATH
    radar_mgr._path = RADAR_PATH
    if vfd_mgr: vfd_mgr.names = _drive_names(*_VFD_ROLES)
    if step_mgr: step_mgr.names = _drive_names(*_STEP_ROLES)
    if brushed_mgr: brushed_mgr.names = _drive_names(*_BRUSH_ROLES)

class _JobFileError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status
        self.msg = msg

@app.exception_handler(_JobFileError)
async def _job_file_error_handler(request, exc):
    # {ok,error,detail}: every editor shows the reason, whichever field it reads
    from starlette.responses import JSONResponse
    return JSONResponse({"ok": False, "error": exc.msg, "detail": exc.msg}, status_code=exc.status)

def _use_file(role: str, file: Optional[str]) -> bool:
    """A role PUT carrying ?file=<name>.json: make that file the role's active
    file BEFORE the body is written, so the save lands in it and every later
    launch opens it (?file=__unused__ = NOT USED). A plain Save for a NOT USED
    role is refused: it has no file to write. Returns True if it changed."""
    if not file:
        if active_files.is_unused(role):
            raise _JobFileError(409, f"{ACTIVE_ROLES[role][1]} is set to 'Not used' -- use Save as... "
                                     f"or pick a file for it in Menu > Job Files first")
        return False
    try:
        changed = active_files.set(role, file)
    except ValueError as e:
        raise _JobFileError(400, str(e))
    _rebind_active_paths()
    if changed:
        print(f"[MCC-Hub] {role} now saves to / launches from {active_files.name(role)}")
    return changed

@app.get("/api/active_files")
def get_active_files():
    """Roles, their active file, candidate files and job suffixes (Job Files panel)."""
    d = active_files.snapshot()
    # 2.13.51 (russ 12/9 'Run In:MCC_WEB_UNI ... just the directory above
    # config'): the app folder this server runs from (frozen: <app>/config,
    # source tree: <repo>/server/config -> the repo folder, not 'server')
    d["runIn"] = ROOT.name
    d["runInPath"] = str(ROOT)
    return d

# Empty content for a role whose file does not exist yet (= what the server is
# running with when the file is missing).
_ROLE_EMPTY = {
    "pid": {"loops": []}, "motors": {"motors": []}, "logic": {"elements": []},
    "math": {"operators": []}, "script": {"events": []},
    "vfd_drives": {"drives": []}, "vfd_motors": {"motors": []}, "vfd_instances": {"instances": []},
    "stepper_configs": {"configs": []}, "stepper_instances": {"instances": []},
    "brushed_motors": {"configs": []}, "brushed_instances": {"instances": []},
}

def _role_empty(role: str) -> dict:
    """The body a NOT USED role runs with."""
    if role == "pico":
        return _pico.default_config()
    if role == "radar":
        return _radar.default_config()
    if role == "scales":
        return {"scales": []}
    return json.loads(json.dumps(_ROLE_EMPTY.get(role, {})))

@app.get("/api/active_files/empty/{role}")
def get_active_role_empty(role: str):
    if role not in ACTIVE_ROLES:
        raise _JobFileError(404, f"unknown role '{role}'")
    return _role_empty(role)

@app.post("/api/active_files/rename")
def rename_active_file(body: dict):
    """Rename one of a role's files in the config folder (Job Files panel)."""
    role = str((body or {}).get("role", ""))
    src = str((body or {}).get("from", ""))
    dst = str((body or {}).get("to", "")).strip()
    if dst and not dst.lower().endswith(".json"):
        dst += ".json"
    try:
        was_active = active_files.rename(role, src, dst)
    except (ValueError, OSError) as e:
        raise _JobFileError(400, str(e))
    _rebind_active_paths()
    return {"ok": True, "file": dst, "active": was_active}

def _role_snapshot(role: str) -> dict:
    """What `role` is running with right now, as file content."""
    if role == "pico":
        return pico_mgr.get_config()
    if role == "radar":
        return radar_mgr.get_config()
    if role == "scales":
        return scale_mgr.get_config()
    p = active_files.path(role)
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    if role == "config":
        return app_cfg.model_dump()
    if role == "expressions":
        return expr_mgr.to_dict()
    return json.loads(json.dumps(_ROLE_EMPTY.get(role, {})))

@app.post("/api/active_files/save_job")
def save_active_job(body: dict):
    """Save the current setup as job <NAME> (2.13.50): job_<NAME>.json records
    which file EVERY role uses, or null = not used. A role on a shared
    fixed-name file (scales.json ...) or on ANOTHER job's file is first copied
    to <stem>_<NAME>.json so the jobs don't share it; a role already on its own
    file (e.g. motor_mixer.json or motor_<NAME>.json) keeps it. Saving over an
    existing job name is fine. The job becomes the current job."""
    try:
        job = active_files.valid_job((body or {}).get("job", ""))
    except ValueError as e:
        raise _JobFileError(400, str(e))
    known = [j for j in active_files.jobs() if j.lower() != job.lower()]
    out, files = [], {}
    for role, (default, label) in ACTIVE_ROLES.items():
        if active_files.is_unused(role):
            files[role] = None
            out.append({"role": role, "label": label, "file": None, "ok": True, "action": "not used"})
            continue
        stem = Path(default).stem
        cur = active_files.display_name(role)
        cur_stem = Path(cur).stem.lower()
        shared = os.path.normcase(cur) == os.path.normcase(default)
        others = any(cur_stem == f"{stem}_{j}".lower() for j in known)
        try:
            if shared or others:
                target = f"{stem}_{job}.json"
                _write_json_file(CFG_DIR / target, _role_snapshot(role))
                active_files.set(role, target)
                action = "copied from " + cur
            else:
                target, action = cur, "kept"
            files[role] = target
            out.append({"role": role, "label": label, "file": target, "ok": True, "action": action})
        except Exception as e:
            files[role] = cur
            out.append({"role": role, "label": label, "file": cur, "ok": False, "error": str(e)})
    active_files.write_sheet(job, files)
    active_files.set_job(job)
    _rebind_active_paths()
    print(f"[MCC-Hub] Saved job {job}: " +
          ", ".join(f"{x['role']}={x['file'] or 'not used'}" for x in out))
    return {"ok": all(x["ok"] for x in out), "job": job, "files": out}

@app.post("/api/active_files/current_job")
def set_current_job(body: dict):
    """Record which job is loaded (after a whole-job switch from the UI)."""
    try:
        active_files.set_job((body or {}).get("job") or None)
    except ValueError as e:
        raise _JobFileError(400, str(e))
    return {"ok": True, "job": active_files.job}

# ---- Export / import a whole job as ONE file on the PC (2.13.51, russ 12/9
# 'when I click save as for the job it doesn't bring up a file dialog ... yes,
# add export and import'). The bundle carries the job sheet (which file each
# kind uses, null = not used) plus every file's content:
#   {"mccJob": 1, "job", "exported", "runIn", "server", "files": {role: name|null},
#    "contents": {name: <json>}}
_JOB_BUNDLE_VER = 1

@app.get("/api/active_files/export_job")
def export_active_job(job: Optional[str] = None):
    """No job (or the current job) = what is loaded RIGHT NOW; another name =
    that job's saved sheet (or its files-only set)."""
    cur = active_files.job
    if job:
        try:
            job = active_files.valid_job(job)
        except ValueError as e:
            raise _JobFileError(400, str(e))
    is_cur = (not job) or (cur is not None and job.lower() == cur.lower())
    if is_cur:
        name, files = (cur or "setup"), active_files.current_files()
    else:
        jobs = active_files.jobs()
        match = [k for k in jobs if k.lower() == job.lower()]
        if not match:
            raise _JobFileError(404, f"no job named '{job}'")
        name = match[0]
        files = {r: jobs[name].get(r) for r in ACTIVE_ROLES}
    contents, missing = {}, []
    for role, f in files.items():
        if not f:
            continue
        p = CFG_DIR / f
        try:
            if p.exists():
                contents[f] = json.loads(p.read_text(encoding="utf-8"))
            elif is_cur:
                contents[f] = _role_snapshot(role)
            else:
                missing.append(f"{ACTIVE_ROLES[role][1]}: {f}")
                files[role] = None
        except Exception as e:
            raise _JobFileError(500, f"{f} unreadable: {e}")
    print(f"[MCC-Hub] Exported job {name} ({len(contents)} files)")
    return {"mccJob": _JOB_BUNDLE_VER, "job": name,
            "exported": datetime.now().isoformat(timespec="seconds"),
            "runIn": ROOT.name, "server": __version__,
            "files": files, "contents": contents, "missing": missing}

@app.post("/api/active_files/import_job")
def import_active_job(body: dict):
    """Write an exported job into the config folder under job name `job`
    (default: the name it was exported as) and record its sheet. Files named
    for the old job (config_OLD.json) or on a shared fixed name (motor.json)
    become <stem>_<job>.json; custom names (motor_mixer.json) keep theirs.
    Never touches a file the RUNNING job uses (unless identical); other
    existing files / the sheet are only replaced with overwrite=true (else 409
    + the list). Does NOT switch to the job -- that is the usual Switch."""
    from starlette.responses import JSONResponse
    body = body or {}
    b = body.get("bundle")
    if (not isinstance(b, dict) or b.get("mccJob") != _JOB_BUNDLE_VER
            or not isinstance(b.get("files"), dict) or not isinstance(b.get("contents"), dict)):
        raise _JobFileError(400, "that is not an MCC job export file (Job Files > Export job)")
    old = str(b.get("job") or "")
    try:
        job = active_files.valid_job(body.get("job") or old)
    except ValueError as e:
        raise _JobFileError(400, str(e))
    overwrite = bool(body.get("overwrite"))
    from active_files import REQUIRED as _REQ
    plan, used = {}, {}
    for role, (default, label) in ACTIVE_ROLES.items():
        src = b["files"].get(role)
        if not src:
            if role in _REQ:
                raise _JobFileError(400, f"the export has no {label} file")
            plan[role] = None
            continue
        if not isinstance(src, str) or not isinstance(b["contents"].get(src), dict):
            raise _JobFileError(400, f"{label}: '{src}' content is missing from the export")
        stem = Path(default).stem
        if os.path.normcase(src) == os.path.normcase(default) or \
                (old and Path(src).stem.lower() == f"{stem}_{old}".lower()):
            target = f"{stem}_{job}.json"
        else:
            target = src
        try:
            target = active_files.check_import_name(role, target)
        except ValueError as e:
            raise _JobFileError(400, f"{label}: {e}")
        k = os.path.normcase(target)
        if k in used:
            raise _JobFileError(400, f"{target} is listed for both {used[k]} and {label}")
        used[k] = label
        plan[role] = (src, target)
    in_use = {os.path.normcase(f) for f in active_files.current_files().values() if f}
    writes, conflicts, blocked, out = [], [], [], []
    for role, v in plan.items():
        label = ACTIVE_ROLES[role][1]
        if v is None:
            out.append({"role": role, "label": label, "file": None, "action": "not used"})
            continue
        src, target = v
        content = b["contents"][src]
        p = CFG_DIR / target
        if p.exists():
            try:
                same = json.loads(p.read_text(encoding="utf-8")) == content
            except Exception:
                same = False
            if same:
                out.append({"role": role, "label": label, "file": target, "action": "already identical"})
                continue
            if os.path.normcase(target) in in_use:
                blocked.append(f"{label}: {target}")
            else:
                conflicts.append(f"{label}: {target}")
            action = "replaced"
        else:
            action = "new file"
        writes.append((target, content))
        out.append({"role": role, "label": label, "file": target, "action": action})
    sheet = {r: (v[1] if v else None) for r, v in plan.items()}
    old_sheet = next((f for k, f in active_files.sheets().items() if k.lower() == job.lower()), None)
    if old_sheet is not None and {r: old_sheet.get(r) for r in ACTIVE_ROLES} != sheet:
        conflicts.append(f"job sheet {job_sheet_name(job)}")
    if blocked:
        raise _JobFileError(409, "these files are in use by the job running now, so importing would change it "
                                 "under you: " + "; ".join(blocked) + " -- import under a different job name")
    if conflicts and not overwrite:
        return JSONResponse({"ok": False, "needOverwrite": True, "conflicts": conflicts,
                             "error": "already in server/config: " + "; ".join(conflicts)}, status_code=409)
    for target, content in writes:
        _write_json_file(CFG_DIR / target, content)
    active_files.write_sheet(job, sheet)
    print(f"[MCC-Hub] Imported job {job} (exported as {old or '?'} from {b.get('runIn') or '?'}): " +
          ", ".join(f"{x['role']}={x['file'] or 'not used'}" for x in out))
    return {"ok": True, "job": job, "files": out}

def job_sheet_name(job: str) -> str:
    return f"job_{job}.json"

@app.get("/api/config")
def get_config():
    # read latest from disk so external edits are visible, then apply the same
    # migrations the server does at boot so the UI sees the first-class structure
    # (legacy counter-on-AI -> board.counters[]; AI slot kept as a spare).
    cfg = _load_json_model(CFG_PATH, AppConfig)
    cfg = migrate_config_to_board_centric(cfg)
    cfg = migrate_counters_to_ctr(cfg)
    cfg = pad_board_channels(cfg)
    return cfg.model_dump()

@app.put("/api/config")
def put_config(body: dict, file: Optional[str] = None):
    global app_cfg, _need_reconfig_filters
    _use_file("config", file)
    app_cfg = AppConfig.model_validate(body)
    # migrate on save too, so the persisted config.json is the clean first-class
    # structure (no legacy counter-on-AI lingering).
    app_cfg = migrate_config_to_board_centric(app_cfg)
    app_cfg = migrate_counters_to_ctr(app_cfg)
    app_cfg = pad_board_channels(app_cfg)
    CFG_PATH.write_text(json.dumps(app_cfg.model_dump(), indent=2))
    _need_reconfig_filters = True
    print("[MCC-Hub] Config updated")
    return {"ok": True}

@app.post("/api/server/restart")
def restart_server():
    """UI-triggered service restart (config page, 2.13.27). Detached so the
    HTTP response gets out before systemd recycles us. Linux/systemd only.
    View-only accounts are blocked by the mutating-API middleware."""
    if os.name == "nt":
        return {"ok": False, "error": "service restart is a Pi/systemd feature"}
    try:
        import subprocess
        subprocess.Popen(["sudo", "-n", "bash", "-c", "sleep 1; systemctl restart mcc-server"],
                         start_new_session=True)
        print("[SERVER] UI-requested service restart in 1s")
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.get("/api/layout/default")
def get_default_layout():
    """SERVER DEFAULT layout (2.13.23): a brand-new browser (phone via the
    tunnel) applies this automatically when it has no locally saved layout."""
    p = CFG_DIR / "layout_default.json"
    if not p.exists():
        return {"ok": False, "exists": False}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.put("/api/layout/default")
def put_default_layout(body: dict):
    p = CFG_DIR / "layout_default.json"
    p.write_text(json.dumps(body, indent=2))
    print("[Layout] server DEFAULT layout updated")
    return {"ok": True}

# ---- SHARED LAYOUT LIBRARY (2.13.28, russ 7/29): named layouts stored on the
# server so ANY visitor (full control or view-only) can browse + load them --
# no file shipping. Loading is a GET (open to viewers; applying a layout is a
# purely local act); publish/delete are mutating verbs, so the view-only
# middleware already 403s them for non-control identities. The last-used
# (localStorage) and first-time default (layout_default.json) behaviors are
# untouched -- the library is opt-in via the Layouts menu.
LAYOUTS_DIR = CFG_DIR / "layouts"

def _layout_slug(name: str) -> str:
    import re as _re
    s = _re.sub(r"[^A-Za-z0-9 _\-]", "", str(name)).strip()[:48]
    return s.replace(" ", "_")

@app.get("/api/layouts")
def list_shared_layouts():
    try:
        if not LAYOUTS_DIR.exists():
            return {"ok": True, "names": []}
        names = sorted(p.stem.replace("_", " ") for p in LAYOUTS_DIR.glob("*.json"))
        return {"ok": True, "names": names}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.get("/api/layouts/{name}")
def get_shared_layout(name: str):
    slug = _layout_slug(name)
    p = LAYOUTS_DIR / (slug + ".json")
    if not slug or not p.exists():
        return {"ok": False, "error": "no such layout"}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.put("/api/layouts/{name}")
def put_shared_layout(name: str, body: dict):
    slug = _layout_slug(name)
    if not slug:
        return {"ok": False, "error": "bad name"}
    try:
        LAYOUTS_DIR.mkdir(parents=True, exist_ok=True)
        p = LAYOUTS_DIR / (slug + ".json")
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(body, indent=2))
        import os as _os
        _os.replace(tmp, p)
        print(f"[Layout] shared layout '{slug}' saved")
        return {"ok": True, "name": slug.replace("_", " ")}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.delete("/api/layouts/{name}")
def delete_shared_layout(name: str):
    slug = _layout_slug(name)
    p = LAYOUTS_DIR / (slug + ".json")
    if not slug or not p.exists():
        return {"ok": False, "error": "no such layout"}
    try:
        p.unlink()
        print(f"[Layout] shared layout '{slug}' deleted")
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

# ---- SHARED CHECKLIST LIBRARY (2.13.30) --------------------------------
# The checklist FILE no longer has to be hand-copied between computers:
# whenever any browser loads a checklist .txt locally, the widget publishes
# it here (PUT), and every other computer can pull it with one click
# (Shared button -> GET list -> GET text). Mirrors the shared-layout
# library: GETs are open (loading is a local act), PUT/DELETE are mutating
# verbs so the view-only middleware already 403s non-control identities.
CHECKLISTS_DIR = CFG_DIR / "checklists"

@app.get("/api/checklists")
def list_shared_checklists():
    try:
        if not CHECKLISTS_DIR.exists():
            return {"ok": True, "names": []}
        names = sorted(p.stem.replace("_", " ") for p in CHECKLISTS_DIR.glob("*.txt"))
        return {"ok": True, "names": names}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.get("/api/checklists/{name}")
def get_shared_checklist(name: str):
    slug = _layout_slug(name)
    p = CHECKLISTS_DIR / (slug + ".txt")
    if not slug or not p.exists():
        return {"ok": False, "error": "no such checklist"}
    try:
        return {"ok": True, "name": slug.replace("_", " "),
                "text": p.read_text(encoding="utf-8")}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.put("/api/checklists/{name}")
def put_shared_checklist(name: str, body: dict):
    slug = _layout_slug(name)
    if not slug:
        return {"ok": False, "error": "bad name"}
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "error": "empty checklist"}
    try:
        CHECKLISTS_DIR.mkdir(parents=True, exist_ok=True)
        p = CHECKLISTS_DIR / (slug + ".txt")
        tmp = p.with_suffix(".txt.tmp")
        tmp.write_text(text, encoding="utf-8")
        import os as _os
        _os.replace(tmp, p)
        print(f"[Checklist] shared checklist '{slug}' saved ({len(text)} chars)")
        return {"ok": True, "name": slug.replace("_", " ")}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.delete("/api/checklists/{name}")
def delete_shared_checklist(name: str):
    slug = _layout_slug(name)
    p = CHECKLISTS_DIR / (slug + ".txt")
    if not slug or not p.exists():
        return {"ok": False, "error": "no such checklist"}
    try:
        p.unlink()
        print(f"[Checklist] shared checklist '{slug}' deleted")
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---- SD/DISK SPACE GUARD (2.13.31) -------------------------------------
# The 9/7 incident: a 14GB full-rate log silently filled the SD card -- the
# logger died mid-run and /api/logs/close 500'd (ENOSPC). Now the server
# checks the logs volume every minute; at >=90%% it broadcasts a disk_alert
# to EVERY connected browser (and carries it in the WS hello for late
# joiners). The modal on any computer can (a) download the closed sessions
# then delete them, or (b) delete oldest until below target. Space recovery
# clears the alert on ALL watchers via the next broadcast.
_disk_alert = {"active": False, "pct": 0.0, "free_gb": 0.0}
_DISK_ALERT_PCT = 90.0
_DISK_CLEAR_PCT = 88.0

def _disk_usage_pct():
    import shutil as _sh
    u = _sh.disk_usage(str(LOGS_DIR))
    return (u.used / u.total * 100.0, u.free / 1e9)

def _closed_log_sessions():
    """Log session dirs EXCLUDING the active one, oldest first."""
    import time as _t
    active = None
    try:
        if session_logger is not None:
            active = os.path.basename(str(session_logger.folder))
    except Exception:
        pass
    out = []
    try:
        for d in sorted((x for x in LOGS_DIR.iterdir() if x.is_dir()),
                        key=lambda x: x.stat().st_mtime):
            if d.name == active:
                continue
            if d.stat().st_mtime > _t.time() - 180:
                continue  # belt-and-suspenders: never touch a dir being written
            files = [f for f in sorted(d.iterdir()) if f.is_file()]
            out.append({"name": d.name,
                        "bytes": sum(f.stat().st_size for f in files),
                        "files": [f.name for f in files]})
    except Exception as e:
        print(f"[DiskGuard] session list failed: {e}")
    return out

async def _disk_guard_task():
    global _disk_alert
    while True:
        try:
            pct, free_gb = _disk_usage_pct()
            was = _disk_alert["active"]
            if pct >= _DISK_ALERT_PCT:
                _disk_alert = {"active": True, "pct": round(pct, 1), "free_gb": round(free_gb, 2)}
                await broadcast({"type": "disk_alert", **_disk_alert})
                if not was:
                    print(f"[DiskGuard] ALERT: logs volume {pct:.1f}% full ({free_gb:.2f} GB free)")
            elif was and pct < _DISK_CLEAR_PCT:
                _disk_alert = {"active": False, "pct": round(pct, 1), "free_gb": round(free_gb, 2)}
                await broadcast({"type": "disk_alert", **_disk_alert})
                print(f"[DiskGuard] cleared: logs volume {pct:.1f}% full")
        except Exception as e:
            print(f"[DiskGuard] check failed: {e}")
        await asyncio.sleep(60)

@app.get("/api/logs/sessions")
def logs_sessions():
    pct, free_gb = _disk_usage_pct()
    act = None
    try:
        # ACTIVE session too (2.13.34) -- the local-viewer flow wants the log
        # of the run being watched; a mid-write CSV snapshot reads fine.
        if session_logger is not None:
            d = LOGS_DIR / os.path.basename(str(session_logger.folder))
            if d.is_dir():
                files = [f for f in sorted(d.iterdir()) if f.is_file()]
                act = {"name": d.name,
                       "bytes": sum(f.stat().st_size for f in files),
                       "files": [f.name for f in files]}
    except Exception:
        pass
    return {"ok": True, "pct": round(pct, 1), "free_gb": round(free_gb, 2),
            "alert": _disk_alert["active"], "active": act,
            "sessions": _closed_log_sessions()}

@app.get("/api/logs/viewer_scales")
def logs_viewer_scales():
    p = LOGS_DIR / "_viewer_scales.json"
    if not p.is_file():
        return {"ok": False, "error": "no viewer bundle yet"}
    return FileResponse(str(p), media_type="application/json")

@app.get("/api/logs/download/{session}/{fname}")
def logs_download(session: str, fname: str):
    if any(c in session + fname for c in ('/', '\\', '..')):
        return {"ok": False, "error": "bad path"}
    tgt = LOGS_DIR / session / fname
    if not tgt.is_file():
        return {"ok": False, "error": "no such file"}
    return FileResponse(str(tgt), filename=f"{session}_{fname}",
                        media_type="application/octet-stream")

@app.post("/api/logs/prune")
async def logs_prune(body: dict = None):
    """Delete oldest CLOSED sessions until the volume is below target_pct
    (default 85). body {"all": true} deletes every closed session (the
    download-then-clear path). The active session is never touched."""
    global _disk_alert
    import shutil as _sh
    body = body or {}
    target = -1.0 if body.get("all") else float(body.get("target_pct", 85))
    deleted = []
    for sess in _closed_log_sessions():
        pct, _free = _disk_usage_pct()
        if target >= 0 and pct <= target:
            break
        _sh.rmtree(LOGS_DIR / sess["name"], ignore_errors=True)
        deleted.append(sess["name"])
        print(f"[DiskGuard] pruned {sess['name']} ({sess['bytes']/1e6:.0f} MB)")
    pct, free_gb = _disk_usage_pct()
    if _disk_alert["active"] and pct < _DISK_CLEAR_PCT:
        _disk_alert = {"active": False, "pct": round(pct, 1), "free_gb": round(free_gb, 2)}
        await broadcast({"type": "disk_alert", **_disk_alert})
    return {"ok": True, "deleted": deleted, "pct": round(pct, 1), "free_gb": round(free_gb, 2)}


@app.post("/api/totals/reset")
def totals_reset():
    """LEGITIMATE lifetime-totals reset (2.13.32): archive the current totals
    to machineTotals_<date>_<time>.json, then zero the guard baseline, the
    statics, and machineTotals.json together -- the monotonic guard accepts
    it because its own reference is updated. No server stop needed (the old
    procedure). The dated archive keeps the odometer history reviewable."""
    global _machine_totals
    import time as _t
    old = dict(_machine_totals)
    live = _totals_backend_get()
    if live:
        for k in MACHINE_TOTALS_KEYS:
            old[k] = max(old.get(k, 0.0), live[k])
    stamp = _t.strftime("%Y-%m-%d_%H%M%S")
    arch = CFG_DIR / f"machineTotals_{stamp}.json"
    try:
        body = {k: old[k] for k in MACHINE_TOTALS_KEYS}
        body["note"] = f"lifetime totals archived at reset {stamp}"
        arch.write_text(json.dumps(body, indent=2))
    except Exception as e:
        return {"ok": False, "error": f"archive failed -- totals NOT reset: {e}"}
    _machine_totals = {k: 0.0 for k in MACHINE_TOTALS_KEYS}
    _totals_backend_set(_machine_totals)
    try:
        _save_machine_totals()
    except Exception as e:
        print(f"[TOTALS] save after reset failed: {e}")
    print(f"[TOTALS] RESET -- archived {arch.name}: " +
          ", ".join(f"{k}={old[k]:.3f}" for k in MACHINE_TOTALS_KEYS))
    return {"ok": True, "archived": arch.name,
            "previous": {k: old[k] for k in MACHINE_TOTALS_KEYS}}

@app.get("/api/pid")
def get_pid():
    return _load_json_model(PID_PATH, PIDFile).model_dump()

@app.put("/api/pid")
def put_pid(body: dict, file: Optional[str] = None):
    global pid_file, cpp_backend, USE_CPP_EXPRESSIONS, CURRENT_DLL_PATH
    _use_file("pid", file)
    pid_file = PIDFile.model_validate(body)
    PID_PATH.write_text(json.dumps(pid_file.model_dump(), indent=2))
    pid_mgr.load(pid_file)
    print("[MCC-Hub] PID file updated")
    
    # Recompile expressions + PIDs
    if USE_CPP_EXPRESSIONS:
        try:
            print("[MCC-Hub] Recompiling with new PID configuration...")
            success = compile_cpp_expressions()
            if success:
                # Reload C++ backend with new versioned DLL
                new_backend = load_cpp_backend(CURRENT_DLL_PATH)
                if new_backend:
                    cpp_backend = new_backend
                    USE_CPP_EXPRESSIONS = True
                    print("[MCC-Hub] ✓ C++ backend reloaded with new PIDs")
                    _site_reseed()
                else:
                    # KEEP the old DLL in control -- never drop to python (2.13.5)
                    print("[MCC-Hub] ✗ Backend reload failed -- old DLL stays in control")
            else:
                print("[MCC-Hub] ✗ Compilation failed, using old DLL")
        except Exception as e:
            print(f"[MCC-Hub] Compilation error: {e}")
            import traceback
            traceback.print_exc()

    # Batch-register any newly-introduced gvar_/bvar_ columns with the
    # active logger so the next frame doesn't trigger N rewrites.
    try:
        if session_logger is not None:
            new_cols = _collect_known_log_columns()
            if new_cols:
                session_logger.add_columns(new_cols)
    except Exception as e:
        log.warning(f"[Logger] Could not register new columns after PID save: {e}")

    return {"ok": True}

@app.get("/api/math_operators")
def get_math_operators():
    return _load_json_model(MATH_PATH, MathOpFile).model_dump()

@app.put("/api/math_operators")
def put_math_operators(body: dict, file: Optional[str] = None):
    global math_mgr
    _use_file("math", file)
    math_file = MathOpFile.model_validate(body)
    MATH_PATH.write_text(json.dumps(math_file.model_dump(), indent=2))
    load_math()
    return {"ok": True}

@app.get("/api/expressions")
def get_expressions():
    """Get all expressions"""
    return expr_mgr.to_dict()

@app.put("/api/expressions")
def put_expressions(body: dict, file: Optional[str] = None):
    """Save expressions and auto-recompile C++ if enabled.

    SAFETY-CRITICAL ORDER (2.13.4): compile FIRST while the OLD backend keeps
    ticking the control, THEN swap the pointer, THEN free the old DLL after a
    grace period. The previous order (disable backend -> FreeLibrary -> compile
    for seconds -> reload) left the control DEAD for the whole MSVC compile:
    the python fallback evaluated the NEW expressions with fresh statics (the
    brief all-relays-on burp on every save), PWM DO lines froze mid-cycle
    (active-low relay board: a frozen-low line = heater POWERED), and
    FreeLibrary on a DLL the acquisition thread was still executing
    intermittently killed that thread outright -- control never resumed until
    a manual server restart, with the relays left wherever they froze.
    Versioned DLL filenames make compile-while-loaded safe: the new build
    never touches the loaded file (same pattern put_pid/put_scales always
    used). On ANY failure the previous DLL simply stays in control.
    """
    global cpp_backend, USE_CPP_EXPRESSIONS, CURRENT_DLL_PATH
    # 2.13.47: a save that SWITCHES the active expressions file must always
    # recompile -- the running DLL came from the OTHER file, so "identical to
    # the file on disk" says nothing about what is actually in control.
    _switched = _use_file("expressions", file)

    try:
        # NO-CHANGE SHORT-CIRCUIT (2.13.11): an identical save must NOT mint a new
        # DLL version (the Expr counter in the UI was ticking up on every Save even
        # with nothing edited) -- and skipping the reload also PRESERVES the live
        # statics (learned feedBaseLpm, energy totals, user-tweaked setpoints)
        # instead of resetting them to file defaults for no reason. Only when a
        # compiled backend is actually in control; any comparison hiccup falls
        # through to the normal save path.
        try:
            if cpp_backend is not None and not _switched:
                # ...but NEVER skip when config.json is newer than the loaded DLL:
                # the DLL binds channel NAMES to slot numbers at compile time, so a
                # config rename/swap NEEDS a recompile even with identical
                # expressions (rig 7/24: demister channel swap left the old DLL
                # reading the pulled-high input as DemisterWater).
                _cfg_newer = False
                try:
                    _ldll = Path(CURRENT_DLL_PATH) if CURRENT_DLL_PATH else None
                    if _ldll and _ldll.exists() and CFG_PATH.exists():
                        _cfg_newer = CFG_PATH.stat().st_mtime > _ldll.stat().st_mtime
                except Exception:
                    _cfg_newer = False
                with open(EXPR_PATH, "r", encoding="utf-8") as _f:
                    _cur = json.load(_f)
                if (not _cfg_newer) and json.dumps(_cur, sort_keys=True) == json.dumps(body, sort_keys=True):
                    log.info(f"[CPP-EXPR] Save identical to running expressions -- no recompile (Expr v{DLL_VERSION} unchanged, statics preserved)")
                    return {"ok": True, "unchanged": True, "version": DLL_VERSION}
        except Exception:
            pass

        expr_mgr.from_dict(body)

        # ALWAYS attempt the C++ recompile on save (2.13.5). The old gate
        # (USE_CPP_EXPRESSIONS or cpp_backend) meant that once a compile failed
        # and the app fell back to python, every subsequent save SKIPPED the
        # compile -- a corrected expression could never recover to C++ without
        # a server restart. Now a successful compile always swaps back in.
        if True:
            log.info("[CPP-EXPR] Expressions saved, recompiling (current control keeps running)...")
            old_backend = cpp_backend

            if not compile_cpp_expressions():
                if old_backend is not None:
                    log.error("[CPP-EXPR] Compile FAILED -- previous DLL remains in control")
                    return {"ok": False,
                            "error": "compile failed; the PREVIOUS expressions are still running"}
                log.error("[CPP-EXPR] Compile FAILED -- running the new expressions in PYTHON fallback")
                return {"ok": False,
                        "error": "compile failed; new expressions are running in the (slow) python engine -- fix and Save again"}

            new_backend = load_cpp_backend(dll_path=CURRENT_DLL_PATH)
            if not new_backend:
                log.error("[CPP-EXPR] Reload FAILED -- previous control remains running")
                return {"ok": False,
                        "error": "compiled but reload failed; the previous control (old DLL or python fallback) is still running"}

            # Atomic pointer swap -- the DAQ loop picks up the new backend on
            # its next tick; an in-flight tick finishes safely on the old
            # object (its refcount keeps it alive).
            cpp_backend = new_backend
            USE_CPP_EXPRESSIONS = True
            log.info(f"[CPP-EXPR] ✓ Swapped to {CURRENT_DLL_PATH} -- control never stopped")
            _site_reseed()

            # Free the OLD DLL later, off-thread, well after any in-flight tick
            # has left it. A failed free is a harmless handle leak (versioned
            # files never collide) -- NEVER a reason to touch the running control.
            if old_backend is not None and old_backend is not new_backend:
                def _free_old_dll(backend=old_backend):
                    import time as _t, ctypes as _ct
                    _t.sleep(2.0)
                    try:
                        if getattr(backend, 'dll', None) is not None and hasattr(_ct, 'windll'):
                            _ct.windll.kernel32.FreeLibrary.argtypes = [_ct.c_void_p]
                            _ct.windll.kernel32.FreeLibrary(backend.dll._handle)
                            backend.dll = None
                            log.info("[CPP-EXPR] ✓ Old DLL freed")
                    except Exception as e:
                        log.warning(f"[CPP-EXPR] Old DLL free failed (harmless leak): {e}")
                import threading as _th
                _th.Thread(target=_free_old_dll, daemon=True,
                           name="free-old-expr-dll").start()

        # Whether or not the C++ recompile ran, tell the active logger
        # about any gvar_/bvar_ columns introduced by the new expression
        # set. This converts what would otherwise be N back-to-back full
        # CSV rewrites (one per new variable, as frames arrive) into ONE
        # batched rewrite right now.
        try:
            if session_logger is not None:
                new_cols = _collect_known_log_columns()
                if new_cols:
                    session_logger.add_columns(new_cols)
        except Exception as e:
            log.warning(f"[Logger] Could not register new columns after recompile: {e}")

        # Refresh the VFD poll/watch list from the new expression set. Without
        # this, a VFD param or #register read newly added to an expression
        # (e.g. "VFD:VFD 1.P0.12") is not polled until the next server restart
        # or VFD-instance save, so it silently reads 0. Status props (.RPM etc.)
        # and raw addresses already polled are unaffected; this just adds any
        # newly-referenced tokens. Driven by expression TEXT, so it is correct
        # whether or not the C++ recompile above succeeded.
        try:
            if vfd_mgr is not None:
                import json as _json
                from vfd_driver import discover_vfd_params
                _exprs = _json.load(open(str(EXPR_PATH))).get("expressions", [])
                vfd_mgr.set_watch_all(discover_vfd_params(_exprs))
                log.info("[VFD] watch list refreshed after recompile")
        except Exception as e:
            log.warning(f"[VFD] watch-list refresh after recompile failed: {e}")

        return {"ok": True}
    except Exception as e:
        log.error(f"[EXPR] Failed to save expressions: {e}")
        return {"ok": False, "error": str(e)}

@app.post("/api/expressions/check")
def check_expression_syntax(body: dict):
    """Check expression syntax"""
    expression = body.get('expression', '')
    
    # Build test signal state with current config
    test_state = {
        'ai_list': [{'name': ch.name} for ch in get_all_analogs(app_cfg)],
        'ai': [0.0] * len(get_all_analogs(app_cfg)),
        'ao_list': [{'name': ch.name} for ch in (get_all_analog_outputs(app_cfg) or [])],
        'ao': [0.0] * len(get_all_analog_outputs(app_cfg) or []),
        'tc_list': [{'name': tc.name} for tc in (get_all_thermocouples(app_cfg) or [])],
        'tc': [0.0] * len(get_all_thermocouples(app_cfg) or []),
        'do_list': [{'name': ch.name} for ch in (get_all_digital_outputs(app_cfg) or [])],
        'do': [0] * len(get_all_digital_outputs(app_cfg) or []),
        'pid_list': [{'name': loop.name} for loop in (pid_mgr.meta if pid_mgr else [])],
        'pid': [{'out': 0, 'u': 0, 'pv': 0, 'target': 0, 'err': 0}] * len(pid_mgr.meta if pid_mgr else []),
        'math_list': [{'name': op.name} for op in math_mgr.operators],
        'math': [0.0] * len(math_mgr.operators),
        'le_list': [{'name': elem.name} for elem in le_mgr.elements],
        'le': [0] * len(le_mgr.elements),
        'expr_list': [{'name': expr.name} for expr in expr_mgr.expressions],
        'expr': [0.0] * len(expr_mgr.expressions),
        'scale_list': [{'name': sc.get('name', f'Scale{i}')}
                       for i, sc in enumerate(scale_mgr._scales)],
        'scales': [0.0] * len(scale_mgr._scales),
        'time': 0.0,
        'sample': 0
    }
    
    return clean_for_json(expr_mgr.check_syntax(expression, test_state))

@app.get("/api/expressions/globals")
def get_expression_globals():
    """Get all global variables (from C++ or Python)"""
    if USE_CPP_EXPRESSIONS and cpp_backend:
        # Return C++ static vars
        static_dict = {}
        if hasattr(cpp_backend, 'staticvar_map') and hasattr(cpp_backend, 'static_vars'):
            log.info(f"[GLOBALS-API] staticvar_map: {cpp_backend.staticvar_map}")
            for name, index in cpp_backend.staticvar_map.items():
                value = float(cpp_backend.static_vars[index])
                static_dict[name] = value
                log.info(f"[GLOBALS-API] {name} (index {index}) = {value}")
        else:
            log.warning("[GLOBALS-API] cpp_backend missing staticvar_map or static_vars")
        log.info(f"[GLOBALS-API] Returning {len(static_dict)} static variables")
        # Scrub NaN/Inf so the response is valid JSON even if a user
        # expression has stored a bad value into a static var.
        return {"globals": clean_for_json(static_dict)}
    else:
        # Return Python global vars
        log.info("[GLOBALS-API] Using Python global vars")
        return {"globals": clean_for_json(expr_global_vars.list_all())}

@app.delete("/api/expressions/globals")
def delete_expression_global(body: dict):
    """Delete a specific global variable"""
    name = body.get('name')
    if name and name in expr_global_vars._vars:
        del expr_global_vars._vars[name]
        return {"ok": True}
    return {"ok": False, "error": "Variable not found"}

@app.post("/api/expressions/globals/clear")
def clear_expression_globals():
    """Clear all global variables"""
    expr_global_vars.clear()
    return {"ok": True}

@app.post("/api/button_vars")
def update_button_vars(body: dict):
    """Update button variable states from frontend"""
    global button_vars
    vars_dict = body.get('vars', {})
    # 2.13.53: a Stop posted while an auto-restart is pending CANCELS it (never re-press
    # Run over an operator's Stop).
    try:
        if _AUTO_RESTART["pending"] and "runSystem" in vars_dict and float(vars_dict["runSystem"] or 0) < 0.5:
            _AUTO_RESTART["pending"] = False
            print("[RESTART] auto-restart cancelled by a Stop (POST /api/button_vars)")
    except Exception:
        pass
    button_vars.update(vars_dict)
    return {"ok": True}

@app.get("/api/button_vars")
def get_button_vars():
    """Get current button variable states"""
    return {"vars": button_vars}

@app.post("/api/static_vars")
def update_static_var(body: dict):
    """Update static variable value at runtime (no recompile needed!)"""
    global cpp_backend
    
    var_name = body.get('name')
    var_value = float(body.get('value', 0))
    
    if not var_name:
        return {"ok": False, "error": "Variable name required"}
    
    # Try C++ backend first
    if cpp_backend and hasattr(cpp_backend, 'staticvar_map') and hasattr(cpp_backend, 'static_vars'):
        if var_name in cpp_backend.staticvar_map:
            index = cpp_backend.staticvar_map[var_name]
            old_value = cpp_backend.static_vars[index]
            cpp_backend.static_vars[index] = var_value
            log.info(f"[STATIC-VAR] Updated {var_name} = {var_value} (was {old_value}, index {index})")
            log.info(f"[STATIC-VAR] Verified: cpp_backend.static_vars[{index}] = {cpp_backend.static_vars[index]}")
            # old_value comes straight off the numpy static array and is NaN
            # until an expression first writes it; clean_for_json -> null so
            # the JSON response can't 500 (allow_nan=False in Starlette).
            return clean_for_json({"ok": True, "old_value": old_value, "new_value": var_value})
    
    # Fall back to Python global vars
    if var_name in expr_global_vars._vars:
        old_value = expr_global_vars._vars[var_name]
        expr_global_vars._vars[var_name] = var_value
        log.info(f"[STATIC-VAR] Updated Python global {var_name} = {var_value} (was {old_value})")
        return clean_for_json({"ok": True, "old_value": old_value, "new_value": var_value, "backend": "python"})
    
    # Variable not found
    if cpp_backend and hasattr(cpp_backend, 'staticvar_map'):
        available = list(cpp_backend.staticvar_map.keys())
    else:
        available = list(expr_global_vars._vars.keys())
    
    log.warning(f"[STATIC-VAR] Variable '{var_name}' not found. Available: {available}")
    return {"ok": False, "error": f"Variable '{var_name}' not found", "available": available}

@app.get("/api/static_vars")
def get_static_vars():
    """Get current static variable values"""
    global cpp_backend
    
    if cpp_backend and hasattr(cpp_backend, 'staticvar_map') and hasattr(cpp_backend, 'static_vars'):
        vars_dict = {}
        _sv = cpp_backend.static_vars
        for name, index in cpp_backend.staticvar_map.items():
            if 0 <= index < len(_sv):
                vars_dict[name] = float(_sv[index])
        # Scrub NaN/Inf — an expression that does 0/0 will silently store
        # NaN into a static var, and json.dumps would otherwise reject the
        # whole response.
        return {"ok": True, "vars": clean_for_json(vars_dict)}
    else:
        return {"ok": False, "error": "C++ backend not available", "vars": {}}

@app.get("/api/script")
def get_script():
    return _load_json_model(SCRIPT_PATH, ScriptFile).model_dump()

@app.put("/api/script")
def put_script(body: dict, file: Optional[str] = None):
    global script_file
    _use_file("script", file)
    # accept legacy list payload as well and wrap
    if isinstance(body, list):
        body = {"events": body}
    script_file = ScriptFile.model_validate(body)
    SCRIPT_PATH.write_text(json.dumps(script_file.model_dump(), indent=2))
    print("[MCC-Hub] Script updated")
    return {"ok": True}

# ---------- REST: motors ----------

@app.get("/api/motors")
def get_motors():
    return _load_json_model(MOTOR_PATH, MotorFile).model_dump()

@app.put("/api/motors")
def put_motors(body: dict, file: Optional[str] = None):
    global motor_file, motor_mgr
    _use_file("motors", file)
    motor_file = MotorFile.model_validate(body)
    MOTOR_PATH.write_text(json.dumps(motor_file.model_dump(), indent=2))
    
    # Reinitialize motor manager with new config
    motor_mgr.disconnect_all()
    for idx, motor_cfg in enumerate(motor_file.motors):
        if motor_cfg.include:
            motor_mgr.add_motor(idx, motor_cfg.model_dump())
    
    print("[MCC-Hub] Motors updated")
    return {"ok": True}

@app.get("/api/motors/ports")
def get_serial_ports():
    """List available COM ports"""
    return {"ports": list_serial_ports()}


# ---------- REST: VFD drives / motors / instances ----------
def _read_json_file(path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[MCC-Hub] {path.name} read failed: {e}")
    return default

def _write_json_file(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(body, indent=2), encoding="utf-8")
    os.replace(tmp, path)

# ---------- REST: stepper drives / configs / instances (MOD Drv) ----------
STEPPER_CONFIGS_PATH = active_files.path("stepper_configs")
STEPPER_INSTANCES_PATH = active_files.path("stepper_instances")

@app.get("/api/stepper/drives")
def get_stepper_drives():
    """Code-defined stepper drive profiles (e.g. DM556RS)."""
    try:
        from stepper_driver import STEPPER_PROFILES
        return {"drives": [{"key": k, "label": p.name} for k, p in STEPPER_PROFILES.items()]}
    except Exception:
        return {"drives": []}

@app.get("/api/stepper/configs")
def get_stepper_configs():
    return _read_json_file(STEPPER_CONFIGS_PATH, {"configs": []})

@app.put("/api/stepper/configs")
def put_stepper_configs(body: dict, file: Optional[str] = None):
    _use_file("stepper_configs", file)
    try:
        _write_json_file(STEPPER_CONFIGS_PATH, body)
        if step_mgr: step_mgr.load_files()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.get("/api/stepper/instances")
def get_stepper_instances():
    return _read_json_file(STEPPER_INSTANCES_PATH, {"instances": []})

@app.put("/api/stepper/instances")
def put_stepper_instances(body: dict, file: Optional[str] = None):
    """Persist + rebuild the stepper instances (mirrors the VFD instance PUT)."""
    _use_file("stepper_instances", file)
    try:
        _write_json_file(STEPPER_INSTANCES_PATH, body)
        if step_mgr:
            step_mgr.load_files()
            results = step_mgr.build(connect=True, do_setup=True)
            step_mgr.start_workers()
            _clear_drive_write_cache('stepper')  # fresh controllers -> re-send commands
            # Normalize (name, ok, error) tuples to dicts so the editor reads
            # x.name/x.ok/x.error the same way it does for the VFD endpoint.
            return {"ok": True, "results": [
                {"name": n, "ok": ok, "error": err} for (n, ok, err) in results]}
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.get("/api/stepper/status")
def get_stepper_status():
    if not step_mgr:
        return {"ok": False, "error": "no stepper manager"}
    return {"ok": True, "steppers": clean_for_json(step_mgr.snapshot_all())}

# --- Manual stepper control (for the drive widget). Commands are QUEUED to the
# drive's worker thread (step_mgr.request_command), so they serialize with the
# background polling on the same serial port -- never call the controller
# directly from the request thread. Mirrors the VFD command endpoints. ---
def _stepper_cmd(name: str, cmd: str, value: float):
    if not step_mgr:
        return {"ok": False, "error": "no stepper manager"}
    if name not in step_mgr.workers:
        return {"ok": False, "error": f"stepper '{name}' not running (include it + Save)"}
    ok = step_mgr.request_command(name, cmd, float(value))
    return {"ok": bool(ok)} if ok else {"ok": False, "error": "command queue full"}

@app.post("/api/stepper/{name}/enable")
def stepper_enable(name: str):
    return _stepper_cmd(name, "ENABLE", 1.0)

@app.post("/api/stepper/{name}/disable")
def stepper_disable(name: str):
    return _stepper_cmd(name, "ENABLE", 0.0)

@app.post("/api/stepper/{name}/velocity")
def stepper_velocity(name: str, body: dict):
    return _stepper_cmd(name, "VELOCITY", float((body or {}).get("rpm", 0.0)))

@app.post("/api/stepper/{name}/stop")
def stepper_stop(name: str):
    return _stepper_cmd(name, "STOP", 0.0)

@app.post("/api/stepper/{name}/alarm_reset")
def stepper_alarm_reset(name: str):
    return _stepper_cmd(name, "ALARM_RESET", 1.0)

@app.post("/api/stepper/{name}/zero_position")
def stepper_zero_position(name: str):
    return _stepper_cmd(name, "ZERO_POSITION", 1.0)

# ---------- REST: brushed drives / motor library / instances (MOD Drv) ----------
BRUSHED_MOTORS_PATH = active_files.path("brushed_motors")
BRUSHED_INSTANCES_PATH = active_files.path("brushed_instances")

@app.get("/api/brushed/drives")
def get_brushed_drives():
    """Code-defined brushed drive profiles (e.g. Sabertooth 2x32)."""
    try:
        from brushed_driver import BRUSHED_PROFILES
        return {"drives": [{"key": k, "label": p.label, "channels": p.channels,
                            "default_baud": p.default_baud, "notes": p.notes}
                           for k, p in BRUSHED_PROFILES.items()]}
    except Exception:
        return {"drives": []}

@app.get("/api/brushed/configs")
def get_brushed_configs():
    return _read_json_file(BRUSHED_MOTORS_PATH, {"configs": []})

@app.put("/api/brushed/configs")
def put_brushed_configs(body: dict, file: Optional[str] = None):
    _use_file("brushed_motors", file)
    try:
        _write_json_file(BRUSHED_MOTORS_PATH, body)
        if brushed_mgr: brushed_mgr.load_files()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.get("/api/brushed/instances")
def get_brushed_instances():
    return _read_json_file(BRUSHED_INSTANCES_PATH, {"instances": []})

@app.put("/api/brushed/instances")
def put_brushed_instances(body: dict, file: Optional[str] = None):
    """Persist + rebuild the brushed instances (mirrors the stepper instance PUT).
    The rebuild zeroes every channel first, so a Save always stops the motors."""
    _use_file("brushed_instances", file)
    try:
        _write_json_file(BRUSHED_INSTANCES_PATH, body)
        if brushed_mgr:
            brushed_mgr.load_files()
            results = brushed_mgr.build(connect=True, do_setup=True)
            brushed_mgr.start_workers()
            _clear_drive_write_cache('brushed')  # fresh channels -> re-send commands
            return {"ok": True, "results": [
                {"name": n, "ok": ok, "error": err} for (n, ok, err) in results]}
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.get("/api/brushed/status")
def get_brushed_status():
    if not brushed_mgr:
        return {"ok": False, "error": "no brushed manager"}
    return {"ok": True, "brushed": clean_for_json(brushed_mgr.snapshot_all())}

# --- Manual brushed control (for the drive widget). Queued to the bus worker
# (brushed_mgr.request_command), so it serializes with the status polling and
# with the other motor channel on the same port.
def _brushed_cmd(name: str, cmd: str, value: float):
    if not brushed_mgr:
        return {"ok": False, "error": "no brushed manager"}
    if name not in brushed_mgr.workers:
        return {"ok": False, "error": f"brushed drive '{name}' not running (include it + Save)"}
    ok = brushed_mgr.request_command(name, cmd, float(value))
    return {"ok": bool(ok)} if ok else {"ok": False, "error": "command queue full"}

@app.post("/api/brushed/{name}/enable")
def brushed_enable(name: str):
    return _brushed_cmd(name, "ENABLE", 1.0)

@app.post("/api/brushed/{name}/disable")
def brushed_disable(name: str):
    return _brushed_cmd(name, "ENABLE", 0.0)

@app.post("/api/brushed/{name}/speed")
def brushed_speed(name: str, body: dict):
    return _brushed_cmd(name, "SPEED", float((body or {}).get("pct", 0.0)))

@app.post("/api/brushed/{name}/stop")
def brushed_stop(name: str):
    return _brushed_cmd(name, "STOP", 1.0)

@app.get("/api/vfd/drives")
def get_vfd_drives():
    return _read_json_file(VFD_DRIVES_PATH, {"drives": []})

@app.put("/api/vfd/drives")
def put_vfd_drives(body: dict, file: Optional[str] = None):
    _use_file("vfd_drives", file)
    try:
        _write_json_file(VFD_DRIVES_PATH, body)
        if vfd_mgr: vfd_mgr.load_files()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.get("/api/vfd/motors")
def get_vfd_motors():
    return _read_json_file(VFD_MOTORS_PATH, {"motors": []})

@app.put("/api/vfd/motors")
def put_vfd_motors(body: dict, file: Optional[str] = None):
    _use_file("vfd_motors", file)
    try:
        _write_json_file(VFD_MOTORS_PATH, body)
        if vfd_mgr: vfd_mgr.load_files()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.get("/api/vfd/instances")
def get_vfd_instances():
    return _read_json_file(VFD_INSTANCES_PATH, {"instances": []})

@app.put("/api/vfd/instances")
def put_vfd_instances(body: dict, file: Optional[str] = None):
    """Save instances and rebuild controllers. Returns per-instance build
    results so the editor can show which ones connected."""
    global vfd_mgr
    _use_file("vfd_instances", file)
    try:
        _write_json_file(VFD_INSTANCES_PATH, body)
        results = []
        if vfd_mgr:
            vfd_mgr.load_files()
            results = vfd_mgr.build(connect=True)
            try: vfd_mgr.check_drives(do_setup=False)  # refresh comms health for the editor
            except Exception: pass
            vfd_mgr.start_workers()   # rebind workers to rebuilt controllers
            try:
                import json as _json
                from vfd_driver import discover_vfd_params
                _exprs = _json.load(open(str(EXPR_PATH))).get("expressions", [])
                vfd_mgr.set_watch_all(discover_vfd_params(_exprs))
            except Exception as _e:
                print(f"[VFD] watch-list setup failed: {_e}")
        return {"ok": True, "results": [
            {"name": n, "ok": ok, "error": err} for (n, ok, err) in results]}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.get("/api/vfd/status")
def get_vfd_status():
    if not vfd_mgr:
        return {"ok": False, "error": "VFD manager not available", "vfds": {}}
    return {"ok": True, "vfds": clean_for_json(vfd_mgr.snapshot_all())}

@app.post("/api/vfd/{name}/enable")
def vfd_enable(name: str, body: dict = None):
    if not vfd_mgr: return {"ok": False, "error": "no VFD manager"}
    c = vfd_mgr.get(name)
    if not c: return {"ok": False, "error": f"no VFD '{name}'"}
    try:
        rev = bool((body or {}).get("reverse", False))
        c.enable(reverse=rev)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.post("/api/vfd/{name}/disable")
def vfd_disable(name: str):
    if not vfd_mgr: return {"ok": False, "error": "no VFD manager"}
    c = vfd_mgr.get(name)
    if not c: return {"ok": False, "error": f"no VFD '{name}'"}
    try:
        c.disable(); return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.post("/api/vfd/{name}/rpm")
def vfd_rpm(name: str, body: dict):
    if not vfd_mgr: return {"ok": False, "error": "no VFD manager"}
    c = vfd_mgr.get(name)
    if not c: return {"ok": False, "error": f"no VFD '{name}'"}
    try:
        c.set_rpm(float(body.get("rpm", 0.0))); return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.post("/api/vfd/{name}/direction")
def vfd_direction(name: str, body: dict):
    if not vfd_mgr: return {"ok": False, "error": "no VFD manager"}
    c = vfd_mgr.get(name)
    if not c: return {"ok": False, "error": f"no VFD '{name}'"}
    try:
        c.set_direction(bool(body.get("reverse", False))); return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.post("/api/vfd/{name}/fault_reset")
def vfd_fault_reset(name: str):
    if not vfd_mgr: return {"ok": False, "error": "no VFD manager"}
    c = vfd_mgr.get(name)
    if not c: return {"ok": False, "error": f"no VFD '{name}'"}
    try:
        c.fault_reset(); return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.post("/api/vfd/{name}/baud")
def vfd_set_baud(name: str, body: dict = None):
    """Change a drive's Modbus baud (drive must be IDLE): writes the baud param
    at the current speed, reopens the PC port to match, verifies, and persists
    the new baud into vfd_instances.json. Reverts to a reachable baud on failure."""
    if not vfd_mgr: return {"ok": False, "error": "no VFD manager"}
    try:
        target = int((body or {}).get("baud"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "missing/invalid 'baud'"}
    res = vfd_mgr.change_baud(name, target)
    if res.get("ok"):
        try:
            data = _read_json_file(VFD_INSTANCES_PATH, {"instances": []})
            for inst in data.get("instances", []):
                if inst.get("name") == name:
                    inst["baud"] = target
            _write_json_file(VFD_INSTANCES_PATH, data)
        except Exception as e:
            res["persist_error"] = str(e)
    return res

@app.get("/api/vfd/health")
def vfd_health():
    """Per-drive comms health from the last startup/rebuild probe (drive
    identified + Modbus reply confirmed). The UI pops up a warning if any failed."""
    if not vfd_mgr:
        return {"ok": False, "error": "no VFD manager", "drives": []}
    drives = getattr(vfd_mgr, "last_health", []) or []
    return {"ok": all(d.get("comms_ok") for d in drives) if drives else True,
            "drives": drives}


@app.get("/api/logic_elements")
def get_logic_elements():
    """Get logic element configuration"""
    if LE_PATH.exists():
        try:
            return json.loads(LE_PATH.read_text())
        except:
            pass
    return {"elements": []}

@app.put("/api/logic_elements")
def put_logic_elements(data: LEFile, file: Optional[str] = None):
    """Update logic element configuration"""
    _use_file("logic", file)
    try:
        LE_PATH.write_text(json.dumps(data.dict(), indent=2))
        load_le()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.post("/api/motors/{index}/rpm")
def set_motor_rpm(index: int, body: dict):
    """Manually set motor RPM"""
    rpm = body.get("rpm", 0.0)
    success = motor_mgr.set_motor_rpm(index, rpm)
    return {"ok": success}

@app.post("/api/motors/{index}/enable")
def enable_motor(index: int):
    """Enable motor"""
    global motor_file
    
    if index >= len(motor_file.motors):
        return {"ok": False, "error": "Motor index out of range"}
    
    # Update the enabled flag in config
    motor_file.motors[index].enabled = True
    MOTOR_PATH.write_text(json.dumps(motor_file.model_dump(), indent=2))
    
    # Enable hardware if motor is in manager
    if index in motor_mgr.motors:
        success = motor_mgr.motors[index].enable_motor()
        return {"ok": success, "enabled": True}
    
    return {"ok": True, "enabled": True, "note": "Config updated, motor not initialized (check include)"}

@app.post("/api/motors/{index}/disable")
def disable_motor(index: int):
    """Disable motor"""
    global motor_file
    
    if index >= len(motor_file.motors):
        return {"ok": False, "error": "Motor index out of range"}
    
    # Update the enabled flag in config
    motor_file.motors[index].enabled = False
    MOTOR_PATH.write_text(json.dumps(motor_file.model_dump(), indent=2))
    
    # Disable hardware and stop motor
    if index in motor_mgr.motors:
        # Send stop command (0 RPM)
        motor_mgr.set_motor_rpm(index, 0, motor_file.motors[index].cw_positive)
        success = motor_mgr.motors[index].disable_motor()
        return {"ok": success, "enabled": False}
    
    return {"ok": True, "enabled": False, "note": "Config updated, motor not initialized (check include)"}

@app.get("/api/motors/{index}/status")
def get_motor_status(index: int):
    """Get motor status"""
    status = motor_mgr.get_motor_status(index)
    if status:
        return status
    return {"error": "Motor not found"}

# ---------- REST: control ----------

@app.post("/api/acq/rate")
def set_rate(req: RateReq):
    global acq_rate_hz, _need_reconfig_filters, app_cfg
    acq_rate_hz = max(1.0, float(req.hz))
    _need_reconfig_filters = True

    # Save rate to config for all enabled boards
    if app_cfg.boards1608:
        for board in app_cfg.boards1608:
            if board.enabled:
                board.sampleRateHz = acq_rate_hz
        
        # Save config to disk
        try:
            CFG_PATH.write_text(json.dumps(app_cfg.model_dump(), indent=2))
            print(f"[MCC-Hub] Rate set to {acq_rate_hz} Hz and saved to config")
        except Exception as e:
            print(f"[MCC-Hub] Rate set to {acq_rate_hz} Hz but failed to save: {e}")
    else:
        print(f"[MCC-Hub] Rate set to {acq_rate_hz} Hz (not saved - no boards)")

    # Reconfigure the E-1608 AI block scan to match the new acquisition rate.
    # This keeps the hardware sampling in sync with the logical acq_rate_hz,
    # while still using block-based reads under the hood for performance.
    try:
        # Get blockSize from first enabled E-1608 board
        blockSize = 128  # Default
        if app_cfg.boards1608:
            for board in app_cfg.boards1608:
                if board.enabled:
                    blockSize = board.blockSize
                    break
        # Note: configure_ai_scan not needed for individual channel reads
    except Exception as e:
        print(f"[MCC-Hub] AI scan reconfig warn: {e}")

    return {"ok": True, "hz": acq_rate_hz}

@app.post("/api/do/set")
def set_do(req: DOReq):
    idx = req.index
    target_state = req.state
    active_high = req.active_high
    #print(f"[CMD] DO{idx} <- {target_state} (active_high={active_high})")
    
    # Check if this DO is gated by a logic element
    try:
        cfg = mcc.cfg
        if cfg is not None:
            all_dos = get_all_digital_outputs(cfg)
            if idx < len(all_dos):
                do_cfg = all_dos[idx]
                le_index = getattr(do_cfg, "logicElement", None)
                
                if le_index is not None and 0 <= le_index < len(le_mgr.outputs):
                    le_output = le_mgr.get_output(le_index)
                    if not le_output:
                        log.info(f"[DO] DO{idx} blocked by LE{le_index} (LE output is False)")
                        return {"ok": False, "reason": f"Blocked by LE{le_index}"}
    except Exception as e:
        log.error(f"[DO] Error checking LE gate: {e}")
    
    mcc.set_do(idx, target_state, active_high=active_high)
    return {"ok": True}

class BuzzStart(BaseModel):
    index: int
    hz: float
    active_high: Optional[bool] = None   # None = use the channel's configured invert

class BuzzStop(BaseModel):
    index: int

@app.post("/api/do/buzz/start")
async def api_buzz_start(req: BuzzStart):
    await mcc.start_buzz(int(req.index), float(req.hz), req.active_high)
    return {"ok": True}

@app.post("/api/do/buzz/stop")
async def api_buzz_stop(req: BuzzStop):
    await mcc.stop_buzz(int(req.index))
    return {"ok": True}

@app.post("/api/ao/set")
def set_ao(req: AOReq):
    global ao_desired_values
    
    # Always update the desired value
    if 0 <= req.index < len(ao_desired_values):
        ao_desired_values[req.index] = req.volts
    
    # Check if this AO has enable gating
    ao_cfg = get_all_analog_outputs(app_cfg)[req.index] if req.index < len(get_all_analog_outputs(app_cfg)) else None
    
    if ao_cfg and ao_cfg.enable_gate:
        # Check the gate signal
        enable_signal = False
        
        if ao_cfg.enable_kind == "do":
            do_snapshot = mcc.get_do_snapshot()
            if ao_cfg.enable_index < len(do_snapshot):
                enable_signal = bool(do_snapshot[ao_cfg.enable_index])
        elif ao_cfg.enable_kind == "le":
            le_tel = le_mgr.get_telemetry()
            if ao_cfg.enable_index < len(le_tel):
                enable_signal = le_tel[ao_cfg.enable_index].get("output", False)
        
        # Only write to hardware if enabled
        if enable_signal:
            mcc.set_ao(req.index, req.volts)
        else:
            # Gate is disabled - don't write, keep at 0V
            mcc.set_ao(req.index, 0.0)
    else:
        # No gating, write directly
        mcc.set_ao(req.index, req.volts)
    
    return {"ok": True}

@app.post("/api/zero_ai")
async def zero_ai_channels(req: dict):
    """Zero/balance AI channels by averaging and adjusting offsets"""
    channels = req.get("channels", [])
    averaging_period = req.get("averaging_period", 1.0)
    balance_to_value = req.get("balance_to_value", 0.0)
    
    if not channels:
        return {"ok": False, "error": "No channels specified"}
    
    # Validate channels
    for ch in channels:
        if ch < 0 or ch >= len(get_all_analogs(app_cfg)):
            return {"ok": False, "error": f"Invalid channel index: {ch}"}
    
    # Collect samples at 100Hz for averaging_period
    sample_rate = 100.0  # Hz
    num_samples = int(averaging_period * sample_rate)
    samples = {ch: [] for ch in channels}
    
    print(f"[Zero AI] Collecting {num_samples} samples for channels {channels}...")
    
    for _ in range(num_samples):
        ai_raw = mcc.read_ai_all()
        
        for ch in channels:
            if ch < len(ai_raw):
                # Apply current slope and offset to get scaled value
                cfg = get_all_analogs(app_cfg)[ch]
                scaled = cfg.slope * ai_raw[ch] + cfg.offset
                samples[ch].append(scaled)
        
        await asyncio.sleep(1.0 / sample_rate)
    
    # Calculate averages and update offsets in actual board structure
    offsets_list = []
    for ch in channels:
        if not samples[ch]:
            return {"ok": False, "error": f"No valid samples for channel {ch}"}
        
        avg = sum(samples[ch]) / len(samples[ch])
        
        # Find which board and channel this global index maps to
        global_idx = ch
        found = False
        for board in app_cfg.boards1608:
            if not board.enabled:
                continue
            if global_idx < len(board.analogs):
                # Found it! Update offset in the actual board structure
                old_offset = board.analogs[global_idx].offset
                new_offset = old_offset - (avg - balance_to_value)
                board.analogs[global_idx].offset = new_offset
                
                offsets_list.append({
                    "channel": ch,
                    "old": old_offset,
                    "new": new_offset,
                    "avg": avg
                })
                print(f"[Zero AI] CH{ch} (board #{board.boardNum}, ch{global_idx}): avg={avg:.6f}, old_offset={old_offset:.6f}, new_offset={new_offset:.6f}")
                found = True
                break
            else:
                global_idx -= len(board.analogs)
        
        if not found:
            print(f"[Zero AI] WARNING: Could not find board for channel {ch}")
    
    # Debug: Check if changes are in the model
    print(f"[Zero AI] Before save - checking offsets in app_cfg:")
    for ch in channels:
        global_idx = ch
        for board in app_cfg.boards1608:
            if not board.enabled:
                continue
            if global_idx < len(board.analogs):
                print(f"  CH{ch} -> board #{board.boardNum}, analog[{global_idx}].offset = {board.analogs[global_idx].offset}")
                break
            else:
                global_idx -= len(board.analogs)
    
    # Save config
    config_dict = app_cfg.model_dump()
    CFG_PATH.write_text(json.dumps(config_dict, indent=2))
    print(f"[Zero AI] Config saved to {CFG_PATH}")
    
    # Verify save
    saved_text = CFG_PATH.read_text()
    print(f"[Zero AI] Saved config size: {len(saved_text)} bytes")

    return {"ok": True, "offsets": offsets_list}

@app.post("/api/zero_tc")
async def zero_tc_channels(req: dict):
    """Zero/balance THERMOCOUPLE channels (2.13.7): average the offset-applied
    readings over the averaging period and adjust each TC's config offset so the
    average lands on balance_to_value. Mirrors /api/zero_ai. Soak the probes at
    a known temperature (overnight ambient / ice bath / boiling water) and
    balance them to it. Channel indices are POSITIONAL over
    get_all_thermocouples() -- the same order the acq loop applies offsets."""
    channels = req.get("channels", [])
    averaging_period = float(req.get("averaging_period", 2.0))
    balance_to_value = float(req.get("balance_to_value", 0.0))

    if not channels:
        return {"ok": False, "error": "No channels specified"}
    tcs = get_all_thermocouples(app_cfg)
    for ch in channels:
        if ch < 0 or ch >= len(tcs):
            return {"ok": False, "error": f"Invalid TC index: {ch}"}

    # TCs are slow (hardware reads shared with the acq loop's ~10Hz cadence);
    # sample at 2 Hz off-thread so this handler never blocks the event loop.
    interval = 0.5
    num_samples = max(2, int(averaging_period / interval))
    samples = {ch: [] for ch in channels}
    print(f"[Zero TC] Collecting {num_samples} samples for TC channels {channels}...")
    for _ in range(num_samples):
        try:
            raw = await asyncio.to_thread(mcc.read_tc_all)
        except Exception as e:
            return {"ok": False, "error": f"TC read failed: {e}"}
        for ch in channels:
            if ch < len(raw):
                v = raw[ch]
                if v is not None and isinstance(v, float) and math.isfinite(v):
                    samples[ch].append(v + tcs[ch].offset)   # offset-applied, like the acq loop
        await asyncio.sleep(interval)

    offsets_list = []
    for ch in channels:
        if not samples[ch]:
            return {"ok": False, "error": f"No valid samples for TC {ch} (open circuit?)"}
        avg = sum(samples[ch]) / len(samples[ch])
        # Walk boardsetc positionally, mirroring get_all_thermocouples order
        # (ENABLED boards only -- same filter, or the indices shift).
        gi = ch
        found = False
        for board in (app_cfg.boardsetc or []):
            if not board.enabled:
                continue
            tclist = board.thermocouples or []
            if gi < len(tclist):
                old_offset = tclist[gi].offset
                new_offset = old_offset - (avg - balance_to_value)
                tclist[gi].offset = new_offset
                offsets_list.append({"channel": ch, "name": tclist[gi].name,
                                     "old": old_offset, "new": new_offset, "avg": avg})
                print(f"[Zero TC] {tclist[gi].name} (board #{board.boardNum} ch{tclist[gi].ch}): "
                      f"avg={avg:.3f}, offset {old_offset:.3f} -> {new_offset:.3f}")
                found = True
                break
            gi -= len(tclist)
        if not found:
            return {"ok": False, "error": f"Could not map TC index {ch} to a board"}

    CFG_PATH.write_text(json.dumps(app_cfg.model_dump(), indent=2))
    print(f"[Zero TC] Config saved to {CFG_PATH}")
    return {"ok": True, "offsets": offsets_list}

# ---------- REST: logs ----------
@app.get("/api/logs")
def list_logs():
    return sorted([p.name for p in LOGS_DIR.glob("*") if p.is_dir()])

@app.post("/api/check_events/save")
async def save_check_events(req: Request):
    """Save full checklist snapshot as chk.json in the current session directory."""
    global session_logger
    try:
        import json as _json
        data = await req.json()
        if session_logger:
            chk_dir = session_logger.path.parent
        else:
            dirs = sorted([p for p in LOGS_DIR.iterdir() if p.is_dir()], key=lambda p: p.name)
            if not dirs:
                return {"ok": False, "error": "No session directory found"}
            chk_dir = dirs[-1]
        chk_path = chk_dir / "chk.json"
        # The disk write happens off the event loop so this handler can't
        # stall WebSocket broadcasts and other API requests — even on a
        # slow disk or under heavy IO load. The snapshot itself is small
        # (current checklist state, not all events ever), so this is
        # quick on a fast disk; the to_thread wrap is just insurance.
        payload = json.dumps(data, indent=2)
        await asyncio.to_thread(chk_path.write_text, payload)
        print(f"[MCC-Hub] Saved chk.json to {chk_path} ({len(data.get('checkEvents', []))} events)")
        return {"ok": True, "path": str(chk_path)}
    except Exception as e:
        print(f"[MCC-Hub] chk.json save error: {e}")
        return {"ok": False, "error": str(e)}

@app.get("/api/logs/{session}/chk")
def get_session_chk(session: str):
    """Return chk.json for a session, or null if none."""
    chk_path = LOGS_DIR / session / "chk.json"
    if chk_path.exists():
        try:
            return json.loads(chk_path.read_text())
        except Exception:
            pass
    return None

# ---------- REST: Pico pulse counters (2.13.43) ----------
@app.get("/api/pico")
def get_pico_config():
    return pico_mgr.get_config()

@app.put("/api/pico")
async def put_pico_config(req: Request):
    """Save config/pico_counters.json and restart the poller. No recompile:
    the values travel by static NAME, so the expression set only needs the
    statics declared (static.picoRate0 = 0 ...)."""
    data = await req.json()
    _use_file("pico", req.query_params.get("file"))
    try:
        pico_mgr.set_config(data)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "status": pico_mgr.status()}

@app.get("/api/pico/status")
def get_pico_status():
    return pico_mgr.status()

@app.get("/api/pico/ports")
def get_pico_ports():
    return {"ports": list_serial_ports()}

@app.post("/api/pico/zero")
async def post_pico_zero(req: Request):
    """Zero the totals (host base + the Pico's counters). Body {ch: n} for one channel."""
    try:
        body = await req.json()
    except Exception:
        body = {}
    ch = body.get("ch") if isinstance(body, dict) else None
    pico_mgr.zero(int(ch) if ch is not None else None)
    return {"ok": True}

# ---------- REST: radar level transmitter (2.13.44) ----------
@app.get("/api/radar")
def get_radar_config():
    return radar_mgr.get_config()

@app.put("/api/radar")
async def put_radar_config(req: Request):
    """Save config/radar_level.json and restart the poller. No recompile: the
    values travel by static NAME (radarDistMM/radarAgeS/radarOK declared in
    Setpoints)."""
    data = await req.json()
    _use_file("radar", req.query_params.get("file"))
    try:
        radar_mgr.set_config(data)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "status": radar_mgr.status()}

@app.get("/api/radar/status")
def get_radar_status():
    return radar_mgr.status()

@app.get("/api/radar/ports")
def get_radar_ports():
    return {"ports": list_serial_ports()}

# ---------- REST: Serial Scales ----------
@app.get("/api/scales")
def get_scales():
    return scale_mgr.get_config()

@app.put("/api/scales")
async def put_scales(req: Request):
    global cpp_backend, USE_CPP_EXPRESSIONS, CURRENT_DLL_PATH
    data = await req.json()
    _use_file("scales", req.query_params.get("file"))
    scale_mgr.set_config(data, SCALES_PATH)

    # Recompile C++ expressions if name changes affect Scale: references.
    # We always recompile here for simplicity — the cost is a few hundred ms
    # and the only practical alternative would be diffing names, which adds
    # complexity for marginal benefit. Same pattern as put_pid.
    if USE_CPP_EXPRESSIONS:
        try:
            print("[MCC-Hub] Recompiling with new scale configuration...")
            success = compile_cpp_expressions()
            if success:
                new_backend = load_cpp_backend(CURRENT_DLL_PATH)
                if new_backend:
                    cpp_backend = new_backend
                    USE_CPP_EXPRESSIONS = True
                    print("[MCC-Hub] ✓ C++ backend reloaded with new scales")
                    _site_reseed()
                else:
                    # KEEP the old DLL in control -- never drop to python (2.13.5)
                    print("[MCC-Hub] ✗ Backend reload failed -- old DLL stays in control")
            else:
                print("[MCC-Hub] ✗ Compilation failed, using old DLL")
        except Exception as e:
            print(f"[MCC-Hub] Recompile after scales-save failed: {e}")

    # Register any new gvar_/bvar_ columns with the active logger in one
    # batched rewrite (rather than letting them trickle in frame-by-frame).
    try:
        if session_logger is not None:
            new_cols = _collect_known_log_columns()
            if new_cols:
                session_logger.add_columns(new_cols)
    except Exception as e:
        log.warning(f"[Logger] Could not register new columns after scales save: {e}")

    return {"ok": True}

@app.get("/api/scales/ports")
def get_scale_ports():
    return {"ports": list_serial_ports()}

@app.get("/api/scales/values")
def get_scale_values():
    return {"values": scale_mgr.get_values()}

@app.get("/api/scales/values/raw")
def get_scale_values_raw():
    """Return un-tared raw values — used by the tare dialog so the user sees
    the actual sensor reading while choosing a target."""
    return {"values": scale_mgr.get_raw_values()}

@app.post("/api/tare_scales")
async def tare_scales(req: dict):
    """Tare/balance serial scale channels by averaging raw readings and
    setting an offset so that displayed value = target_value.

    Request body:
      channels: list[int]               — scale indices to tare
      averaging_period: float (seconds) — how long to sample (default 1.0)
      target_value: float               — desired displayed value (default 0.0)

    Offset semantics: displayed = raw + offset. To make displayed == target,
    offset = target - raw_average.
    """
    channels = req.get("channels", [])
    averaging_period = float(req.get("averaging_period", 1.0))
    target_value = float(req.get("target_value", 0.0))

    if not channels:
        return {"ok": False, "error": "No channels specified"}

    num_scales = len(scale_mgr.get_raw_values())
    for ch in channels:
        if ch < 0 or ch >= num_scales:
            return {"ok": False, "error": f"Invalid scale index: {ch}"}

    # Sample the latest raw value at 10 Hz over the averaging window.
    # Serial scales typically emit 1-10 Hz; oversampling at 100 Hz would just
    # produce duplicate readings without improving the average.
    sample_rate = 10.0
    num_samples = max(1, int(averaging_period * sample_rate))
    samples: dict[int, list[float]] = {ch: [] for ch in channels}

    print(f"[Tare Scales] Collecting {num_samples} samples over {averaging_period}s "
          f"for scales {channels}, target={target_value}")

    last_seen: dict[int, float | None] = {ch: None for ch in channels}
    for _ in range(num_samples):
        raw = scale_mgr.get_raw_values()
        for ch in channels:
            if ch < len(raw):
                v = raw[ch]
                # Only record when the value has changed (avoid weighting stale reads).
                # If it never changes during the window, last_seen carries the single
                # value forward and the average is well-defined.
                if v != last_seen[ch]:
                    samples[ch].append(v)
                    last_seen[ch] = v
        await asyncio.sleep(1.0 / sample_rate)

    offsets_applied: list[dict] = []
    new_offsets: dict[int, float] = {}
    for ch in channels:
        if not samples[ch]:
            # No fresh samples observed — fall back to the current value if any
            cur = scale_mgr.get_raw_values()
            if ch < len(cur):
                samples[ch] = [cur[ch]]
            else:
                return {"ok": False, "error": f"No samples for scale {ch}"}

        avg = sum(samples[ch]) / len(samples[ch])
        cfg = scale_mgr._scales[ch] if ch < len(scale_mgr._scales) else {}
        try:
            old_offset = float(cfg.get("offset", 0.0))
        except (TypeError, ValueError):
            old_offset = 0.0
        new_offset = target_value - avg
        new_offsets[ch] = new_offset
        offsets_applied.append({
            "channel": ch,
            "name": cfg.get("name", f"Scale{ch}"),
            "raw_avg": avg,
            "old_offset": old_offset,
            "new_offset": new_offset,
            "displayed": avg + new_offset,  # should equal target_value
            "samples_used": len(samples[ch])
        })
        print(f"[Tare Scales] Scale{ch} ({cfg.get('name', '')}): "
              f"raw_avg={avg:.4f}, old_offset={old_offset:.4f}, "
              f"new_offset={new_offset:.4f} -> target={target_value}")

    scale_mgr.set_offsets(new_offsets, SCALES_PATH)
    print(f"[Tare Scales] Saved offsets to {SCALES_PATH}")
    return {"ok": True, "offsets": offsets_applied}

@app.post("/api/check_events")
async def post_check_events(req: Request):
    """Receive checklist check events from frontend and append to the
    current session's in-memory accumulator. The actual CSV write happens
    once at session close.

    The call to write_check_events is wrapped in asyncio.to_thread to keep
    even hypothetical future I/O off the event loop — historically this
    handler was a major source of UI freezes (10-20 seconds per X/Backspace
    keypress) because the underlying logger was rewriting the entire CSV
    on every call. With the O(1) in-memory accumulator now in place the
    to_thread wrap is overkill, but it's cheap and prevents regression.
    """
    global session_logger
    try:
        data = await req.json()
        events = data.get("events", [])
        if session_logger and events:
            await asyncio.to_thread(session_logger.write_check_events, events)
        # Relay to every connected browser. Same-machine windows already
        # synced via BroadcastChannel; this is what carries checks to OTHER
        # computers watching the same server. The originating window sees
        # the echo too and skips it (idempotent apply, see app.js).
        for ev in events:
            try:
                await broadcast({"type": "check_event", "op": "add", "ev": ev})
            except Exception:
                pass
        return {"ok": True, "count": len(events)}
    except Exception as e:
        return {"ok": False, "error": str(e)}

# ====================== checklist host arbitration ========================
# One browser can volunteer to HOST the checklist: its copy (items, cursor,
# check events) is pushed to the server and broadcast to every connected
# browser, whose checklist widgets adopt it. After adoption the existing
# check/uncheck relay keeps all copies in step; hosting only distributes
# the FILE and decides who is authoritative.
#
# Arbitration: claiming while another live host exists puts the claim in a
# pending slot and asks the current host (via its WebSocket) to relinquish.
# The host answers through /respond; silence expires after PENDING_TTL so
# an unattended host cannot wedge the system -- but it also is not stolen
# from: expiry DENIES the request. A DISCONNECTED host is replaced
# immediately (its WS is gone, nothing to ask).
ws_client_ids: dict = {}                     # client_id -> WebSocket
_cl_host = {"id": None, "data": None}        # current host + its checklist
_cl_pending = {"id": None, "data": None, "ts": 0.0}
_CL_PENDING_TTL = 30.0                       # seconds before a claim expires

async def _ws_send_to(cid, msg):
    """Best-effort targeted send to one client by id."""
    w = ws_client_ids.get(cid)
    if w is None:
        return False
    try:
        txt = json.dumps(msg, separators=(",", ":"))
        st = _ws_tx.get(w)
        if st is not None:
            # Through the client's mailbox so ordering vs broadcast holds.
            st["q"].append(txt)
            st["ev"].set()
            return True
        await w.send_text(txt)
        return True
    except Exception:
        return False

async def _cl_expire_pending():
    """Drop a stale pending claim, notifying the requester."""
    if _cl_pending["id"] and (time.time() - _cl_pending["ts"]) > _CL_PENDING_TTL:
        stale = _cl_pending["id"]
        _cl_pending.update({"id": None, "data": None, "ts": 0.0})
        await _ws_send_to(stale, {"type": "cl_host", "op": "timeout"})

async def _cl_install_host(cid, data):
    """Make cid the host with the given checklist and tell everyone."""
    _cl_host["id"] = cid
    _cl_host["data"] = data
    fname = (data or {}).get("checklistPath", "?")
    print(f"[MCC-Hub] checklist host = {cid} ({fname})")
    await broadcast({"type": "cl_host", "op": "set",
                     "host_id": cid, "checklist": data})

@app.get("/api/checklist_host")
async def get_checklist_host():
    """Current hosting state + the hosted checklist itself, so a browser
    that opens its checklist dock late can adopt immediately."""
    return {"host_id": _cl_host["id"],
            "has_data": _cl_host["data"] is not None,
            "checklist": _cl_host["data"]}

@app.post("/api/checklist_host/claim")
async def checklist_host_claim(req: Request):
    """A browser wants to host. Granted instantly when there is no live
    host (or the claimer already hosts -- that refreshes the data, used
    when the host loads a different checklist file). Otherwise the claim
    goes pending and the current host is asked to relinquish."""
    try:
        body = await req.json()
        cid = body.get("client_id")
        data = body.get("checklist")
        if not cid or not isinstance(data, dict):
            return {"ok": False, "error": "client_id and checklist required"}
        await _cl_expire_pending()

        # Already the host: refresh the shared copy and rebroadcast.
        if _cl_host["id"] == cid:
            await _cl_install_host(cid, data)
            return {"ok": True, "granted": True}

        # No host, or the recorded host has no live connection: take over.
        if _cl_host["id"] is None or _cl_host["id"] not in ws_client_ids:
            await _cl_install_host(cid, data)
            return {"ok": True, "granted": True}

        # A different request is already waiting its turn.
        if _cl_pending["id"] and _cl_pending["id"] != cid:
            return {"ok": False,
                    "error": "Another computer is already requesting to host. Try again shortly."}

        # Park the claim and ask the current host to relinquish.
        _cl_pending.update({"id": cid, "data": data, "ts": time.time()})
        sent = await _ws_send_to(_cl_host["id"],
                                 {"type": "cl_host", "op": "request"})
        if not sent:
            # Host vanished between the liveness check and the send.
            _cl_pending.update({"id": None, "data": None, "ts": 0.0})
            await _cl_install_host(cid, data)
            return {"ok": True, "granted": True}
        return {"ok": True, "granted": False, "pending": True,
                "ttl": _CL_PENDING_TTL}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.post("/api/checklist_host/respond")
async def checklist_host_respond(req: Request):
    """The current host answers a relinquish request (allow true/false)."""
    try:
        body = await req.json()
        cid = body.get("client_id")
        allow = bool(body.get("allow"))
        if _cl_host["id"] != cid:
            return {"ok": False, "error": "You are not the current host."}
        await _cl_expire_pending()
        if not _cl_pending["id"]:
            return {"ok": False, "error": "The request already expired or was cancelled."}
        requester, data = _cl_pending["id"], _cl_pending["data"]
        _cl_pending.update({"id": None, "data": None, "ts": 0.0})
        if not allow:
            await _ws_send_to(requester, {"type": "cl_host", "op": "denied"})
            return {"ok": True, "relinquished": False}
        if requester not in ws_client_ids:
            return {"ok": True, "relinquished": False,
                    "note": "Requester disconnected; you remain host."}
        await _ws_send_to(requester, {"type": "cl_host", "op": "granted"})
        await _cl_install_host(requester, data)
        return {"ok": True, "relinquished": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.post("/api/checklist_host/cancel")
async def checklist_host_cancel(req: Request):
    """The requester gave up waiting (timeout or Cancel button)."""
    try:
        body = await req.json()
        if _cl_pending["id"] == body.get("client_id"):
            _cl_pending.update({"id": None, "data": None, "ts": 0.0})
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.post("/api/checklist_host/release")
async def checklist_host_release(req: Request):
    """The host unchecked its Host box: hosting ends for everyone."""
    try:
        body = await req.json()
        if _cl_host["id"] != body.get("client_id"):
            return {"ok": False, "error": "You are not the current host."}
        _cl_host["id"] = None
        _cl_host["data"] = None
        print("[MCC-Hub] checklist hosting released")
        await broadcast({"type": "cl_host", "op": "set", "host_id": None})
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.post("/api/check_events/uncheck")
async def post_check_events_uncheck(req: Request):
    """Relay a checklist UNcheck to every connected browser and drop the
    matching event from the active session's in-memory accumulator so the
    chk_events column embedded at close reflects the final checked state.
    This is the cross-computer counterpart of the same-machine
    BroadcastChannel relay — a second computer only hears about checks and
    unchecks through the server."""
    global session_logger
    try:
        data = await req.json()
        item_num = data.get("itemNum")
        if item_num is None:
            return {"ok": False, "error": "itemNum required"}
        if session_logger:
            try:
                await asyncio.to_thread(session_logger.remove_check_event, item_num)
            except AttributeError:
                pass  # older logger without remove support; chk.json still rules
        try:
            await broadcast({"type": "check_event", "op": "remove",
                             "itemNum": item_num})
        except Exception:
            pass
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.post("/api/logs/close")
def close_log(body: dict = None):
    """Close current log and start a new one. Optional body {"name": "..."}
    names the new session directory (2.13.8) -- sanitized to filesystem-safe
    characters; empty/omitted falls back to the timestamp convention; an
    existing name gets the timestamp appended instead of colliding.
    2.13.9: optional {"reset_t0": true} -- the new session logs RELATIVE time
    (t column starts at ~0); the client resets its chart clocks to match."""
    global session_logger
    if session_logger:
        session_logger.close()
        session_logger = None

        # Create new session (custom name or timestamp default)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        raw = ((body or {}).get("name") or "").strip()
        name = re.sub(r"[^A-Za-z0-9_\-]", "_", raw.replace(" ", "_"))[:64].strip("_.")
        session_id = name if name else ts
        session_dir = LOGS_DIR / session_id
        if session_dir.exists():
            session_id = f"{session_id}_{ts}"
            session_dir = LOGS_DIR / session_id
        session_dir.mkdir(parents=True, exist_ok=True)
        # Carry known gvar_/bvar_ columns into the new session too.
        reset_t0 = bool((body or {}).get("reset_t0"))
        t_zero = time.time() if reset_t0 else None
        session_logger = SessionLogger(session_dir, known_columns=_collect_known_log_columns(),
                                       col_names=_collect_log_col_names(), t_zero=t_zero,
                                       **_session_logger_opts())

        msg = f"Log closed and new session started: {session_id}"
        if reset_t0:
            msg += " (clocks reset to T0)"
        return {"ok": True, "message": msg, "session_id": session_id, "reset_t0": reset_t0}
    else:
        return {"ok": False, "message": "No active log to close"}

@app.post("/api/history")
def chart_history(body: dict = None):
    """Chart backfill (2.13.46, russ 12/3: 'if I do an F5 I lose the running
    charts, plus if I log in on my phone it starts new chart traces... keep
    the data on the pi and serve the current trace buffer'): serves the
    ACTIVE session CSV's recent samples for the requested chart selectors so
    every browser (F5, phone, second laptop) seeds the SAME traces on the
    LOG's clock. The log keeps running server-side regardless of browsers;
    'start a new log' (optionally reset_t0) stays the only way to zero.

    Body: {"selectors": [{"kind": "static", "index": "feedRpmSet"}, ...],
           "secs": window depth, "maxPts": decimation target}
    Reply: {"ok", "now" (server wall s), "t0_wall" (log start, wall s),
            "t": [wall-epoch s per sample], "series": [[v...]|null per sel]}
    null series = that kind isn't in the session CSV (ctr/dopin/math).
    Only the active (current) file is read; a window crossing a daily
    rotation starts at that file's first row."""
    global session_logger
    body = body or {}
    sl = session_logger
    if not sl or not getattr(sl, "path", None):
        return {"ok": False, "error": "no active log"}
    sels = body.get("selectors") or []
    secs = max(10.0, min(float(body.get("secs") or 3600), 86400.0))
    max_pts = max(50, min(int(body.get("maxPts") or 2000), 20000))
    name_for = getattr(sl, "_name_for", {}) or {}

    def col_for(sel):
        k = (sel or {}).get("kind"); ix = (sel or {}).get("index")
        try:
            if k in ("static", "global"): return f"gvar_{ix}"
            if k == "button":             return f"bvar_{ix}"
            if k in ("ai", "ao", "do", "tc", "expr"):
                g = f"{k}{int(ix)}"; return name_for.get(g, g)
            if k == "pid":                return f"pid{int(ix)}_out"
            if k == "scale":              return f"scale{int(ix)}"
        except (TypeError, ValueError):
            return None
        return None  # dopin / ctr / math: not in the session CSV

    cols = [col_for(s) for s in sels]
    try:
        try:
            sl.f.flush()   # logger holds a 1 MB buffer; make the tail current
        except Exception:
            pass
        with open(sl.path, "rb") as f:
            header_b = f.readline()
            hdr_end = f.tell()
            header = header_b.decode("utf-8", "replace").rstrip("\r\n").split(",")
            idx = {h: i for i, h in enumerate(header)}
            if "t" not in idx:
                return {"ok": True, "now": time.time(), "t0_wall": 0,
                        "t": [], "series": [([] if c else None) for c in cols]}
            ti = idx["t"]
            first_line = f.readline().decode("utf-8", "replace")
            try:
                first_t = float(first_line.split(",")[ti])
            except (ValueError, IndexError):
                first_t = 0.0
            # tail-read backward until the collected span covers `secs`
            f.seek(0, 2); size = f.tell()
            cap = 64 * 1024 * 1024
            pos = size; data = b""
            chunk = 1 << 20
            while pos > hdr_end and len(data) < cap:
                n = min(chunk, pos - hdr_end)
                pos -= n
                f.seek(pos)
                data = f.read(n) + data
                nl = data.find(b"\n")
                try:
                    t_first_full = float(data[nl+1:].split(b",", ti+1)[ti])
                    t_last = float(data.rsplit(b"\n", 2)[-2].split(b",", ti+1)[ti]) \
                        if data.endswith(b"\n") else \
                        float(data.rsplit(b"\n", 1)[-1].split(b",", ti+1)[ti])
                    if pos == hdr_end or (t_last - t_first_full) >= secs:
                        break
                except (ValueError, IndexError):
                    continue
    except FileNotFoundError:
        return {"ok": False, "error": "log file missing"}

    raw_lines = data.split(b"\n")
    if pos > hdr_end and raw_lines:
        raw_lines = raw_lines[1:]      # first line is partial
    # parse t per line (cheap split), window + stride, full split only on kept
    parsed = []
    for lb in raw_lines:
        if not lb:
            continue
        try:
            parsed.append((float(lb.split(b",", ti + 1)[ti]), lb))
        except (ValueError, IndexError):
            continue
    if not parsed:
        return {"ok": True, "now": time.time(), "t0_wall": 0,
                "t": [], "series": [([] if c else None) for c in cols]}
    t_end = parsed[-1][0]
    t_start = t_end - secs
    lo = 0
    while lo < len(parsed) and parsed[lo][0] < t_start:
        lo += 1
    parsed = parsed[lo:]
    stride = max(1, len(parsed) // max_pts)
    parsed = parsed[::stride]
    want = [(idx.get(c) if c else None) for c in cols]
    tz = float(getattr(sl, "_t_zero", 0.0) or 0.0)
    out_t = [p[0] + tz for p in parsed]
    split_rows = [lb.decode("utf-8", "replace").split(",") for _, lb in parsed]
    series = []
    for wi, c in zip(want, cols):
        if c is None or wi is None:
            series.append(None)
            continue
        vals = []
        for p in split_rows:
            try:
                vals.append(float(p[wi]) if wi < len(p) and p[wi] != "" else None)
            except ValueError:
                vals.append(None)
        series.append(vals)
    t0_wall = tz if tz > 0 else first_t
    return {"ok": True, "now": time.time(), "t0_wall": t0_wall,
            "t": out_t, "series": series}

@app.get("/api/logs/{session}/csv")
def download_csv(session: str):
    path = LOGS_DIR/session/"session.csv"
    return FileResponse(str(path), filename=f"{session}.csv")

# ============================ log viewer launch ============================
@app.post("/api/log_viewer/launch")
def launch_log_viewer(body: dict = None):
    """Spawn the standalone log_viewer.py app on the server machine.

    The browser can't launch local applications itself, so it asks us to.
    This only makes sense when the browser and server run on the same
    machine (the normal single-box setup) — the viewer window opens on
    the SERVER's display.

    Optional body: {"session": "<name>"} pre-opens that session's CSV.
    """
    import subprocess, shutil
    body = body or {}

    # Find the viewer script: next to server.py first, then CWD.
    candidates = [
        Path(__file__).parent / "log_viewer.py",
        Path.cwd() / "log_viewer.py",
    ]
    script = next((p for p in candidates if p.exists()), None)
    if script is None:
        return {"ok": False, "error":
                "log_viewer.py not found next to server.py. Copy it into "
                "the server directory (or install dir for the frozen EXE)."}

    # Pick a Python. In a frozen EXE, sys.executable is the EXE itself —
    # useless for running a .py — so we hunt the PATH instead.
    if getattr(sys, 'frozen', False):
        py = shutil.which("python") or shutil.which("python3") or shutil.which("py")
        if not py:
            return {"ok": False, "error":
                    "No Python interpreter found on PATH. Install Python "
                    "(python.org) or run the viewer manually: "
                    f"python {script}"}
    else:
        py = sys.executable

    args = [py, str(script)]
    sess = body.get("session")
    if sess:
        csv_path = LOGS_DIR / sess / "session.csv"
        if csv_path.exists():
            args.append(str(csv_path))

    # Chart view bundle from the browser:
    #   scales  — {csvCol: {scale, offset, label}} display transforms
    #   names   — {csvCol: friendlyName} for every configured signal
    #   charted — [csvCol, ...] columns shown on charts (viewer enables these)
    # Written as one JSON file and handed to the viewer via --scales. The
    # viewer also accepts the old flat scales-only format for back-compat.
    scales  = body.get("scales")  if isinstance(body.get("scales"), dict)  else {}
    names   = body.get("names")   if isinstance(body.get("names"), dict)   else {}
    charted = body.get("charted") if isinstance(body.get("charted"), list) else []
    colors  = body.get("colors")  if isinstance(body.get("colors"), dict)  else {}
    if scales or names or charted or colors:
        try:
            scales_path = LOGS_DIR / "_viewer_scales.json"
            scales_path.write_text(json.dumps(
                {"scales": scales, "names": names, "charted": charted,
                 "colors": colors},
                indent=2), encoding="utf-8")
            args += ["--scales", str(scales_path)]
            print(f"[MCC-Hub] Viewer bundle: {len(scales)} scaled, "
                  f"{len(names)} named, {len(charted)} charted -> {scales_path}")
        except Exception as e:
            # Non-fatal — the viewer just opens without the chart-view extras.
            print(f"[MCC-Hub] Could not write viewer scales: {e}")

    if body.get("bundle_only"):
        # LOCAL-VIEWER flow (2.13.34): the clicking browser invokes its own
        # machine's mccviewer: protocol handler (viewer_local_launch.py),
        # which downloads the log + this bundle and opens log_viewer.py on
        # THAT computer. Here we only prepare the bundle -- no rig launch.
        return {"ok": True, "bundle": True}

    try:
        kwargs = {"close_fds": True}
        if sys.platform == "win32":
            # Detach so the viewer survives a server restart and doesn't
            # share our console.
            kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED | NEW_PROCESS_GROUP
        else:
            # RIG DISPLAY ATTACH (2.13.33): the systemd service has no display
            # env, so the Tk viewer died with "no $DISPLAY". The Pi's kiosk
            # session runs Xwayland on :0 owned by piconnect -- borrow its
            # auth cookie (sudo cp to an mvr-owned copy) and the viewer opens
            # on the RIG'S TOUCHSCREEN. (The viewer always appears on the
            # server's own display, never on a remote browser's machine.)
            env = dict(os.environ)
            if not env.get("DISPLAY"):
                try:
                    xa = "/tmp/.mcc_viewer_xauth"
                    subprocess.run(["sudo", "-n", "cp", "/home/piconnect/.Xauthority", xa],
                                   check=True, timeout=5)
                    subprocess.run(["sudo", "-n", "chown", str(os.getuid()), xa],
                                   check=True, timeout=5)
                    env["DISPLAY"] = ":0"
                    env["XAUTHORITY"] = xa
                    kwargs["env"] = env
                    print("[MCC-Hub] Viewer display: attached to the kiosk session (:0)")
                except Exception as e:
                    print(f"[MCC-Hub] Viewer display attach failed ({e}) -- "
                          "no display for the Tk viewer; it will exit immediately")
        subprocess.Popen(args, **kwargs)
        print(f"[MCC-Hub] Launched log viewer: {' '.join(args)}")
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": f"Launch failed: {e}"}

# ============================ chk.json merge ===============================
def _read_csv_head(csv_path):
    """Return (header_fields, row1_fields_or_None, delim) reading only the
    first two LINES of the file — never the whole thing. The chk_events
    payload always lives in row 1, so this is all we need to know the
    embed status of even a multi-GB CSV."""
    with open(csv_path, "r", newline="", encoding="utf-8", errors="replace") as f:
        h_line = f.readline()
        r1_line = f.readline()
    delim = "\t" if "\t" in h_line else ","
    header = next(csv.reader([h_line], delimiter=delim)) if h_line else []
    row1 = next(csv.reader([r1_line], delimiter=delim)) if r1_line.strip() else None
    return [c.strip() for c in header], row1, delim

def _read_csv_t_range(csv_path, header, row1, delim):
    """Best-effort (t_first, t_last) from the first data row and the file
    tail. Returns (None, None) if there's no 't' column or parsing fails."""
    lower = [c.lower() for c in header]
    t_idx = next((i for i, c in enumerate(lower)
                  if c in ("t", "time", "timestamp")), None)
    if t_idx is None or row1 is None:
        return None, None
    try:
        t_first = float(row1[t_idx])
    except (ValueError, IndexError):
        return None, None
    # Tail: read the last ~64 KB and take the final complete line.
    t_last = t_first
    try:
        size = os.path.getsize(csv_path)
        with open(csv_path, "rb") as f:
            f.seek(max(0, size - 65536))
            tail = f.read().decode("utf-8", errors="replace")
        lines = [ln for ln in tail.split("\n") if ln.strip()]
        if lines:
            last = next(csv.reader([lines[-1]], delimiter=delim))
            t_last = float(last[t_idx])
    except Exception:
        pass
    return t_first, t_last

def _chk_merge_status(session_dir):
    """Compute merge status for one session dir. Returns a dict the
    candidates endpoint serves to the browser, or None if the session
    isn't a merge candidate (missing chk.json or session.csv)."""
    chk_path = session_dir / "chk.json"
    csv_path = session_dir / "session.csv"
    if not chk_path.exists() or not csv_path.exists():
        return None
    try:
        snap = json.loads(chk_path.read_text(encoding="utf-8"))
        events = snap.get("checkEvents", [])
    except Exception as e:
        return {"session": session_dir.name, "error": f"chk.json unreadable: {e}"}

    header, row1, delim = _read_csv_head(csv_path)
    embedded = "none"
    if "chk_events" in header and row1 is not None:
        idx = header.index("chk_events")
        cell = row1[idx] if idx < len(row1) else ""
        if cell.strip():
            try:
                existing = json.loads(cell)
                embedded = "identical" if existing == events else "different"
            except Exception:
                embedded = "different"   # unparseable cell ≠ our events

    is_active = bool(session_logger and
                     session_logger.path.parent.name == session_dir.name)
    return {
        "session":  session_dir.name,
        "events":   len(events),
        "embedded": embedded,
        "is_active": is_active,
        "csv_mb":   round(csv_path.stat().st_size / (1024 * 1024), 1),
    }

@app.get("/api/chk_merge/candidates")
def chk_merge_candidates():
    """Sessions that have BOTH a chk.json and a session.csv, with their
    embed status. The browser's merge dialog lists these."""
    out = []
    try:
        for p in sorted(LOGS_DIR.iterdir(), key=lambda p: p.name, reverse=True):
            if not p.is_dir():
                continue
            st = _chk_merge_status(p)
            if st:
                out.append(st)
    except Exception as e:
        return {"ok": False, "error": str(e), "sessions": []}
    return {"ok": True, "sessions": out}

@app.post("/api/chk_merge/{session}")
def chk_merge(session: str, body: dict = None):
    """Merge a session's chk.json checkEvents into its session.csv as the
    chk_events column — the manual recovery path for sessions where the
    server was terminated before close() could embed them.

    Sanity checks (each requires force=true to override):
      * The CSV already has DIFFERENT chk_events embedded  -> 'conflict'
      * Event timestamps fall outside the CSV's time range -> 'time_mismatch'
    If the embedded events are IDENTICAL to chk.json, nothing is written
    and we report that — re-merging the same data is a no-op by design.

    The merge itself STREAMS the CSV row-by-row to a temp file and then
    atomically replaces the original (os.replace), so memory stays flat
    even for multi-GB files and a crash mid-merge can't corrupt the CSV.

    This is a sync (def) endpoint, so FastAPI runs it on a threadpool
    worker — a long merge does not block the asyncio event loop.
    """
    body = body or {}
    force = bool(body.get("force"))
    session_dir = LOGS_DIR / session
    chk_path = session_dir / "chk.json"
    csv_path = session_dir / "session.csv"

    if not chk_path.exists():
        return {"ok": False, "error": "No chk.json in this session"}
    if not csv_path.exists():
        return {"ok": False, "error": "No session.csv in this session"}
    if session_logger and session_logger.path.parent.name == session:
        return {"ok": False, "error":
                "This is the ACTIVE session — its CSV is open for writing. "
                "Stop the log (Start New Log) first, which embeds the "
                "events automatically anyway."}

    try:
        snap = json.loads(chk_path.read_text(encoding="utf-8"))
        events = snap.get("checkEvents", [])
    except Exception as e:
        return {"ok": False, "error": f"chk.json unreadable: {e}"}
    if not events:
        return {"ok": False, "error": "chk.json has no check events to merge"}

    header, row1, delim = _read_csv_head(csv_path)
    if not header or row1 is None:
        return {"ok": False, "error": "CSV has no data rows"}

    # --- sanity 1: existing embed -----------------------------------------
    if "chk_events" in header:
        idx = header.index("chk_events")
        cell = row1[idx] if idx < len(row1) else ""
        if cell.strip():
            try:
                existing = json.loads(cell)
            except Exception:
                existing = None
            if existing == events:
                return {"ok": True, "merged": False, "status": "identical",
                        "message": "CSV already contains these exact events "
                                   "— nothing to merge."}
            if not force:
                return {"ok": False, "needs_force": True, "status": "conflict",
                        "message": f"CSV already has {len(existing) if isinstance(existing, list) else '?'} "
                                   f"embedded events that DIFFER from chk.json's "
                                   f"{len(events)}. Merging will OVERWRITE the "
                                   f"embedded set with chk.json's."}

    # --- sanity 2: time range ----------------------------------------------
    t_first, t_last = _read_csv_t_range(csv_path, header, row1, delim)
    ev_ts = [ev.get("tServer", ev.get("t")) for ev in events]
    ev_ts = [float(t) for t in ev_ts if t is not None]
    if t_first is not None and ev_ts:
        # Only comparable when both look like the same time base (Unix
        # epoch ≈ 1e9+). A session-relative t column can't be checked.
        if t_first > 1e9 and min(ev_ts) > 1e9:
            TOL = 300.0   # 5-minute slack on each end
            if (min(ev_ts) < t_first - TOL) or (max(ev_ts) > t_last + TOL):
                if not force:
                    return {"ok": False, "needs_force": True,
                            "status": "time_mismatch",
                            "message": "Event timestamps fall OUTSIDE this "
                                       "CSV's time range — this chk.json may "
                                       "belong to a different session. "
                                       f"CSV: {t_first:.0f}…{t_last:.0f}, "
                                       f"events: {min(ev_ts):.0f}…{max(ev_ts):.0f}."}

    # --- the merge: stream copy with the column injected --------------------
    json_str = json.dumps(events)
    tmp_path = csv_path.with_suffix(".csv.tmp")
    try:
        with open(csv_path, "r", newline="", encoding="utf-8", errors="replace") as rf, \
             open(tmp_path, "w", newline="", encoding="utf-8") as wf:
            rd = csv.reader(rf, delimiter=delim)
            wr = csv.writer(wf, delimiter=delim)
            hdr = next(rd)
            if "chk_events" in hdr:
                col_idx = hdr.index("chk_events")
                append_col = False
            else:
                hdr.append("chk_events")
                col_idx = len(hdr) - 1
                append_col = True
            wr.writerow(hdr)
            for i, row in enumerate(rd):
                if append_col:
                    row.append(json_str if i == 0 else "")
                else:
                    while len(row) <= col_idx:
                        row.append("")
                    if i == 0:
                        row[col_idx] = json_str
                wr.writerow(row)
        os.replace(tmp_path, csv_path)   # atomic on same filesystem
    except Exception as e:
        try: tmp_path.unlink(missing_ok=True)
        except Exception: pass
        return {"ok": False, "error": f"Merge write failed: {e}"}

    print(f"[MCC-Hub] Merged {len(events)} check events from chk.json into {csv_path}")
    return {"ok": True, "merged": True, "status": "merged",
            "message": f"Embedded {len(events)} events into {session}/session.csv."}

# @app.get("/api/diag")
# def diag():
#     from mcc_bridge import HAVE_MCCULW, HAVE_ULDAQ
#     return {
#         "mcculw": HAVE_MCCULW,
#         "uldaq": HAVE_ULDAQ,
#         "board1608": app_cfg.board1608.model_dump(),
#         "boardetc": app_cfg.boardetc.model_dump(),
#     }

# ---------- WebSocket ----------
@app.websocket("/ws")
async def ws(ws: WebSocket):
    await ws.accept()
    ws_clients.append(ws)
    # Per-connection identity: used by the checklist-host arbitration so
    # the server can address ONE browser (the current host) and recognise
    # claims/releases coming back over HTTP from the same client.
    import uuid as _uuid
    client_id = _uuid.uuid4().hex[:12]
    ws_client_ids[client_id] = ws
    print(f"[WS] client connected; total={len(ws_clients)} id={client_id}")

    # Hello: hardware/runtime status for THIS client. Button colorization
    # (hwReady in app.js) used to rely on a single boot-time /api/diag
    # fetch — if that one fetch failed (server restarting, transient
    # network), the client's buttons stayed in the un-connected color
    # forever. Sending the status on every (re)connect makes it
    # self-healing.
    try:
        await ws.send_text(json.dumps({
            "type": "hello",
            "have_mcculw": bool(HAVE_MCCULW),
            "have_hw": bool(HAVE_MCCULW or HAVE_ULDAQ),
            "have_uldaq": bool(HAVE_ULDAQ),
            "server": SERVER_VERSION,
            "client_id": client_id,
            "readonly": _is_view_only(ws.headers),
            "disk_alert": _disk_alert,
            # Active log-session name: the one-shot {"type":"session"}
            # broadcast fires when acquisition starts, which since 2.13.35
            # (acq at boot) happens before any browser is connected -- a
            # client joining later never learned it and the top-bar session
            # badge sat blank (russ 10/27). Self-healing via hello, like hwReady.
            "session": (session_logger.path.parent.name if session_logger else None),
        }, separators=(",", ":")))
    except Exception as e:
        print(f"[WS] failed sending hello: {e}")

    # Send a snapshot of recent console output to this client only, so
    # the console widget has history right away. Subsequent lines arrive
    # via the regular broadcast tick. `replace:true` tells the client to
    # discard its current contents (this is a full re-sync, not an append).
    try:
        snapshot = _console_snapshot()
        if snapshot:
            await ws.send_text(json.dumps({
                "type": "console",
                "lines": snapshot,
                "replace": True,
            }, separators=(",", ":")))
    except Exception as e:
        print(f"[WS] failed sending console snapshot: {e}")

    # Start this client's sender pump AFTER hello + console snapshot so those
    # always arrive first; broadcast skips the client until the mailbox exists.
    _tx_state = {"tick": None, "q": deque(), "ev": asyncio.Event(), "task": None}
    _tx_state["task"] = asyncio.create_task(_ws_tx_pump(ws, _tx_state))
    _ws_tx[ws] = _tx_state

    # If this is the first client, start acquisition
    global run_task
    if run_task is None or run_task.done():
        print("[WS] starting acquisition task")
        run_task = asyncio.create_task(acq_loop())

    try:
        while True:
            _ = await ws.receive_text()  # keepalive or client cmds in future
    except WebSocketDisconnect:
        print("[WS] disconnect")
    finally:
        if ws in ws_clients:
            ws_clients.remove(ws)
        ws_client_ids.pop(client_id, None)
        st = _ws_tx.pop(ws, None)
        if st is not None and st.get("task"):
            st["task"].cancel()
        # If the departing browser was hosting the checklist, hosting ends
        # with it -- everyone's Host checkbox clears and machines go back
        # to independent checklists until someone claims again.
        if _cl_host["id"] == client_id:
            _cl_host["id"] = None
            _cl_host["data"] = None
            print(f"[WS] checklist host {client_id} disconnected; hosting released")
            try:
                await broadcast({"type": "cl_host", "op": "set", "host_id": None})
            except Exception:
                pass
        if not ws_clients:
            # CONTROL NEVER STOPS because browsers left. The old cancel-on-
            # zero-clients froze heater DOs in their last state and the
            # restart reused dead uldaq handles (7/24 400C runaway). Once
            # started, the loop runs until server shutdown.
            print("[WS] no clients; acquisition continues headless")

# app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="static")

if __name__ == "__main__":
    # Frozen-EXE-friendly main: ALWAYS write a startup log file, ALWAYS
    # pause before exit when running as a PyInstaller EXE. Without this,
    # any failure (crash, clean exit, port already in use, …) closes the
    # console window before the user can read what happened.
    import traceback as _tb
    _frozen = getattr(sys, 'frozen', False)
    _log_path = "mcc_startup.log"        # next to the EXE; always created
    _exit_code = 0
    _crashed = False
    try:
        # Open the log immediately and tee a copy of stderr to it so we
        # capture EVERY error message even if our fd-capture failed earlier.
        _log_file = open(_log_path, "w", encoding="utf-8", buffering=1)
        _log_file.write(f"[MCC-Hub] startup begin (frozen={_frozen})\n")
        _log_file.flush()
    except Exception:
        _log_file = None

    def _log_write(msg):
        """Write a line to BOTH the original stderr and the startup log,
        if either is available. Used by the crash handler so we have
        independent records of what happened."""
        for target in (sys.__stderr__, sys.stderr, _log_file):
            if target is None: continue
            try:
                target.write(msg)
                target.flush()
            except Exception:
                pass

    try:
        import uvicorn, os
        port = int(os.environ.get("PORT", "8000"))
        uv_level = os.environ.get("UVICORN_LEVEL", "warning").lower()
        access = os.environ.get("UVICORN_ACCESS", "0") == "0"
        # Optional HTTPS: drop a cert.pem + key.pem into CFG_DIR/ssl (the
        # mkcert tool makes locally-trusted ones in two commands) and the
        # server switches to TLS automatically. Browsers then treat the
        # origin as secure — no "Not secure" chip in installed app
        # windows, and secure-context APIs (clipboard, native
        # crypto.randomUUID, ...) work on remote machines. Note: with TLS
        # on, plain http:// no longer answers on this port — use https://
        # on every machine. app.js already upgrades its WebSocket to wss
        # automatically based on the page protocol.
        ssl_kwargs = {}
        proto = "http"
        try:
            _cert = CFG_DIR / "ssl" / "cert.pem"
            _key  = CFG_DIR / "ssl" / "key.pem"
            if _cert.exists() and _key.exists():
                ssl_kwargs = {"ssl_certfile": str(_cert), "ssl_keyfile": str(_key)}
                proto = "https"
                _log_write(f"[MCC-Hub] HTTPS enabled (certs in {_cert.parent})\n")
        except Exception as _ssl_err:
            _log_write(f"[MCC-Hub] HTTPS cert check failed ({_ssl_err}); serving plain HTTP\n")
        _log_write(f"[MCC-Hub] Starting Uvicorn on {proto}://127.0.0.1:{port}\n")
        uvicorn.run(app, host="0.0.0.0", port=port, log_level=uv_level, access_log=access, **ssl_kwargs)
        _log_write("[MCC-Hub] Uvicorn exited normally.\n")
    except SystemExit as e:
        _log_write(f"[MCC-Hub] SystemExit with code={e.code}\n")
        _exit_code = e.code if isinstance(e.code, int) else 1
    except BaseException as _err:
        _crashed = True
        _exit_code = 1
        _log_write("\n========== MCC-Hub crashed during startup ==========\n")
        _log_write(_tb.format_exc())
        _log_write("====================================================\n")
    finally:
        # Always pause when running as a frozen EXE — this is the whole
        # point of the wrapper. If the user double-clicked the EXE, the
        # console will close on exit and they'll never see what went
        # wrong. The pause keeps the window open until they hit Enter.
        if _frozen:
            try:
                # Tell them what happened so they know what to look at.
                if _crashed:
                    msg = "\n[ Press Enter to close — see error above or mcc_startup.log ]\n"
                else:
                    msg = "\n[ Server exited. Press Enter to close — see mcc_startup.log ]\n"
                # Use the *original* stdout for the prompt so it's visible
                # even if our wrappers got into a bad state.
                tgt = sys.__stdout__ or sys.stdout
                if tgt is not None:
                    tgt.write(msg)
                    tgt.flush()
                try:
                    input()
                except EOFError:
                    pass
            except Exception:
                pass
        if _log_file is not None:
            try: _log_file.close()
            except Exception: pass
        sys.exit(_exit_code)
