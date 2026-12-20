"""Alpaca paper broker implementing the shared Broker interface.

Account reads and order matching use Alpaca's paper API. The framework keeps no
local account ledger, and settle() is a no-op. submit_order() translates an
OrderIntent into an Alpaca request and returns broker rejections as rejected
Orders with the reason in raw.

Registered as "alpaca". Credentials and paper mode come from ALPACA_API_KEY,
ALPACA_SECRET_KEY, and ALPACA_PAPER environment variables."""
from __future__ import annotations

import json
import hashlib
import math
import os
import re
from datetime import datetime, timezone
from decimal import Decimal

from sortinostreet.core.broker import Broker, PaperReconciliationError
from sortinostreet.core.clock import Clock
from sortinostreet.core.models import (
    Account, Order, OrderClass, OrderIntent, OrderStatus, OrderType, Position, Side, TimeInForce,
)
from sortinostreet.core.registry import BROKER_REGISTRY


def _clean_error(e: Exception) -> str:
    """Humanize an exception for the agent:
      - an Alpaca APIError carries a JSON body ('{"code":42210000,"message":"asset not found"}')
        — keep only the `message`;
      - pydantic validation errors append an errors.pydantic.dev URL the agent can't follow
        — strip it."""
    msg = str(e)
    m = re.search(r"\{.*\}", msg)
    if m:
        try:
            body = json.loads(m.group(0))
            if isinstance(body, dict) and body.get("message"):
                return str(body["message"])
        except (json.JSONDecodeError, ValueError):
            pass
    # strip pydantic's errors.pydantic.dev URL and its `[type=...]` tail
    msg = re.sub(r"\s*For further information visit https?://errors\.pydantic\.dev\S*", "", msg)
    msg = re.sub(r"\s*\[type=[^\]]*\]", "", msg)
    # strip the "N validation error(s) for <Model> / Value error," header, keep the message
    msg = re.sub(r"\s*\d+ validation errors? for \w+\s*\n?\s*Value error,?\s*", "", msg, flags=re.IGNORECASE)
    return msg.strip()


# alpaca status string -> our OrderStatus (inbound only; see _to_order)
_STATUS = {
    "new": OrderStatus.ACCEPTED, "accepted": OrderStatus.ACCEPTED,
    "pending_new": OrderStatus.PENDING, "pending": OrderStatus.PENDING,
    "filled": OrderStatus.FILLED, "partially_filled": OrderStatus.PARTIALLY_FILLED,
    "canceled": OrderStatus.CANCELLED, "cancelled": OrderStatus.CANCELLED,
    "expired": OrderStatus.EXPIRED, "rejected": OrderStatus.REJECTED,
}


def _f(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _enum_val(x) -> str:
    """Normalize an Alpaca enum or string to its bare lowercase value.

    Accept OrderSide.BUY, "OrderSide.BUY", and "buy" as the same direction."""
    v = getattr(x, "value", None)
    s = v if isinstance(v, str) else str(x)
    return s.split(".")[-1].lower()


@BROKER_REGISTRY.register("alpaca")
class AlpacaBroker(Broker):
    def __init__(self) -> None:
        key = os.environ.get("ALPACA_API_KEY", "")
        secret = os.environ.get("ALPACA_SECRET_KEY", "")
        if os.environ.get("ALPACA_PAPER", "true").strip().lower() != "true":
            raise ValueError("Paper trading requires ALPACA_PAPER=true and an Alpaca paper account")
        if not (key and secret):
            raise RuntimeError("AlpacaBroker: ALPACA_API_KEY / ALPACA_SECRET_KEY not set in env")
        from alpaca.trading.client import TradingClient
        from sortinostreet.data.http import install_read_retries
        self._client = TradingClient(key, secret, paper=True)
        install_read_retries(self._client)
        self._paper = True
        self._order_book = None
        self._asset_cache: dict[str, dict] = {}

    def execution_identity(self) -> str:
        """Stable private account scope for execution recovery; never a credential digest."""
        raw_id = self._client.get_account().id
        if raw_id is None or not str(raw_id).strip():
            raise ValueError("Alpaca account is missing its execution identity")
        account_id = str(raw_id)
        environment = "paper" if self._paper else "live"
        return f"alpaca:{environment}:" + hashlib.sha256(account_id.encode()).hexdigest()

    # ── asset metadata (shortability etc.) ────────────────────────────────────
    def get_asset_info(self, symbol: str) -> dict | None:
        """Cached asset metadata for pre-trade advisories (shortable / tradable / fractionable).
        None if the lookup fails."""
        if symbol not in self._asset_cache:
            try:
                a = self._client.get_asset(self._to_alpaca_sym(symbol))
                self._asset_cache[symbol] = {
                    "tradable": bool(getattr(a, "tradable", True)),
                    "shortable": bool(getattr(a, "shortable", False)),
                    "marginable": bool(getattr(a, "marginable", False)),
                    "fractionable": bool(getattr(a, "fractionable", False)),
                    "easy_to_borrow": bool(getattr(a, "easy_to_borrow", False)),
                }
            except Exception:
                return None
        return self._asset_cache[symbol]

    # Use O:-prefixed OCC symbols internally. Strip the prefix for Alpaca requests
    # and restore it on responses; equity symbols pass through unchanged.
    @staticmethod
    def _to_alpaca_sym(symbol: str) -> str:
        symbol = symbol.strip().upper()
        return symbol[2:] if symbol.startswith("O:") else symbol

    @staticmethod
    def _from_alpaca_sym(symbol: str) -> str:
        # An OCC option symbol is 21 chars: 1-6 char root, then YYMMDD + C/P + 8-digit strike (15
        # chars). Re-tag anything matching that shape; leave equities (AAPL, SOXX) alone.
        s = symbol or ""
        if not s.startswith("O:") and len(s) >= 16 and s[-9] in "CP" and s[-8:].isdigit():
            return "O:" + s
        return s

    # ── truth reads ──────────────────────────────────────────────────────────
    def get_account(self) -> Account:
        a = self._client.get_account()
        return Account(
            cash=_f(a.cash), equity=_f(a.equity), buying_power=_f(a.buying_power),
            currency=getattr(a, "currency", "USD") or "USD",
            as_of=datetime.now().astimezone(),
            raw={"account_number": getattr(a, "account_number", None),
                 "status": str(getattr(a, "status", ""))},
        )

    def get_positions(self) -> list[Position]:
        out: list[Position] = []
        for p in self._client.get_all_positions():
            out.append(Position(
                symbol=self._from_alpaca_sym(p.symbol), qty=_f(p.qty), avg_entry_price=_f(p.avg_entry_price),
                market_value=_f(p.market_value), unrealized_pl=_f(p.unrealized_pl),
                current_price=_f(p.current_price),
                raw={"side": str(getattr(p, "side", ""))},
            ))
        return out

    def get_orders(self, *, open_only: bool = False, limit: int | None = None) -> list[Order]:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
        status = QueryOrderStatus.OPEN if open_only else QueryOrderStatus.ALL
        # Request nested exit legs on bracket/OCO parents. Pass the requested limit
        # through so the broker returns the intended number of recent orders.
        req = GetOrdersRequest(status=status, nested=True, **({"limit": limit} if limit else {}))
        orders = self._client.get_orders(filter=req)
        return [self._to_order(o) for o in orders]

    def get_fill_events(self, *, after: datetime, until: datetime) -> list[dict]:
        """Read execution activities in ``(after, until]`` without changing broker state.

        Activities identify each partial execution separately, including bracket/OCO exits and
        orders that were cancelled after a partial fill. Order snapshots cannot recover that
        history: their filled quantity is cumulative, and nested exits may not be top-level rows.
        The caller owns the replay boundary and activity-ID deduplication across calls.
        """
        for name, bound in (("after", after), ("until", until)):
            if not isinstance(bound, datetime) or bound.tzinfo is None or bound.utcoffset() is None:
                raise ValueError(f"fill activity {name} must be a timezone-aware datetime")
        after, until = after.astimezone(timezone.utc), until.astimezone(timezone.utc)
        if until < after:
            raise ValueError("fill activity until precedes after")
        if until == after:
            return []

        params = {"after": after.isoformat(), "until": until.isoformat(),
                  "direction": "asc", "page_size": 100}
        events: list[dict] = []
        seen: set[str] = set()
        while True:
            # TradingClient already supplies the Trading API /v2 prefix. This is the account's
            # own activities endpoint, not the separate Broker API account-management endpoint.
            page = self._client.get("/account/activities/FILL", data=dict(params))
            if not isinstance(page, list):
                raise ValueError("fill activity response must be a list")
            if len(page) > params["page_size"]:
                raise ValueError("fill activity response exceeds requested page size")
            for raw in page:
                event = self._fill_event(raw)
                if event["id"] in seen:
                    raise ValueError("fill activity pagination repeated an activity ID")
                seen.add(event["id"])
                at = datetime.fromisoformat(event["filled_at"])
                # Keep full microseconds and enforce the boundary locally too: an inclusive
                # server boundary must not replay executions from before this process began.
                if after < at <= until:
                    events.append(event)
            if len(page) < params["page_size"]:
                return events
            params["page_token"] = page[-1]["id"]

    @staticmethod
    def _fill_event(raw: dict) -> dict:
        """Validate a FILL activity; malformed data must not look like an empty trading window."""
        if not isinstance(raw, dict):
            raise ValueError("fill activity must be an object")
        for key in ("id", "order_id", "symbol", "side", "transaction_time"):
            if not isinstance(raw.get(key), str) or not raw[key].strip():
                raise ValueError(f"fill activity has invalid {key}")
        if raw.get("activity_type", "FILL") != "FILL":
            raise ValueError("non-FILL activity returned by FILL endpoint")
        # Map Alpaca sell_short activities to the sell direction while preserving
        # the provider label in the execution record. Other values must be recognized
        # explicitly before they can be interpreted as a trade direction.
        side = {"buy": "buy", "sell": "sell", "sell_short": "sell"}.get(raw["side"])
        if side is None:
            raise ValueError("fill activity side must be buy, sell or sell_short")
        try:
            at = datetime.fromisoformat(raw["transaction_time"].replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("fill activity has invalid transaction_time") from exc
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("fill activity transaction_time must include a timezone")
        values = {}
        for key in ("qty", "price"):
            try:
                value = float(raw[key])
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"fill activity has invalid {key}") from exc
            if isinstance(raw[key], bool) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"fill activity {key} must be finite and positive")
            values[key] = value
        # Some activity payloads omit order_status. A FILL still proves this execution occurred;
        # a later cancelled/expired order status must not discard its earlier partial execution.
        status = raw.get("order_status")
        partial = raw.get("type") == "partial_fill" or (status and status != "filled")
        event = {"id": raw["id"], "order_id": raw["order_id"],
                 "symbol": AlpacaBroker._from_alpaca_sym(raw["symbol"]), "side": side,
                 "filled_qty": values["qty"], "filled_avg_price": values["price"],
                 "status": "partially_filled" if partial else "filled",
                 "filled_at": at.astimezone(timezone.utc).isoformat()}
        if raw["side"] != side:
            event["broker_side"] = raw["side"]
        return event

    # ── actions ────────────────────────────────────────────────────────────
    def bind_order_book(self, book) -> None:
        """Record the CLI run's submission receipts. Other broker callers remain standalone."""
        self._order_book = book

    @staticmethod
    def _order_evidence(raw):
        def timestamp(field):
            at = getattr(raw, field, None)
            if at is None:
                return None
            if isinstance(at, str):
                at = datetime.fromisoformat(at.replace("Z", "+00:00"))
            if not isinstance(at, datetime) or at.utcoffset() is None:
                raise ValueError(f"invalid broker order {field}")
            return at.astimezone(timezone.utc)

        oid = str(getattr(raw, "id", None) or "")
        symbol = getattr(raw, "symbol", None)
        side = _enum_val(getattr(raw, "side", ""))
        if not oid or not symbol or side not in {"buy", "sell"}:
            raise ValueError("broker order receipt lacks its ID, symbol or side")
        filled = getattr(raw, "filled_qty", None)
        if filled is None:
            raise ValueError("missing cumulative fill quantity in broker receipt")
        filled = Decimal(str(filled))
        if not filled.is_finite() or filled < 0:
            raise ValueError("invalid cumulative fill quantity in broker receipt")
        times = [t for t in (timestamp("filled_at"), timestamp("updated_at")) if t is not None]
        qty = getattr(raw, "qty", None)
        return {"id": oid, "symbol": AlpacaBroker._from_alpaca_sym(symbol), "side": side,
                "client_order_id": str(getattr(raw, "client_order_id", "") or ""),
                "type": _enum_val(getattr(raw, "type", "") or getattr(raw, "order_type", "")),
                "qty": Decimal(str(qty)) if qty is not None else None,
                "filled_qty": filled, "submitted_at": timestamp("submitted_at"),
                "activity_at": max(times) if times else None,
                "replaced_by": str(getattr(raw, "replaced_by", None) or ""),
                "legs": [AlpacaBroker._order_evidence(leg) for leg in getattr(raw, "legs", None) or []]}

    def paper_order_receipt(self, *, order_id=None, client_id=None) -> dict:
        """Fetch a parent and its broker-created legs; activity IDs alone omit this ancestry."""
        from alpaca.trading.requests import GetOrderByIdRequest
        if bool(order_id) == bool(client_id):
            raise ValueError("supply exactly one broker order ID or client order ID")
        if client_id:
            parent = self._client.get_order_by_client_id(client_id)
            if getattr(parent, "client_order_id", None) != client_id:
                raise ValueError("Alpaca returned a different client order ID")
            order_id = str(parent.id)
        raw = self._client.get_order_by_id(order_id, filter=GetOrderByIdRequest(nested=True))
        result = self._order_evidence(raw)
        if result["id"] != order_id:
            raise ValueError("Alpaca returned a different broker order ID")
        return result

    def paper_order_absent(self, client_id) -> bool:
        """Check a token against Alpaca when the operator confirms non-acceptance."""
        from alpaca.common.exceptions import APIError
        try:
            self._client.get_order_by_client_id(client_id)
        except APIError as exc:
            if exc.status_code == 404:
                return True
            raise
        return False

    def _send_paper_order(self, symbol, side, order_type, qty, send, *, kind, percentage=None):
        book = getattr(self, "_order_book", None)
        key = None
        if book is not None:
            canonical = self._from_alpaca_sym(self._to_alpaca_sym(symbol))
            key = book.reserve(kind, canonical, side=side.value if side else None, qty=qty,
                               percentage=percentage)
        try:
            raw = send(key)
        except Exception as exc:
            if key:
                status = getattr(exc, "status_code", None)
                if status in {400, 401, 403, 404, 422} and "client_order_id" not in str(exc).lower():
                    book.reject(key)
                else:
                    # A timeout may arrive after acceptance. Keep its durable ID for
                    # reconciliation and block another submission until it is resolved.
                    raise PaperReconciliationError(f"submission {key} has an unknown broker outcome") from exc
            return Order(id="", symbol=symbol, side=side or Side.SELL, qty=qty or 0.0,
                         status=OrderStatus.REJECTED, order_type=order_type, raw={"error": _clean_error(exc)})
        if key:
            try:
                book.acknowledge(key, str(raw.id or ""))
            except Exception as exc:
                raise PaperReconciliationError(f"submission {key} needs broker receipt recovery") from exc
        return self._to_order(raw)

    def submit_order(self, intent: OrderIntent) -> Order:
        try:
            req = self._build_request(intent)
            self._check_request(intent, req)
        except Exception as exc:
            return Order(id="", symbol=intent.symbol, side=intent.side, qty=intent.qty or 0.0,
                         status=OrderStatus.REJECTED, order_type=intent.order_type,
                         raw={"error": _clean_error(exc)})

        def send(key):
            if key is not None:
                req.client_order_id = key
            return self._client.submit_order(order_data=req)

        return self._send_paper_order(intent.symbol, intent.side, intent.order_type, intent.qty,
                                      send, kind="submit")

    def cancel_order(self, order_id: str) -> None:
        self._client.cancel_order_by_id(order_id)

    def settle(self, clock: Clock) -> None:
        """No-op: Alpaca's server already matched. (SimBroker does real matching.)"""
        return None

    # ── translation helpers ──────────────────────────────────────────────────
    @staticmethod
    def _check_request(intent: OrderIntent, request) -> None:
        """Check the serialized execution conditions before reserving or sending an order."""
        fields = request.to_request_fields()
        if _enum_val(fields.get("type")) != intent.order_type.value:
            raise ValueError("paper request changed order_type")
        if _enum_val(fields.get("order_class") or "simple") != intent.order_class.value:
            raise ValueError("paper request changed order_class")
        if _enum_val(fields.get("side")) != intent.side.value:
            raise ValueError("paper request changed side")
        if _enum_val(fields.get("time_in_force")) != intent.time_in_force.value:
            raise ValueError("paper request changed time_in_force")
        if fields.get("qty") != intent.qty or fields.get("notional") != intent.notional:
            raise ValueError("paper request changed qty or notional")
        if intent.order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT):
            expected = (intent.take_profit_limit if intent.order_class is OrderClass.OCO
                        else intent.limit_price)
            if fields.get("limit_price") != expected:
                raise ValueError("paper request changed limit_price")
        if intent.order_type in (OrderType.STOP, OrderType.STOP_LIMIT):
            if fields.get("stop_price") != intent.stop_price:
                raise ValueError("paper request changed stop_price")
        if intent.order_class is not OrderClass.SIMPLE:
            take, stop = fields.get("take_profit") or {}, fields.get("stop_loss") or {}
            if (take.get("limit_price") != intent.take_profit_limit
                    or stop.get("stop_price") != intent.stop_loss_stop
                    or stop.get("limit_price") != intent.stop_loss_limit):
                raise ValueError("paper request changed take_profit or stop_loss conditions")

    def _build_request(self, intent: OrderIntent):
        from alpaca.trading.enums import (
            OrderClass as AOrderClass, OrderSide, PositionIntent as APosIntent, TimeInForce as ATIF,
        )
        from alpaca.trading.requests import (
            LimitOrderRequest, MarketOrderRequest, StopLimitOrderRequest, StopLossRequest,
            StopOrderRequest, TakeProfitRequest, TrailingStopOrderRequest,
        )
        side = OrderSide.BUY if intent.side is Side.BUY else OrderSide.SELL
        tif = {
            TimeInForce.DAY: ATIF.DAY, TimeInForce.GTC: ATIF.GTC,
            TimeInForce.IOC: ATIF.IOC, TimeInForce.FOK: ATIF.FOK,
        }[intent.time_in_force]
        common = dict(symbol=self._to_alpaca_sym(intent.symbol), side=side, time_in_force=tif)
        if intent.position_intent is not None:          # options: open/close semantics
            common["position_intent"] = APosIntent(intent.position_intent.value)
        if intent.extended_hours and intent.order_type is OrderType.LIMIT:
            common["extended_hours"] = True             # Alpaca: limit-only for pre/post-market
        if intent.qty is not None:
            common["qty"] = intent.qty
        else:
            common["notional"] = intent.notional

        # ── trailing-stop: its own request type (no class/legs) ──
        if intent.order_type is OrderType.TRAILING_STOP:
            kw = dict(common)
            if intent.trail_price is not None:
                kw["trail_price"] = intent.trail_price
            else:
                kw["trail_percent"] = intent.trail_percent
            return TrailingStopOrderRequest(**kw)

        # ── advanced classes: attach take-profit / stop-loss legs ──
        if intent.order_class is not OrderClass.SIMPLE:
            common["order_class"] = {
                OrderClass.BRACKET: AOrderClass.BRACKET,
                OrderClass.OCO: AOrderClass.OCO,
                OrderClass.OTO: AOrderClass.OTO,
            }[intent.order_class]
            if intent.take_profit_limit is not None:
                common["take_profit"] = TakeProfitRequest(limit_price=intent.take_profit_limit)
            if intent.stop_loss_stop is not None:
                sl = {"stop_price": intent.stop_loss_stop}
                if intent.stop_loss_limit is not None:
                    sl["limit_price"] = intent.stop_loss_limit
                common["stop_loss"] = StopLossRequest(**sl)

        # Exits do not change the entry type. OCO uses its take-profit as the primary limit.
        if intent.order_type is OrderType.MARKET:
            return MarketOrderRequest(**common)
        if intent.order_type is OrderType.LIMIT:
            limit = intent.limit_price
            if intent.order_class is OrderClass.OCO and limit is None:
                limit = intent.take_profit_limit
            return LimitOrderRequest(limit_price=limit, **common)
        if intent.order_type is OrderType.STOP:
            return StopOrderRequest(stop_price=intent.stop_price, **common)
        if intent.order_type is OrderType.STOP_LIMIT:
            return StopLimitOrderRequest(
                limit_price=intent.limit_price, stop_price=intent.stop_price, **common)
        raise ValueError(f"unsupported order type {intent.order_type!r}")

    def close_position(self, symbol: str, *, qty: float | None = None,
                       percentage: float | None = None) -> Order:
        """Liquidate (part of) a position by share qty OR percentage: Alpaca submits a market order
        to flatten and we return its receipt. A definitive refusal becomes a rejected Order;
        an ambiguous response from a tracked request requires receipt recovery."""
        from alpaca.trading.requests import ClosePositionRequest
        try:
            req = None
            if qty is not None:
                req = ClosePositionRequest(qty=str(qty))
            elif percentage is not None:
                req = ClosePositionRequest(percentage=str(percentage))
        except Exception as exc:
            return Order(id="", symbol=symbol, side=Side.SELL, qty=qty or 0.0,
                         status=OrderStatus.REJECTED, order_type=OrderType.MARKET,
                         raw={"error": _clean_error(exc)})

        def send(key):
            # Alpaca's native liquidation endpoint accepts quantity or percentage.
            # Retain its atomic position semantics and durably bind its returned ID.
            return self._client.close_position(self._to_alpaca_sym(symbol), close_options=req)

        return self._send_paper_order(symbol, None, OrderType.MARKET, qty, send,
                                      kind="close", percentage=percentage)

    def _to_order(self, o) -> Order:
        side = Side.BUY if "buy" in _enum_val(getattr(o, "side", "")) else Side.SELL
        try:
            order_type = OrderType(_enum_val(getattr(o, "order_type", getattr(o, "type", "market"))))
        except ValueError:
            order_type = OrderType.MARKET
        status = _STATUS.get(_enum_val(getattr(o, "status", "")), OrderStatus.PENDING)
        return Order(
            id=str(getattr(o, "id", "")), symbol=self._from_alpaca_sym(o.symbol), side=side,
            qty=_f(getattr(o, "qty", None)),
            status=status, order_type=order_type,
            filled_qty=_f(getattr(o, "filled_qty", 0.0)),
            filled_avg_price=(_f(o.filled_avg_price) if getattr(o, "filled_avg_price", None) else None),
            submitted_at=getattr(o, "submitted_at", None),
            filled_at=getattr(o, "filled_at", None),      # Alpaca publishes both natively
            updated_at=(getattr(o, "updated_at", None) or getattr(o, "canceled_at", None)
                        or getattr(o, "expired_at", None)),
            limit_price=(_f(o.limit_price) if getattr(o, "limit_price", None) else None),
            raw=self._order_raw(o),
        )

    @staticmethod
    def _order_raw(o) -> dict:
        """Map Alpaca order fields to the shared order serializer's raw shape.

        Include stop price, time in force, and nested bracket/OCO exit legs. Map Alpaca's
        legs to children so pending_exits has the same shape for both brokers."""
        raw = {"alpaca_status": str(getattr(o, "status", ""))}
        for key, attr in (("notional", "notional"), ("stop_price", "stop_price"), ("tif", "time_in_force"),
                          ("trail_percent", "trail_percent"), ("trail_price", "trail_price")):
            v = getattr(o, attr, None)
            if v is not None:
                raw[key] = _enum_val(v) if attr == "time_in_force" else _f(v)
        cls = _enum_val(getattr(o, "order_class", "") or "")
        if cls and cls != "simple":
            raw["order_class"] = cls
        # `legs` is present on the PARENT of a bracket/OCO. Map to the same keys SimBroker stashes,
        # so order_to_dict needs no per-broker branch.
        kids: dict = {}
        for leg in (getattr(o, "legs", None) or []):
            lt = _enum_val(getattr(leg, "order_type", getattr(leg, "type", "")) or "")
            lim, stp = getattr(leg, "limit_price", None), getattr(leg, "stop_price", None)
            if lt == "limit" and lim is not None:
                kids["take_profit_limit"] = _f(lim)
            elif lt in ("stop", "stop_limit") and stp is not None:
                kids["stop_loss_stop"] = _f(stp)
                if lim is not None:
                    kids["stop_loss_limit"] = _f(lim)
        if kids:
            raw["children"] = kids
        return raw
