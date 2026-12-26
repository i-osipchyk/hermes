"""Pepperstone CFD DataSource via the cTrader Open API (Spotware).

Two cTrader-specific quirks are handled here (see ADR-0006):

1. **Timestamps aren't midnight-anchored.** cTrader/Pepperstone treats the trading
   day as rolling at 17:00 New York, so its native 4h/1d bars don't line up with a
   midnight-anchored view (or with how TradingView draws them). We therefore build
   the CFD Instrument with a ``day_anchor`` of 17:00 America/New_York, and — crucially
   — **rebuild every timeframe above 1h from 1h bars** using Hermes's own bucketing,
   never trusting cTrader's native higher-timeframe bars.

2. **Optional whole-hour offset.** If the raw bar timestamps still look shifted for a
   given account/symbol, ``bar_utc_offset_minutes`` corrects them to true UTC.

Credentials need no arguments. The client id, secret and access token are the account's
**one shared pair** in AWS SSM (``/platform/shared/ctrader-*``), which only the platform's
refresher writes; they're re-read every ``_SHARED_TTL_S`` so a refresh is picked up without a
restart. Explicit arguments win over SSM, and the ``CTRADER_*`` env vars are the fallback when
SSM is off (``HERMES_CTRADER_SHARED_PATH=""``) or unreachable. ``CTRADER_ACCOUNT_ID`` stays in
the environment: the account is per project, the token is not. Never copy the token into
``.env``: a refresh kills the copy (``~/dev/trading/platform/docs/conventions.md`` § cTrader tokens).

The transport is the Spotware Open API (Protobuf over TLS, via the ``ctrader-open-api``
Twisted client). ``_CTraderConnection`` bridges that async, callback-driven client behind
a plain blocking call so ``history()`` can stay a normal synchronous method; it requires
credentials and live network, so it is not exercised in tests. The pure
decode/normalise/paginate/resample logic *is* tested.
"""

from __future__ import annotations

import logging
import os
import threading
import time as time_mod
from datetime import UTC, datetime, time
from queue import Queue
from zoneinfo import ZoneInfo

from ...core import Bar, Cfd, Instrument, SessionCalendar, Symbol, Timeframe
from ..aggregation import MultiTimeframeView
from ..cache import BarCache, checked_through, complete_bars
from ..source import DataSource

_H1 = Timeframe.parse("1h")
_PRICE_SCALE = 1e5  # cTrader trendbar prices are integers scaled by 10^5
# Hermes Timeframe -> cTrader trendbar period name (only <= 1h is fetched natively).
_PERIOD = {"1m": "M1", "5m": "M5", "15m": "M15", "30m": "M30", "1h": "H1", "1d": "D1", "1w": "W1"}
_MAX_TRENDBARS_PER_REQUEST = 1000  # Spotware Open API page size cap

# Forex/CFD trading week: opens Sunday 17:00 NY, closes Friday 17:00 NY.
_CFD_SESSION = SessionCalendar(
    timezone=ZoneInfo("America/New_York"),
    open_time=None,                 # continuous within trading days
    close_time=None,
    weekdays=(0, 1, 2, 3, 4, 6),    # Mon-Fri + Sunday evening open
    day_anchor=time(17, 0),         # 17:00 NY day rollover (aligns 4h/1d)
)

# The constructor's tick_size/lot_size default to FX conventions (0.00001 pip,
# 100_000-unit standard lot), which are wrong for other asset classes on the same
# account -- an index CFD isn't quoted or sized like a forex pair. Confirmed
# live against a Pepperstone cTrader account via ProtoOASymbolByIdReq
# (digits=1 -> tick_size=0.1, lotSize=100 for both): index CFDs price to one
# decimal and size in lots of 100 units, not FX pip/100k-lot conventions.
# With credentials, get_instrument reads digits/lotSize/stepVolume from the broker
# (ProtoOASymbolByIdReq) for every symbol; this table is only the OFFLINE fallback
# (ticker -> (tick_size, lot_size, volume_step)) used when no credentials are set.
# volume_step is the minimum ORDER SIZE increment in lots and is unrelated to
# tick_size (the price increment) -- Pepperstone's index CFDs trade in 0.01 lots
# while pricing to 0.1, and FX trades in 0.01 lots while pricing to 0.00001.
_DEFAULT_VOLUME_STEP = 0.01
_SYMBOL_SPECS: dict[str, tuple[float, float, float]] = {
    "US500": (0.1, 100.0, 0.01),
    "NAS100": (0.1, 100.0, 0.01),
}


def spec_from_proto(digits: int, lot_size: int, step_volume: int) -> tuple[float, float, float]:
    """Decode a ProtoOASymbol's ``(digits, lotSize, stepVolume)`` into Hermes'
    ``(tick_size, lot_size, volume_step)``.

    ``lotSize`` and ``stepVolume`` are in cents of a unit on the wire, so a 100k-unit
    FX lot is 10_000_000. ``volume_step`` is expressed in lots (step / lotSize).
    """
    return 10.0 ** -digits, lot_size / 100, step_volume / lot_size


def trendbar_to_bar(
    low: int,
    delta_open: int,
    delta_high: int,
    delta_close: int,
    volume: float,
    ts_minutes: int,
    timeframe: Timeframe,
    *,
    offset_minutes: int = 0,
    scale: float = _PRICE_SCALE,
) -> Bar:
    """Decode a cTrader ProtoOATrendbar into a normalized, UTC-correct ``Bar``.

    cTrader encodes a bar as ``low`` plus unsigned deltas; ``ts_minutes`` is minutes
    since the Unix epoch. ``offset_minutes`` is subtracted to correct any residual
    non-UTC shift.
    """
    epoch = (ts_minutes - offset_minutes) * 60
    return Bar(
        datetime.fromtimestamp(epoch, tz=UTC),
        timeframe,
        (low + delta_open) / scale,
        (low + delta_high) / scale,
        low / scale,
        (low + delta_close) / scale,
        float(volume),
    )


def resample_from_hourly(
    bars_1h: list[Bar], instrument: Instrument, target: Timeframe
) -> list[Bar]:
    """Build closed ``target`` bars from 1h bars using Hermes's own bucketing, so
    higher-TF alignment is under our control (not cTrader's)."""
    view = MultiTimeframeView(instrument, _H1, [target])
    for b in bars_1h:
        view.push(b)
    return view[target].closed()


def prev_page_end(
    page: list[dict], from_ms: int, period_seconds: int
) -> int | None:
    """Return the next ``toTimestamp`` (ms) for backward pagination, or ``None`` when done.

    The cTrader API returns up to ``count`` bars whose timestamps fall in
    [fromTimestamp, toTimestamp], filling from ``toTimestamp`` backward.  To
    fetch the next older chunk, step ``toTimestamp`` to just before the earliest
    bar in the current page.

    Stop conditions:
    - Empty page: no data exists in the current window → done.
    - ``next_end <= from_ms``: the beginning of the requested range is reached.

    Note: a short (but non-empty) page does *not* mean there is no earlier data —
    the API may return fewer bars than ``count`` due to calendar gaps while older
    bars still exist.  Only an empty page reliably signals exhaustion.

    Pure so the pagination logic is tested without a live connection.
    """
    if not page:
        return None
    first_ts_ms = min(tb["utcTimestampInMinutes"] for tb in page) * 60_000
    next_end = first_ts_ms - period_seconds * 1000
    if next_end <= from_ms:
        return None
    return next_end


def _ms(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def _int_env(name: str) -> int | None:
    raw = os.environ.get(name)
    return int(raw) if raw else None


log = logging.getLogger(__name__)

# How long a read of the shared pair is trusted. Short, because after the platform
# refreshes the token the old one stops working.
_SHARED_TTL_S = 60.0
_shared_cache: dict[str, tuple[float, dict[str, str]]] = {}
_shared_lock = threading.Lock()


def _fetch_shared(path: str) -> dict[str, str]:
    """``{"client-id": ..., "client-secret": ..., "access-token": ...}`` from SSM under ``path``."""
    import boto3

    ssm = boto3.client("ssm", region_name=os.environ.get("AWS_REGION", "eu-west-1"))
    names = [f"{path}/ctrader-{k}" for k in ("client-id", "client-secret", "access-token")]
    res = ssm.get_parameters(Names=names, WithDecryption=True)
    return {p["Name"].rsplit("/ctrader-", 1)[1]: p["Value"] for p in res["Parameters"]}


def shared_credentials() -> dict[str, str]:
    """The shared cTrader pair, cached for ``_SHARED_TTL_S``; ``{}`` when off or unreachable."""
    path = os.environ.get("HERMES_CTRADER_SHARED_PATH", "/platform/shared").rstrip("/")
    if not path:
        return {}
    with _shared_lock:
        hit = _shared_cache.get(path)
        if hit is not None and time_mod.monotonic() - hit[0] < _SHARED_TTL_S:
            return hit[1]
        try:
            values = _fetch_shared(path)
        except Exception as exc:  # no boto3, no AWS credentials, no network
            log.warning("cTrader: can't read %s/ctrader-* from SSM (%s); using CTRADER_* env", path, exc)
            values = {}
        _shared_cache[path] = (time_mod.monotonic(), values)
        return values


class _CTraderConnection:
    """One authenticated cTrader session per (client_id, access_token, account_id, host),
    reused across requests and ``CTraderSource`` instances — the TLS handshake plus
    app/account auth handshake is expensive, and the Open API expects a long-lived
    connection rather than one per request.

    This is the sole networked piece of :class:`CTraderSource`: it bridges the
    ``ctrader-open-api`` Twisted client (an async, callback/Deferred-driven library)
    behind plain blocking calls, running the reactor on a dedicated background thread
    so ``history()`` can stay a normal synchronous method. Requires live credentials +
    network, so it is not exercised in tests — see module docstring.
    """

    _instances: dict[tuple, _CTraderConnection] = {}
    _registry_lock = threading.Lock()
    _reactor = None
    _reactor_thread: threading.Thread | None = None
    _reactor_lock = threading.Lock()

    def __init__(
        self, client_id: str, client_secret: str, access_token: str, account_id: int, host: str
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._access_token = access_token
        self._account_id = account_id
        self._host = host
        self._client = None
        self._symbol_ids: dict[str, int] = {}
        self._setup_lock = threading.Lock()

    @classmethod
    def get(
        cls, client_id: str, client_secret: str, access_token: str, account_id: int, host: str
    ) -> _CTraderConnection:
        key = (client_id, access_token, account_id, host)
        with cls._registry_lock:
            conn = cls._instances.get(key)
            if conn is None:
                conn = cls(client_id, client_secret, access_token, account_id, host)
                cls._instances[key] = conn
        return conn

    @classmethod
    def _get_reactor(cls):
        with cls._reactor_lock:
            if cls._reactor_thread is None:
                from twisted.internet import reactor

                cls._reactor = reactor
                cls._reactor_thread = threading.Thread(
                    target=reactor.run, kwargs={"installSignalHandlers": False}, daemon=True
                )
                cls._reactor_thread.start()
        return cls._reactor

    def _call(self, make_deferred, timeout: float = 30):
        """Run ``make_deferred()`` on the reactor thread and block for its result.
        ``make_deferred`` must perform the actual Twisted call when invoked — that's
        what makes it safe to hand to ``callFromThread``."""
        reactor = self._get_reactor()
        result: Queue = Queue(maxsize=1)

        def _start():
            from ctrader_open_api import Protobuf

            def _on_response(r):
                try:
                    msg = Protobuf.extract(r)
                    if type(msg).__name__ in ("ProtoOAErrorRes", "ProtoErrorRes"):
                        result.put(("err", RuntimeError(
                            f"cTrader API error {msg.errorCode}: {msg.description}"
                        )))
                    else:
                        result.put(("ok", msg))
                except Exception as exc:
                    result.put(("err", exc))

            d = make_deferred()
            d.addCallback(_on_response)
            d.addErrback(lambda f: result.put(("err", f.value)))

        reactor.callFromThread(_start)
        status, value = result.get(timeout=timeout)
        if status == "err":
            raise RuntimeError(f"cTrader request failed: {value}") from value
        return value

    def _ensure_authed(self) -> None:
        with self._setup_lock:
            if self._client is not None:
                return
            from ctrader_open_api import Client, EndPoints, TcpProtocol

            host = (
                EndPoints.PROTOBUF_LIVE_HOST
                if self._host == "live"
                else EndPoints.PROTOBUF_DEMO_HOST
            )
            client = Client(host, EndPoints.PROTOBUF_PORT, TcpProtocol)
            connected = threading.Event()
            client.setConnectedCallback(lambda _c: connected.set())
            reactor = self._get_reactor()
            reactor.callFromThread(client.startService)
            if not connected.wait(timeout=15):
                raise TimeoutError("cTrader: TLS connection to the Open API timed out")
            self._client = client
            self._call(
                lambda: client.send(
                    "ProtoOAApplicationAuthReq",
                    clientId=self._client_id,
                    clientSecret=self._client_secret,
                )
            )
            self._call(
                lambda: client.send(
                    "ProtoOAAccountAuthReq",
                    ctidTraderAccountId=self._account_id,
                    accessToken=self._access_token,
                )
            )

    def symbol_id(self, ticker: str) -> int:
        self._ensure_authed()
        if ticker not in self._symbol_ids:
            res = self._call(
                lambda: self._client.send(
                    "ProtoOASymbolsListReq", ctidTraderAccountId=self._account_id
                )
            )
            self._symbol_ids.update({s.symbolName: s.symbolId for s in res.symbol})
            if ticker not in self._symbol_ids:
                raise ValueError(f"cTrader: unknown symbol {ticker!r} on account {self._account_id}")
        return self._symbol_ids[ticker]

    def symbol_spec(self, ticker: str) -> tuple[int, int, int]:
        """Raw ``(digits, lotSize, stepVolume)`` for ``ticker`` from ProtoOASymbolByIdReq."""
        symbol_id = self.symbol_id(ticker)
        res = self._call(
            lambda: self._client.send(
                "ProtoOASymbolByIdReq",
                ctidTraderAccountId=self._account_id,
                symbolId=[symbol_id],
            )
        )
        s = res.symbol[0]
        return s.digits, s.lotSize, s.stepVolume

    def trendbars(self, symbol_id: int, period: str, from_ms: int, to_ms: int, count: int) -> list:
        self._ensure_authed()
        from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOATrendbarPeriod

        res = self._call(
            lambda: self._client.send(
                "ProtoOAGetTrendbarsReq",
                ctidTraderAccountId=self._account_id,
                symbolId=symbol_id,
                period=ProtoOATrendbarPeriod.Value(period),
                fromTimestamp=from_ms,
                toTimestamp=to_ms,
                count=count,
            )
        )
        return list(res.trendbar)


class CTraderSource(DataSource):
    name = "ctrader"

    def __init__(
        self,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        access_token: str | None = None,
        account_id: int | None = None,
        host: str = "live",                 # "live" or "demo"
        cache: BarCache | None = None,
        session: SessionCalendar = _CFD_SESSION,
        bar_utc_offset_minutes: int = 0,
        tick_size: float = 0.00001,
        lot_size: float = 100_000.0,
        leverage: float = 30.0,
        volume_step: float = _DEFAULT_VOLUME_STEP,
    ) -> None:
        # Explicit args win; otherwise the shared SSM pair, then the environment
        # (resolved on each access, see the properties below).
        self._client_id = client_id
        self._client_secret = client_secret
        self._access_token = access_token
        self.account_id = account_id if account_id is not None else _int_env("CTRADER_ACCOUNT_ID")
        self.host = host
        self.cache = cache or BarCache()
        self.session = session
        self.bar_utc_offset_minutes = bar_utc_offset_minutes
        self.tick_size = tick_size
        self.lot_size = lot_size
        self.leverage = leverage
        self.volume_step = volume_step
        self._broker_specs: dict[str, tuple[float, float, float]] = {}

    def _credential(self, explicit: str | None, key: str) -> str | None:
        return explicit or shared_credentials().get(key) or os.environ.get(
            "CTRADER_" + key.upper().replace("-", "_")
        )

    @property
    def client_id(self) -> str | None:
        return self._credential(self._client_id, "client-id")

    @property
    def client_secret(self) -> str | None:
        return self._credential(self._client_secret, "client-secret")

    @property
    def access_token(self) -> str | None:
        return self._credential(self._access_token, "access-token")

    def get_instrument(self, symbol: Symbol) -> Cfd:
        tick_size, lot_size, volume_step = _SYMBOL_SPECS.get(
            symbol.ticker, (self.tick_size, self.lot_size, self.volume_step)
        )
        if self._has_credentials():
            if symbol.ticker not in self._broker_specs:
                self._broker_specs[symbol.ticker] = spec_from_proto(
                    *self._connection().symbol_spec(symbol.ticker)
                )
            tick_size, lot_size, volume_step = self._broker_specs[symbol.ticker]
        return Cfd(
            symbol,
            session=self.session,
            tick_size=tick_size,
            lot_size=lot_size,
            leverage=self.leverage,
            volume_step=volume_step,
        )

    def history(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        for gap_start, gap_end in self.cache.missing_ranges(instrument, timeframe, start, end):
            if str(timeframe) in _PERIOD:
                # Use native cTrader bars when a direct mapping exists (includes
                # D1/W1 which have much deeper history than H1).  For D1/W1 the
                # 17:00 NY day_anchor on the Instrument's session calendar corrects
                # any residual timestamp offset at display/bucketing time.
                fetched = self._fetch_native(instrument, timeframe, gap_start, gap_end)
            else:
                # No native mapping (e.g. 4h): rebuild from 1h (see ADR-0006).
                hourly = self._fetch_native(instrument, _H1, gap_start, gap_end)
                # resample_from_hourly returns only SEALED buckets, so the trailing
                # partial bucket of every gap is absent -- mark_checked must not
                # claim it or it is never fetched again (see checked_through).
                fetched = resample_from_hourly(hourly, instrument, timeframe)
            fetched = complete_bars(fetched, timeframe)
            self.cache.write(instrument, timeframe, fetched)
            self.cache.mark_checked(
                instrument, timeframe, gap_start,
                checked_through(fetched, timeframe, gap_start, gap_end),
            )
        return self.cache.read(instrument, timeframe, start, end)

    def supported_timeframes(self) -> set[Timeframe]:
        # Native <= 1h; everything above is synthesised from 1h, so effectively any
        # integer-multiple-of-1h timeframe is available.
        return {Timeframe.parse(t) for t in ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w")}

    # --- network (requires credentials; not exercised in tests) ----------------

    def _fetch_native(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        period = _PERIOD.get(str(timeframe))
        if period is None:
            raise ValueError(f"cTrader native fetch: no period mapping for {timeframe}")
        raw = self._request_trendbars(
            instrument.symbol.ticker, period, timeframe.seconds, start, end
        )
        return [
            trendbar_to_bar(
                low=tb["low"],
                delta_open=tb["deltaOpen"],
                delta_high=tb["deltaHigh"],
                delta_close=tb["deltaClose"],
                volume=tb["volume"],
                ts_minutes=tb["utcTimestampInMinutes"],
                timeframe=timeframe,
                offset_minutes=self.bar_utc_offset_minutes,
            )
            for tb in raw
        ]

    def _request_trendbars(
        self, ticker: str, period: str, period_seconds: int, start: datetime, end: datetime
    ) -> list[dict]:
        """Call the Spotware Open API for trendbars, paginating backward until the
        full [start, end] window is covered.  Returns dicts with the raw
        ProtoOATrendbar fields sorted ascending by time.  Requires credentials +
        live network; not exercised in tests — see module docstring.

        The cTrader API fills each request from ``toTimestamp`` backward (returning
        the most recent ``count`` bars in the window), so we page by decrementing
        ``toTimestamp`` to just before the earliest bar of each page.
        """
        conn = self._connection()
        symbol_id = conn.symbol_id(ticker)
        from_ms = _ms(start)
        to_ms: int | None = _ms(end)
        out: list[dict] = []
        while to_ms is not None:
            page = [
                {
                    "low": tb.low,
                    "deltaOpen": tb.deltaOpen,
                    "deltaHigh": tb.deltaHigh,
                    "deltaClose": tb.deltaClose,
                    "volume": tb.volume,
                    "utcTimestampInMinutes": tb.utcTimestampInMinutes,
                }
                for tb in conn.trendbars(symbol_id, period, from_ms, to_ms, _MAX_TRENDBARS_PER_REQUEST)
            ]
            out.extend(page)
            to_ms = prev_page_end(page, from_ms, period_seconds)
        out.sort(key=lambda tb: tb["utcTimestampInMinutes"])
        return out

    def _has_credentials(self) -> bool:
        return all((self.client_id, self.client_secret, self.access_token, self.account_id))

    def _connection(self) -> _CTraderConnection:
        if not self._has_credentials():
            raise RuntimeError(
                "CTraderSource requires client_id, client_secret, access_token, account_id "
                "(pass explicitly; the first three come from SSM /platform/shared/ctrader-* "
                "with AWS credentials, or CTRADER_* env; set CTRADER_ACCOUNT_ID)."
            )
        try:
            import ctrader_open_api  # noqa: F401
        except ImportError as e:  # pragma: no cover
            raise ImportError(
                "CTraderSource needs 'ctrader-open-api'. pip install 'hermes[pepperstone]'."
            ) from e
        # The connection pool is keyed on the token, so a refreshed one opens a new session.
        return _CTraderConnection.get(
            self.client_id, self.client_secret, self.access_token, self.account_id, self.host
        )


# Pepperstone is accessed through cTrader — expose under the broker name too.
class PepperstoneSource(CTraderSource):
    name = "pepperstone"
