#!/usr/bin/env python3

import argparse
import csv
import json
import math
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mininet"))
sys.path.insert(0, str(ROOT / "resilience"))

# Import only the existing project's modules; these files are not modified.
from topologie_iot import IoTTopo  # noqa: E402
from qos_monitor import CLASSES, collect  # noqa: E402
from mininet.link import TCLink  # noqa: E402
from mininet.log import setLogLevel  # noqa: E402
from mininet.net import Mininet  # noqa: E402
from mininet.node import OVSBridge  # noqa: E402

INTERFACE = "s1-eth7"
SERVER_IP = "10.0.0.7"
LINK_ID = "s1-s2"


@dataclass(frozen=True)
class Flow:
    name: str
    port: int
    rate_mbps: float
    udp: bool
    minimum_mbps: float
    host: str = ""
    bind_ip: str = ""


BASE_FLOWS = {
    "alarme": Flow("alarme", 5501, 0.08, True, 0.08),
    "acces": Flow("acces", 5502, 0.08, True, 0.08),
    "capteur": Flow("capteur", 5503, 0.04, False, 0.04),
    "backup": Flow("backup", 5504, 5.0, False, 3.0),
    "camera1": Flow("camera1", 5505, 6.0, True, 2.5),
    "camera2": Flow("camera2", 5506, 6.0, True, 2.5),
}
FLEXIBLE = ("camera1", "camera2", "backup", "best_effort")


def scenario_flows(scenario):
    """Return the exact offered-load profile for a reproducible experiment."""
    flows = dict(BASE_FLOWS)
    if scenario == "data_stress":
        # Synthetic UDP stress on the backup host's DATA-class IP. This is NOT
        # a faithful backup application benchmark (real backup remains TCP).
        # Cameras stay active but low so DATA is the principal overloaded class.
        flows["backup"] = Flow("backup", 5504, 9.0, True, 3.0)
        for name in ("camera1", "camera2"):
            flows[name] = Flow(name, BASE_FLOWS[name].port, 1.5, True, 1.5)
    elif scenario == "default_stress":
        # Traffic from alias IP 10.0.0.99 is not in the existing static QoS
        # filters, so it should enter HTB DEFAULT (5:40). We explicitly check
        # its classification before trusting results.
        flows["backup"] = Flow("backup", 5504, 3.0, False, 3.0)
        for name in ("camera1", "camera2"):
            flows[name] = Flow(name, BASE_FLOWS[name].port, 1.0, True, 1.0)
        flows["best_effort"] = Flow(
            "best_effort", 5507, 9.0, True, 2.0,
            host="camera2", bind_ip="10.0.0.99",
        )
    elif scenario != "mixed":
        raise ValueError(f"Unknown scenario: {scenario}")
    return flows


# Drops per second. INITIAL LAB thresholds; tune with repeated measurements.
DROP_THRESHOLDS = {"5:10": 1.0, "5:20": 30.0, "5:30": 30.0, "5:40": 30.0}
RECOVERY_DROP_LIMITS = {"5:10": 0.0, "5:20": 1.0, "5:30": 2.0, "5:40": 2.0}
# Approximate maximum sensible backlogs by class. DATA's persistent 15-30
# packet queue in prior mixed runs must not block all recovery indefinitely;
# a probe is subsequently accepted only if queue drops stay low.
RECOVERY_BACKLOG_LIMITS = {"5:10": 8, "5:20": 12, "5:30": 30, "5:40": 10}
LINK_INTERFACES = ("s1-eth7", "s2-eth3")
BASELINE_CLASS = {"LINK": "NO_DIFFERENTIATED_QOS"}


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def stop_process(process):
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=2)


class Lab:
    """Own Mininet, client/server processes, CSV records and cleanup."""

    def __init__(self, args):
        self.args = args
        self.flows = scenario_flows(args.scenario)
        self.output = ROOT / "results" / "resilience" / (
            "run_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            + "_" + args.mode + "_" + args.scenario
        )
        self.output.mkdir(parents=True, exist_ok=False)
        self.net = Mininet(
            topo=IoTTopo(), controller=None,
            switch=OVSBridge, link=TCLink, autoSetMacs=True,
        )
        self.processes = []
        self.log_handles = []
        self.clients = {}
        self.rates = {name: flow.rate_mbps for name, flow in self.flows.items()}
        self.start_time = None
        self.measurements = []
        self.event_handle = None
        self.event_writer = None
        self.sample_handle = None
        self.sample_writer = None
        self.seq = 0
        self.reverse_handle = None
        self.reverse_writer = None
        self.active_classes = (BASELINE_CLASS if args.mode == "baseline" else CLASSES)
        self.last_reading = None
        self.net_started = False
        self.experiment_status = "STARTED"

    @property
    def flexible_names(self):
        return tuple(name for name in FLEXIBLE if name in self.flows)

    def elapsed(self):
        return round(time.monotonic() - self.start_time, 2) if self.start_time else 0.0

    def event(self, name, message="", *, flow="", old="", new=""):
        event = [utc_now(), self.elapsed(), name, flow, old, new, message]
        self.event_writer.writerow(event)
        self.event_handle.flush()
        print(f"  [EVENT {self.elapsed():5.1f}s] {name}: {message}", flush=True)

    def popen(self, host, command, log_name):
        log = (self.output / log_name).open("w", buffering=1)
        self.log_handles.append(log)
        proc = self.net.get(host).popen(
            command, stdout=log, stderr=subprocess.STDOUT,
        )
        self.processes.append(proc)
        return proc

    def launch_server(self, name):
        flow = self.flows[name]
        proc = self.popen(
            "serveur", ["iperf3", "-s", "-p", str(flow.port), "--forceflush"],
            f"server_{name}.log",
        )
        return proc

    def start_client(self, name, rate, label):
        """Start a client, retrying if iperf3 server is releasing old test."""
        spec = self.flows[name]
        command = [
            "iperf3", "-c", SERVER_IP, "-p", str(spec.port),
            "-b", f"{rate:g}M", "-t", str(int(self.args.duration + 120)),
            "-i", "1", "--forceflush",
        ]
        if spec.udp:
            command += ["-u", "-l", "1200"]
        if spec.bind_ip:
            command += ["-B", spec.bind_ip]
        for attempt in range(1, 5):
            log_name = f"{name}_{label}_try{attempt}.log"
            proc = self.popen(spec.host or name, command, log_name)
            time.sleep(0.9)
            if proc.poll() is None:
                self.clients[name] = proc
                self.rates[name] = rate
                return
            self.event(
                "CLIENT_RETRY",
                f"{name} exited early; inspect {log_name}", flow=name,
            )
            if attempt < 4:
                time.sleep(1.4)
        raise RuntimeError(
            f"{name} could not connect; see {self.output}/{log_name} "
            f"and server_{name}.log"
        )

    def change_rates(self, targets, reason):
        """Change only flexible sending rates. Restart gap is logged explicitly."""
        targets = {
            name: float(rate) for name, rate in targets.items()
            if name in self.flows and not math.isclose(self.rates[name], rate, abs_tol=0.001)
        }
        if not targets:
            return False
        for name, rate in targets.items():
            spec = self.flows[name]
            if name not in FLEXIBLE or not (spec.minimum_mbps <= rate <= spec.rate_mbps):
                raise ValueError(f"Unsafe bitrate requested: {name}={rate}")

        previous_rates = {name: self.rates[name] for name in targets}
        self.event("ACTUATION_BEGIN", reason + f"; targets={targets}")
        start = time.monotonic()
        for name in targets:
            stop_process(self.clients.get(name))
        time.sleep(1.5)  # iperf3 server must release its earlier session
        try:
            for name, rate in targets.items():
                self.start_client(name, rate, reason.lower())
        except Exception:
            self.event("ACTUATION_FAILED", "Attempting rate rollback")
            for name in targets:
                stop_process(self.clients.get(name))
            time.sleep(1.5)
            for name, rate in previous_rates.items():
                self.start_client(name, rate, "rollback_after_error")
            raise
        for name, rate in targets.items():
            self.event(
                "RATE_CHANGED", reason, flow=name,
                old=f"{previous_rates[name]:g}", new=f"{rate:g}",
            )
        self.event("ACTUATION_END", f"Monitor paused for {time.monotonic() - start:.2f}s")
        return True

    def check_clients(self):
        for name, process in self.clients.items():
            if process.poll() is not None:
                raise RuntimeError(
                    f"{name} ended unexpectedly; inspect logs in {self.output}"
                )

    def prepare(self):
        self.event_handle = (self.output / "events.csv").open("w", newline="")
        self.event_writer = csv.writer(self.event_handle)
        self.event_writer.writerow(
            ["timestamp_utc", "elapsed_s", "event", "flow", "old_mbps", "new_mbps", "details"]
        )
        self.event_handle.flush()
        self.sample_handle = (self.output / "classes.csv").open("w", newline="")
        self.sample_writer = csv.writer(self.sample_handle)
        self.sample_writer.writerow([
            "timestamp_utc", "elapsed_s", "sample_interval_s", "phase", "class_id",
            "class_name", "throughput_mbps", "drops_per_s", "backlog_packets",
            "camera1_target_mbps", "camera2_target_mbps", "backup_target_mbps",
            "best_effort_target_mbps",
        ])
        self.sample_handle.flush()
        if self.args.mode != "baseline":
            self.reverse_handle = (self.output / "reverse_classes.csv").open("w", newline="")
            self.reverse_writer = csv.writer(self.reverse_handle)
            self.reverse_writer.writerow([
                "timestamp_utc", "elapsed_s", "class_id", "class_name",
                "return_direction_throughput_mbps", "netem_drops_per_s", "backlog_packets",
            ])
            self.reverse_handle.flush()
        config = {
            "started_utc": utc_now(), "mode": self.args.mode,
            "link_id": LINK_ID, "bottleneck_interface": INTERFACE,
            "capacity_mbps": 10,
            "flows": {n: vars(v) for n, v in self.flows.items()},
            "scenario": self.args.scenario,
            "scenario_note": (
                "Synthetic UDP traffic on backup's DATA-class IP; not TCP backup"
                if self.args.scenario == "data_stress" else
                "Synthetic unclassified UDP from a camera2 IP alias into DEFAULT 5:40"
                if self.args.scenario == "default_stress" else
                "Mixed UDP/TCP IoT workload; target TCP bitrates may differ from delivery"
            ),
            "drop_thresholds_per_s": DROP_THRESHOLDS,
            "recovery_drop_limits_per_s": RECOVERY_DROP_LIMITS,
            "duration_s": self.args.duration,
            "method": "queue-drop thresholds and hysteresis; single-source recovery probes",
            "course_topics": ["QoS baseline vs static HTB", "class priorities", "rate/ceil borrowing",
                              "congestion and qdisc losses", "application adaptation", "recovery", "ICMP RTT"],
            "important_limit": "iperf3 restart causes traffic gaps; report source-rate tradeoff",
            "confirm_samples": self.args.confirm_samples,
            "stable_samples": self.args.stable_samples,
            "probe_samples": self.args.probe_samples,
            "cooldown_s": self.args.cooldown,
            "prediction_file": self.args.prediction_file,
            "qos_baseline": self.args.mode == "baseline",
            "baseline_drop_source": "max(qdisc drop counters, interface tx_dropped) if baseline",
            "recovery_backlog_limits": RECOVERY_BACKLOG_LIMITS,
            "prediction_format": {
                "link_id": LINK_ID,
                "timestamp_utc": "2026-11-24T12:00:00Z",
                "congestion_probability": 0.90,
                "prediction_horizon_seconds": 10,
                "affected_classes": ["5:20"],
            },
        }
        (self.output / "config.json").write_text(json.dumps(config, indent=2) + "\n")

        print(f"Starting existing Mininet topology: {self.args.scenario} / "
              f"{self.args.mode}", flush=True)
        print("Traffic targets (Mbit/s; UDP marked explicitly):", flush=True)
        for spec in self.flows.values():
            print(f"  {spec.name:8s} {spec.rate_mbps:5.2f} "
                  f"{'UDP' if spec.udp else 'TCP'}", flush=True)
        self.net.start()
        self.net_started = True
        if self.args.scenario == "default_stress":
            # /32 avoids installing a competing /24 connected route that could
            # steal camera2's normal source address for 10.0.0.7 traffic.
            # The extra alias is removed automatically on net.stop().
            host = self.net.get("camera2")
            host.cmd("ip addr add 10.0.0.99/32 dev camera2-eth0")
            actual = host.cmd("ip -o addr show dev camera2-eth0")
            if "10.0.0.99/32" not in actual:
                raise RuntimeError("Could not create best-effort IP alias: " + actual)
        if self.args.mode != "baseline":
            subprocess.run(
                [sys.executable, "-B", str(ROOT / "qos" / "qos_statique.py"), "apply"],
                check=True,
            )
            # Fail fast on missing HTB classes rather than misclassify load.
            for iface in LINK_INTERFACES:
                collect(iface)
        else:
            print("BASELINE: Mininet 10 Mbit/s TCLink shaping; no static QoS classes.", flush=True)
        for iface in LINK_INTERFACES:
            for kind in ("class", "qdisc", "filter"):
                proc = subprocess.run(
                    ["tc", "-s", kind, "show", "dev", iface],
                    text=True, capture_output=True,
                )
                (self.output / f"tc_{iface}_{kind}.txt").write_text(
                    proc.stdout + ("\nSTDERR: " + proc.stderr if proc.stderr else "")
                )
        for name in self.flows:
            self.launch_server(name)
        time.sleep(1.2)
        for name in self.flows:
            self.start_client(name, self.rates[name], "initial")
        self.check_clients()
        self.popen(
            "alarme",
            ["ping", "-i", "0.5", "-c", str(max(10, int((self.args.duration - 4) * 2))), SERVER_IP],
            "alarm_ping.log",
        )
        self.start_time = time.monotonic()
        self.event("RUN_STARTED", f"mode={self.args.mode}; no MQTT required")

    def log_sample(self, timestamp, elapsed, dt, phase, readings):
        self.seq += 1
        for cid, label in self.active_classes.items():
            r = readings[cid]
            self.sample_writer.writerow([
                timestamp, round(elapsed, 2), round(dt, 3), phase,
                cid, label, round(r["mbps"], 4), round(r["drops"], 3),
                r["backlog"], self.rates["camera1"], self.rates["camera2"],
                self.rates["backup"], self.rates.get("best_effort", ""),
            ])
            self.measurements.append((phase, cid, r["mbps"], r["drops"]))
        self.sample_handle.flush()
        print(
            f"{elapsed:5.0f}s [{phase}] "
            + " | ".join(
                f"{self.active_classes[c]} {readings[c]['mbps']:.2f} Mb/s, "
                f"{readings[c]['drops']:.0f} drops/s, "
                f"q={readings[c]['backlog']}"
                for c in self.active_classes
            ),
            flush=True,
        )

    def log_reverse_sample(self, timestamp, elapsed, dt, current, previous):
        if not self.reverse_writer:
            return
        readings = record(current, previous, dt)
        for cid, label in CLASSES.items():
            row = readings[cid]
            self.reverse_writer.writerow([
                timestamp, round(elapsed, 2), cid, label,
                round(row["mbps"], 4), round(row["drops"], 3), row["backlog"],
            ])
        self.reverse_handle.flush()

    def summary(self):
        lines = [
            "CyberQoS Resilience — experiment summary",
            f"Run: {self.output.name}",
            "HTB class throughput reflects class-transmitted bytes; NetEm drops are queue-level losses.",
            "Rates are requested SOURCE bitrates; changing them also changes the workload.",
            "Iperf3 process restarts interrupt traffic; see events.csv for action gaps.",
            "Baseline LINK drops use maximum qdisc/interface count; not class-level NetEm losses.",
            f"Run status: {self.experiment_status}",
            "",
        ]
        phases = list(dict.fromkeys(item[0] for item in self.measurements))
        for phase in phases:
            lines.append(f"[{phase}]")
            for cid, label in self.active_classes.items():
                values = [(mbps, drops) for p, c, mbps, drops in self.measurements if p == phase and c == cid]
                if values:
                    mean_mbps = sum(x[0] for x in values) / len(values)
                    mean_drops = sum(x[1] for x in values) / len(values)
                    lines.append(
                        f"  {label:10s} avg={mean_mbps:6.2f} Mbit/s "
                        f"drops={mean_drops:7.2f}/s across {len(values)} samples"
                    )
            lines.append("")
        lines.append("Final requested flexible rates (Mbit/s): " + ", ".join(
            f"{name}={self.rates[name]:g}" for name in self.flexible_names
        ))
        ping_path = self.output / "alarm_ping.log"
        if ping_path.exists():
            content = ping_path.read_text(errors="replace")
            packet_match = re.search(
                r"(\d+) packets transmitted, (\d+) received, ([\d.]+)% packet loss",
                content,
            )
            rtt_match = re.search(
                r"rtt min/avg/max/mdev = ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+) ms",
                content,
            )
            if packet_match:
                lines.append(
                    f"Alarm ICMP: {packet_match.group(1)} sent, "
                    f"{packet_match.group(2)} received, {packet_match.group(3)}% lost"
                )
            else:
                lines.append("Alarm ICMP: summary unavailable; inspect alarm_ping.log")
            if rtt_match:
                lines.append(f"Alarm ICMP RTT min/avg/max/mdev: "
                             f"{rtt_match.group(1)}/{rtt_match.group(2)}/"
                             f"{rtt_match.group(3)}/{rtt_match.group(4)} ms")
        else:
            lines.append("Alarm ICMP log missing")
        lines.append("Interpret averages cautiously: phases can contain transition samples.")
        lines.append("If all offered traffic remains high, full bitrate recovery may be unsafe.")
        if self.args.scenario != "default_stress":
            lines.append("DEFAULT monitored but no explicit unclassified source in this scenario.")
        if self.args.scenario == "default_stress":
            lines.append("DEFAULT source is synthetic UDP sent from unclassified IP 10.0.0.99.")
        if self.args.mode == "baseline":
            lines.append("Baseline has no separate HTB classes; LINK drops are NOT directly comparable to static class drops.")
        if self.args.mode != "baseline":
            lines.append("Return path class counters are in reverse_classes.csv (s2-eth3).")
        if self.args.mode == "adaptive":
            lines.append("No applied DSCP, policing, ECN, or actual AI model is claimed.")
        (self.output / "summary.txt").write_text("\n".join(lines) + "\n")
        for handle in self.log_handles:
            handle.flush()
        self.write_udp_observations()
        print("\n" + "\n".join(lines), flush=True)
        print(f"Results saved in: {self.output}", flush=True)

    def write_udp_observations(self):
        """Extract UDP server interval jitter/loss from available iperf3 logs.

        Per-interval values cover only intervals actually printed. This method
        never reports a missing sample as 0% loss or fabricates a full-run
        end-to-end loss rate across traffic-generator restarts.
        """
        path = self.output / "udp_receiver_samples.csv"
        # iperf3 per-interval receiver fields follow: bitrate jitter loss/total (%).
        pattern = re.compile(
            r"(\d+(?:\.\d+)?)\s+([KMG]?)bits/sec\s+"
            r"(\d+(?:\.\d+)?)\s+ms\s+(\d+)/(\d+)\s+"
            r"\(([\d.]+)%\)"
        )
        count = 0
        with path.open("w", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(["flow", "line", "reported_rate_mbps", "jitter_ms",
                             "lost_packets", "total_packets", "interval_loss_percent"])
            for name, flow in self.flows.items():
                if not flow.udp:
                    continue
                log = self.output / f"server_{name}.log"
                if not log.exists():
                    continue
                for line in log.read_text(errors="replace").splitlines():
                    m = pattern.search(line)
                    if not m:
                        continue
                    rate = float(m.group(1)) * {"": 1e-6, "K": 1e-3, "M": 1, "G": 1e3}[m.group(2)]
                    writer.writerow([name, line.strip(), round(rate, 5),
                                     m.group(3), m.group(4), m.group(5), m.group(6)])
                    count += 1
        if count == 0:
            print("Note: no iperf3 UDP receiver intervals parsed; raw server logs retained.")
        else:
            print(f"Parsed {count} UDP receiver measurements: {path.name}")

    def close(self):
        for process in reversed(self.processes):
            try:
                stop_process(process)
            except Exception as exc:
                print(f"Process cleanup warning: {exc}", file=sys.stderr)
        for handle in self.log_handles:
            handle.close()
        if self.sample_handle:
            self.sample_handle.close()
        if self.reverse_handle:
            self.reverse_handle.close()
        if self.event_handle:
            self.event_handle.close()
        try:
            self.net.stop()
        except Exception as exc:
            print(f"Mininet cleanup warning: {exc}", file=sys.stderr)


def classify(readings):
    """Names of classes experiencing sustained packet drops in this sample."""
    return [cid for cid, row in readings.items()
            if row["drops"] >= DROP_THRESHOLDS[cid]]


def healthy(readings):
    """Hysteresis: class-specific drop and backlog limits for recovery."""
    return all(
        r["drops"] <= RECOVERY_DROP_LIMITS[cid]
        and r["backlog"] is not None
        and r["backlog"] <= RECOVERY_BACKLOG_LIMITS[cid]
        for cid, r in readings.items()
    )


def initial_mitigation(affected, rates, flows):
    """Constrain only adjustable applications related to the affected classes."""
    change = {}
    if "5:10" in affected:
        names = FLEXIBLE  # Protect critical flows by relieving flexible demand.
    elif "5:40" in affected and "best_effort" in flows:
        names = ("best_effort",)  # DEFAULT-class source, where present.
    elif "5:40" in affected:
        names = FLEXIBLE
    else:
        names = []
        if "5:20" in affected:
            names += ["camera1", "camera2"]
        if "5:30" in affected:
            names += ["backup"]
    for name in names:
        if name in rates and rates[name] > flows[name].minimum_mbps:
            change[name] = flows[name].minimum_mbps
    return change


def predicted_risk(path, threshold, max_age_seconds):
    """Optional contract for friend's AI. Reject missing/stale/invalid predictions."""
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text())
        if not isinstance(data, dict) or data.get("link_id") != LINK_ID:
            return None
        p = data["congestion_probability"]
        horizon = data["prediction_horizon_seconds"]
        if (isinstance(p, bool) or not isinstance(p, (int, float)) or
                not math.isfinite(p) or not (threshold <= p <= 1) or
                not isinstance(horizon, (int, float)) or isinstance(horizon, bool) or
                not math.isfinite(horizon) or horizon <= 0):
            return None
        stamp = datetime.fromisoformat(data["timestamp_utc"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        if 0 <= age <= max_age_seconds:
            affected = data.get("affected_classes", [])
            if not isinstance(affected, list) or any(
                not isinstance(x, str) or x not in CLASSES for x in affected
            ):
                return None
            return (p, horizon, tuple(affected))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def record(reading_now, reading_before, delta, classes=CLASSES):
    results = {}
    if delta <= 0:
        raise RuntimeError("Nonpositive sampling interval")
    for cid in classes:
        old, new = reading_before[cid], reading_now[cid]
        if old["bytes"] is None or old["drops"] is None:
            raise RuntimeError(f"Missing counters for {cid}")
        bytes_delta = new["bytes"] - old["bytes"]
        drop_delta = new["drops"] - old["drops"]
        if bytes_delta < 0 or drop_delta < 0:
            raise RuntimeError(f"Counters reset on {cid}: do not mix two QoS configurations")
        results[cid] = {
            "mbps": bytes_delta * 8 / delta / 1_000_000,
            "drops": drop_delta / delta,
            "backlog": new["backlog"],
        }
    return results


def choose_probe(lab, blocked, start_index):
    """Round-robin, class-aware gradual recovery."""
    names = lab.flexible_names
    for offset in range(len(names)):
        index = (start_index + offset) % len(names)
        name = names[index]
        if name not in blocked and lab.rates[name] < lab.flows[name].rate_mbps - 0.001:
            step = lab.args.probe_step_video if name.startswith("camera") else lab.args.probe_step_other
            new_rate = min(lab.flows[name].rate_mbps, round(lab.rates[name] + step, 2))
            return name, new_rate, (index + 1) % len(names)
    return None


def read_baseline_link(interface):
    """Read link bytes and best available queue-drop counter.

    A Mininet TCLink has its own shaping queue even with NO differentiated QoS.
    The largest qdisc dropped counter (usually its NetEm child) is recorded,
    without summing counters that may count the same discarded packets twice.
    If tc statistics are unavailable, use the interface tx_dropped counter.
    Baseline qdisc drops are NOT one-to-one comparable to HTB class drops.
    """
    base = Path("/sys/class/net") / interface / "statistics"
    drops = int((base / "tx_dropped").read_text())
    proc = subprocess.run(
        ["tc", "-s", "qdisc", "show", "dev", interface],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode == 0:
        counts = [int(x) for x in re.findall(r"\bdropped\s+(\d+)", proc.stdout)]
        if counts:
            drops = max(drops, max(counts))
    return {
        "bytes": int((base / "tx_bytes").read_text()),
        "drops": drops,
        "backlog": 0,  # We do not infer a combined backlog from qdisc nesting.
    }


def sample_counters(lab):
    if lab.args.mode == "baseline":
        return {"LINK": read_baseline_link(INTERFACE)}
    return collect(INTERFACE)


def run(lab):
    args = lab.args
    lab.prepare()
    previous = sample_counters(lab)
    previous_reverse = (collect("s2-eth3") if args.mode != "baseline" else None)
    previous_time = time.monotonic()
    phase = "BASELINE" if args.mode == "baseline" else "STATIC_ONLY"
    bad_counts = {cid: 0 for cid in CLASSES}
    healthy_count = 0
    next_probe_index = 0
    bad_after_mitigation = 0
    cooldown_until = 0.0
    blocked = set()
    probe = None  # (flow, previous_rate, healthy_count, bad_count, total_samples)
    warned_unresolved = False

    while lab.elapsed() < args.duration:
        time.sleep(1)
        lab.check_clients()
        current = sample_counters(lab)
        current_reverse = (collect("s2-eth3") if args.mode != "baseline" else None)
        now = time.monotonic()
        dt = now - previous_time
        readings = record(current, previous, dt, lab.active_classes)
        elapsed = lab.elapsed()
        timestamp = utc_now()
        lab.log_sample(timestamp, elapsed, dt, phase, readings)
        if current_reverse is not None:
            lab.log_reverse_sample(timestamp, elapsed, dt, current_reverse, previous_reverse)
        previous, previous_reverse, previous_time = current, current_reverse, now
        if (args.scenario == "default_stress" and args.mode != "baseline"
                and elapsed >= 3 and elapsed < 4.5
                and readings["5:40"]["mbps"] < 0.01):
            raise RuntimeError(
                "DEFAULT test did not reach class 5:40; confirm iperf3 -B alias "
                "and filters in tc_s1-eth7_filter.txt. Do not claim DEFAULT result."
            )

        if args.mode in ("static", "baseline"):
            continue

        affected = classify(readings)
        is_healthy = healthy(readings)
        action = None
        event_reason = ""

        if phase == "STATIC_ONLY":
            risk = predicted_risk(
                args.prediction_file, args.prediction_threshold, args.prediction_max_age
            )
            if risk:
                risk_classes = risk[2] or ("5:20", "5:30")
                action = initial_mitigation(risk_classes, lab.rates, lab.flows)
                event_reason = (f"PREDICTED_CONGESTION p={risk[0]:.2f} "
                                f"horizon={risk[1]}s classes={list(risk_classes)}")
            else:
                for cid in CLASSES:
                    bad_counts[cid] = bad_counts[cid] + 1 if cid in affected else 0
                confirmed = [cid for cid, count in bad_counts.items()
                             if count >= args.confirm_samples]
                if confirmed:
                    action = initial_mitigation(confirmed, lab.rates, lab.flows)
                    event_reason = "MEASURED_CONGESTION classes=" + ",".join(confirmed)
            if action:
                lab.event("MITIGATION_TRIGGERED", event_reason)
                lab.change_rates(action, "MITIGATION")
                phase = "MITIGATION"
                healthy_count = 0
                bad_after_mitigation = 0
                cooldown_until = time.monotonic() + args.cooldown
            elif any(count >= args.confirm_samples for count in bad_counts.values()):
                lab.event("NO_ACTUATOR", f"No adjustable source for {affected}")
                bad_counts = {cid: 0 for cid in CLASSES}

        elif phase == "PROBING":
            name, previous_rate, probe_good, probe_bad, samples = probe
            samples += 1
            probe_bad = probe_bad + 1 if affected else 0
            probe_good = probe_good + 1 if is_healthy else 0
            if probe_bad >= 2 or (samples >= args.probe_samples + 3 and not is_healthy):
                lab.event("PROBE_REJECTED", f"{name}: overload/unstable queues after rate increase")
                lab.change_rates({name: previous_rate}, "PROBE_ROLLBACK")
                blocked.add(name)
                phase, probe, healthy_count = "MITIGATION", None, 0
                cooldown_until = time.monotonic() + args.cooldown
            elif probe_good >= args.probe_samples:
                lab.event("PROBE_ACCEPTED", f"{name} maintained {lab.rates[name]:g} Mbit/s target")
                phase, probe, healthy_count = "MITIGATION", None, 0
                cooldown_until = time.monotonic() + args.cooldown
            else:
                probe = (name, previous_rate, probe_good, probe_bad, samples)

        elif phase == "MITIGATION":
            if affected:
                bad_after_mitigation += 1
                healthy_count = 0
                if bad_after_mitigation >= args.confirm_samples:
                    # Escalate only if a flexible source remains above its minimum.
                    # This matters if a camera-only response cannot relieve mixed load.
                    remaining = {
                        n: lab.flows[n].minimum_mbps for n in lab.flexible_names
                        if lab.rates[n] > lab.flows[n].minimum_mbps + 0.001
                    }
                    if remaining:
                        lab.event("MITIGATION_ESCALATED", "Persistent drops after first response")
                        lab.change_rates(remaining, "ESCALATION")
                        blocked.clear()
                        cooldown_until = time.monotonic() + args.cooldown
                    elif not warned_unresolved:
                        lab.event("UNRESOLVED_CONGESTION", "Minimum flexible rates reached")
                        warned_unresolved = True
                    bad_after_mitigation = 0
            else:
                bad_after_mitigation = 0
                healthy_count = healthy_count + 1 if is_healthy else 0
                if (args.recovery and healthy_count >= args.stable_samples
                        and time.monotonic() >= cooldown_until
                        and args.duration - lab.elapsed() >= args.probe_samples + 7):
                    proposed = choose_probe(lab, blocked, next_probe_index)
                    if proposed:
                        name, new_rate, next_probe_index = proposed
                        prev_rate = lab.rates[name]
                        lab.event("RECOVERY_PROBE", f"Try {name} {prev_rate:g} -> {new_rate:g} Mbit/s")
                        lab.change_rates({name: new_rate}, "RECOVERY_PROBE")
                        phase = "PROBING"
                        probe = (name, prev_rate, 0, 0, 0)
                        healthy_count = 0
                    elif not warned_unresolved:
                        lab.event("RECOVERY_LIMIT", "All rates restored or unsafe probe levels blocked")
                        warned_unresolved = True

        # Never treat long restart intervals as single 'per-second' samples.
        # Reset counters and timestamp after any source-rate change.
        if lab.elapsed() - elapsed > 0.5:
            previous = sample_counters(lab)
            previous_reverse = (collect("s2-eth3") if args.mode != "baseline" else None)
            previous_time = time.monotonic()


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("baseline", "static", "adaptive"), default="adaptive")
    parser.add_argument("--scenario", choices=("mixed", "data_stress", "default_stress"), default="mixed")
    parser.add_argument("--suite", action="store_true", help="Run matched static/adaptive experiments automatically")
    parser.add_argument("--suite-scenarios", default="mixed,data_stress",
                        help="Comma-separated scenarios; optional default_stress")
    parser.add_argument("--suite-modes", default="static,adaptive",
                        help="Comma-separated: baseline,static,adaptive")
    parser.add_argument("--repeats", type=int, default=1,
                        help="Repeat each suite comparison N times (for reproducibility)")
    parser.add_argument("--duration", type=int, default=85, help="Measure for N seconds")
    parser.add_argument("--confirm-samples", type=int, default=3)
    parser.add_argument("--stable-samples", type=int, default=8)
    parser.add_argument("--probe-samples", type=int, default=5)
    parser.add_argument("--cooldown", type=float, default=6.0)
    parser.add_argument("--probe-step-video", type=float, default=0.5)
    parser.add_argument("--probe-step-other", type=float, default=1.0)
    parser.add_argument("--no-recovery", dest="recovery", action="store_false")
    parser.add_argument("--prediction-file", default=None,
                        help="Optional fresh JSON record from the friend's predictor")
    parser.add_argument("--prediction-threshold", type=float, default=0.85)
    parser.add_argument("--prediction-max-age", type=float, default=5.0)
    args = parser.parse_args()
    if not (15 <= args.duration <= 600):
        parser.error("duration must be 15 to 600 seconds")
    if (args.confirm_samples < 1 or args.stable_samples < 1 or
            args.probe_samples < 1 or args.cooldown < 0):
        parser.error("invalid sample count or cooldown")
    if not 0 <= args.prediction_threshold <= 1 or args.prediction_max_age <= 0:
        parser.error("invalid prediction threshold or age")
    if args.probe_step_video <= 0 or args.probe_step_other <= 0 or not 1 <= args.repeats <= 10:
        parser.error("invalid probe step or repeats")
    for value, choices, flag in (
        (args.suite_modes, {"baseline", "static", "adaptive"}, "--suite-modes"),
        (args.suite_scenarios, {"mixed", "data_stress", "default_stress"}, "--suite-scenarios"),
    ):
        if not value or not set(value.split(",")).issubset(choices):
            parser.error(f"invalid {flag}: {value}")
    return args


def run_once(args):
    lab = Lab(args)
    try:
        run(lab)
        lab.experiment_status = "COMPLETED"
        if lab.event_writer:
            lab.event("RUN_COMPLETED", "Reached requested experiment duration")
    except KeyboardInterrupt:
        lab.experiment_status = "INTERRUPTED"
        if lab.event_writer:
            lab.event("INTERRUPTED", "Stopped manually")
        print("\nInterrupted; closing Mininet safely.", flush=True)
        raise
    except Exception as exc:
        lab.experiment_status = "FAILED"
        if lab.event_writer:
            lab.event("EXPERIMENT_FAILED", str(exc))
        raise
    finally:
        try:
            if lab.sample_handle:
                lab.summary()
        finally:
            lab.close()
    return lab


def main():
    args = parse_args()
    if os.geteuid() != 0:
        raise SystemExit("Mininet needs root privileges. Run with sudo python3 -B ...")
    setLogLevel("warning")
    if args.suite:
        folder = ROOT / "results" / "resilience" / (
            "suite_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        )
        folder.mkdir(parents=True)
        rows = []
        observations = []
        try:
            for number in range(1, args.repeats + 1):
                for scenario in args.suite_scenarios.split(","):
                    for mode in args.suite_modes.split(","):
                        current = argparse.Namespace(**vars(args))
                        current.mode, current.scenario = mode, scenario
                        print(f"\n========== SUITE {number}/{args.repeats}: {scenario}, {mode} ==========")
                        lab = run_once(current)
                        rows.append((number, scenario, mode, str(lab.output)))
                        for phase in dict.fromkeys(x[0] for x in lab.measurements):
                            for cid in lab.active_classes:
                                subset = [(rate, drops) for p, c, rate, drops in lab.measurements
                                          if p == phase and c == cid]
                                if subset:
                                    observations.append((
                                        number, scenario, mode, phase, cid,
                                        round(sum(r for r, d in subset) / len(subset), 4),
                                        round(sum(d for r, d in subset) / len(subset), 4),
                                        len(subset), str(lab.output),
                                    ))
        finally:
            with (folder / "suite_index.csv").open("w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["repetition", "scenario", "mode", "results_directory"])
                writer.writerows(rows)
            with (folder / "suite_comparison.csv").open("w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["repetition", "scenario", "mode", "phase", "class_id",
                                 "avg_throughput_mbps", "avg_drops_per_s", "sample_count",
                                 "results_directory"])
                writer.writerows(observations)
            print(f"Suite index: {folder / 'suite_index.csv'}")
            print(f"Suite comparison: {folder / 'suite_comparison.csv'}")
    else:
        run_once(args)


if __name__ == "__main__":
    main()
