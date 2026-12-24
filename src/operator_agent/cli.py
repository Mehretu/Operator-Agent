"""CLI entry point for OperatorAgent."""

from __future__ import annotations

import argparse
import json

import uvicorn

from .config import load_settings
from .evals import run_eval_suite
from .registry import export_json_schemas, load_registries
from .relay import RelayPoller
from .reports import generate_all_reports
from .server import OperatorFrontDoor, create_app
from .simulator import run_sales_week


def main() -> None:
    parser = argparse.ArgumentParser(description="Operator Agent (TRP2 Week 3)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("validate-registries", help="Validate owner/product/agent schemas and Harness evidence paths")
    sub.add_parser("export-schemas", help="Export JSON Schemas under schemas/")
    sub.add_parser("run-week", help="Run compressed 4-week sales cycle simulation")
    ev = sub.add_parser("eval", help="Run pass^k eval suite including SC1-SC4 before/after")
    ev.add_argument("-k", type=int, default=3)
    sub.add_parser("generate-docs", help="Regenerate OFFER.md, RULES.md, RESULTS.md, FAILURES.md")
    srv = sub.add_parser("serve", help="Start Sim Hours operator@1.0.0 front door (HTTP or --relay)")
    srv.add_argument("--port", type=int, default=None)
    srv.add_argument("--relay", action="store_true", help="Connect outbound via Sim Hours Relay transport (requires RELAY_KEY)")

    args = parser.parse_args()
    settings = load_settings()

    if args.cmd == "validate-registries":
        bundle = load_registries(settings, verify_evidence_files=True)
        print(f"OK: owner={bundle.owner.id} v{bundle.owner.version}, products={list(bundle.products)}, agents={list(bundle.agents)}, skills={list(bundle.skills)}")
    elif args.cmd == "export-schemas":
        export_json_schemas(settings.root_dir / "schemas")
        print("OK: exported schemas to schemas/")
    elif args.cmd == "run-week":
        summary = run_sales_week(settings)
        print(json.dumps(summary.__dict__, indent=2))
    elif args.cmd == "eval":
        res = run_eval_suite(settings, k=args.k)
        print(json.dumps({k: v for k, v in res.items() if k != "before_v1_baseline"}, indent=2))
    elif args.cmd == "generate-docs":
        out = generate_all_reports(settings)
        print("Generated:", {k: str(v) for k, v in out.items()})
    elif args.cmd == "serve":
        if args.relay:
            door = OperatorFrontDoor(settings)
            try:
                RelayPoller(settings, door).run_forever()
            finally:
                door.close()
        else:
            port = args.port or settings.port
            uvicorn.run(create_app(settings), host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
