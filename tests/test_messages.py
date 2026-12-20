"""Round-trip serialization and dispatch tests for shared/messages.py."""

import json

import pytest
from pydantic import ValidationError

from shared.messages import (
    BookSnapshot,
    CancelOrder,
    CommandAck,
    ErrorMsg,
    Handshake,
    IPOSubscribe,
    Leaderboard,
    OrderAck,
    QueueUpdate,
    LadderSnapshot,
    LadderLevel,
    LadderBlock,
    PlaceOrder,
    PortfolioUpdate,
    SecurityDef,
    SessionEvent,
    ShockResult,
    Signal,
    TeacherCommand,
    TradeExecution,
    parse_message,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def round_trip(model_instance):
    """Serialise to JSON and back; assert equality."""
    raw = json.loads(model_instance.model_dump_json())
    restored = model_instance.__class__.model_validate(raw)
    assert restored == model_instance
    return raw


# ---------------------------------------------------------------------------
# Client → Exchange: round-trip tests
# ---------------------------------------------------------------------------

class TestHandshake:
    def test_round_trip_trader(self):
        msg = Handshake(team_id="team_alpha", role="trader", level=2)
        round_trip(msg)

    def test_round_trip_broker(self):
        msg = Handshake(team_id="broker_1", role="broker", level=4)
        round_trip(msg)

    def test_round_trip_observer(self):
        msg = Handshake(team_id="obs", role="observer", level=1)
        round_trip(msg)

    def test_round_trip_teacher(self):
        msg = Handshake(team_id="teacher_dash", role="teacher", level=1)
        round_trip(msg)

    def test_type_discriminator(self):
        msg = Handshake(team_id="x", role="trader", level=1)
        assert msg.type == "handshake"

    def test_invalid_role(self):
        with pytest.raises(ValidationError):
            Handshake(team_id="x", role="admin", level=1)

    def test_missing_team_id(self):
        with pytest.raises(ValidationError):
            Handshake(role="trader", level=1)


class TestPlaceOrder:
    def test_round_trip_limit(self):
        msg = PlaceOrder(
            team_id="t1", symbol="AAPL", side="buy",
            order_type="limit", price=150.50, quantity=10,
        )
        round_trip(msg)

    def test_round_trip_market(self):
        msg = PlaceOrder(
            team_id="t1", symbol="TSLA", side="sell",
            order_type="market", price=0.0, quantity=5,
        )
        round_trip(msg)

    def test_round_trip_ioc(self):
        msg = PlaceOrder(
            team_id="t2", symbol="BTC", side="buy",
            order_type="ioc", price=30000.0, quantity=1,
        )
        round_trip(msg)

    def test_type_discriminator(self):
        msg = PlaceOrder(
            team_id="t1", symbol="X", side="buy",
            order_type="limit", price=1.0, quantity=1,
        )
        assert msg.type == "place_order"

    def test_invalid_side(self):
        with pytest.raises(ValidationError):
            PlaceOrder(
                team_id="t1", symbol="X", side="long",
                order_type="limit", price=1.0, quantity=1,
            )

    def test_invalid_order_type(self):
        with pytest.raises(ValidationError):
            PlaceOrder(
                team_id="t1", symbol="X", side="buy",
                order_type="teleport", price=1.0, quantity=1,
            )

    def test_stop_order_round_trip(self):
        msg = PlaceOrder(team_id="t1", symbol="AAPL", side="sell",
                         order_type="stop_limit", price=194.0, quantity=10,
                         stop_price=195.0)
        again = PlaceOrder.model_validate_json(msg.model_dump_json())
        assert again.stop_price == pytest.approx(195.0)
        assert again.order_type == "stop_limit"

    def test_stop_price_is_optional_for_wire_compat(self):
        raw = ('{"type":"place_order","team_id":"t1","symbol":"X",'
               '"side":"buy","order_type":"limit","price":1.0,"quantity":1}')
        assert PlaceOrder.model_validate_json(raw).stop_price is None

    def test_missing_quantity(self):
        with pytest.raises(ValidationError):
            PlaceOrder(
                team_id="t1", symbol="X", side="buy",
                order_type="limit", price=1.0,
            )


class TestCancelOrder:
    def test_round_trip(self):
        msg = CancelOrder(team_id="t1", order_id="ord-001", symbol="AAPL")
        round_trip(msg)

    def test_type_discriminator(self):
        msg = CancelOrder(team_id="t1", order_id="o", symbol="X")
        assert msg.type == "cancel_order"

    def test_missing_order_id(self):
        with pytest.raises(ValidationError):
            CancelOrder(team_id="t1", symbol="AAPL")


class TestTeacherCommand:
    def test_round_trip_open_session(self):
        msg = TeacherCommand(command="open_session")
        raw = round_trip(msg)
        assert raw["type"] == "teacher_command"
        assert raw["command"] == "open_session"
        assert raw["params"] == {}

    def test_round_trip_inject_shock(self):
        msg = TeacherCommand(
            command="inject_shock",
            params={"shock_id": "flash_crash"},
        )
        raw = round_trip(msg)
        assert raw["params"]["shock_id"] == "flash_crash"

    def test_round_trip_set_fee_rate(self):
        msg = TeacherCommand(command="set_fee_rate", params={"rate": 0.002})
        raw = round_trip(msg)
        assert raw["params"]["rate"] == pytest.approx(0.002)

    def test_type_discriminator(self):
        msg = TeacherCommand(command="close_session")
        assert msg.type == "teacher_command"

    def test_parse_message_dispatch(self):
        raw = {"type": "teacher_command", "command": "open_session", "params": {}}
        msg = parse_message(raw)
        assert isinstance(msg, TeacherCommand)
        assert msg.command == "open_session"

    def test_missing_command(self):
        with pytest.raises(ValidationError):
            TeacherCommand(params={"x": 1})


# ---------------------------------------------------------------------------
# Exchange → Client: round-trip tests
# ---------------------------------------------------------------------------

class TestOrderAck:
    def test_round_trip(self):
        msg = OrderAck(
            order_id="ord-42", team_id="t1", symbol="NVDA",
            side="buy", price=420.0, quantity=3,
        )
        round_trip(msg)

    def test_type_discriminator(self):
        msg = OrderAck(
            order_id="o", team_id="t", symbol="X",
            side="sell", price=1.0, quantity=1,
        )
        assert msg.type == "order_ack"

    def test_invalid_side(self):
        with pytest.raises(ValidationError):
            OrderAck(
                order_id="o", team_id="t", symbol="X",
                side="short", price=1.0, quantity=1,
            )

    def test_queue_fields_default_zero(self):
        # Backward-compat: older senders omit the queue fields.
        msg = OrderAck(order_id="o", team_id="t", symbol="X",
                       side="buy", price=1.0, quantity=1)
        assert msg.queue_ahead == 0 and msg.level_qty == 0

    def test_queue_fields_round_trip(self):
        msg = OrderAck(order_id="o", team_id="t", symbol="X", side="buy",
                       price=1.0, quantity=1, queue_ahead=12, level_qty=17)
        raw = round_trip(msg)
        assert raw["queue_ahead"] == 12 and raw["level_qty"] == 17
        parsed = parse_message(raw)
        assert isinstance(parsed, OrderAck) and parsed.queue_ahead == 12


class TestQueueUpdate:
    def test_round_trip(self):
        msg = QueueUpdate(order_id="o", team_id="t", symbol="NVDA", side="buy",
                          price=420.0, queue_ahead=3, level_qty=9)
        round_trip(msg)

    def test_type_and_dispatch(self):
        msg = QueueUpdate(order_id="o", team_id="t", symbol="X", side="sell",
                          price=1.0, queue_ahead=0, level_qty=5)
        assert msg.type == "queue_update"
        parsed = parse_message(json.loads(msg.model_dump_json()))
        assert isinstance(parsed, QueueUpdate) and parsed.queue_ahead == 0

    def test_missing_required_field(self):
        with pytest.raises(ValidationError):
            QueueUpdate(order_id="o", team_id="t", symbol="X", side="buy",
                        price=1.0, queue_ahead=0)   # level_qty missing


class TestLadderSnapshot:
    def _mk(self):
        return LadderSnapshot(
            symbol="AAPL",
            bids=[LadderLevel(price=100.0, qty=8, blocks=[
                LadderBlock(team_id="a", qty=5), LadderBlock(team_id="b", qty=3)])],
            asks=[LadderLevel(price=101.0, qty=4, blocks=[
                LadderBlock(team_id="d", qty=4)])])

    def test_round_trip(self):
        round_trip(self._mk())

    def test_type_and_dispatch(self):
        m = self._mk()
        assert m.type == "ladder_snapshot"
        parsed = parse_message(json.loads(m.model_dump_json()))
        assert isinstance(parsed, LadderSnapshot)
        assert parsed.bids[0].blocks[0].team_id == "a"   # front of queue
        assert parsed.bids[0].qty == 8


class TestTradeExecution:
    def test_round_trip(self):
        msg = TradeExecution(
            trade_id="tr-1", symbol="TSLA", price=200.0, quantity=5,
            buyer_id="b1", seller_id="s1", aggressor="buy", fee=0.10,
        )
        round_trip(msg)

    def test_type_discriminator(self):
        msg = TradeExecution(
            trade_id="t", symbol="X", price=1.0, quantity=1,
            buyer_id="b", seller_id="s", aggressor="sell", fee=0.0,
        )
        assert msg.type == "trade_execution"

    def test_invalid_aggressor(self):
        with pytest.raises(ValidationError):
            TradeExecution(
                trade_id="t", symbol="X", price=1.0, quantity=1,
                buyer_id="b", seller_id="s", aggressor="neutral", fee=0.0,
            )


class TestBookSnapshot:
    def test_round_trip(self):
        msg = BookSnapshot(
            symbol="AAPL",
            bids=[[149.5, 100.0], [149.0, 200.0]],
            asks=[[150.0, 50.0], [150.5, 75.0]],
            mid_price=149.75,
            spread=0.50,
        )
        round_trip(msg)

    def test_signal_fields_default_and_round_trip(self):
        # M6: microprice/obi default to 0.0 (backward compatible)...
        plain = BookSnapshot(symbol="X", bids=[], asks=[], mid_price=0.0, spread=0.0)
        assert plain.microprice == 0.0 and plain.obi == 0.0
        # ...and round-trip when set.
        msg = BookSnapshot(symbol="AAPL", bids=[[100.0, 5.0]], asks=[[101.0, 3.0]],
                           mid_price=100.5, spread=1.0, microprice=100.3, obi=0.25)
        raw = round_trip(msg)
        assert raw["microprice"] == 100.3 and raw["obi"] == 0.25

    def test_type_discriminator(self):
        msg = BookSnapshot(
            symbol="X", bids=[], asks=[], mid_price=0.0, spread=0.0,
        )
        assert msg.type == "book_snapshot"

    def test_empty_book(self):
        msg = BookSnapshot(
            symbol="BTC", bids=[], asks=[], mid_price=30000.0, spread=0.0,
        )
        raw = round_trip(msg)
        assert raw["bids"] == []
        assert raw["asks"] == []

    def test_asset_type_round_trips(self):
        msg = BookSnapshot(
            symbol="ARENA10", bids=[], asks=[], mid_price=100.0, spread=0.0,
            asset_type="future",
        )
        raw = round_trip(msg)
        assert raw["asset_type"] == "future"

    def test_asset_type_defaults_to_equity(self):
        # An older venue's payload has no asset_type; the field must default
        # so brokers can keep keying their quoting universe off it.
        raw = json.loads(BookSnapshot(
            symbol="X", bids=[], asks=[], mid_price=1.0, spread=0.0,
        ).model_dump_json())
        raw.pop("asset_type", None)
        assert parse_message(raw).asset_type == "equity"


class TestIPOSubscribe:
    def test_round_trip(self):
        msg = IPOSubscribe(team_id="alpha_trader_1", symbol="ORCA",
                           quantity=250, max_price=27.5, team="Team Alpha")
        round_trip(msg)

    def test_type_discriminator(self):
        msg = IPOSubscribe(team_id="t1", symbol="ORCA", quantity=1)
        assert msg.type == "ipo_subscribe"

    def test_max_price_defaults_to_top_of_range_sentinel(self):
        msg = IPOSubscribe(team_id="t1", symbol="ORCA", quantity=10)
        assert msg.max_price == 0.0 and msg.team == ""

    def test_missing_quantity(self):
        with pytest.raises(ValidationError):
            IPOSubscribe(team_id="t1", symbol="ORCA")


class TestPortfolioUpdate:
    def test_round_trip(self):
        msg = PortfolioUpdate(
            team_id="t1",
            cash=10000.0,
            positions={"AAPL": 5, "TSLA": -2},
            realized_pnl=250.0,
            unrealized_pnl=-50.0,
            total_fees_paid=3.75,
            net_worth=10200.0,
        )
        round_trip(msg)

    def test_type_discriminator(self):
        msg = PortfolioUpdate(
            team_id="t", cash=0.0, positions={},
            realized_pnl=0.0, unrealized_pnl=0.0,
            total_fees_paid=0.0, net_worth=0.0,
        )
        assert msg.type == "portfolio_update"

    def test_empty_positions(self):
        msg = PortfolioUpdate(
            team_id="t", cash=5000.0, positions={},
            realized_pnl=0.0, unrealized_pnl=0.0,
            total_fees_paid=0.0, net_worth=5000.0,
        )
        raw = round_trip(msg)
        assert raw["positions"] == {}


class TestLeaderboard:
    def test_round_trip(self):
        msg = Leaderboard(
            traders=[{"team_id": "t1", "net_worth": 10500.0}],
            brokers=[{"team_id": "b1", "spread_income": 200.0}],
            exchange_fees=50.0,
            tick=42,
        )
        round_trip(msg)

    def test_type_discriminator(self):
        msg = Leaderboard(traders=[], brokers=[], exchange_fees=0.0, tick=0)
        assert msg.type == "leaderboard"

    def test_empty_lists(self):
        msg = Leaderboard(traders=[], brokers=[], exchange_fees=0.0, tick=1)
        raw = round_trip(msg)
        assert raw["traders"] == []
        assert raw["brokers"] == []


class TestSessionEvent:
    def test_round_trip_with_data(self):
        msg = SessionEvent(
            event="SESSION_OPEN",
            message="Trading session has started",
            data={"tick": 1, "symbols": ["AAPL", "TSLA"]},
        )
        round_trip(msg)

    def test_round_trip_no_data(self):
        msg = SessionEvent(event="SESSION_CLOSED", message="Session over")
        raw = round_trip(msg)
        assert raw["data"] == {}

    def test_type_discriminator(self):
        msg = SessionEvent(event="E", message="M")
        assert msg.type == "session_event"

    def test_default_empty_data(self):
        msg = SessionEvent(event="TEST", message="hello")
        assert msg.data == {}

    def test_m13_securitized_payloads_round_trip(self):
        # M13 adds no message fields: the new events ride SessionEvent.data.
        # Their payloads must survive the wire exactly as the engine sends them.
        import plugins.instruments.abs_deal as abs_deal
        _, rec = abs_deal.run_period(abs_deal.make_deal1(), None, 3.0, 0.005)
        wf = rec.to_dict()
        wf.update({"deal": "DEAL1", "pay_day": 3, "per_unit": {"DEAL1_A": 31.0},
                   "paid": {"DEAL1_A": {"t": 310.0}}})
        for msg in (SessionEvent(event="WATERFALL", message="DEAL1 p1", data=wf),
                    SessionEvent(event="FACTOR_UPDATE", message="f", data={
                        "symbol": "MBS_30Y_60", "kind": "MBS", "day": 1,
                        "factor_before": 1.0, "factor_after": 0.9915}),
                    SessionEvent(event="COUPON", message="c", data={
                        "symbol": "MBS_30Y_60", "kind": "MBS", "per_bond": 7.25,
                        "paid": {"t": 72.5}})):
            raw = round_trip(msg)
            assert raw["data"] == json.loads(json.dumps(msg.data))


class TestCommandAck:
    def test_round_trip(self):
        msg = CommandAck(command="open_session", ok=False,
                         detail="session already open — nothing to do")
        round_trip(msg)

    def test_defaults_and_discriminator(self):
        msg = CommandAck(command="set_week")
        assert msg.type == "command_ack"
        assert msg.ok is True
        assert msg.detail == ""


class TestErrorMsg:
    def test_round_trip(self):
        msg = ErrorMsg(code="INSUFFICIENT_FUNDS", message="Not enough cash to place order")
        round_trip(msg)

    def test_type_discriminator(self):
        msg = ErrorMsg(code="E", message="m")
        assert msg.type == "error"

    def test_missing_code(self):
        with pytest.raises(ValidationError):
            ErrorMsg(message="oops")

    def test_missing_message(self):
        with pytest.raises(ValidationError):
            ErrorMsg(code="X")


# ---------------------------------------------------------------------------
# Plugin types: round-trip tests
# ---------------------------------------------------------------------------

class TestSignal:
    def test_round_trip_with_confidence(self):
        msg = Signal(
            symbol="NVDA", side="buy", quantity=10,
            price=450.0, confidence=0.85,
        )
        round_trip(msg)

    def test_round_trip_default_confidence(self):
        msg = Signal(symbol="SPY", side="sell", quantity=5, price=440.0)
        raw = round_trip(msg)
        assert raw["confidence"] == 1.0

    def test_type_discriminator(self):
        msg = Signal(symbol="X", side="buy", quantity=1, price=1.0)
        assert msg.type == "signal"

    def test_invalid_side(self):
        with pytest.raises(ValidationError):
            Signal(symbol="X", side="hold", quantity=1, price=1.0)


class TestShockResult:
    def test_round_trip(self):
        msg = ShockResult(
            prices={"AAPL": 130.0, "TSLA": 180.0},
            message="Flash crash: equity selloff",
            affected=["AAPL", "TSLA"],
        )
        round_trip(msg)

    def test_type_discriminator(self):
        msg = ShockResult(prices={}, message="ok", affected=[])
        assert msg.type == "shock_result"

    def test_empty_affected(self):
        msg = ShockResult(prices={"BTC": 28000.0}, message="m", affected=[])
        raw = round_trip(msg)
        assert raw["affected"] == []


class TestSecurityDef:
    def test_round_trip(self):
        msg = SecurityDef(
            id="AAPL", name="Apple Inc.", asset_type="equity",
            base_price=150.0, color="#A2AAAD",
        )
        round_trip(msg)

    def test_type_discriminator(self):
        msg = SecurityDef(
            id="X", name="X", asset_type="equity",
            base_price=1.0, color="#fff",
        )
        assert msg.type == "security_def"

    def test_missing_asset_type(self):
        with pytest.raises(ValidationError):
            SecurityDef(id="X", name="X", base_price=1.0, color="#fff")

    def test_instrument_defaults_to_none(self):
        msg = SecurityDef(id="X", name="X", asset_type="equity",
                          base_price=1.0, color="#fff")
        assert msg.instrument is None
        assert round_trip(msg)["instrument"] is None

    def test_instrument_round_trip(self):
        from plugins.instruments.spec import InstrumentSpec, future_spec
        spec = future_spec("ARENA10", "ARENA-10", underlying="ARENA10_INDEX",
                           multiplier=1.0, tick_size=0.01)
        msg = SecurityDef(id="ARENA10", name="ARENA-10", asset_type="future",
                          base_price=290.0, color="#facc15",
                          instrument=spec.to_dict())
        raw = round_trip(msg)
        assert InstrumentSpec.from_dict(raw["instrument"]) == spec


# ---------------------------------------------------------------------------
# parse_message dispatch tests
# ---------------------------------------------------------------------------

class TestParseMessage:
    def _raw(self, model_instance):
        return json.loads(model_instance.model_dump_json())

    def test_dispatch_handshake(self):
        msg = Handshake(team_id="t", role="trader", level=1)
        parsed = parse_message(self._raw(msg))
        assert isinstance(parsed, Handshake)

    def test_dispatch_place_order(self):
        msg = PlaceOrder(
            team_id="t", symbol="X", side="buy",
            order_type="limit", price=1.0, quantity=1,
        )
        parsed = parse_message(self._raw(msg))
        assert isinstance(parsed, PlaceOrder)

    def test_dispatch_cancel_order(self):
        msg = CancelOrder(team_id="t", order_id="o", symbol="X")
        parsed = parse_message(self._raw(msg))
        assert isinstance(parsed, CancelOrder)

    def test_dispatch_order_ack(self):
        msg = OrderAck(
            order_id="o", team_id="t", symbol="X",
            side="buy", price=1.0, quantity=1,
        )
        parsed = parse_message(self._raw(msg))
        assert isinstance(parsed, OrderAck)

    def test_dispatch_trade_execution(self):
        msg = TradeExecution(
            trade_id="t", symbol="X", price=1.0, quantity=1,
            buyer_id="b", seller_id="s", aggressor="buy", fee=0.0,
        )
        parsed = parse_message(self._raw(msg))
        assert isinstance(parsed, TradeExecution)

    def test_dispatch_book_snapshot(self):
        msg = BookSnapshot(
            symbol="X", bids=[], asks=[], mid_price=1.0, spread=0.0,
        )
        parsed = parse_message(self._raw(msg))
        assert isinstance(parsed, BookSnapshot)

    def test_dispatch_portfolio_update(self):
        msg = PortfolioUpdate(
            team_id="t", cash=0.0, positions={},
            realized_pnl=0.0, unrealized_pnl=0.0,
            total_fees_paid=0.0, net_worth=0.0,
        )
        parsed = parse_message(self._raw(msg))
        assert isinstance(parsed, PortfolioUpdate)

    def test_dispatch_leaderboard(self):
        msg = Leaderboard(traders=[], brokers=[], exchange_fees=0.0, tick=0)
        parsed = parse_message(self._raw(msg))
        assert isinstance(parsed, Leaderboard)

    def test_dispatch_session_event(self):
        msg = SessionEvent(event="E", message="m")
        parsed = parse_message(self._raw(msg))
        assert isinstance(parsed, SessionEvent)

    def test_dispatch_error_msg(self):
        msg = ErrorMsg(code="X", message="m")
        parsed = parse_message(self._raw(msg))
        assert isinstance(parsed, ErrorMsg)

    def test_dispatch_signal(self):
        msg = Signal(symbol="X", side="buy", quantity=1, price=1.0)
        parsed = parse_message(self._raw(msg))
        assert isinstance(parsed, Signal)

    def test_dispatch_shock_result(self):
        msg = ShockResult(prices={}, message="m", affected=[])
        parsed = parse_message(self._raw(msg))
        assert isinstance(parsed, ShockResult)

    def test_dispatch_security_def(self):
        msg = SecurityDef(
            id="X", name="X", asset_type="equity",
            base_price=1.0, color="#fff",
        )
        parsed = parse_message(self._raw(msg))
        assert isinstance(parsed, SecurityDef)

    def test_dispatch_preserves_values(self):
        msg = Handshake(team_id="alpha", role="broker", level=3)
        parsed = parse_message(self._raw(msg))
        assert parsed.team_id == "alpha"
        assert parsed.role == "broker"
        assert parsed.level == 3

    def test_unknown_type_raises_key_error(self):
        with pytest.raises(KeyError, match="Unknown message type"):
            parse_message({"type": "not_a_real_type", "foo": "bar"})

    def test_missing_type_raises_key_error(self):
        with pytest.raises(KeyError, match="missing required 'type'"):
            parse_message({"team_id": "t"})

    def test_bad_payload_raises_validation_error(self):
        with pytest.raises(ValidationError):
            parse_message({"type": "handshake", "role": "hacker", "level": 1})


# ---------------------------------------------------------------------------
# Multi-asset wire additions (M8 §8.7) and protocol-1 downgrade
# ---------------------------------------------------------------------------

from shared.messages import (  # noqa: E402
    PART2_FIELDS,
    downgrade,
    dump_json,
    has_part2_data,
    record_json,
)


def _portfolio(**extra):
    return PortfolioUpdate(team_id="t1", cash=10_000.0, positions={"ARENA10": 3},
                           realized_pnl=1.0, unrealized_pnl=2.0,
                           total_fees_paid=0.5, net_worth=10_003.0, **extra)


def _book(**extra):
    return BookSnapshot(symbol="ARENA10", bids=[[290.0, 5.0]], asks=[[290.5, 2.0]],
                        mid_price=290.25, spread=0.5, asset_type="future", **extra)


PART2_PORTFOLIO = dict(
    cash_by_ccy={"USD": 9_000.0, "EUR": 900.0},
    margin_used=120.0,
    greeks={"NVDA": {"delta": 0.5, "gamma": 0.01, "vega": 12.0, "theta": -3.0}},
    dv01=42.5,
    fx_exposure={"EUR": 990.0},
)


class TestProtocolField:
    def test_handshake_protocol_defaults_to_1(self):
        msg = Handshake(team_id="t", role="trader", level=1)
        assert msg.protocol == 1
        assert round_trip(msg)["protocol"] == 1

    def test_handshake_protocol_2_round_trip(self):
        msg = Handshake(team_id="t", role="trader", level=1, protocol=2)
        assert round_trip(msg)["protocol"] == 2

    def test_old_handshake_json_without_protocol_parses(self):
        msg = parse_message({"type": "handshake", "team_id": "t",
                             "role": "trader", "level": 1})
        assert msg.protocol == 1


class TestPart2Fields:
    def test_book_snapshot_instrument_mark_default_and_round_trip(self):
        assert _book().instrument_mark == {}
        raw = round_trip(_book(instrument_mark={"carry": 0.012, "dv01": 8.1}))
        assert raw["instrument_mark"] == {"carry": 0.012, "dv01": 8.1}

    def test_portfolio_part2_defaults(self):
        p = _portfolio()
        assert p.cash_by_ccy == {} and p.margin_used == 0.0
        assert p.greeks == {} and p.dv01 == 0.0 and p.fx_exposure == {}

    @pytest.mark.parametrize("field", sorted(PART2_PORTFOLIO))
    def test_portfolio_part2_field_round_trip(self, field):
        raw = round_trip(_portfolio(**{field: PART2_PORTFOLIO[field]}))
        assert raw[field] == PART2_PORTFOLIO[field]

    def test_portfolio_all_part2_fields_round_trip(self):
        round_trip(_portfolio(**PART2_PORTFOLIO))

    def test_default_factories_are_not_shared(self):
        a, b = _portfolio(), _portfolio()
        a.cash_by_ccy["USD"] = 1.0
        assert b.cash_by_ccy == {}


class TestDowngrade:
    def test_part2_registry(self):
        assert PART2_FIELDS[PortfolioUpdate] == {
            "cash_by_ccy", "margin_used", "greeks", "dv01", "fx_exposure",
            "pending_by_ccy",                                   # M16
            "cs01"}                                             # M21
        assert PART2_FIELDS[BookSnapshot] == {"instrument_mark", "region",
                                              "region_phase"}   # M14
        assert PART2_FIELDS[SecurityDef] == {"instrument"}
        assert PART2_FIELDS[Handshake] == {"protocol"}

    @pytest.mark.parametrize("msg", [
        _portfolio(**PART2_PORTFOLIO),
        _book(instrument_mark={"carry": 1.0}),
        SecurityDef(id="X", name="X", asset_type="equity", base_price=1.0,
                    color="#fff", instrument={"symbol": "X"}),
        Handshake(team_id="t", role="trader", level=1, protocol=2),
    ])
    def test_downgrade_strips_exactly_the_part2_keys(self, msg):
        full = msg.model_dump()
        down = downgrade(msg)
        # M16: pending_by_ccy is left out of every serialisation while empty;
        # M21: cs01 while 0.0.
        want = PART2_FIELDS[type(msg)] - ({"pending_by_ccy", "cs01"} - set(full))
        assert set(full) - set(down) == want
        assert {k: v for k, v in full.items()
                if k not in PART2_FIELDS[type(msg)]} == down

    def test_downgrade_leaves_other_classes_alone(self):
        msg = SessionEvent(event="EXPIRY", message="m",
                           data={"symbol": "X", "settlement_price": 1.0,
                                 "positions_closed": {}})
        assert downgrade(msg) == msg.model_dump()
        assert dump_json(msg, 1) == dump_json(msg, 2) == msg.model_dump_json()

    def test_v1_json_is_the_pre_m8_json(self):
        """What a protocol-1 bot receives: no new key, nothing reordered."""
        msg = _portfolio(**PART2_PORTFOLIO)
        v1 = json.loads(dump_json(msg, 1))
        assert list(v1) == [
            "type", "team_id", "cash", "positions", "realized_pnl",
            "unrealized_pnl", "total_fees_paid", "total_rebates_earned",
            "total_carry_paid", "liquidated", "net_worth", "gross_exposure",
            "leverage", "margin_ratio", "borrowed", "max_leverage"]
        assert list(json.loads(dump_json(_book(), 1))) == [
            "type", "symbol", "bids", "asks", "mid_price", "spread",
            "ref_price", "asset_type", "microprice", "obi"]
        # A v1 payload still parses (the Part II fields come back as defaults).
        assert PortfolioUpdate.model_validate(v1).margin_used == 0.0

    def test_v2_json_carries_everything(self):
        msg = _portfolio(**PART2_PORTFOLIO)
        assert PortfolioUpdate.model_validate_json(dump_json(msg, 2)) == msg

    def test_record_json_is_v1_until_a_part2_field_is_set(self):
        plain = _book()
        assert not has_part2_data(plain)
        assert record_json(plain) == dump_json(plain, 1)
        rich = _book(instrument_mark={"carry": 1.0})
        assert has_part2_data(rich)
        assert record_json(rich) == dump_json(rich, 2)
        assert not has_part2_data(SessionEvent(event="E", message="m"))


class TestRegionFields:
    """M14: BookSnapshot.region / region_phase (protocol 2, defaulted)."""

    def test_round_trip_and_v1_strip(self):
        b = _book(region="TOKYO", region_phase="preopen")
        assert parse_message(json.loads(b.model_dump_json())) == b
        assert has_part2_data(b)
        v1 = json.loads(dump_json(b, 1))
        assert "region" not in v1 and "region_phase" not in v1
        assert json.loads(dump_json(b, 2))["region_phase"] == "preopen"
        assert not has_part2_data(_book())


# ---------------------------------------------------------------------------
# M15 wire-gateway correlation fields (§15.2)
# ---------------------------------------------------------------------------

from shared.messages import WIRE_FIELDS  # noqa: E402

_WIRE_SAMPLES = [
    (PlaceOrder(team_id="t", symbol="AAPL", side="buy", order_type="limit",
                price=1.0, quantity=1), {"cl_ord_id": "c1"}),
    (CancelOrder(team_id="t", order_id="o", symbol="AAPL"), {"cl_ord_id": "c2"}),
    (OrderAck(order_id="o", team_id="t", symbol="AAPL", side="buy",
              price=1.0, quantity=1), {"cl_ord_id": "c3"}),
    (ErrorMsg(code="X", message="m"), {"cl_ord_id": "c4", "order_id": "o4"}),
    (TradeExecution(trade_id="tr", symbol="AAPL", price=1.0, quantity=1,
                    buyer_id="a", seller_id="b", aggressor="buy", fee=0.0),
     {"order_id": "o5"}),
]


class TestWireFields:
    @pytest.mark.parametrize("msg,extra", _WIRE_SAMPLES)
    def test_empty_fields_are_left_out_of_every_dump(self, msg, extra):
        for name in extra:
            assert getattr(msg, name) == ""
            assert name not in json.loads(msg.model_dump_json())
            assert name not in msg.model_dump()
            assert name not in json.loads(dump_json(msg, 2))

    @pytest.mark.parametrize("msg,extra", _WIRE_SAMPLES)
    def test_set_fields_round_trip(self, msg, extra):
        full = msg.model_copy(update=extra)
        raw = round_trip(full)
        for k, v in extra.items():
            assert raw[k] == v
        assert parse_message(raw) == full

    @pytest.mark.parametrize("msg,extra", _WIRE_SAMPLES)
    def test_protocol_1_never_sees_them(self, msg, extra):
        full = msg.model_copy(update=extra)
        assert dump_json(full, 1) == msg.model_dump_json()
        assert set(full.model_dump()) - set(downgrade(full)) == set(extra)
        # M27: TradeExecution's PART2 set also holds combo_id (PART4_FIELDS).
        assert (PART2_FIELDS[type(msg)] - WIRE_FIELDS[type(msg).__name__]
                <= {"combo_id"})
        assert WIRE_FIELDS[type(msg).__name__] <= PART2_FIELDS[type(msg)]

    def test_unset_fields_carry_no_part2_data(self):
        for msg, _ in _WIRE_SAMPLES:
            assert not has_part2_data(msg)
            assert record_json(msg) == msg.model_dump_json()


# ---------------------------------------------------------------------------
# Part III (M17 §17.7): Incorporate, FirmInstruction, FirmState, FirmEvent
# ---------------------------------------------------------------------------

from shared.messages import (  # noqa: E402
    PART3_MODELS,
    PART3_TYPES,
    PUBLIC_FIRM_EVENTS,
    FirmEvent,
    FirmInstruction,
    FirmState,
    Incorporate,
    is_part3,
)

_PART3_SAMPLES = [
    Incorporate(team="Rocket", firm_type="prop"),
    Incorporate(team="Rocket", firm_type="prop", firm_id="rocket_capital",
                seats=["rocket_broker"], params={"x": 1}, request_id="r1"),
    FirmInstruction(firm_id="rocket_capital", action="allocate",
                    params={"from": "treasury", "to": "rocket_trader1",
                            "amount": 1000.0, "ccy": "USD"}, request_id="r2"),
    FirmState(firm_id="rocket_capital", firm_type="prop", owners=["Rocket"],
              seats=["rocket_broker", "rocket_trader1"], tick=42),
    FirmState(firm_id="rocket_capital", firm_type="prop", owners=["Rocket"],
              seats=["rocket_broker"], tick=42, period=2, status="breach",
              assets={"seats": 300_000.0, "treasury": 5.0},
              liabilities={"seat_deficits": 0.0}, equity=300_005.0,
              aum=300_005.0, units=3000.0, nav_per_unit=100.0017,
              capital_ratio=0.25, capital_requirement=0.0,
              limits={"gross": {"used": 4.92e6, "limit": 5e6}},
              fees={"mgmt": 0.02}, extra={"journal": [{"kind": "transfer"}]}),
    FirmEvent(firm_id="rocket_capital", event="INCORPORATED", message="m"),
    FirmEvent(firm_id="rocket_capital", event="INSTRUCTION_RESULT", message="ok",
              data={"request_id": "r2", "ok": True, "detail": "ok"}),
]


class TestPart3Messages:
    @pytest.mark.parametrize("msg", _PART3_SAMPLES)
    def test_round_trip_and_dispatch(self, msg):
        raw = round_trip(msg)
        assert parse_message(raw) == msg

    def test_discriminators(self):
        assert Incorporate(team="t", firm_type="prop").type == "incorporate"
        assert FirmInstruction(firm_id="f", action="a").type == "firm_instruction"
        assert FirmEvent(firm_id="f", event="E", message="m").type == "firm_event"
        assert FirmState(firm_id="f", firm_type="p", owners=[], seats=[],
                         tick=0).type == "firm_state"

    def test_defaults(self):
        inc = Incorporate(team="Rocket", firm_type="prop")
        assert inc.firm_id == "" and inc.seats == [] and inc.params == {}
        st = FirmState(firm_id="f", firm_type="prop", owners=[], seats=[], tick=1)
        assert st.status == "active" and st.limits == {} and st.extra == {}

    def test_required_fields(self):
        with pytest.raises(ValidationError):
            Incorporate(firm_type="prop")
        with pytest.raises(ValidationError):
            FirmInstruction(action="allocate")
        with pytest.raises(ValidationError):
            FirmState(firm_id="f", firm_type="prop", owners=[], seats=[])

    def test_part3_registry(self):
        assert PART3_TYPES == {"firm_state", "firm_event"}
        assert PART3_MODELS == {FirmState, FirmEvent}
        assert is_part3(_PART3_SAMPLES[3]) and is_part3(_PART3_SAMPLES[5])
        assert not is_part3(_PART3_SAMPLES[0])
        assert not is_part3(SessionEvent(event="E", message="m"))
        assert {"INCORPORATED", "DISSOLVED", "DEFAULT", "RESOLUTION",
                "BANK_RUN", "EXIT"} == PUBLIC_FIRM_EVENTS

    def test_handshake_protocol_3_round_trip(self):
        msg = Handshake(team_id="t", role="trader", level=1, protocol=3)
        assert round_trip(msg)["protocol"] == 3

    def test_union_types_carry_the_new_classes(self):
        from typing import get_args
        from shared.messages import AnyClientMessage, AnyExchangeMessage
        client = get_args(get_args(AnyClientMessage)[0])
        exch = get_args(get_args(AnyExchangeMessage)[0])
        assert Incorporate in client and FirmInstruction in client
        assert FirmState in exch and FirmEvent in exch
# ── M16 §16.10: PortfolioUpdate.pending_by_ccy ─────────────────────────────

class TestPendingByCcy:
    def _msg(self, **kw):
        from shared.messages import PortfolioUpdate
        return PortfolioUpdate(team_id="t", cash=1.0, positions={},
                               realized_pnl=0.0, unrealized_pnl=0.0,
                               total_fees_paid=0.0, net_worth=1.0, **kw)

    def test_round_trip(self):
        msg = self._msg(pending_by_ccy={"BRL": -5500.0, "USD": 1000.0})
        raw = dump_json(msg, 2)
        assert json.loads(raw)["pending_by_ccy"] == {"BRL": -5500.0, "USD": 1000.0}
        assert parse_message(json.loads(raw)) == msg

    def test_stripped_for_protocol_1_and_absent_while_empty(self):
        msg = self._msg(pending_by_ccy={"BRL": -1.0})
        assert "pending_by_ccy" not in json.loads(dump_json(msg, 1))
        empty = self._msg()
        assert "pending_by_ccy" not in json.loads(dump_json(empty, 2))
        assert not has_part2_data(empty) or empty.cash_by_ccy == {}
        assert has_part2_data(msg)
        assert "pending_by_ccy" in json.loads(record_json(msg))


def test_ipo_subscribe_anchor_round_trip():
    """M20 §20.9: IPOSubscribe.anchor — defaulted, omitted while False."""
    import json as _json
    from shared.messages import IPOSubscribe, parse_message as _parse
    plain = IPOSubscribe(team_id="b", symbol="X", quantity=5)
    assert "anchor" not in _json.loads(plain.model_dump_json())
    msg = IPOSubscribe(team_id="b", symbol="X", quantity=5, anchor=True)
    assert _parse(_json.loads(msg.model_dump_json())) == msg


# ── M21 §IV.5: PortfolioUpdate.cs01 (PART4_FIELDS) ──────────────────────────

class TestCs01:
    def _msg(self, **kw):
        from shared.messages import PortfolioUpdate
        return PortfolioUpdate(team_id="t", cash=1.0, positions={},
                               realized_pnl=0.0, unrealized_pnl=0.0,
                               total_fees_paid=0.0, net_worth=1.0, **kw)

    def test_default_and_round_trip(self):
        assert self._msg().cs01 == 0.0
        msg = self._msg(cs01=-419.64)
        raw = dump_json(msg, 2)
        assert json.loads(raw)["cs01"] == -419.64
        assert parse_message(json.loads(raw)) == msg

    def test_stripped_for_protocol_1_and_absent_while_zero(self):
        msg = self._msg(cs01=41.96)
        assert "cs01" not in json.loads(dump_json(msg, 1))
        empty = self._msg()
        assert "cs01" not in json.loads(dump_json(empty, 2))
        assert "cs01" not in json.loads(record_json(empty))
        assert dump_json(empty, 2) == self._msg().model_dump_json()
        assert has_part2_data(msg)
        assert "cs01" in json.loads(record_json(msg))

    def test_part4_registry(self):
        from shared.messages import PART4_FIELDS, PortfolioUpdate
        assert PART4_FIELDS[PortfolioUpdate] == frozenset({"cs01"})
        assert set(PART4_FIELDS) <= {PortfolioUpdate, TradeExecution}   # + M27
        assert PART4_FIELDS[PortfolioUpdate] <= PART2_FIELDS[PortfolioUpdate]

    def test_pre_m21_json_is_unchanged(self):
        """With cs01 at its default the JSON keys are exactly the M16 ones."""
        keys = list(json.loads(dump_json(self._msg(), 2)))
        assert "cs01" not in keys and keys[-1] == "fx_exposure"


# ── M22 §IV.5 / §22.3: PrimaryOrder / PrimaryResult (protocol 4) ────────────

class TestPrimaryMessages:
    def test_primary_order_round_trip(self):
        from shared.messages import PrimaryOrder
        msg = PrimaryOrder(product="ARENA10_ETF", action="create", units=3,
                           request_id="r1")
        raw = json.loads(msg.model_dump_json())
        assert raw == {"type": "primary_order", "product": "ARENA10_ETF",
                       "action": "create", "units": 3, "amount": 0.0,
                       "request_id": "r1"}
        assert parse_message(raw) == msg

    def test_primary_order_defaults_and_actions(self):
        from pydantic import ValidationError as VE
        from shared.messages import PrimaryOrder
        m = PrimaryOrder(product="MMF", action="subscribe", amount=1e6)
        assert m.units == 0 and m.request_id == ""
        with pytest.raises(VE):
            PrimaryOrder(product="X", action="steal")

    def test_primary_result_round_trip(self):
        from shared.messages import PrimaryResult
        msg = PrimaryResult(request_id="r1", ok=True, product="ARENA10_ETF",
                            action="create", units=1, strike_tick=40,
                            nav=290.35, cash=-400.0,
                            delivered={"ARENA10_ETF": 1000, "AAPL": -100})
        raw = json.loads(msg.model_dump_json())
        assert raw["type"] == "primary_result" and raw["delivered"]["AAPL"] == -100
        assert parse_message(raw) == msg
        bad = PrimaryResult(ok=False, product="X", action="redeem",
                            detail="PRIMARY_FORBIDDEN")
        assert parse_message(json.loads(bad.model_dump_json())) == bad

    def test_part4_registry_types(self):
        from shared.messages import (PART3_MODELS, PART4_MODELS, PART4_TYPES,
                                     PrimaryOrder, PrimaryResult, is_part4)
        from shared.messages import ExerciseNotice
        assert PART4_TYPES == {"primary_result", "exercise_notice"}       # M25
        assert PART4_MODELS == {PrimaryResult, ExerciseNotice}
        assert is_part4(PrimaryResult(ok=True, product="X", action="create"))
        assert not is_part4(PrimaryOrder(product="X", action="create"))
        assert not PART4_MODELS & PART3_MODELS

    def test_protocol_3_never_receives_primary_result(self, tmp_path, monkeypatch):
        import asyncio
        import exchange.config as config
        from exchange.server import ExchangeServer
        from shared.messages import PrimaryResult
        monkeypatch.setattr(config, "RECORD_SESSIONS", False)

        class WS:
            def __init__(self):
                self.sent = []

            async def send(self, data):
                self.sent.append(data)

        srv = ExchangeServer()
        socks = {}
        for bot, proto in (("p1", 1), ("p2", 2), ("p3", 3), ("p4", 4)):
            ws = WS()
            srv.clients[bot] = ws
            srv.ws_to_team[ws] = bot
            srv.protocol[bot] = proto
            socks[bot] = ws
        res = PrimaryResult(ok=True, product="ARENA10_ETF", action="create")
        for ws in socks.values():
            asyncio.run(srv._send(ws, res))
        asyncio.run(srv._broadcast(res))
        for bot in ("p1", "p2", "p3"):
            assert socks[bot].sent == []
        assert [json.loads(x)["type"] for x in socks["p4"].sent] == [
            "primary_result", "primary_result"]


# ── M25 §IV.5 / §25.8: ExerciseRequest / ExerciseNotice (protocol 4) ─────────

class TestExerciseMessages:
    def test_exercise_request_round_trip(self):
        from shared.messages import ExerciseRequest
        msg = ExerciseRequest(symbol="CB_TSLA_3Y", quantity=5, request_id="c1")
        raw = json.loads(msg.model_dump_json())
        assert raw == {"type": "exercise_request", "symbol": "CB_TSLA_3Y",
                       "quantity": 5, "request_id": "c1"}
        assert parse_message(raw) == msg
        assert ExerciseRequest(symbol="X", quantity=1).request_id == ""

    def test_exercise_notice_round_trip(self):
        from shared.messages import ExerciseNotice
        msg = ExerciseNotice(symbol="CB_TSLA_3Y", kind="converted", quantity=5,
                             strike=392.0, deliveries={"CB_TSLA_3Y": -5, "TSLA": 12},
                             cash=301.23, request_id="c1", detail="voluntary")
        raw = json.loads(msg.model_dump_json())
        assert raw["type"] == "exercise_notice" and raw["deliveries"]["TSLA"] == 12
        assert parse_message(raw) == msg
        rej = ExerciseNotice(symbol="CB_TSLA_3Y", kind="rejected",
                             detail="CONVERSION_DISABLED")
        assert parse_message(json.loads(rej.model_dump_json())) == rej

    def test_exercise_notice_kind_is_closed(self):
        from pydantic import ValidationError as VE
        from shared.messages import ExerciseNotice
        with pytest.raises(VE):
            ExerciseNotice(symbol="X", kind="lapsed")

    def test_exercise_notice_is_part4_and_request_is_not(self):
        from shared.messages import ExerciseNotice, ExerciseRequest, is_part4
        assert is_part4(ExerciseNotice(symbol="X", kind="converted"))
        assert not is_part4(ExerciseRequest(symbol="X", quantity=1))

    def test_protocol_3_never_receives_exercise_notice(self, monkeypatch):
        import asyncio
        import exchange.config as config
        from exchange.server import ExchangeServer
        from shared.messages import ExerciseNotice
        monkeypatch.setattr(config, "RECORD_SESSIONS", False)

        class WS:
            def __init__(self):
                self.sent = []

            async def send(self, data):
                self.sent.append(data)

        srv = ExchangeServer()
        socks = {}
        for bot, proto in (("p1", 1), ("p2", 2), ("p3", 3), ("p4", 4)):
            ws = WS()
            srv.clients[bot] = ws
            srv.ws_to_team[ws] = bot
            srv.protocol[bot] = proto
            socks[bot] = ws
        note = ExerciseNotice(symbol="CB_NVDA_2Y", kind="converted", quantity=1)
        for ws in socks.values():
            asyncio.run(srv._send(ws, note))
        asyncio.run(srv._broadcast(note))
        for bot in ("p1", "p2", "p3"):
            assert socks[bot].sent == []
        assert [json.loads(x)["type"] for x in socks["p4"].sent] == [
            "exercise_notice", "exercise_notice"]


# ── M27 §IV.5 / §27.9: TradeExecution.combo_id (PART4_FIELDS, protocol 4) ──

class TestComboId:
    def _fill(self, **kw):
        return TradeExecution(trade_id="t1:0", symbol="CL1", price=70.12,
                              quantity=5, buyer_id="a", seller_id="b",
                              aggressor="buy", fee=0.0, **kw)

    def test_default_is_left_out_of_every_dump(self):
        msg = self._fill()
        assert msg.combo_id == ""
        for proto in (1, 2, 3, 4):
            assert "combo_id" not in json.loads(dump_json(msg, proto))
        assert "combo_id" not in json.loads(record_json(msg))
        assert dump_json(msg, 4) == msg.model_dump_json()

    def test_round_trip(self):
        msg = self._fill(combo_id="cmb-1", order_id="o1")
        raw = json.loads(dump_json(msg, 4))
        assert raw["combo_id"] == "cmb-1" and raw["order_id"] == "o1"
        assert parse_message(raw) == msg

    def test_stripped_below_protocol_4(self):
        msg = self._fill(combo_id="cmb-1", order_id="o1")
        assert "combo_id" not in json.loads(dump_json(msg, 1))
        for proto in (2, 3):
            raw = json.loads(dump_json(msg, proto))
            assert "combo_id" not in raw and raw["order_id"] == "o1"
        assert "combo_id" not in downgrade(msg)

    def test_registries(self):
        from shared.messages import PART4_FIELDS, PROTOCOL4_ONLY_FIELDS
        assert PART4_FIELDS[TradeExecution] == frozenset({"combo_id"})
        assert PROTOCOL4_ONLY_FIELDS[TradeExecution] == frozenset({"combo_id"})
        assert PART4_FIELDS[TradeExecution] <= PART2_FIELDS[TradeExecution]

    def test_pre_m27_json_is_unchanged(self):
        keys = list(json.loads(self._fill().model_dump_json()))
        assert keys[-1] == "taker_id" and "combo_id" not in keys
