"""Command line interface.

Exit codes: 0 success; 1 regression, failed run, failed cleanup or failed
verification; 2 invalid input or refused; 130 aborted.
"""

import argparse
import json
import sys

from . import __version__, bundle, catalog, compare, orchestrator, profiles, scenario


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
    p.add_argument("--profile", help="ClusterScope connection profile JSON; enables real SQL")
    p.add_argument("--simulate", action="store_true",
                   help="use the simulated workload whatever cluster.mode says; "
                        "faults are still real and still need the lab flag")
    p.set_defaults(call=_run)

    p = commands.add_parser("profiles", help="connection profile import/export (no passwords)")
    profile_commands = p.add_subparsers(dest="profile_command", required=True)
    q = profile_commands.add_parser(
        "import", help="import DBeaver data-sources.json connections as profile files")
    q.add_argument("source", help="DBeaver data-sources.json")
    q.add_argument("--name", help="import only the connection with this name")
    q.add_argument("--out", default="profiles", metavar="DIR", help="default: ./profiles")
    q.set_defaults(call=_profiles_import)
    q = profile_commands.add_parser(
        "export", help="export a ClusterScope profile as DBeaver data-sources.json")
    q.add_argument("profile"); q.add_argument("output")
    q.set_defaults(call=_profiles_export)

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
        engine = spec["workload"].get("engine", "auto")
        if engine == "ysql" or spec["cluster"].get("user") or spec["cluster"].get("profile"):
            print("note: run will execute real SQL (password from CLUSTERSCOPE_PG_PASSWORD)")
            sslmode = spec["cluster"]["sslmode"]
            if sslmode in ("verify-ca", "verify-full"):
                source = spec["cluster"]["sslrootcert"] or "the system trust store"
                print(f"note: TLS is required and the server certificate is checked "
                      f"against {source} ({sslmode})")
            else:
                print(f"note: the server certificate is not verified (sslmode {sslmode}); "
                      "use verify-full with sslrootcert to verify it")
        elif engine == "tcp-probe":
            print("note: run will time TCP connects only; no SQL will be executed")
        elif spec["cluster"]["hosts"]:
            print("note: hosts are set but no SQL user is; set CLUSTERSCOPE_PG_USER or "
                  "cluster.user for real SQL, or workload.engine: tcp-probe")
        else:
            print("note: run will be refused unless SQL is configured or --simulate is passed")
    if fault:
        print(f"note: fault {fault['type']!r} needs --i-understand-this-is-a-lab")
        if fault["type"] == "node-stop" and not fault["stop_command"]:
            print("note: node-stop will not be executed, as no command is declared")
    return 0


def _run(args):
    runner = orchestrator.Orchestrator(scenario.load(args.scenario), args.out,
                                       acknowledged=args.lab, simulate=args.simulate,
                                       profile_path=args.profile)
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


def _profiles_import(args):
    paths, warnings = profiles.import_file(args.source, name=args.name, out=args.out)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    for path in paths:
        print(f"imported {path} (password omitted)")
    return 0


def _profiles_export(args):
    path = profiles.export_file(args.profile, args.output)
    print(f"exported {path} (password omitted)")
    return 0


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
    print("Engines: auto, ysql (real PostgreSQL/YSQL, built-in client), tcp-probe, simulate.")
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
    except (orchestrator.RunError, compare.CompareError, profiles.ProfileError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
    return 2
