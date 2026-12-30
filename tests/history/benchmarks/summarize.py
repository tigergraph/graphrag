"""Format the recorded latency and stage samples without raw fixture data."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def report(before, after=None):
    print("| Operation | Run | Successful n | p50 ms | p95 ms | p99 ms | Successes/s | Error rate |")
    print("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name, first in before["operations"].items():
        for label, stats in [("Before", first)] + ([("After", after["operations"][name])] if after else []):
            print(f"| {name} | {label} | {stats['n']} | {stats['p50']:.2f} | {stats['p95']:.2f} | "
                  f"{stats['p99']:.2f} | {stats['throughput_per_second']:.2f} | {stats['error_rate']:.1%} |")
    for name in ("agent_list", "begin_service", "finish_service", "feedback", "delete", "concurrent_read_20",
                 "concurrent_begin_20", "concurrent_finish_20"):
        print(name)
        for label, run in [("Before", before)] + ([("After", after)] if after else []):
            print(label)
            for block in ("timings", "http"):
                for stage, dist in run[block][name].items():
                    print(f"  {stage:24} {dist['n']:4} {dist['p50']:9.2f} {dist['p95']:9.2f} {dist['p99']:9.2f}")


if __name__ == "__main__":
    read = lambda variant: json.loads((ROOT/f"{variant}.json").read_text())["scenarios"]["tigergraph"]
    report(read("before"), read("after") if "--both" in sys.argv else None)
