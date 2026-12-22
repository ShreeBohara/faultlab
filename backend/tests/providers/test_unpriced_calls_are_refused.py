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
from faultlab.research import cli as study_cli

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


def pin_today(monkeypatch, day):
    monkeypatch.setattr(pricing, 'date', type('PinnedDate', (date,), {'today': classmethod(lambda cls: day)}))


# (price table contents, what the refusal must say)
NO_BOUND = {
    'missing': ({'entries': []}, 'no entry in the pricing table'),
    'unverified': ({'entries': [entry(verified=False)]}, 'not marked verified'),
    'stale': ({'entries': [stale()]}, f'last usable day {date.today() - timedelta(days=1)}'),
    'unreadable': ({'raw': '{not json'}, 'pricing table is unusable'),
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
def test_a_study_that_could_not_pay_is_refused_before_it_creates_anything(tmp_path, monkeypatch, capsys, prices, changes, model, reason):
    settings = openai_settings(tmp_path, *prices, **changes)
    monkeypatch.setattr(Settings, 'from_env', lambda **_: settings)
    assert study_cli.main(study(tmp_path, '--adapter', 'model-actor', '--model', model)) == 2
    assert reason in capsys.readouterr().err
    assert sorted(path.name for path in tmp_path.iterdir()) == ['prices.json']


@pytest.mark.parametrize('command', [
    ['--adapter', 'claude-agent', '--model', 'claude-y'],
    ['--adapter', 'claude-agent', '--model', 'claude-x', '--mechanic', 'claude-agent', '--mechanic-model', 'claude-y'],
])
def test_a_study_on_the_subscription_needs_the_api_price(tmp_path, monkeypatch, capsys, command):
    settings = Settings(faultlab_pricing_table=table(tmp_path, entry('anthropic:claude-x')))
    monkeypatch.setattr(Settings, 'from_env', lambda **_: settings)
    assert study_cli.main(study(tmp_path, *command)) == 2
    assert 'anthropic:claude-y is unpriced' in capsys.readouterr().err
    assert sorted(path.name for path in tmp_path.iterdir()) == ['prices.json']


def test_the_study_gives_its_subscription_sessions_the_price_it_checked(tmp_path, monkeypatch):
    settings = Settings(faultlab_pricing_table=table(tmp_path, entry('anthropic:claude-x')))
    monkeypatch.setattr(Settings, 'from_env', lambda **_: settings)
    args = SimpleNamespace(adapter='claude-agent', model='claude-x', execute_live=True, dollars=0.05, advice_presentation=None,
                           mechanic='claude-agent', mechanic_model='claude-x', mechanic_turns=8)
    assert study_cli.build_adapter_factory(args, trials=1)(None).rates == (0.25, 2.0)
    assert study_cli.build_mechanic(args).rates == (0.25, 2.0)
