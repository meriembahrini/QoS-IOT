
#!/usr/bin/env python3

import argparse
import csv
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

CLASSES = {
    "5:10": "CRITIQUE",
    "5:20": "STREAMING",
    "5:30": "DATA",
    "5:40": "DEFAULT",
}


def run_tc(kind, interface):
    """Retrieve traffic-control statistics."""
    result = subprocess.run(
        ["tc", "-s", kind, "show", "dev", interface],
        capture_output=True,
        text=True,
        check=False,
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"Cannot read tc {kind}: {result.stderr.strip()}"
        )

    return result.stdout


def sections(output, prefix):
    """Split tc text into individual class/qdisc records."""
    return [
        part for part in re.split(
            rf"(?=^{prefix}\s)",
            output,
            flags=re.MULTILINE,
        )
        if part.startswith(prefix + " ")
    ]


def sent_bytes(section):
    match = re.search(
        r"\bSent\s+(\d+)\s+bytes\s+\d+\s+pkt",
        section,
    )
    return int(match.group(1)) if match else None


def dropped_packets(section):
    match = re.search(r"\bdropped\s+(\d+)", section)
    return int(match.group(1)) if match else None


def backlog_packets(section):
    match = re.search(
        r"\bbacklog\s+\S+\s+(\d+)p\b",
        section,
    )
    return int(match.group(1)) if match else None


def collect(interface):
    """Collect cumulative counters for every QoS class."""

    class_output = run_tc("class", interface)
    qdisc_output = run_tc("qdisc", interface)

    result = {
        cid: {
            "bytes": None,
            "drops": None,
            "backlog": None,
        }
        for cid in CLASSES
    }

    # HTB class byte counters
    for block in sections(class_output, "class"):
        header = block.splitlines()[0]
        match = re.match(
            r"class\s+htb\s+(\S+)", header
        )

        if match and match.group(1) in result:
            cid = match.group(1)
            result[cid]["bytes"] = sent_bytes(block)

    # NetEm queue drops and backlog
    for block in sections(qdisc_output, "qdisc"):
        header = block.splitlines()[0]

        if not header.startswith("qdisc netem "):
            continue

        match = re.search(
            r"\bparent\s+(\S+)", header
        )

        if match and match.group(1) in result:
            cid = match.group(1)
            result[cid]["drops"] = dropped_packets(block)
            result[cid]["backlog"] = backlog_packets(block)

    # Avoid silently reporting missing data as zero.
    for cid, values in result.items():
        if values["bytes"] is None:
            raise RuntimeError(
                f"Missing HTB statistics for {cid}. "
                "Is static QoS installed?"
            )

        if values["drops"] is None:
            raise RuntimeError(
                f"Missing NetEm drop statistics for {cid}. "
                "Check 'tc -s qdisc show'."
            )

    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--interface", default="s1-eth7"
    )
    parser.add_argument(
        "--interval", type=float, default=1.0
    )
    parser.add_argument(
        "--output",
        default="results/resilience/qos_monitor.csv"
    )
    args = parser.parse_args()

    if args.interval <= 0:
        parser.error("Interval must be positive")

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)

    previous = collect(args.interface)
    previous_time = time.monotonic()

    fields = [
        "timestamp_utc",
        "interface",
        "class_id",
        "traffic_class",
        "throughput_mbps",
        "netem_drops_delta",
        "backlog_packets",
    ]

    print("\n===== CYBERQOS QoS MONITOR V2 =====")
    print(f"Interface: {args.interface}")
    print(f"Output: {output}")
    print("Press Ctrl+C to stop.\n")

    with output.open("w", newline="") as file:
        writer = csv.DictWriter(
            file, fieldnames=fields
        )
        writer.writeheader()

        try:
            while True:
                time.sleep(args.interval)

                current = collect(args.interface)
                now = time.monotonic()
                elapsed = now - previous_time

                timestamp = datetime.now(
                    timezone.utc
                ).isoformat()

                print("\n--- QoS Class Statistics ---")

                for cid, name in CLASSES.items():
                    old = previous[cid]
                    new = current[cid]

                    byte_delta = (
                        new["bytes"] - old["bytes"]
                    )
                    drop_delta = (
                        new["drops"] - old["drops"]
                    )

                    # Counters can reset if QoS is replaced.
                    if byte_delta < 0 or drop_delta < 0:
                        print(
                            f"{name}: counters reset; "
                            "skipping this sample"
                        )
                        continue

                    mbps = (
                        byte_delta * 8 /
                        elapsed / 1_000_000
                    )

                    row = {
                        "timestamp_utc": timestamp,
                        "interface": args.interface,
                        "class_id": cid,
                        "traffic_class": name,
                        "throughput_mbps": round(
                            mbps, 3
                        ),
                        "netem_drops_delta": drop_delta,
                        "backlog_packets": new["backlog"],
                    }

                    writer.writerow(row)

                    print(
                        f"{name:10s} | "
                        f"{mbps:6.2f} Mbit/s | "
                        f"NetEm drops: {drop_delta:5d} | "
                        f"Backlog: {new['backlog']}"
                    )

                file.flush()
                previous = current
                previous_time = now

        except KeyboardInterrupt:
            print("\nMonitoring stopped.")
            print(f"Saved to: {output}")


if __name__ == "__main__":
    main()
