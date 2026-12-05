#!/usr/bin/env python3
"""
umod4 automated test runner.

Usage:
    uv run tests/runner.py [suite ...] [--sta-ssid S --sta-password P --device-name N]

    suite          One or more suite names (e.g. test_basic test_wifi).  Omit to run all.
    --sta-ssid     WiFi (STA) SSID  (or set UMOD4_STA_SSID env var)
    --sta-password WiFi (STA) password  (or set UMOD4_STA_PASSWORD env var)
    --device-name  Device name to assign  (or set UMOD4_DEVICE_NAME env var)
    --ap-ssid      AP SSID to write to device config  (or set UMOD4_AP_SSID env var)
    --ap-password  AP password to write to device config  (or set UMOD4_AP_PASSWORD env var)
    --no-flash     Skip reflashing WP; run tests against already-loaded firmware

Run it with 'uv run' so the project environment is used: test_ota_ep imports DeviceClient
which needs 'requests', and the harness needs 'pyserial' (both are in the "test" dependency
group in pyproject.toml). Other suites use only the standard library.

The runner:
  1. Runs pre-flight checks (USB devices, tools, build artifacts, args)
  2. Erases and flashes WP with the latest firmware (always destructive)
  3. Starts OpenOCD and resets WP (guarantees clean boot)
  4. Waits for RTT to come up
  5. Runs each test suite in order, passing a shared context dict between them
  6. Writes a Markdown report to build/test_reports/ and exits 0 (all pass) or 1 (any fail)
"""

import argparse
import contextlib
import io
import sys
import os
import importlib
import re
import subprocess
import time

# Allow 'from harness.xxx import ...' and 'from suites.xxx import ...'
sys.path.insert(0, os.path.dirname(__file__))

from harness.openocd import OpenOCD, OpenOCDError, RTT_PORT_BASE
from harness import preflight
from harness import build
from harness import env_check
from harness.rtt import RttChannel, RttCapture, RttError
from harness.usbipd import ensure_attached, ensure_detached

CMSIS_DAP_HW_ID = "2e8a:000c"

PROJECT_ROOT       = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WP_ENTER_BOOTSEL   = os.path.join(PROJECT_ROOT, "tools", "wp_enter_bootsel")
WP_USB_BOOT_BINARY = os.path.join(PROJECT_ROOT, "build", "WpUsbBoot", "WpUsbBoot")
FLASH_WP           = os.path.join(PROJECT_ROOT, "tools", "flash_WP")
WP_BUILD_DIR       = os.path.join(PROJECT_ROOT, "build", "WP")


# -------------------------------------------------------------------------
class SuiteAbort(Exception):
    """Raised by results.abort() — stops the current suite; runner continues."""
    pass


class RunnerFatal(Exception):
    """Raised by results.fatal() — stops the entire runner."""
    pass


class Results:
    def __init__(self):
        self._entries      = []   # (status, suite, name, detail)
        self._suite_output = {}   # suite_name -> captured stdout text
        self._suite_ch0    = {}   # suite_name -> WP printf (ch0) text
        self._suite_heap   = {}   # suite_name -> (remaining, free)
        self.secrets       = []   # literal values (WiFi/AP passwords) to mask in everything written to disk
        self._spans        = []   # (monotonic start time, suite name), to place a late join in its suite
        self._suite        = "preflight"
        self._t0           = time.monotonic()
        self.retries        = 0

    # The WP prints the whole /api/config body to RTT when it is provisioned, passwords included,
    # and the report copies that output.  Mask the JSON values and any literal secret we were given.
    _SECRET_JSON_RE = re.compile(r'("(?:wifi_password|ap_password)"\s*:\s*")([^"]*)(")')

    def redact(self, text):
        text = self._SECRET_JSON_RE.sub(r"\1<redacted>\3", text)
        for secret in self.secrets:
            if secret and len(secret) >= 4:
                text = text.replace(secret, "<redacted>")
        return text

    def start_suite(self, name):
        self._suite = name
        self._spans.append((time.monotonic(), name))

    def start(self, name):
        print(f"  ----  {name}", end="\r", file=sys.__stdout__, flush=True)

    def passed(self, name, detail=""):
        self._record("PASS", name, detail)
        print(f"  PASS  {name}" + (f"  {detail}" if detail else ""), file=sys.__stdout__, flush=True)

    def failed(self, name, detail=""):
        self._record("FAIL", name, detail)
        print(f"  FAIL  {name}" + (f"  {detail}" if detail else ""), file=sys.__stdout__, flush=True)

    def warn(self, name, detail=""):
        """Record WARN — noted in report but does not fail the run."""
        self._record("WARN", name, detail)
        print(f"  WARN  {name}" + (f"  {detail}" if detail else ""), file=sys.__stdout__, flush=True)

    def abort(self, name, detail=""):
        """Record ABORT and stop the current suite."""
        self._record("ABORT", name, detail)
        print(f"  ABORT {name}" + (f"  {detail}" if detail else ""), file=sys.__stdout__, flush=True)
        raise SuiteAbort(name)

    def fatal(self, name, detail=""):
        """Record FATAL and stop the entire runner."""
        self._record("FATAL", name, detail)
        print(f"  FATAL {name}" + (f"  {detail}" if detail else ""), file=sys.__stdout__, flush=True)
        raise RunnerFatal(name)

    def record_suite_output(self, suite_name, text):
        self._suite_output[suite_name] = text

    def record_ch0_output(self, suite_name, text):
        self._suite_ch0[suite_name] = text

    # ---- WiFi join tracking ------------------------------------------------------------------
    # The WP prints one "WiFiMgr: JOIN result=..." line each time it gets an IP.  The first join
    # attempt after a reboot sometimes fails (seen with a UniFi AP firmware); the firmware retries
    # and recovers, so no suite fails, but how often it happens is worth watching.  RttCapture
    # keeps every boot banner and JOIN line with its arrival time across the whole run.  After the
    # last suite, judge_wifi_joins() pairs each boot with the join that follows it, so a join that
    # lands after the suite that caused the reboot is still seen.  None of this fails the run.

    WIFI_JOIN_WINDOW_S = 30.0    # a boot must live this long before "no JOIN line" counts

    def _suite_at(self, t):
        name = None
        for start, suite in self._spans:
            if start <= t:
                name = suite
        return name or "wifi_joins"

    def judge_wifi_joins(self, events, end_time, window_s=WIFI_JOIN_WINDOW_S):
        """events: RttCapture.wifi_events().  end_time: monotonic time of the end of the capture."""
        self._joins = []            # (result, attempts, join_ms, boot_ms)
        # One line per boot banner / JOIN line, for the report: seconds since the first suite started.
        t_ref = self._spans[0][0] if self._spans else (events[0][0] if events else 0.0)
        self._wifi_timeline = []
        for t, kind, f in events:
            if kind == "disconnect":
                what = "(RTT port disconnected)"
            elif kind == "connect":
                what = "(RTT port connected)"
            elif kind == "boot":
                what = "boot banner"
            else:
                what = f"JOIN result={f[0]} attempts={f[1]} join_ms={f[2]} boot_ms={f[3]}"
            self._wifi_timeline.append(f"{t - t_ref:8.1f} s  {self._suite_at(t):<20} {what}")
        self._wifi_never = 0        # boots that lived past the window without a JOIN line
        self._wifi_cut_short = 0    # boots reset again before a join could be expected
        self._wifi_no_cred = 0      # boots with no credentials: not expected to join
        # Drop any earlier judgement (judge may be called twice if the run is retried).
        self._entries = [e for e in self._entries if not e[2].startswith("wifi_")]

        # Connect/disconnect events are for the timeline, and to know when we stopped being able to see.
        blind_at = [ev[0] for ev in events if ev[1] == "disconnect"]
        events = [ev for ev in events if ev[1] in ("boot", "join")]
        boots = [i for i, ev in enumerate(events) if ev[1] == "boot"]
        # A JOIN seen before any boot banner belongs to a boot that began before capture started.
        groups = []
        if events and events[0][1] != "boot":
            groups.append((None, 0, boots[0] if boots else len(events)))
        for n, i in enumerate(boots):
            groups.append((events[i][0], i + 1, boots[n + 1] if n + 1 < len(boots) else len(events)))

        for t_boot, lo, hi in groups:
            joins = [ev for ev in events[lo:hi] if ev[1] == "join"]
            if not joins:
                if t_boot is None:
                    continue
                t_next = events[hi][0] if hi < len(events) else end_time
                # If the RTT connection dropped first (OpenOCD stopped, usually to reflash), nobody
                # saw what the boot did after that, so the boot was only observed up to there.
                t_next = min([t_next] + [t for t in blind_at if t > t_boot])
                if t_next - t_boot >= window_s:
                    self._wifi_never += 1
                    self._entries.append(("WARN", self._suite_at(t_boot), "wifi_no_join",
                        f"no JOIN line within {window_s:.0f} s of a boot (WiFi credentials were set)"))
                else:
                    self._wifi_cut_short += 1
                continue
            for t, _kind, f in joins:
                result, attempts, join_ms, boot_ms = f
                if result == "no_credentials":
                    self._wifi_no_cred += 1
                    continue
                self._joins.append(f)
                if result != "clean":
                    self._entries.append(("WARN", self._suite_at(t), f"wifi_join_{result}",
                        f"first join attempt failed: {attempts} attempt(s), connected "
                        f"{join_ms / 1000:.1f} s after the first attempt (boot + {boot_ms / 1000:.1f} s)"))

    def wifi_join_summary(self):
        """One line for the report header, or "" if no boot or join was seen."""
        joins = getattr(self, "_joins", [])
        extras = []
        if getattr(self, "_wifi_never", 0):
            extras.append(f"{self._wifi_never} boot(s) never joined")
        if getattr(self, "_wifi_cut_short", 0):
            extras.append(f"{self._wifi_cut_short} boot(s) reset before a join could be expected")
        if getattr(self, "_wifi_no_cred", 0):
            extras.append(f"{self._wifi_no_cred} boot(s) without credentials")
        if not joins and not extras:
            return ""
        clean = sum(1 for j in joins if j[0] == "clean")
        retry = sum(1 for j in joins if j[0] == "retry")
        apfb  = sum(1 for j in joins if j[0] == "ap_fallback")
        text  = f"{len(joins)} join(s): {clean} clean, {retry} needed a retry, {apfb} fell back to AP mode"
        if joins:
            text += f" (slowest {max(j[2] for j in joins) / 1000:.1f} s)"
        if extras:
            text += "; " + "; ".join(extras)
        return text

    def record_heap(self, suite_name, remaining, free):
        self._suite_heap[suite_name] = (remaining, free)

    def _record(self, status, name, detail):
        self._entries.append((status, self._suite, name, detail))

    def downgrade_suite_to_warn(self, suite_name):
        """Downgrade all ABORT/FATAL/FAIL entries for a suite to WARN with
        a RETRY prefix, so the transient failure is visible in the report
        but doesn't fail the run."""
        for i, (status, suite, name, detail) in enumerate(self._entries):
            if suite == suite_name and status in ("ABORT", "FATAL", "FAIL"):
                self._entries[i] = ("WARN", suite, name, f"RETRY: {detail}")

    @property
    def all_passed(self):
        return all(e[0] in ("PASS", "WARN") for e in self._entries)

    @property
    def counts(self):
        passed  = sum(1 for e in self._entries if e[0] == "PASS")
        warned  = sum(1 for e in self._entries if e[0] == "WARN")
        aborted = sum(1 for e in self._entries if e[0] in ("ABORT", "FATAL"))
        return passed, len(self._entries), aborted, warned

    def write_report(self, path):
        import datetime
        import shutil
        os.makedirs(os.path.dirname(path), exist_ok=True)
        passed, total, aborted, warned = self.counts
        duration = time.monotonic() - self._t0
        run_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        overall  = "PASS" if self.all_passed else "FAIL"
        summary  = f"{passed}/{total} passed"
        if warned:
            summary += f"  •  {warned} warning(s)"
        if aborted:
            summary += f"  •  {aborted} aborted"

        lines = [
            "# umod4 Test Report", "",
            f"**Run:** {run_time}",
            f"**Duration:** {duration:.1f} s",
            f"**Status:** {overall} — {summary}",
        ]
        joins_line = self.wifi_join_summary()
        if joins_line:
            lines.append(f"**WiFi joins:** {joins_line}")
        lines += ["", "---", ""]

        # Group entries by suite, preserving run order
        suites_seen  = []
        suite_entries = {}
        for status, suite, name, detail in self._entries:
            if suite not in suite_entries:
                suite_entries[suite] = []
                suites_seen.append(suite)
            suite_entries[suite].append((status, name, detail))

        for suite_name in suites_seen:
            entries     = suite_entries[suite_name]
            suite_pass  = sum(1 for s, _, _ in entries if s == "PASS")
            lines.append(f"## {suite_name}  ({suite_pass}/{len(entries)})")
            lines.append("")
            lines.append("| Status | Test | Message |")
            lines.append("| --- | --- | --- |")
            for status, name, detail in entries:
                lines.append(f"| {status} | {name} | {str(detail).replace('|', chr(92) + '|')} |")
            heap = self._suite_heap.get(suite_name)
            if heap:
                remaining, free = heap
                lines.append("")
                lines.append(f"*Heap after: remaining={remaining} free={free}*")
            output = self._suite_output.get(suite_name, "").strip()
            if output:
                lines.append("")
                lines.append("```")
                lines.extend(output.splitlines())
                lines.append("```")
            ch0 = self._suite_ch0.get(suite_name, "").strip()
            if ch0:
                lines.append("")
                lines.append("**WP printf (ch0):**")
                lines.append("```")
                lines.extend(ch0.splitlines())
                lines.append("```")
            lines.append("")

        timeline = getattr(self, "_wifi_timeline", [])
        if timeline:
            lines += ["---", "", "## WiFi boot/join timeline (seconds since the first suite started)", "", "```"]
            lines += timeline
            lines += ["```", ""]

        lines += ["---", "", summary]

        with open(path, "w") as f:
            f.write(self.redact("\n".join(lines) + "\n"))

        latest = os.path.join(os.path.dirname(path), "latest.md")
        shutil.copy2(path, latest)

        # Plain-text failure summary for notification scripts (e.g. nightly_run.sh).
        failures = [(suite, name, detail) for status, suite, name, detail in self._entries
                    if status in ("FAIL", "ABORT", "FATAL")]
        failures_path = os.path.join(os.path.dirname(path), "latest_failures.txt")
        if failures:
            with open(failures_path, "w") as f:
                for suite, name, detail in failures:
                    line = f"{suite}/{name}"
                    if detail:
                        line += f": {detail}"
                    f.write(self.redact(line) + "\n")
        elif os.path.exists(failures_path):
            os.remove(failures_path)


# -------------------------------------------------------------------------
# Suite ordering is load-bearing — do not rearrange without understanding the
# dependencies below.
#
#  test_provisioning  Erases and reflashes WP; must run first so every
#                     subsequent suite runs against known-good WP firmware.
#  test_basic         WP/SD health checks; no external dependencies.
#  test_logstore      LogStore FSCK error injection + verification.
#  test_sd_removal    Simulated card ejection/reinsertion; proves LogStore's
#                     active-log state is reset on unmount. Needs test_basic's
#                     active log as a before/after baseline.
#  test_ep_swd        Verifies EP SWD connectivity; must precede test_ota_ep
#                     (the OTA path uses SWD to program EP).
#  test_wifi          Connects to WiFi and stores wp_ip in context; must
#                     precede test_ota_ep (upload uses the HTTP server).
#  test_cleanup       Deletes transient files (.um4, .uf2) from SD card to
#                     prevent LFS block-allocator degradation across runs.
#                     Needs wp_ip; must precede OTA suites.
#  test_ota_ep        Reflashes EP via HTTP+SWD.  EP carries the ECU firmware
#                     image, so the ECU is only on latest firmware AFTER this
#                     suite completes.  test_ecu must not run before this.
#  test_ecu           ECU sensor and timing checks.  Depends on EP (and
#                     therefore ECU firmware) being up-to-date.
#  test_ota_wp        Reflashes WP last: WP reboots at the end, which tears
#                     down the RTT session and ends the run.
SUITES = [
    "suites.test_provisioning",
    "suites.test_config_migration",
    "suites.test_basic",
    "suites.test_logstore",
    "suites.test_sd_removal",
    "suites.test_ep_swd",
    "suites.test_wifi",
    "suites.test_cleanup",
    "suites.test_ota_ep",
    "suites.test_ecu",
    "suites.test_ota_wp",
]

def load_suites(names=None):
    if names:
        return [importlib.import_module(f"suites.{n.removeprefix('suites.')}") for n in names]
    return [importlib.import_module(s) for s in SUITES]


WP_VFY_CHANNEL = 1

# Keywords in failure details that indicate transient infrastructure errors
# (not real test failures). These get retried once.
_TRANSIENT_KEYWORDS = [
    "Timeout",
    "timed out",
    "RTT control block not found",
    "CMSIS-DAP command mismatch",
    "Failed to write memory",
    "Failed to read memory",
    "OpenOCD failed",
    "OpenOCD reconnect failed",
    "SWD DPIDR",
    "CMD13 timeout",
]


def _suite_has_transient_failure(results, suite_name):
    """Check if a suite's failures look transient (infrastructure, not logic)."""
    for status, suite, name, detail in results._entries:
        if suite != suite_name:
            continue
        if status not in ("ABORT", "FATAL", "FAIL"):
            continue
        detail_str = str(detail)
        if any(kw in detail_str for kw in _TRANSIENT_KEYWORDS):
            return True
    return False


def _suite_failed(results, suite_name):
    """Check if a suite has any ABORT/FATAL/FAIL entries."""
    return any(status in ("ABORT", "FATAL", "FAIL")
               for status, suite, name, detail in results._entries
               if suite == suite_name)


def _run_suite(suite, suite_name, ocd, results, context, ch0):
    """Run a suite, retrying once if it fails with a transient error."""
    results.start_suite(suite_name)
    ch0.mark()
    print(f"[{suite.__name__}]", file=sys.__stdout__, flush=True)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            suite.run(ocd, results, context)
    except SuiteAbort:
        pass
    except RunnerFatal:
        # Keep what the suite printed and what the WP printed up to the fatal error:
        # the report is the only record of why the run was aborted.
        captured = buf.getvalue().strip()
        if captured:
            results.record_suite_output(suite_name, captured)
        ch0_text = ch0.since_mark().strip()
        if ch0_text:
            results.record_ch0_output(suite_name, ch0_text)
        raise
    except Exception as e:
        # Any unhandled exception in a suite must not kill the whole run —
        # record it as a failure and continue, so later suites still run
        # and a report still gets written.
        import traceback
        tb = traceback.format_exc()
        print(tb, file=sys.__stdout__, flush=True)
        results.failed(f"{suite_name}_crashed", f"{type(e).__name__}: {e}")

    captured = buf.getvalue().strip()
    if captured:
        results.record_suite_output(suite_name, captured)
    ch0_text = ch0.since_mark().strip()
    if ch0_text:
        results.record_ch0_output(suite_name, ch0_text)

    # Retry once if failure looks transient
    if _suite_failed(results, suite_name) and _suite_has_transient_failure(results, suite_name):
        results.retries += 1
        print(f"  ** Transient failure detected — retrying {suite_name} **",
              file=sys.__stdout__, flush=True)
        results.downgrade_suite_to_warn(suite_name)
        time.sleep(2.0)

        results.start_suite(suite_name)
        ch0.mark()
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                suite.run(ocd, results, context)
        except SuiteAbort:
            pass
        captured = buf.getvalue().strip()
        if captured:
            results.record_suite_output(suite_name, captured)
        ch0_text = ch0.since_mark().strip()
        if ch0_text:
            results.record_ch0_output(suite_name, ch0_text)

    remaining, free = _check_heap(ocd)
    if remaining is not None:
        results.record_heap(suite_name, remaining, free)
        print(f"  heap: remaining={remaining} free={free}",
              file=sys.__stdout__, flush=True)


def _check_heap(ocd):
    """Query WP heap via RTT. Returns (remaining, free) or (None, None) on failure."""
    import json
    try:
        with RttChannel(ocd.rtt_port(WP_VFY_CHANNEL)) as vfy:
            reply = vfy.command("heap", timeout=5.0)
            h = json.loads(reply).get("heap", {})
            return h.get("remaining"), h.get("free")
    except Exception:
        return None, None


def flash_wp():
    """Put WP into BOOTSEL mode via SWD, then flash the latest firmware.
    Raises RuntimeError on any failure so the caller can record it properly."""
    for label, path in [
        ("wp_enter_bootsel", WP_ENTER_BOOTSEL),
        ("flash_WP",         FLASH_WP),
    ]:
        if not os.path.isfile(path):
            raise RuntimeError(f"{label} script not found at {path}")
    if not os.path.isfile(WP_USB_BOOT_BINARY):
        raise RuntimeError(f"WpUsbBoot binary not found at {WP_USB_BOOT_BINARY}")
    if not os.path.isdir(WP_BUILD_DIR):
        raise RuntimeError(f"WP build directory not found at {WP_BUILD_DIR}")

    print("Entering WP BOOTSEL mode via SWD...", flush=True)
    result = subprocess.run([WP_ENTER_BOOTSEL, WP_USB_BOOT_BINARY],
                            capture_output=True, text=True)
    if result.returncode != 0:
        # Prefer stdout: the wrapper script's own diagnostic echoes (the
        # actionable messages) go to stdout, while OpenOCD's verbose log
        # noise goes to stderr and is non-empty on essentially every run,
        # so falling back to stderr-first buries the useful message.
        detail = result.stdout.strip() or result.stderr.strip()
        raise RuntimeError(f"wp_enter_bootsel failed (exit {result.returncode}): {detail}")

    print(f"Flashing WP from {WP_BUILD_DIR} ...", flush=True)
    result = subprocess.run([FLASH_WP, WP_BUILD_DIR],
                            capture_output=True, text=True)
    if result.returncode != 0:
        detail = result.stdout.strip() or result.stderr.strip()
        raise RuntimeError(f"flash_WP failed (exit {result.returncode}): {detail}")
    print("Flash complete.\n", flush=True)


# -------------------------------------------------------------------------
def _parse_args():
    p = argparse.ArgumentParser(description="umod4 automated test runner",
                                add_help=True)
    p.add_argument("suites", nargs="*",
                   help="Suite names to run (default: all)")
    p.add_argument("--sta-ssid",     dest="ssid",
                   default=os.environ.get("UMOD4_STA_SSID", ""),
                   help="WiFi (STA) SSID for provisioning (or set UMOD4_STA_SSID)")
    p.add_argument("--sta-password", dest="password",
                   default=os.environ.get("UMOD4_STA_PASSWORD", ""),
                   help="WiFi (STA) password for provisioning (or set UMOD4_STA_PASSWORD)")
    p.add_argument("--device-name",  dest="device_name",
                   default=os.environ.get("UMOD4_DEVICE_NAME", "umod4_test_hw"),
                   help="Device name to assign during provisioning (or set UMOD4_DEVICE_NAME)")
    p.add_argument("--ap-ssid",      dest="ap_ssid",
                   default=os.environ.get("UMOD4_AP_SSID", ""),
                   help="AP SSID to write to device config (or set UMOD4_AP_SSID)")
    p.add_argument("--ap-password",  dest="ap_password",
                   default=os.environ.get("UMOD4_AP_PASSWORD", ""),
                   help="AP password to write to device config (or set UMOD4_AP_PASSWORD)")
    p.add_argument("--l000c", dest="l000c",
                   default=None, type=lambda x: int(x, 0),
                   help="Expected ECU L000C register value (hex or decimal; default: use test constant 0x10)")
    p.add_argument("--preflight-only", action="store_true", dest="preflight_only",
                   help="Run pre-flight checks only, then exit")
    p.add_argument("--skip-preflight", action="store_true", dest="skip_preflight",
                   help="Skip the environment check and the USB/tool preflight checks (for stress-test loops where the probe is known-good)")
    p.add_argument("--no-flash", action="store_true", dest="no_flash",
                   help="Skip reflashing WP and run tests against the already-loaded firmware")
    p.add_argument("--no-build", action="store_true", dest="no_build",
                   help="Do not run ninja first: test the build artifacts exactly as they are")
    p.add_argument("--list", action="store_true", dest="list_suites",
                   help="List the available suites, then exit (no hardware needed)")
    return p.parse_args()


def list_suites():
    """Print each registered suite's name and the first line of its docstring."""
    mods  = load_suites()
    names = [m.__name__.removeprefix("suites.") for m in mods]
    width = max(len(n) for n in names)
    for name, mod in zip(names, mods):
        doc = (mod.__doc__ or "").strip().splitlines()
        print(f"{name:<{width}}  {doc[0] if doc else ''}")


def main():
    import datetime
    args    = _parse_args()
    if args.list_suites:
        list_suites()
        return
    suites  = load_suites(args.suites if args.suites else None)

    run_ts      = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    report_dir  = os.path.join(PROJECT_ROOT, "build", "test_reports")
    report_path = os.path.join(report_dir, f"run_{run_ts}.md")

    results = Results()
    results.secrets = [args.password, args.ap_password]
    ocd     = OpenOCD(verbose=False)
    ch0     = RttCapture(RTT_PORT_BASE + 0)   # WP printf; reconnects automatically

    # Assigned for real just before the suites run.  The finally block below reads it, and a
    # successful --preflight-only never gets that far.
    context = {}

    try:
        if not args.skip_preflight:
            print("[harness.env]", file=sys.__stdout__, flush=True)
            results.start_suite("env")
            env_check.run(results, PROJECT_ROOT)

        if args.no_build:
            print("Build not checked (--no-build): testing the artifacts as they are.",
                  file=sys.__stdout__, flush=True)
        else:
            print("[harness.build]", file=sys.__stdout__, flush=True)
            results.start_suite("build")
            build.run(results, PROJECT_ROOT)

        if args.skip_preflight:
            try:
                ensure_attached(CMSIS_DAP_HW_ID)
            except RuntimeError as e:
                results.fatal("cmsis_dap_attach", str(e))
        else:
            print("[harness.preflight]", file=sys.__stdout__, flush=True)
            results.start_suite("preflight")

            suite_names = [s.__name__ for s in suites]
            preflight.run_all(results, args, PROJECT_ROOT, suite_names)

            try:
                ensure_attached(CMSIS_DAP_HW_ID)
            except RuntimeError as e:
                results.fatal("cmsis_dap_attach", str(e))

            preflight.check_probe_not_busy(results)

        if not args.preflight_only:
            # Suites that manage their own WP flash and OpenOCD lifecycle.
            # When ALL selected suites are self-managed, the runner skips the
            # normal pre-suite flash + OCD startup; the first self-managed suite
            # is responsible for starting OpenOCD before subsequent suites run.
            # When mixed with normal suites (e.g. test_basic + test_config_migration),
            # the runner starts OCD normally; the self-managed suite restarts it
            # in its own first step.
            _SELF_MANAGED = {"test_provisioning", "test_config_migration"}
            prov_selected = all(
                any(name in s.__name__ for name in _SELF_MANAGED)
                for s in suites
            )

            if not prov_selected:
                # Normal run: (optionally) flash WP then start OpenOCD.
                # Self-managed suites skip this and handle erase+flash+OCD themselves.
                if args.no_flash:
                    print("Skipping WP flash (--no-flash).", flush=True)
                else:
                    try:
                        flash_wp()
                    except RuntimeError as e:
                        results.fatal("wp_flash", str(e))

                print("Starting OpenOCD...", flush=True)
                try:
                    ocd.start(reset=True)
                    ocd.wait_ready()
                except (OpenOCDError, OSError) as e:
                    # Nothing has run yet, so keep what OpenOCD and the WP printed:
                    # they are the only evidence of why start-up failed.
                    results.record_suite_output(results._suite,
                        "OpenOCD log (tail):\n" + ocd._last_log(40))
                    startup_ch0 = ch0.since_mark().strip()
                    if startup_ch0:
                        results.record_ch0_output(results._suite, startup_ch0)
                    results.fatal("openocd_rtt", str(e))

                # Guard against a pending TBYB warm-boot: if the last flash used
                # 'picotool load -p 1', the bootrom boots in TBYB mode, check_tbyb()
                # commits (2 s busy-wait) then watchdog-resets WP.  OpenOCD fires
                # "RTT ready" during the first (warm) boot, but VfyTask never runs
                # until the subsequent cold boot.  Sleeping here lets that entire
                # cycle complete before the first test command is sent.
                time.sleep(5.0)
                print("RTT ready.\n")

            # ── Test suites ───────────────────────────────────────────────────
            context = {    # shared state across suites
                "ssid":        args.ssid,
                "password":    args.password,
                "device_name": args.device_name,
                "ap_ssid":     args.ap_ssid,
                "ap_password": args.ap_password,
                "l000c":       args.l000c,
            }
            for suite in suites:
                suite_name = suite.__name__.removeprefix("suites.")
                _run_suite(suite, suite_name, ocd, results, context, ch0)
                print(file=sys.__stdout__)

    except RunnerFatal:
        pass   # FATAL recorded; fall through to report + exit 1

    finally:
        # Post-run cleanup: on a successful run, delete any files created
        # during the run (OTA uploads, logs from each reboot) so the next
        # run starts with a lean card. Skip on failure — leave evidence.
        if results.all_passed and context.get("wp_ip"):
            try:
                sys.path.insert(0, os.path.join(PROJECT_ROOT, "tools", "server"))
                from device_client import DeviceClient
                client = DeviceClient(context["wp_ip"])
                # WP may be rebooting (e.g. after OTA); wait up to 30s for HTTP
                files = None
                for attempt in range(6):
                    files = client.list_log_files(quiet=(attempt < 5))
                    if files is not None:
                        break
                    time.sleep(5.0)
                deleted = 0
                for f in (files or []):
                    name = f.get("filename", "") or f.get("name", "")
                    ext = os.path.splitext(name)[1].lower()
                    if ext in (".um4", ".uf2"):
                        ok, _ = client.delete_log_file(name)
                        if ok:
                            deleted += 1
                if deleted:
                    print(f"Post-run cleanup: deleted {deleted} file(s)",
                          file=sys.__stdout__, flush=True)
            except Exception as e:
                print(f"Post-run cleanup failed (non-fatal): {e}",
                      file=sys.__stdout__, flush=True)
        # WiFi joins: let the last boot finish joining, then pair every boot with its join.
        try:
            ch0.wait_for_pending_join(Results.WIFI_JOIN_WINDOW_S)
            results.judge_wifi_joins(ch0.wifi_events(), time.monotonic())
        except Exception as e:
            print(f"WiFi join check failed (non-fatal): {e}", file=sys.__stdout__, flush=True)
        ch0.stop()
        ocd.stop()
        ensure_detached(CMSIS_DAP_HW_ID)

    results.write_report(report_path)
    passed, total, aborted, warned = results.counts
    summary = f"{passed}/{total} passed ({results.retries} retries)"
    if warned:
        summary += f"  •  {warned} warning(s)"
    if aborted:
        summary += f"  •  {aborted} aborted"
    print(f"{'OK' if results.all_passed else 'FAILED'}  {summary}")
    joins_line = results.wifi_join_summary()
    if joins_line:
        print(f"WiFi joins: {joins_line}")
    print(f"Report: {report_path}")
    sys.exit(0 if results.all_passed else 1)


if __name__ == "__main__":
    main()
