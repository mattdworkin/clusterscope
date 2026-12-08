"""Command line interface.

Exit codes: 0 success; 1 regression, failed run, failed cleanup or failed
verification; 2 invalid input or refused; 130 aborted.
"""

import argparse
import json
import sys

from . import __version__, bundle, catalog, compare, orchestrator, scenario


def _parser():
    parser = argparse.ArgumentParser(
        prog="clusterscope", description="Flight recorder for distributed SQL clusters.")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    p = commands.add_parser("validate", help="check a scenario without running it")
    p.add_argument("scenario")
    p.set_defaults(call=_validate)

    p = commands.add_parser("run", help="run a scenario and write an evidence bundle")
    p.add_argument("scenario")
    p.add_argument("--out", default="bundles", metavar="DIR", help="default: ./bundles")
    p.add_argument("--i-understand-this-is-a-lab", dest="lab", action="store_true",
                   help="required for any scenario with a fault")
    p.add_argument("--simulate", action="store_true",
                   help="use the simulated workload whatever cluster.mode says; "
                        "faults are still real and still need the lab flag")
    p.set_defaults(call=_run)

    p = commands.add_parser("compare", help="compare a candidate bundle B with a reference A")
    p.add_argument("bundle_a")
    p.add_argument("bundle_b")
    p.add_argument("--max-throughput-drop", type=float, default=10.0, metavar="PERCENT")
    p.add_argument("--max-p99-rise", type=float, default=20.0, metavar="PERCENT")
    p.add_argument("--max-error-rise", type=float, default=0.5, metavar="POINTS")
    p.add_argument("--max-recovery-rise", type=float, default=2.0, metavar="SECONDS")
    p.add_argument("--json", action="store_true")
    p.set_defaults(call=_compare)

    p = commands.add_parser("verify", help="check a bundle against its checksums")
    p.add_argument("bundle")
    p.set_defaults(call=_verify)

    p = commands.add_parser("catalog", help="list workloads and faults")
    p.set_defaults(call=_catalog)
    return parser


def _validate(args):
    spec = scenario.load(args.scenario)
    print(f"OK: {spec['scenario']}")
    mode, fault = spec["cluster"]["mode"], spec["fault"]
    if mode != "simulate":
        print("note: v1 has no YSQL driver; a run will "
              + ("time TCP connects only" if spec["cluster"]["hosts"] else
                 "be refused, as cluster.hosts is empty") + ", unless you pass --simulate")
    if fault:
        print(f"note: fault {fault['type']!r} needs --i-understand-this-is-a-lab")
        if fault["type"] == "node-stop" and not fault["stop_command"]:
            print("note: node-stop will not be executed, as no command is declared")
    return 0


def _run(args):
    runner = orchestrator.Orchestrator(scenario.load(args.scenario), args.out,
                                       acknowledged=args.lab, simulate=args.simulate)
    path = runner.run()
    analysis = json.loads((path / "analysis.json").read_text(encoding="utf-8"))
    suffix = " (SIMULATED)" if analysis["simulated"] else ""
    print(f"\nRun: {runner.status}" + (f" ({runner.error})" if runner.error else ""))
    print(f"Verdict: {analysis['verdict'].upper()}{suffix}")
    for check in analysis["thresholds"]:
        print(f"  {check['name']}: {check['actual']} (limit {check['limit']}) {check['status']}"
              + (f", {check['reason']}" if check["reason"] else ""))
    print(f"Diagnosis{suffix}: {analysis['diagnosis']['summary']}")
    if runner.fault:
        print(f"Fault: {runner.fault.record['status']}; cleaned up: "
              f"{'yes' if runner.cleaned_up else 'NO'}")
    print(f"Bundle: {path}\nReport: {path / 'report.html'}")
    if runner.status == "failed" or not runner.cleaned_up:
        return 1
    return 130 if runner.status == "aborted" else 0


def _compare(args):
    result = compare.compare(args.bundle_a, args.bundle_b, args.max_throughput_drop,
                             args.max_p99_rise, args.max_error_rise, args.max_recovery_rise)
    print(json.dumps(result, indent=2) if args.json else compare.to_text(result))
    return 1 if result["verdict"] == "regression" else 0


def _verify(args):
    problems = bundle.verify(args.bundle)
    print("\n".join(problems) or "OK: all checksums match")
    return 1 if problems else 0


def _catalog(args):
    for title, entries in (("Workloads", catalog.WORKLOADS), ("Faults", catalog.FAULTS)):
        print(f"{title}:")
        for name, text in entries.items():
            print(f"  {name:<20}{text}")
        print()
    print(f"Hard caps: allocate_percent <= {catalog.MAX_ALLOCATE_PERCENT}, fault duration <= "
          f"{catalog.MAX_FAULT_SECONDS}s, scratch file <= {catalog.MAX_SCRATCH_MB} MB, one target node.")
    print("Every fault needs --i-understand-this-is-a-lab.")
    return 0


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        return args.call(args)
    except scenario.ScenarioError as exc:
        print("Invalid scenario:", file=sys.stderr)
        for error in exc.errors:
            print(f"  - {error}", file=sys.stderr)
    except (orchestrator.RunError, compare.CompareError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
    return 2
