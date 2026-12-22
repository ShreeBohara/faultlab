"""A call without a verified, current dollar bound never leaves the machine (docs/providers.md).

Every test counts three things: SDK requests, subprocesses, and ledger rows.
"""
import asyncio
from dataclasses import replace
from datetime import date, timedelta
import json
from types import SimpleNamespace

import pytest

import check_provider
from app.config import ConfigurationError, Settings
from app.providers import ProviderCheckError, pricing, wandb_inference
from app.providers.admission import PaidCallRefused, UnpricedModel, check_paid_run, price_for_role, subscription_price
from app.providers.pricing import STALE_AFTER
from app.providers.runtime import RuntimeProvider, RuntimeProviderError
from app.providers.spend import SpendLedger
from faultlab.adapters.claude_agent import ClaudeAgentAdapter
from faultlab.lab import cli as run_cli
from faultlab.research import cli as study_cli
from faultlab.research.mechanic import ClaudeCodeMechanic

MODEL = 'openai:gpt-5-mini'
MESSAGES = [{'role': 'user', 'content': 'x'}]


def entry(ref=MODEL, **changes):
    return {'ref': ref, 'input_per_million': 0.25, 'output_per_million': 2.0, 'verified': True,
            'verified_on': date.today().isoformat(), 'source': 'test', **changes}


def stale(ref=MODEL):
    return entry(ref, verified_on=(date.today() - STALE_AFTER - timedelta(days=1)).isoformat())


def table(tmp_path, *entries, raw=None):
    path = tmp_path / 'prices.json'
    path.write_text(raw if raw is not None else json.dumps({'schema': 'faultlab-pricing-table/v1', 'entries': list(entries)}))
    return str(path)


def openai_settings(tmp_path, *entries, raw=None, **changes):
    return Settings(**{'openai_api_key': 'openai-private-key', 'faultlab_actor_model': MODEL,
                       'faultlab_pricing_table': table(tmp_path, *entries, raw=raw), **changes})


def runtime(settings, ledger, calls, usage=None):
    """The real RuntimeProvider on a fake SDK client; ``calls`` also records that a client was built."""
    async def create(**kwargs):
        calls.append('request')
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason='stop', message=SimpleNamespace(content='{}'))], usage=usage)

    def factory(**_):
        calls.append('client')
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return RuntimeProvider(settings, live_authorized=True, client_factory=factory, spend_ledger=ledger)


@pytest.fixture
def no_claude_session(monkeypatch):
    """No test here may reach a Claude Code session: a missing check fails the test instead of starting the program."""
    import claude_agent_sdk

    def session(**_):
        pytest.fail('Started a Claude Code session')
    monkeypatch.setattr(claude_agent_sdk, 'query', session)


def pin_today(monkeypatch, day):
    monkeypatch.setattr(pricing, 'date', type('PinnedDate', (date,), {'today': classmethod(lambda cls: day)}))


# (price table contents, what the refusal must say)
NO_BOUND = {
    'missing': ({'entries': []}, 'no entry in the pricing table'),
    'unverified': ({'entries': [entry(verified=False)]}, 'not marked verified'),
    'stale': ({'entries': [stale()]}, f'last usable day {date.today() - timedelta(days=1)}'),
    'unreadable': ({'raw': '{not json'}, 'pricing table is unusable'),
    'null entries': ({'raw': '{"schema": "faultlab-pricing-table/v1", "entries": null}'}, 'pricing table is unusable'),
    'entries not a list': ({'raw': '{"schema": "faultlab-pricing-table/v1", "entries": 5}'}, 'pricing table is unusable'),
    'no entries key': ({'raw': '{"schema": "faultlab-pricing-table/v1"}'}, 'pricing table is unusable'),
    'null entry': ({'entries': [None]}, 'pricing table is unusable'),
    'huge rate': ({'entries': [entry(input_per_million=10 ** 400)]}, 'pricing table is unusable'),
    'last date there is': ({'entries': [entry(verified_on='9999-12-31')]}, 'in the future'),
    'future': ({'entries': [entry(verified_on=(date.today() + timedelta(days=3)).isoformat())]}, 'in the future'),
    'zero': ({'entries': [entry(input_per_million=0, output_per_million=0)]}, 'a price of zero'),
    'zero input': ({'entries': [entry(input_per_million=0)]}, 'a price of zero'),
}


@pytest.mark.parametrize('role', ['actor', 'explorer', 'mechanic'])
@pytest.mark.parametrize('case', NO_BOUND)
def test_a_call_without_a_bound_sends_nothing_and_records_nothing(tmp_path, case, role):
    prices, reason = NO_BOUND[case]
    settings = openai_settings(tmp_path, *prices.get('entries', []), raw=prices.get('raw'))
    ledger, calls = SpendLedger(tmp_path / 'ledger.sqlite3'), []
    with pytest.raises(RuntimeProviderError) as refused:
        asyncio.run(runtime(settings, ledger, calls).complete(MESSAGES, role=role))
    assert calls == [] and ledger.summary().calls == 0
    assert refused.value.code == 'UNPRICED_MODEL' and refused.value.generation is None
    assert MODEL in str(refused.value) and reason in str(refused.value)
    assert 'private-key' not in str(refused.value) and str(tmp_path) not in str(refused.value)


def test_an_absent_table_file_refuses_without_naming_the_local_path(tmp_path):
    settings = openai_settings(tmp_path, faultlab_pricing_table=str(tmp_path / 'absent.json'))
    ledger, calls = SpendLedger(tmp_path / 'ledger.sqlite3'), []
    with pytest.raises(RuntimeProviderError, match='Cannot read pricing table absent.json') as refused:
        asyncio.run(runtime(settings, ledger, calls).complete(MESSAGES))
    assert refused.value.code == 'UNPRICED_MODEL' and calls == [] and ledger.summary().calls == 0
    assert str(tmp_path) not in str(refused.value)


@pytest.mark.parametrize('days_after,sent', [(90, True), (91, False)])
def test_the_shipped_anthropic_price_stops_working_after_its_last_day(tmp_path, monkeypatch, days_after, sent):
    """The defect as found: with a $0.001 cap nothing was sent in the window, and everything was sent after it."""
    ref = 'anthropic:claude-haiku-5-5'
    pin_today(monkeypatch, pricing.load_table()[ref].verified_on + timedelta(days=days_after))
    settings = Settings(anthropic_api_key='anthropic-private-key', faultlab_actor_model=ref)
    ledger, calls = SpendLedger(tmp_path / 'ledger.sqlite3'), []
    if sent:
        asyncio.run(runtime(settings, ledger, calls).complete(MESSAGES))
        with pytest.raises(RuntimeProviderError) as capped:
            asyncio.run(runtime(replace(settings, faultlab_monthly_dollar_cap=0.001), ledger, calls).complete(MESSAGES))
        assert capped.value.code == 'MONTHLY_CAP' and calls == ['client', 'request'] and ledger.summary().calls == 1
    else:
        with pytest.raises(RuntimeProviderError, match='is stale') as refused:
            asyncio.run(runtime(settings, ledger, calls).complete(MESSAGES))
        assert refused.value.code == 'UNPRICED_MODEL' and calls == [] and ledger.summary().calls == 0


def test_a_priced_call_still_reserves_then_settles(tmp_path):
    ledger, calls = SpendLedger(tmp_path / 'ledger.sqlite3'), []
    provider = runtime(openai_settings(tmp_path, entry()), ledger, calls, SimpleNamespace(prompt_tokens=1000, completion_tokens=100))
    assert asyncio.run(provider.complete(MESSAGES)).cost_usd == pytest.approx(0.00045)
    summary = ledger.summary()
    assert calls == ['client', 'request'] and summary.calls == 1
    assert summary.reserved_bound == pytest.approx(0.012) and summary.settled_actual == pytest.approx(0.00045)


def test_allow_stale_prices_is_the_owners_explicit_exception(tmp_path):
    ledger, calls = SpendLedger(tmp_path / 'ledger.sqlite3'), []
    settings = openai_settings(tmp_path, stale(), faultlab_allow_stale_prices=True)
    asyncio.run(runtime(settings, ledger, calls).complete(MESSAGES))
    assert calls == ['client', 'request'] and ledger.summary().calls == 1


def test_a_subscription_model_without_an_api_price_starts_no_subprocess(tmp_path, monkeypatch):
    binary = tmp_path / 'claude'
    binary.write_text('#!/bin/sh\nexit 1\n')
    binary.chmod(0o755)

    async def spawn(*_, **__):
        pytest.fail('Started the Claude Code CLI for an unpriced model')
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    settings = Settings(faultlab_actor_model='claude-code:claude-new', faultlab_claude_code_bin=str(binary),
                        faultlab_pricing_table=table(tmp_path, stale('anthropic:claude-new')))
    ledger = SpendLedger(tmp_path / 'ledger.sqlite3')
    with pytest.raises(RuntimeProviderError, match='claude-code:claude-new: anthropic:claude-new is stale') as refused:
        asyncio.run(RuntimeProvider(settings, live_authorized=True, spend_ledger=ledger).complete(MESSAGES))
    assert refused.value.code == 'UNPRICED_MODEL' and ledger.summary().calls == 0


def test_an_unpriced_refusal_is_never_retried():
    from app.agents.transport_retry import blind_retry_allowed
    assert not blind_retry_allowed(RuntimeProviderError('x', code='UNPRICED_MODEL'))


@pytest.mark.parametrize('cap', [float('inf'), float('nan'), 0.0, -1.0])
def test_a_cap_that_is_not_an_amount_refuses_every_call(tmp_path, cap):
    ledger, calls = SpendLedger(tmp_path / 'ledger.sqlite3'), []
    settings = openai_settings(tmp_path, entry(), faultlab_monthly_dollar_cap=cap)
    with pytest.raises(RuntimeProviderError, match='FAULTLAB_MONTHLY_DOLLAR_CAP') as refused:
        asyncio.run(runtime(settings, ledger, calls).complete(MESSAGES))
    assert refused.value.code == 'MONTHLY_CAP' and calls == [] and ledger.summary().calls == 0


def test_allowing_stale_prices_does_not_allow_a_future_one(tmp_path):
    settings = openai_settings(tmp_path, entry(verified_on='9999-12-31'), faultlab_allow_stale_prices=True)
    with pytest.raises(UnpricedModel, match='in the future'):
        price_for_role(settings, 'actor')


@pytest.mark.parametrize('url,free', [('http://localhost:11434/v1', True), ('http://127.0.0.1:8000/v1', True), ('https://[::1]:8000/v1', True),
                                      ('https://models.example.com/v1', False), ('https://localhost.example.com/v1', False)])
def test_zero_is_a_price_only_for_a_model_on_this_machine(tmp_path, url, free):
    settings = Settings(faultlab_actor_model='custom:llama', faultlab_custom_base_url=url, faultlab_custom_api_key='custom-private-key',
                        faultlab_pricing_table=table(tmp_path, entry('custom:llama', input_per_million=0, output_per_million=0)))
    ledger, calls = SpendLedger(tmp_path / 'ledger.sqlite3'), []
    if free:
        asyncio.run(runtime(settings, ledger, calls).complete(MESSAGES))
        assert calls == ['client', 'request'] and ledger.summary().calls == 1
    else:
        with pytest.raises(RuntimeProviderError, match='a price of zero') as refused:
            asyncio.run(runtime(settings, ledger, calls).complete(MESSAGES))
        assert refused.value.code == 'UNPRICED_MODEL' and calls == [] and ledger.summary().calls == 0


def test_a_hand_set_price_of_zero_is_no_price_so_the_table_decides(tmp_path):
    settings = Settings(wandb_model='some/model', faultlab_pricing_model='some/model', faultlab_pricing_verified=True,
                        faultlab_input_dollars_per_million=0, faultlab_output_dollars_per_million=0,
                        faultlab_pricing_table=table(tmp_path))
    with pytest.raises(UnpricedModel, match='no entry in the pricing table'):
        price_for_role(settings, 'actor')
    (tmp_path / 'priced').mkdir()
    priced = replace(settings, faultlab_pricing_table=table(tmp_path / 'priced', entry('wandb:some/model')))
    assert price_for_role(priced, 'actor').rates == (0.25, 2.0)


@pytest.mark.parametrize('role', ['explorer', 'mechanic'])
def test_hand_set_lab_prices_need_their_verified_flag(tmp_path, role):
    settings = Settings(wandb_model='actor/model', faultlab_lab_model='lab/model', faultlab_lab_pricing_model='lab/model',
                        faultlab_lab_input_dollars_per_million=1.0, faultlab_lab_output_dollars_per_million=2.0,
                        faultlab_pricing_table=table(tmp_path))
    with pytest.raises(UnpricedModel, match='wandb:lab/model.*no entry in the pricing table'):
        price_for_role(settings, role)
    env = tmp_path / 'settings.env'
    env.write_text('FAULTLAB_LAB_PRICING_VERIFIED=true\n')
    assert Settings.from_env(env_path=env).faultlab_lab_pricing_verified is True and Settings().faultlab_lab_pricing_verified is False
    assert price_for_role(replace(settings, faultlab_lab_pricing_verified=True), role).rates == (1.0, 2.0)


# ---- Smoke checks: no exception for an unpriced model ----

def test_the_generic_smoke_check_refuses_an_unpriced_model_and_says_why(tmp_path, monkeypatch, capsys):
    settings = openai_settings(tmp_path, entry(verified=False))
    monkeypatch.setattr(Settings, 'from_env', lambda **_: settings)
    monkeypatch.setattr(check_provider, 'runtime_client_factory', lambda **_: pytest.fail('Client for an unpriced smoke check'))
    assert check_provider.main(['check', '--provider', 'openai', '--model', 'gpt-5-mini', '--generate']) == 1
    captured = capsys.readouterr()
    assert MODEL in captured.err and 'not marked verified' in captured.err and captured.out == ''
    assert not settings.spend_ledger_path.exists() or SpendLedger(settings.spend_ledger_path).summary().calls == 0


def wandb_settings(tmp_path, *entries, **changes):
    return Settings(wandb_api_key='wandb-private-key', wandb_entity='team', wandb_project='proj', wandb_model='some/model',
                    faultlab_pricing_table=table(tmp_path, *entries), **changes)


def test_the_traced_wandb_smoke_check_refuses_before_any_client(tmp_path, monkeypatch):
    monkeypatch.setattr(wandb_inference, '_client', lambda _: pytest.fail('Client for a refused smoke check'))
    with pytest.raises(ProviderCheckError, match='some/model.*no entry in the pricing table'):
        wandb_inference.generate_once(wandb_settings(tmp_path))
    with pytest.raises(ProviderCheckError, match='monthly cap'):
        wandb_inference.generate_once(wandb_settings(tmp_path, entry('wandb:some/model'), faultlab_monthly_dollar_cap=0.001))


@pytest.mark.parametrize('usage,settled', [(SimpleNamespace(prompt_tokens=1000, completion_tokens=100), 0.00045), (None, None)])
def test_the_traced_wandb_smoke_check_reserves_and_settles_its_call(tmp_path, monkeypatch, usage, settled):
    settings = wandb_settings(tmp_path, entry('wandb:some/model'))
    ledger = SpendLedger(settings.spend_ledger_path)

    class Client:
        models = SimpleNamespace(list=lambda: SimpleNamespace(data=[SimpleNamespace(id='some/model')]))
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def create(self, **_):
            assert ledger.summary().committed == pytest.approx(0.012)       # reserved before the request leaves
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='ok'))], usage=usage)
        @property
        def chat(self): return SimpleNamespace(completions=self)
    monkeypatch.setattr(wandb_inference, '_client', lambda _: Client())
    monkeypatch.setattr(wandb_inference, 'trace_request', lambda _, request: (request(), 'https://trace.invalid'))
    assert wandb_inference.generate_once(settings).response == 'ok'
    summary = ledger.summary()
    assert summary.calls == 1 and summary.committed == pytest.approx(0.012 if settled is None else settled)


# ---- The check a command makes before it creates a run ----

def test_a_paid_run_needs_a_price_the_promised_model_and_room(tmp_path):
    settings = openai_settings(tmp_path, entry(), faultlab_monthly_dollar_cap=1.0)
    run = check_paid_run(settings, model=MODEL, planned_usd=0.9)
    assert run.price.bound_usd == pytest.approx(0.012) and run.needed_usd == 0.9 and run.committed_usd == 0
    assert not settings.spend_ledger_path.exists()                          # asking creates no ledger
    assert check_paid_run(settings).needed_usd == pytest.approx(0.012)      # without a plan, one call must fit
    SpendLedger(settings.spend_ledger_path).reserve(provider='openai', model=MODEL, role='actor', bound_usd=0.2, cap_usd=1.0)
    with pytest.raises(PaidCallRefused, match='monthly cap. 0.2000 dollars committed'):
        check_paid_run(settings, model=MODEL, planned_usd=0.9)
    with pytest.raises(PaidCallRefused, match='names model openai:gpt-5, but the actor is configured to call openai:gpt-5-mini'):
        check_paid_run(settings, model='openai:gpt-5')
    with pytest.raises(ConfigurationError, match='OPENAI_API_KEY'):
        check_paid_run(replace(settings, openai_api_key=''))
    for cap in (0.0, -1.0, float('nan'), float('inf')):
        with pytest.raises(PaidCallRefused, match='FAULTLAB_MONTHLY_DOLLAR_CAP'):
            check_paid_run(replace(settings, faultlab_monthly_dollar_cap=cap))
    with pytest.raises(PaidCallRefused, match='planned dollars'):
        check_paid_run(settings, planned_usd=float('nan'))
    with pytest.raises(UnpricedModel, match='no entry in the pricing table'):
        check_paid_run(replace(settings, faultlab_pricing_table=table(tmp_path)))


def test_a_subscription_run_needs_a_price_but_no_room_of_its_own(tmp_path):
    binary = tmp_path / 'claude'
    binary.write_text('')
    settings = Settings(faultlab_actor_model='claude-code:claude-x', faultlab_claude_code_bin=str(binary),
                        faultlab_pricing_table=table(tmp_path, entry('anthropic:claude-x')), faultlab_monthly_dollar_cap=0.001)
    assert check_paid_run(settings, planned_usd=50.0).needed_usd == 0
    assert subscription_price(settings, 'claude-x') == subscription_price(settings, 'claude-code:claude-x') == price_for_role(settings, 'actor')
    with pytest.raises(UnpricedModel, match='anthropic:claude-y is unpriced'):
        subscription_price(settings, 'claude-y')


def study(tmp_path, *extra):
    return ['repair', '--store', str(tmp_path / 'trials.sqlite3'), '--out', str(tmp_path / 'out'), '--worlds', str(tmp_path / 'worlds'),
            '--execute-live', '--dollars', '0.05', *extra]


@pytest.mark.parametrize('prices,changes,model,reason', [
    ([], {}, MODEL, 'no entry in the pricing table'),
    ([stale()], {}, MODEL, 'last usable day'),
    ([entry()], {'faultlab_monthly_dollar_cap': 1.0}, MODEL, 'monthly cap'),        # 0.05 a trial fits; the whole study does not
    ([entry()], {}, 'openai:gpt-5', 'configured to call openai:gpt-5-mini'),
])
def test_a_study_that_could_not_pay_is_refused_before_it_creates_anything(tmp_path, monkeypatch, capsys, no_claude_session, prices, changes, model, reason):
    settings = openai_settings(tmp_path, *prices, **changes)
    monkeypatch.setattr(Settings, 'from_env', lambda **_: settings)
    assert study_cli.main(study(tmp_path, '--adapter', 'model-actor', '--model', model)) == 2
    assert reason in capsys.readouterr().err
    assert sorted(path.name for path in tmp_path.iterdir()) == ['prices.json']


@pytest.mark.parametrize('command', [
    ['--adapter', 'claude-agent', '--model', 'claude-y'],
    ['--adapter', 'claude-agent', '--model', 'claude-x', '--mechanic', 'claude-agent', '--mechanic-model', 'claude-y'],
])
def test_a_study_on_the_subscription_needs_the_api_price(tmp_path, monkeypatch, capsys, no_claude_session, command):
    settings = Settings(faultlab_pricing_table=table(tmp_path, entry('anthropic:claude-x')))
    monkeypatch.setattr(Settings, 'from_env', lambda **_: settings)
    assert study_cli.main(study(tmp_path, *command)) == 2
    assert 'anthropic:claude-y is unpriced' in capsys.readouterr().err
    assert sorted(path.name for path in tmp_path.iterdir()) == ['prices.json']


def test_the_study_gives_its_subscription_sessions_the_price_it_checked(tmp_path, monkeypatch, no_claude_session):
    settings = Settings(faultlab_pricing_table=table(tmp_path, entry('anthropic:claude-x')))
    monkeypatch.setattr(Settings, 'from_env', lambda **_: settings)
    args = SimpleNamespace(adapter='claude-agent', model='claude-x', execute_live=True, dollars=0.05, advice_presentation=None,
                           mechanic='claude-agent', mechanic_model='claude-x', mechanic_turns=8)
    assert study_cli.build_adapter_factory(args, trials=1)(None).rates == (0.25, 2.0)
    assert study_cli.build_mechanic(args).rates == (0.25, 2.0)


# ---- faultlab run ----

ORDERS, BOOKINGS = 'orders.upgrade_then_confirm/v1', 'bookings.move_with_hold/v1'


def run(tmp_path, *extra, pack=ORDERS, dollars='0.05'):
    return ['--store', str(tmp_path / 'trials.sqlite3'), '--worlds', str(tmp_path / 'worlds'), '--pack', pack, '--execute-live',
            '--dollars', dollars, *extra]


@pytest.mark.parametrize('adapter,pack', [('model-actor', ORDERS), ('pack-actor', BOOKINGS)])
@pytest.mark.parametrize('prices,changes,model,reason', [
    ([], {}, MODEL, 'no entry in the pricing table'),
    ([stale()], {}, MODEL, 'last usable day'),
    ([entry()], {'faultlab_monthly_dollar_cap': 0.06}, MODEL, 'monthly cap'),       # one trial fits; the batch does not
    ([entry()], {}, 'openai:gpt-5', 'configured to call openai:gpt-5-mini'),
])
def test_a_run_that_could_not_pay_is_refused_before_it_creates_anything(tmp_path, monkeypatch, capsys, adapter, pack, prices, changes,
                                                                        model, reason):
    settings = openai_settings(tmp_path, *prices, **changes)
    monkeypatch.setattr(Settings, 'from_env', lambda **_: settings)
    monkeypatch.setattr('app.providers.runtime.RuntimeProvider.complete', lambda *_, **__: pytest.fail('Sent a call'))
    assert run_cli.main(run(tmp_path, '--adapter', adapter, '--model', model, '--k', '2', pack=pack)) == 2
    captured = capsys.readouterr()
    assert reason in captured.err and captured.out == ''
    assert sorted(path.name for path in tmp_path.iterdir()) == ['prices.json']


def test_a_run_on_the_subscription_needs_the_api_price_and_uses_the_one_it_checked(tmp_path, monkeypatch, capsys, no_claude_session):
    settings = Settings(faultlab_pricing_table=table(tmp_path, entry('anthropic:claude-x')))
    monkeypatch.setattr(Settings, 'from_env', lambda **_: settings)
    assert run_cli.main(run(tmp_path, '--adapter', 'claude-agent', '--model', 'claude-y')) == 2
    assert 'anthropic:claude-y is unpriced' in capsys.readouterr().err
    assert sorted(path.name for path in tmp_path.iterdir()) == ['prices.json']
    seen = []
    monkeypatch.setattr(run_cli, 'load_adapter', lambda adapter_id, **options: seen.append(options))
    args = SimpleNamespace(adapter='claude-agent', model='claude-x', execute_live=True, dollars=0.05, batch_dollars=None, pack=ORDERS)
    run_cli.build_adapter(args, trials=1)
    assert seen[0]['rates'] == (0.25, 2.0)


@pytest.mark.parametrize('extra,planned', [
    (['--k', '3'], 0.15), (['--k', '3', '--scenario', 'b'], 0.30),
    (['--k', '3', '--batch-dollars', '0.1'], 0.10),          # the batch may not spend more than its own cap
    (['--k', '3', '--batch-dollars', '50'], 0.15),           # nor more than its trials' bounds together
])
def test_a_run_asks_for_room_for_its_whole_batch(tmp_path, monkeypatch, extra, planned):
    from app.providers import admission
    asked = []

    def ask(settings, role, *, model, planned_usd):
        asked.append((role, model, planned_usd))
        raise PaidCallRefused('enough')
    monkeypatch.setattr(admission, 'check_paid_run', ask)
    monkeypatch.setattr(Settings, 'from_env', lambda **_: openai_settings(tmp_path, entry()))
    assert run_cli.main(run(tmp_path, '--adapter', 'model-actor', '--model', MODEL, '--scenario', 'a', *extra)) == 2
    assert asked == [('actor', MODEL, pytest.approx(planned))]


# ---- Claude Code sessions: the last check, whoever builds them ----

@pytest.mark.parametrize('build', [ClaudeAgentAdapter, ClaudeCodeMechanic])
def test_a_claude_code_session_without_a_price_cannot_be_built(monkeypatch, no_claude_session, build):
    with pytest.raises(ValueError, match='claude-new.*no entry in the pricing table'):
        build('claude-new')
    for rates in ((0.0, 0.0), (0.0, 1.0), (-1.0, 1.0), (float('nan'), 1.0), (float('inf'), 1.0), ()):
        with pytest.raises(ValueError, match='positive dollar amounts'):
            build('claude-new', rates=rates)
    assert build('claude-new', rates=(0.25, 2.0)).rates == (0.25, 2.0)
    ref = 'anthropic:claude-haiku-5-5'
    priced = pricing.load_table()[ref]
    pin_today(monkeypatch, priced.verified_on)
    assert build('claude-code:claude-haiku-5-5').rates == (priced.input_per_million, priced.output_per_million)
    pin_today(monkeypatch, priced.last_usable_day + timedelta(days=1))
    with pytest.raises(ValueError, match='is stale'):
        build('claude-haiku-5-5')


def test_a_claude_agent_built_by_id_is_refused_too(no_claude_session):
    from faultlab.adapters import load_adapter
    with pytest.raises(ValueError, match='no entry in the pricing table'):
        load_adapter('claude-agent', model='claude-new')


@pytest.mark.parametrize('dollars', ['inf', 'nan', '0', '-1'])
def test_a_subscription_run_needs_a_real_dollar_bound_per_trial(tmp_path, monkeypatch, capsys, no_claude_session, dollars):
    monkeypatch.setattr(Settings, 'from_env', lambda **_: Settings(faultlab_pricing_table=table(tmp_path, entry('anthropic:claude-x'))))
    assert run_cli.main(run(tmp_path, '--adapter', 'claude-agent', '--model', 'claude-x', dollars=dollars)) == 2
    assert 'positive --dollars bound' in capsys.readouterr().err
    assert not (tmp_path / 'trials.sqlite3').exists()


@pytest.mark.parametrize('cap', [float('inf'), float('nan')])
def test_the_ledger_itself_takes_no_unlimited_cap(tmp_path, cap):
    ledger = SpendLedger(tmp_path / 'ledger.sqlite3')
    with pytest.raises(ValueError, match='finite'):
        ledger.reserve(provider='openai', model='m', role='actor', bound_usd=0.01, cap_usd=cap)
    assert ledger.summary().calls == 0
