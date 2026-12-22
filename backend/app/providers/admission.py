"""Whether a paid call may start: a verified dollar bound first, then room under the monthly cap.

Two callers share these rules. ``RuntimeProvider`` prices every call with ``price_for_role`` and refuses
one it cannot bound, before a client or subprocess exists. A command that is about to start many calls
(``faultlab run``, ``faultlab study ...``) asks ``check_paid_run`` first, so a run that could only fail
call by call is refused before it creates anything.

Nothing here sends a request, and a refusal writes nothing. Importing this module performs no I/O.
"""

from dataclasses import dataclass, replace
import math

from app.config import ConfigurationError, Settings
from app.providers.pricing import PricingTableError, describe
from app.providers.spend import SpendLedger, current_month


class PaidCallRefused(ValueError):
    """A paid call or run that must not start; the message is safe to show and holds no credential."""


class UnpricedModel(PaidCallRefused):
    """The model has no usable price, so no call to it can be bounded in dollars."""


@dataclass(frozen=True)
class CallPrice:
    model: str                       # the canonical model name the call would be sent to
    rates: tuple[float, float]       # dollars per million input and output tokens
    bound_usd: float                 # the worst case of one admitted call at those rates


@dataclass(frozen=True)
class PaidRun:
    price: CallPrice
    needed_usd: float                # what the run may add to the monthly ledger; 0 on a subscription
    committed_usd: float
    cap_usd: float


def price_for_role(settings: Settings, role: str) -> CallPrice:
    """The verified rates and worst-case dollars of one call by this role, or ``UnpricedModel``."""
    model = settings.model_for_role(role)
    rates = settings.model_rates_for_role(role)
    if rates is None:
        raise UnpricedModel(f"Refused: no dollar bound for model {model or '(none configured)'}: {_why_unpriced(settings, role)}. "
                            "Nothing was sent. docs/providers.md says how to price a model.")
    return CallPrice(model=model, rates=rates, bound_usd=settings.call_dollar_bound(rates))


def _why_unpriced(settings: Settings, role: str) -> str:
    try:
        ref = settings.pricing_ref_for_role(role)
        found = describe(ref, path=settings.pricing_table_path, allow_stale=settings.faultlab_allow_stale_prices)
    except PricingTableError as error:
        return f"the pricing table is unusable ({error})"
    except ConfigurationError as error:
        return f"configure {error}"
    except ValueError as error:                    # an unknown default provider
        return str(error)
    if found["status"] == "priced" and 0 in (found["input_per_million"], found["output_per_million"]):
        return f"{ref} has a price of zero, which only a custom model on this machine may have"
    # "priced" here means the table changed between the two reads: still refused, the next call will see it.
    return f"{ref} is {found['status']}, {found.get('reason', 'the pricing table changed during the check')}"


def monthly_cap(settings: Settings) -> float:
    """The month's ceiling in dollars; an infinite, missing or non-positive one is refused, never read as "no cap"."""
    cap = settings.faultlab_monthly_dollar_cap
    if not (math.isfinite(cap) and cap > 0):
        raise PaidCallRefused("Refused: FAULTLAB_MONTHLY_DOLLAR_CAP must be a positive dollar amount. Nothing was started.")
    return cap


def check_paid_run(settings: Settings, role: str = "actor", *, model: str | None = None,
                   planned_usd: float | None = None) -> PaidRun:
    """Refuse a run whose first call, or whose declared worst case, could not be admitted.

    ``model`` is the model the caller promised to run: the provider sends each role's *configured* model,
    so a different one would be paid for and then thrown away. ``planned_usd`` is the run's declared
    maximum; without it only one call must fit. A subscription model needs a price but no room of its own.
    Raises ``ConfigurationError`` for missing credentials and ``PaidCallRefused`` for the rest.
    """
    configured = settings.model_for_role(role)
    if model is not None and model != configured:
        raise PaidCallRefused(f"Refused: the run names model {model}, but the {role} is configured to call "
                              f"{configured or '(none)'} (FAULTLAB_{role.upper()}_MODEL). Nothing was started.")
    settings.require_provider(role)
    price = price_for_role(settings, role)
    cap = monthly_cap(settings)
    if planned_usd is not None and not (math.isfinite(planned_usd) and planned_usd >= 0):
        raise PaidCallRefused("Refused: the run's planned dollars must be a finite amount of at least 0. Nothing was started.")
    subscription = settings.model_ref_for_role(role).provider == "claude-code"
    needed = 0.0 if subscription else max(price.bound_usd, planned_usd or 0.0)
    path = settings.spend_ledger_path
    committed = SpendLedger(path).summary().committed if path.exists() else 0.0
    if committed + needed > cap:
        raise PaidCallRefused(f"Refused: monthly cap. {committed:.4f} dollars committed + {needed:.4f} for this run "
                              f"> {cap:.2f} for {current_month()}. Nothing was started.")
    return PaidRun(price=price, needed_usd=needed, committed_usd=committed, cap_usd=cap)


def subscription_price(settings: Settings, model: str) -> CallPrice:
    """The API-equivalent price of a model run on the Claude subscription outside ``RuntimeProvider``."""
    name = model.strip().removeprefix("claude-code:")
    return price_for_role(replace(settings, faultlab_actor_model=f"claude-code:{name}"), "actor")
