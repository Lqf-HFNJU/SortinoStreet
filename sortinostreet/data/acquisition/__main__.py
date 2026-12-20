"""CLI for public historical data acquisition."""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from sortinostreet.config.dotenv import load_env_file
from .calendar import make_plan
from .errors import AcquisitionError
from .pipeline import run_download, validate_existing
from .settings import load_settings


def main(argv=None):
    parser = argparse.ArgumentParser(description="Download and validate a SortinoStreet historical dataset")
    parser.add_argument("--config", required=True, help="download YAML (separate from agent experiment YAML)")
    parser.add_argument("--env", default=".env", help="provider and news model settings file (exported variables take precedence)")
    parser.add_argument("--start", help="first New York date, YYYY-MM-DD (trade date for stocks and ETFs)")
    parser.add_argument("--end", help="last New York date, YYYY-MM-DD (trade date for stocks and ETFs)")
    parser.add_argument("--warmup-sessions", type=int,
                        help="earlier trading sessions to include; 0 disables warmup, omitted uses YAML")
    parser.add_argument("--name", help="output dataset directory name; overrides dataset.name")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="show sessions, sources and required environment variables offline")
    mode.add_argument("--validate-only", action="store_true", help="verify an existing build without downloading")
    mode.add_argument("--force", action="store_true", help="refresh source responses and rebuild instead of resuming")
    args = parser.parse_args(argv)
    try:
        overrides = {key: value for key, value in {
            "start": args.start, "end": args.end,
            "warmup_sessions": args.warmup_sessions, "name": args.name,
        }.items() if value is not None}
        settings = load_settings(args.config, dataset_overrides=overrides)
        if args.plan:
            print(json.dumps(make_plan(settings), indent=2))
            return 0
        if args.validate_only:
            report = validate_existing(settings)
            print(json.dumps(report, indent=2))
            return 0 if report["passed"] else 1
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        load_env_file(args.env)
        manifest = run_download(settings, force=args.force)
        acquisition = manifest["acquisition"]
        root = (Path(settings["dataset"]["root"]) / settings["dataset"]["name"]).resolve()
        summary = {"dataset": str(root), "status": acquisition["status"],
                   "backtest_ready": acquisition["backtest_ready"], "files": len(manifest["files"]),
                   "tasks": acquisition["tasks"], "failures": acquisition["failures"],
                   "validation_errors": acquisition["validation"]["errors"],
                   "validation_warnings": acquisition["validation"]["warnings"],
                   "manifest": str(root / "manifest.json")}
        print(json.dumps(summary, indent=2))
        return 0 if acquisition["status"] == "complete" else 1
    except AcquisitionError as exc:
        print("Download error: " + str(exc))
        return 2
    except KeyboardInterrupt:
        print("Interrupted. Run the same command again. Verified download tasks can resume.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
