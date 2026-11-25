"""The strategy is built and set up before it is called `coded`: a file that does not import, has
no factory, shares one Strategy between calls, has no base timeframe, or declares more
parameters than the spec named is caught while the Quant can still fix it. Running on bars
still happens at the first `hermes run`; this is the part that needs no data.

The check executes the Quant's file, so the driver runs it in a subprocess (HERMES_RESEARCH=1)."""

import pytest

from hermes.research.strategy_check import check_strategy, check_strategy_isolated
from tests.artifact_helpers import good_spec

_OK = '''
from datetime import datetime, timedelta, timezone
from hermes import Backtest, Parameter, Strategy, Symbol, Timeframe
from hermes.core import Bar, CryptoPair
from hermes.data import InMemorySource

D1 = Timeframe.parse("1d")
SYM = Symbol("BTCUSDT", "binance")


class S(Strategy):
    def setup(self):
        pass

    def on_bar(self, bar):
        pass


def build_backtest(**overrides):
    inst = CryptoPair(SYM, base_asset="BTC", quote_currency="USDT", tick_size=0.01)
    t0 = datetime(2020, 1, 1, tzinfo=timezone.utc)
    bars = [Bar(t0 + timedelta(days=i), D1, 100, 101, 99, 100, 1.0) for i in range(30)]
    kw = dict(strategy=S(), source=InMemorySource(inst, {D1: bars}), symbol=SYM,
              timeframes=[D1], start=bars[0].timestamp, end=bars[-1].timestamp)
    kw.update(overrides)
    return Backtest(**kw)
'''


@pytest.fixture
def sdir(tmp_path):
    d = tmp_path / "strategies" / "fam"
    d.mkdir(parents=True)
    return d


def _write(sdir, name, text):
    (sdir / f"{name}.py").write_text(text)
    return sdir.parent


def test_a_sound_strategy_passes(sdir):
    root = _write(sdir, "ok", _OK)
    assert check_strategy(root, "ok", good_spec(timeframes=["1d"], parameters=[])) == []


def test_a_file_that_does_not_import_is_reported_with_its_error(sdir):
    root = _write(sdir, "bad", "def build_backtest(:\n")
    problems = check_strategy(root, "bad")
    assert len(problems) == 1 and "import" in problems[0] and "SyntaxError" in problems[0]


def test_a_name_with_no_file_is_reported(sdir):
    assert "no strategy named 'ghost'" in check_strategy(sdir.parent, "ghost")[0]


def test_a_factory_that_returns_the_same_strategy_twice_is_reported(sdir):
    shared = _OK.replace("def build_backtest(**overrides):",
                         "SHARED = S()\n\n\ndef build_backtest(**overrides):").replace(
        "strategy=S()", "strategy=SHARED")
    root = _write(sdir, "shared", shared)
    assert any("fresh" in p for p in check_strategy(root, "shared"))


def test_a_factory_that_raises_is_reported(sdir):
    root = _write(sdir, "boom", _OK.replace("kw.update(overrides)", "raise KeyError('x')"))
    assert any("build_backtest() raised KeyError" in p for p in check_strategy(root, "boom"))


def test_a_base_timeframe_outside_the_specs_is_reported(sdir):
    root = _write(sdir, "ok", _OK)
    problems = check_strategy(root, "ok", good_spec(timeframes=["5m"], parameters=[]))
    assert any("1d" in p and "5m" in p for p in problems), problems


def test_more_declared_parameters_than_the_spec_named_is_reported(sdir):
    code = _OK.replace("    def setup(self):\n        pass\n",
                       "    def setup(self):\n        self.param(Parameter('a', 1.0))\n"
                       "        self.param(Parameter('b', 2.0))\n")
    root = _write(sdir, "many", code)
    problems = check_strategy(root, "many", good_spec(timeframes=["1d"], parameters=[]))
    assert any("2 parameter" in p for p in problems), problems
    spec = good_spec(timeframes=["1d"], parameters=[],
                     extra_parameters_justification="both are physical constants")
    assert check_strategy(root, "many", spec) == []


def test_the_isolated_check_gives_the_same_answer_in_a_subprocess(sdir):
    root = _write(sdir, "bad", "def build_backtest(:\n")
    problems = check_strategy_isolated(root, "bad", None)
    assert len(problems) == 1 and "SyntaxError" in problems[0]
    ok_root = _write(sdir, "ok", _OK)
    assert check_strategy_isolated(ok_root, "ok", good_spec(timeframes=["1d"], parameters=[])) == []


def test_the_isolated_check_does_not_hand_the_strategy_the_drivers_environment(sdir, monkeypatch):
    probe = _OK + "\nimport os\nassert os.environ.get('HERMES_RESEARCH') == '1', 'not isolated'\n"
    root = _write(sdir, "probe", probe)
    monkeypatch.delenv("HERMES_RESEARCH", raising=False)
    assert check_strategy_isolated(root, "probe", None) == []


# --- the driver: built before it is coded ---------------------------------------------


def test_a_strategy_that_does_not_build_is_sent_back_to_the_quant_with_the_reason(tmp_path):
    from tests.pipeline_helpers import Project

    proj = Project(tmp_path)
    proj.driver.strategy_checker = lambda name, spec: ["build_backtest() raised KeyError: 'x'"]
    idea = proj.idea()

    summary = proj.driver.run(idea)

    assert summary.stopped == "stalled" and "build_backtest() raised KeyError" in summary.detail
    assert proj.book.get(idea).status != "coded"


def test_the_idea_is_not_coded_if_the_strategy_stops_building_after_it_was_written(tmp_path):
    from tests.pipeline_helpers import Project

    proj = Project(tmp_path)
    idea = proj.idea()
    proj.driver.run(idea, until="mark_coded")            # written and reviewed
    proj.driver.strategy_checker = lambda name, spec: ["setup() raised ValueError: bad"]

    summary = proj.driver.run(idea, max_steps=1)

    assert summary.stopped == "stalled" and "does not build" in summary.detail
    assert proj.book.get(idea).resume_status == "quantified"       # parked, never coded


def test_every_variant_the_loop_approved_is_built_too(tmp_path):
    from hermes.research.artifacts import Proposal
    from hermes.research.loop import record_proposal
    from tests.artifact_helpers import good_spec
    from tests.pipeline_helpers import Project

    proj = Project(tmp_path)
    idea = proj.idea()
    proj.store.write(idea, "spec", good_spec(), role="researcher")
    proj.book.update(idea, strategy="s1")
    seen = []
    proj.driver.strategy_checker = lambda name, spec: (seen.append(name), [])[1]
    record_proposal(proj.store, idea, Proposal(
        iteration=1, recommendation="propose", axis="entry", change="c", variant_name="s1_v1",
        reading="r", would_count_against="w"), reviewer="validator")

    assert proj.driver._strategy_problems(idea) == []

    assert {"s1", "s1_v1"} <= set(seen)
