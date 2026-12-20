"""Durable attribution of paper orders and their broker execution activities."""

from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import fcntl
import json
from pathlib import Path
from uuid import uuid4

from sortinostreet.core.broker import PaperReconciliationError
from sortinostreet.evaluation.checkpoint import save_checkpoint
from sortinostreet.evaluation.paper_fills import normalize_fill, parse_timestamp, same_execution


def _time(value) -> datetime:
    if isinstance(value, datetime):
        value = value.isoformat()
    return parse_timestamp(value, "paper execution time")


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing paper order {label}")
    return value


def confirmed_order_ids(book: dict) -> frozenset[str]:
    """Verify the persisted order-to-run mapping and return its broker order IDs."""
    if not isinstance(book, dict) or not isinstance(book.get("orders"), dict):
        raise ValueError("invalid paper order book")
    _text(book.get("account_identity"), "account identity")
    _text(book.get("run_id"), "run ID")
    if _time(book.get("start")) > _time(book.get("deadline")):
        raise ValueError("invalid paper scoring interval")
    owners = set()
    operations = {"submit", "close"}
    for key, request in book["orders"].items():
        _text(key, "request key")
        if (not isinstance(request, dict) or request.get("kind") not in operations
                or request.get("status") not in {"pending", "accepted", "rejected"}
                or not isinstance(request.get("broker_ids"), list)):
            raise ValueError("invalid paper order reservation")
        _text(request.get("symbol"), "symbol")
        ids = request["broker_ids"]
        if request["status"] == "accepted":
            if not ids or request.get("root_id") not in ids:
                raise ValueError("accepted paper order lacks its broker receipt")
        elif ids or request.get("root_id"):
            raise ValueError("unconfirmed paper request has broker order IDs")
        for order_id in ids:
            _text(order_id, "broker ID")
            if order_id in owners:
                raise ValueError("broker order ID has conflicting paper reservations")
            owners.add(order_id)
    return frozenset(owners)


def validate_execution_snapshot(book: dict, snapshot: dict, *, run_id: str,
                                through=None, account_identity: str | None = None) -> list[dict]:
    """Verify the run, account, interval, receipts and unique fills before offline scoring."""
    owners = confirmed_order_ids(book)
    if any(row["status"] == "pending" for row in book["orders"].values()):
        raise ValueError("paper order ownership has unresolved requests")
    if (not isinstance(snapshot, dict) or book["run_id"] != run_id or snapshot.get("run_id") != run_id
            or snapshot.get("account_identity") != book["account_identity"]
            or (account_identity is not None and account_identity != book["account_identity"])):
        raise ValueError("paper execution snapshot run or account mismatch")
    start, end = _time(snapshot.get("start")), _time(snapshot.get("through"))
    if (start != _time(book["start"]) or not start <= end <= _time(book["deadline"])
            or (through is not None and end != _time(through))):
        raise ValueError("paper execution snapshot interval mismatch")
    if not isinstance(snapshot.get("fills"), list):
        raise ValueError("missing paper execution activity list")
    fills, seen = [], set()
    for value in snapshot["fills"]:
        fill = normalize_fill(value)
        if (fill["id"] in seen or fill["order_id"] not in owners
                or not start <= _time(fill["filled_at"]) <= end):
            raise ValueError("duplicate, unowned or out-of-period paper execution")
        seen.add(fill["id"])
        fills.append(fill)
    # Alpaca supplies activity IDs along with its ascending execution history. Stable
    # sorting preserves the broker's sequence for simultaneous executions.
    return sorted(fills, key=lambda row: _time(row["filled_at"]))


class PaperOrderBook:
    """Bind receipts to one run before a broker mutation. Call under its journal lock."""

    def __init__(self, run_dir, *, account_identity, started_at, deadline):
        self.directory = Path(run_dir)
        self.path = self.directory / "paper_orders.json"
        self.account_identity = _text(account_identity, "account identity")
        self.run_id = self.directory.name
        self._poisoned = False
        if self.path.exists():
            self._data = json.loads(self.path.read_bytes())
            confirmed_order_ids(self._data)
            if self._data["run_id"] != self.run_id or self._data["account_identity"] != account_identity:
                raise ValueError("paper order book belongs to another run or account")
        else:
            self._data = {"run_id": self.run_id, "account_identity": self.account_identity,
                          "start": _time(started_at).isoformat(), "deadline": _time(deadline).isoformat(),
                          "orders": {}}
            confirmed_order_ids(self._data)
            save_checkpoint(self.path, self._data)
        self.start = _time(self._data["start"])
        self.deadline = _time(self._data["deadline"])

    def bind(self, broker):
        if broker.execution_identity() != self.account_identity:
            raise ValueError("paper order book requires its original broker account")
        self.resolve_pending(broker)
        broker.bind_order_book(self)

    def _save(self, key, row):
        if self._poisoned:
            raise PaperReconciliationError("order write failed; reopen the original run")
        if self._data["orders"].get(key) == row:
            return
        new = {**self._data, "orders": {**self._data["orders"], key: row}}
        confirmed_order_ids(new)
        try:
            save_checkpoint(self.path, new)
        except BaseException:
            self._poisoned = True
            raise
        self._data = new

    def reserve(self, kind, symbol, *, side=None, qty=None, percentage=None):
        # An unknown submission or native close may already have reached the broker.
        for existing, row in self._data["orders"].items():
            if row["status"] == "pending":
                raise PaperReconciliationError(f"paper order {existing} is awaiting its broker receipt")
        key = "ss-" + uuid4().hex
        self._save(key, {"kind": kind, "symbol": symbol, "side": side, "qty": qty,
                         "percentage": percentage, "status": "pending", "broker_ids": [],
                         "recorded_at": datetime.now(timezone.utc).isoformat()})
        return key

    def acknowledge(self, key, root_id):
        order_id = _text(root_id, "broker ID")
        row = self._data["orders"][key]
        if row["status"] != "pending":
            raise ValueError("paper request has already been resolved")
        self._save(key, {**row, "root_id": order_id, "broker_ids": [order_id], "status": "accepted"})

    def reject(self, key):
        row = self._data["orders"][key]
        if row["status"] != "pending":
            raise ValueError("a confirmed paper receipt cannot be rejected")
        self._save(key, {**row, "status": "rejected"})

    def resolve_pending(self, broker):
        """Recover any acknowledgement lost during a prior process before allowing new trades."""
        if not any(row["status"] == "pending" for row in self._data["orders"].values()):
            return
        try:
            self._resolve(broker, pending_only=True)
        except PaperReconciliationError:
            raise
        except Exception as exc:
            raise PaperReconciliationError(
                f"pending paper receipt unavailable ({type(exc).__name__}); resume to retry") from exc

    def _resolve(self, broker, *, pending_only=False):
        """Resolve each accepted parent and explicit broker-created legs or replacements."""
        order_details = {}
        for key, saved in list(self._data["orders"].items()):
            if saved["status"] == "rejected" or (pending_only and saved["status"] != "pending"):
                continue
            if saved["kind"] == "close" and saved["status"] == "pending":
                raise PaperReconciliationError(
                    f"native close {key} has no durable broker receipt; "
                    f"resolve it with python -m sortinostreet.evaluation.paper_orders {self.directory}")
            if saved["status"] == "pending":
                root = broker.paper_order_receipt(client_id=key)
            else:
                root = broker.paper_order_receipt(order_id=saved["root_id"])
            if (root["symbol"] != saved["symbol"] or
                    (saved.get("side") and root["side"] != saved["side"]) or
                    (saved["kind"] == "submit" and root["client_order_id"] != key) or
                    (saved.get("root_id") and root["id"] != saved["root_id"])):
                raise PaperReconciliationError(f"broker receipt conflicts with paper order {key}")
            self._save(key, {**saved, "status": "accepted", "root_id": root["id"],
                             "broker_ids": sorted(set(saved["broker_ids"]) | {root["id"]})})
            found = {}
            todo = [root]
            # Broker order lookups may omit completed legs on later reads. Reverify
            # all durable child IDs even when the latest nesting no longer lists them.
            to_fetch = set(saved["broker_ids"])
            while todo or to_fetch:
                if not todo:
                    candidate = to_fetch.pop()
                    if candidate in found:
                        continue
                    todo.append(broker.paper_order_receipt(order_id=candidate))
                order = todo.pop()
                oid = order["id"]
                if oid in found:
                    continue
                found[oid] = order
                todo.extend(order["legs"])
                if order["replaced_by"]:
                    to_fetch.add(order["replaced_by"])
            self._save(key, {**self._data["orders"][key], "broker_ids": sorted(found)})
            order_details.update(found)
        return order_details

    def reconcile(self, broker, *, through):
        """Publish owned fills after resolving receipts and checking activity completeness."""
        cutoff = _time(through)
        if self._poisoned:
            raise PaperReconciliationError("order write failed; reopen the original run")
        if not self.start <= cutoff <= self.deadline:
            raise ValueError("paper reconciliation cutoff is outside its run")
        if broker.execution_identity() != self.account_identity:
            raise ValueError("paper execution reconciliation account mismatch")
        try:
            orders = self._resolve(broker)
            # Alpaca describes the search bounds in terms of activity creation. A
            # transaction may be reported later, or a current order may have also
            # filled after cutoff. Fetch through reconciliation time, then select by
            # execution time. Widen by one tick to include exact endpoint fills even
            # if the service interprets “until” as exclusive.
            frontier = max([cutoff, datetime.now(timezone.utc),
                            *(row["activity_at"] for row in orders.values() if row["activity_at"])])
            tick = timedelta(microseconds=1)
            activities = broker.get_fill_events(after=self.start - tick, until=frontier + tick)
            if not isinstance(activities, list):
                raise ValueError("Alpaca execution history is incomplete")
        except Exception as exc:
            if isinstance(exc, PaperReconciliationError):
                raise
            raise PaperReconciliationError(
                f"paper broker evidence unavailable ({type(exc).__name__}); resume to retry") from exc
        fills, seen = [], set()
        external_count = 0
        total = defaultdict(Decimal)
        for raw in activities:
            fill = normalize_fill(raw)
            if fill["id"] in seen:
                raise ValueError("duplicate Alpaca activity in execution reconciliation")
            seen.add(fill["id"])
            at = _time(fill["filled_at"])
            if fill["order_id"] not in orders:
                if self.start <= at <= cutoff:
                    external_count += 1
                continue
            if not self.start <= at <= frontier + tick:
                raise ValueError("broker fill outside requested execution interval")
            order = orders[fill["order_id"]]
            if order["symbol"] != fill["symbol"] or order["side"] != fill["side"]:
                raise ValueError("execution conflicts with its broker order")
            total[fill["order_id"]] += Decimal(str(fill["filled_qty"]))
            if at <= cutoff:
                fills.append(fill)
        for oid, order in orders.items():
            if total[oid] < order["filled_qty"]:
                raise PaperReconciliationError(f"execution activities for order {oid} are delayed; resume to retry")
        out = {"run_id": self.run_id, "account_identity": self.account_identity,
               "start": self.start.isoformat(), "through": cutoff.isoformat(), "fills": fills,
               "external_fill_count": external_count}
        out["fills"] = validate_execution_snapshot(self._data, out, run_id=self.run_id)
        path = self.directory / "paper_executions.json"
        if path.exists():
            previous = validate_execution_snapshot(self._data, json.loads(path.read_bytes()), run_id=self.run_id)
            current = {fill["id"]: fill for fill in fills}
            for fill in previous:
                if _time(fill["filled_at"]) <= cutoff:
                    replacement = current.get(fill["id"])
                    if replacement is None or not same_execution(fill, replacement):
                        raise PaperReconciliationError(f"broker history changed for certified execution {fill['id']}")
        save_checkpoint(path, out)
        return out

    def resolve_receipt(self, broker, key, *, order_id=None, not_accepted=False, evidence):
        """Record an operator-verified receipt for a submission interrupted before acknowledgement."""
        _text(evidence, "verification evidence")
        if bool(order_id) == bool(not_accepted):
            raise ValueError("supply one broker order ID or a confirmed non-acceptance")
        if broker.execution_identity() != self.account_identity:
            raise ValueError("paper receipt account mismatch")
        row = self._data["orders"].get(key)
        if not row or row["status"] != "pending":
            raise ValueError("request is absent or already resolved")
        if not_accepted:
            if row["kind"] == "submit" and not broker.paper_order_absent(key):
                raise ValueError("Alpaca has an order for this client order ID")
            updated = {**row, "status": "rejected"}
        else:
            order = broker.paper_order_receipt(order_id=order_id)
            if (order["id"] != order_id or order["symbol"] != row["symbol"] or
                    (row.get("side") and order["side"] != row["side"]) or
                    (row["kind"] == "submit" and order["client_order_id"] != key) or
                    (row["kind"] == "close" and (order["type"] != "market" or
                      order["client_order_id"].startswith("ss-")))):
                raise ValueError("broker receipt conflicts with the original request")
            if row.get("qty") is not None and order["qty"] != Decimal(str(row["qty"])):
                raise ValueError("broker receipt quantity conflicts with the request")
            if order.get("submitted_at") and order["submitted_at"] < self.start:
                raise ValueError("broker receipt predates this run")
            for path in self.directory.parent.glob("*/paper_orders.json"):
                book = json.loads(path.read_bytes())
                if book.get("account_identity") == self.account_identity and order_id in confirmed_order_ids(book):
                    raise ValueError("broker receipt has already been assigned to a request")
            updated = {**row, "status": "accepted", "root_id": order_id, "broker_ids": [order_id]}
        self._save(key, {**updated, "verified_at": datetime.now(timezone.utc).isoformat(),
                         "verification": evidence})


@contextmanager
def _receipt_lock(directory, card):
    # The live runner already holds the first lock. The second serializes manual
    # claims across benchmark identities sharing this results root.
    locks = directory.parent / "_paper_fills"
    scope = _text(card.get("execution_scope"), "execution scope")
    if Path(scope).name != scope:
        raise ValueError("invalid run card execution scope")
    with (locks / f"{scope}.lock").open("r+") as active, (locks / "receipts.lock").open("a+") as manual:
        fcntl.flock(active, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(manual, fcntl.LOCK_EX)
        yield


def main(argv=None):
    parser = argparse.ArgumentParser(description="Inspect or resolve paper requests interrupted before broker acknowledgement")
    parser.add_argument("directory", type=Path, help="results/RUN_ID")
    parser.add_argument("--resolve", metavar="REQUEST", help="resolve a pending request using verified broker evidence")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--order-id", help="broker order ID from the original submission receipt")
    group.add_argument("--not-accepted", action="store_true", help="record confirmed non-acceptance by Alpaca")
    parser.add_argument("--evidence", help="brief source of the verified receipt or non-acceptance (no credentials)")
    parser.add_argument("--env", default=".env", help="credential file used for broker receipt verification")
    args = parser.parse_args(argv)
    try:
        card = json.loads((args.directory / "run_card.json").read_bytes())
        stored = json.loads((args.directory / "paper_orders.json").read_bytes())
        if not args.resolve:
            if args.evidence or args.order_id or args.not_accepted:
                parser.error("receipt options require --resolve REQUEST")
            confirmed_order_ids(stored)
            for key, row in stored["orders"].items():
                if row["status"] == "pending":
                    print(key, row["kind"], row["symbol"], row.get("recorded_at", ""))
            return 0
        if not args.evidence:
            parser.error("--resolve requires --evidence")
        from sortinostreet.brokers.alpaca_broker import AlpacaBroker
        from sortinostreet.config.dotenv import load_env_file
        load_env_file(args.env)
        with _receipt_lock(args.directory, card):
            card = json.loads((args.directory / "run_card.json").read_bytes())
            if card.get("status") == "completed":
                raise ValueError("run is already completed")
            broker = AlpacaBroker()
            book = PaperOrderBook(args.directory, account_identity=broker.execution_identity(),
                                 started_at=stored["start"], deadline=stored["deadline"])
            book.resolve_receipt(broker, args.resolve, order_id=args.order_id,
                                 not_accepted=args.not_accepted, evidence=args.evidence)
        print("Receipt recorded. Resume the original run to reconcile executions.")
        return 0
    except (ValueError, RuntimeError, OSError, KeyError) as exc:
        print(f"Cannot verify paper receipt: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
