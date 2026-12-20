"""One command to acquire, audit, and publish an offline-readable dataset."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path

from .calendar import make_plan, required_providers
from .context import BuildContext, DatasetLock
from .errors import AcquisitionError
from .transport import JsonClient, atomic_json
from .validation import validate

OWNER = "sortinostreet-acquisition"
log = logging.getLogger(__name__)


def _root(settings):
    return (Path(settings["dataset"]["root"]) / settings["dataset"]["name"]).resolve()


def _read_managed(root):
    path = root / "manifest.json"
    if not path.exists():
        if root.exists() and any(p.name != ".download" for p in root.iterdir()):
            raise AcquisitionError("target contains unmanaged files; choose a new dataset.name")
        return None
    try:
        manifest = json.loads(path.read_text())
    except (OSError, ValueError):
        raise AcquisitionError("target manifest is unreadable; choose a new dataset.name") from None
    acquisition = manifest.get("acquisition") if isinstance(manifest, dict) else None
    if (not isinstance(acquisition, dict) or acquisition.get("owner") != OWNER
            or not isinstance(acquisition.get("plan"), dict)):
        raise AcquisitionError("target is an existing unmanaged dataset; choose a new dataset.name")
    return manifest


def _public_artifacts(ctx):
    outputs = {}
    for receipt in ctx.receipts.values():
        if receipt["status"] not in {"complete", "empty"}:
            continue
        for artifact in receipt["artifacts"]:
            if not artifact["path"].startswith(".download/"):
                name = artifact["path"]
                value = {key: val for key, val in artifact.items() if key != "path"}
                if name in outputs and outputs[name] != value:
                    raise AcquisitionError("conflicting completed outputs for " + name)
                outputs[name] = value
    return dict(sorted(outputs.items()))


def run_download(settings, *, force=False, client_factory=JsonClient):
    plan = make_plan(settings)
    root = _root(settings)
    with DatasetLock(root):
        previous = _read_managed(root)
        owned = set((previous or {}).get("files", {}))
        owned.update((previous or {}).get("acquisition", {}).get("retained_files", []))
        ctx = BuildContext(settings, plan["sessions"], force=force, client_factory=client_factory)
        # Credential presence is checked before publishing a building manifest. No HTTP here.
        for provider in required_providers(settings):
            ctx.client(provider)
        manifest = {"name": settings["dataset"]["name"], "start": settings["dataset"]["start"],
                    "end": settings["dataset"]["end"], "data_start": ctx.start,
                    "frequency": "1min", "universe": settings["dataset"]["universe"],
                    "market_timezone": "America/New_York", "files": {},
                    "acquisition": {"owner": OWNER, "status": "building", "backtest_ready": False,
                        "started_at": datetime.now(timezone.utc).isoformat(),
                        "retained_files": sorted(owned),
                        "settings": settings, "plan": plan,
                        "minute_label": "interval_start",
                        "decision_convention": "The existing simulator consumes the minute labelled at a decision; quote time is that minute's last second."}}
        atomic_json(root / "manifest.json", manifest)
        from . import market, auxiliary, news, crypto
        for name, collector in (("market", market.collect), ("auxiliary", auxiliary.collect),
                                ("news", news.collect), ("crypto", crypto.collect)):
            log.info("Collecting %s data", name)
            try:
                collector(ctx)
            except Exception as exc:
                def failed(error=exc):
                    raise error
                ctx.run("stage:" + name, "local", {"stage": name}, failed)
        manifest["files"] = _public_artifacts(ctx)
        manifest["acquisition"]["observations"] = ctx.observations
        failed = [receipt for receipt in ctx.receipts.values() if receipt["status"] == "failed"]
        validation = validate(root, manifest, settings, plan["sessions"])
        complete = not failed and validation["passed"]
        owned.update(name for name in ctx.written if not name.startswith(".download/"))
        # Retire only artifacts owned by an earlier successful manifest; keep originals.
        # This prevents a disabled source from leaking stale data into runtime readers.
        if complete:
            archive = root / ".download" / "superseded" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
            for name in owned:
                if name not in manifest["files"]:
                    path = (root / name).resolve()
                    if not path.is_relative_to(root):
                        raise AcquisitionError("previous manifest contains an invalid artifact path")
                    if path.exists():
                        destination = archive / name
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        path.replace(destination)
        manifest["acquisition"].update({
            "status": "complete" if complete else "partial",
            "retained_files": [] if complete else sorted(owned),
            "backtest_ready": complete and validation["backtest_ready"],
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "tasks": {"total": len(ctx.receipts), "failed": len(failed),
                      "resumed": sum(r.get("resumed", False) for r in ctx.receipts.values()),
                      "empty": sum(r["status"] == "empty" for r in ctx.receipts.values())},
            "failures": [{"task": r["identity"]["task"], "provider": r["identity"]["provider"],
                          "error": r["error"]} for r in failed],
            "validation": validation,
        })
        atomic_json(root / "manifest.json", manifest)
        atomic_json(root / ".download" / "last_validation.json", validation)
        return manifest


def validate_existing(settings):
    root = _root(settings)
    # Avoid creating a dataset directory just to check whether it exists.
    if not (root / "manifest.json").is_file():
        raise AcquisitionError("no acquired dataset to validate")
    with DatasetLock(root):
        manifest = _read_managed(root)
        if manifest is None:
            raise AcquisitionError("no acquired dataset to validate")
        if manifest["acquisition"].get("settings") != settings:
            raise AcquisitionError("configuration differs from the stored build; run acquisition before validation")
        sessions = make_plan(settings)["sessions"]
        report = validate(root, manifest, settings, sessions)
        if manifest["acquisition"]["status"] != "complete":
            report["passed"] = False
            report["backtest_ready"] = False
            report["errors"].append({"reason": "acquisition contains unfinished or failed tasks"})
        atomic_json(root / ".download" / "last_validation.json", report)
        return report
