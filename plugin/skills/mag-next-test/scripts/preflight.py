"""Plan a fixed-spend, equal split Poisson A/B test. One JSON request on stdin."""
import json
import math
import sys
from decimal import Decimal, ROUND_CEILING

GO = "запускать"
SWITCH = "взять более частое событие"
RAISE = "увеличить бюджет"
STOP = "не запускать"
POWER = 0.80
MAX_TERMS = 1_000_000
TOO_BIG = "Расчёт превышает предел в миллион событий. Нужен отдельный расчёт."
TAIL = 0.025  # two-sided 5%, count only rejections in the intended direction


def conditional_power(p):
    """For each total n, P(B >= critical_n | n) when P(B | event) = p.

    Track the largest k with P(A <= k | n, null) <= .025. When one event
    is added, k can stay put or increase by one. At fixed k the CDF loses
    P(A=k) * P(next is A). Update both distributions at the same boundary.
    """
    for _ in range(6):
        yield 0.0
    k = 0
    null = mass0 = .5 ** 5
    alt = mass1 = p ** 5
    n = 5
    while True:
        n += 1
        null -= mass0 * .5
        alt -= mass1 * (1 - p)
        mass0 *= .5 * n / (n - k)
        mass1 *= p * n / (n - k)
        next0 = mass0 * (n - k) / (k + 1)
        if null + next0 <= TAIL:
            mass0 = next0
            mass1 *= (n - k) * (1 - p) / ((k + 1) * p)
            k += 1
            null += mass0
            alt += mass1
        yield alt


def required_per_arm(drop_pct):
    """Events expected at the baseline price per arm, rounded up to whole events."""
    if not 0 < drop_pct < 100:
        raise ValueError("Нужно относительное снижение цены в процентах между 0 и 100.")
    ratio = 1 / (1 - drop_pct / 100)
    stream = conditional_power(ratio / (1 + ratio))
    probabilities = []

    def window(count):
        # Total at the alternative is Poisson. Omitted tails contribute zero.
        mean = count * (1 + ratio)
        width = math.ceil(12 * math.sqrt(mean) + 32)
        return mean, width, math.ceil(mean) + width

    def powered(count):
        mean, width, end = window(count)
        while len(probabilities) <= end:
            probabilities.append(next(stream))
        log_mean = math.log(mean)
        power = math.fsum(probabilities[n] * math.exp(n * log_mean - mean - math.lgamma(n + 1))
                          for n in range(max(6, int(mean) - width), end + 1))
        return power >= POWER

    # Largest count whose sum still fits into MAX_TERMS. Give up only if it lacks power too.
    limit, above = 0, MAX_TERMS
    while above - limit > 1:
        mid = (limit + above) // 2
        if window(mid)[2] <= MAX_TERMS:
            limit = mid
        else:
            above = mid
    if limit == 0:
        raise ValueError(TOO_BIG)
    low, high = 0, 1
    while not powered(high):
        if high == limit:
            raise ValueError(TOO_BIG)
        low, high = high, min(high * 2, limit)
    while high - low > 1:
        mid = (low + high) // 2
        if powered(mid):
            high = mid
        else:
            low = mid
    return high


def positive(data, key):
    value = data.get(key)
    if type(value) not in (int, float, Decimal) or not 1e-12 <= value < 10**12:
        raise ValueError(f"Нет значения в допустимом диапазоне [10⁻¹², 10¹²) для {key}.")
    return Decimal(str(value))


def estimate(data, budget):
    name = data.get("event")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Нужно название события.")
    drop = positive(data, "drop_pct")
    n = required_per_arm(float(drop))
    result = dict(event=name, drop_pct=float(drop), required_per_arm=n, required_total=2 * n, max_cost_eur=float(budget / 2 / n))
    events = data.get("unique_events")
    if events is None or data.get("spend_eur") is None:
        return result
    # Only a JSON integer. Attribution shares and their floats are not people.
    if type(events) is not int or not 0 <= events < 10**12:
        raise ValueError("Нужно целое число уникальных событий. Доли атрибуции не подходят, округлять их нельзя.")
    spend = positive(data, "spend_eur")
    if events == 0:
        return dict(result, spend_eur=float(spend), unique_events=0)
    # Round up each arm separately so the split remains exactly equal in cents.
    per_arm = (spend * n / events).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    return dict(result, spend_eur=float(spend), unique_events=events, cost_eur=float(spend / events),
                expected_per_arm=float(budget * events / spend / 2), required_eur=float(2 * per_arm))


def same_basis(data):
    """Refuse inconsistent inputs before any decision, even when the proxy would not be needed."""
    proxy = data.get("proxy")
    events = [data, proxy] if isinstance(proxy, dict) else [data]
    if any(e.get("model") != "last_paid" for e in events):
        raise ValueError("Для каждого события нужна модель last_paid: в ней ученик учтён один раз. Доли U-shape не подходят.")
    # Exact Decimal comparison. An unknown spend is not a mismatch, estimate() handles it.
    if len({positive(e, "spend_eur") for e in events if e.get("spend_eur") is not None}) > 1:
        raise ValueError("Расход у замены и целевого события разный. Нужны оба числа одной кампании за одно окно.")


def decide(data):
    same_basis(data)
    budget = positive(data, "budget_eur")
    ceiling = positive(data, "max_budget_eur") if "max_budget_eur" in data else budget
    if ceiling < budget or budget * 50 != int(budget * 50):
        raise ValueError("Проверь потолок и возможность разделить бюджет поровну до цента.")
    main = estimate(data, budget)
    summary = dict(budget_per_arm_eur=float(budget / 2), primary=main)
    if main.get("unique_events") == 0:
        return STOP, "За этот расход не было ни одного события, цену посчитать нельзя.", summary
    if "cost_eur" not in main or data.get("comparable") is not True:
        return STOP, "Нет сопоставимой цены: нужны расход и число уникальных событий.", summary
    if data.get("independent") is not True:
        return STOP, "Нужны независимые события в непересекающихся группах.", summary
    required = Decimal(str(main["required_eur"]))
    if required <= budget:
        return GO, "Бюджета хватает для целевого события.", summary
    proxy = data.get("proxy")
    if isinstance(proxy, dict) and all(proxy.get(k) is True for k in ("approved", "independent", "comparable")):
        alternative = estimate(proxy, budget)
        summary["proxy"] = alternative
        if (alternative["event"].strip().casefold() != main["event"].strip().casefold()
                and alternative.get("cost_eur", math.inf) < main["cost_eur"]
                and Decimal(str(alternative["required_eur"])) <= budget):
            return SWITCH, "Вывод допустим только о цене заменяющего события.", summary
    if required <= ceiling:
        return RAISE, "Запросить дополнительный бюджет и пересчитать после согласования.", summary
    return STOP, "Для целевого события не хватает лимита, допустимой замены в бюджете нет.", summary


def preflight(data):
    try:
        if not isinstance(data, dict):
            raise ValueError("Нужен JSON-объект.")
        decision, reason, details = decide(data)
    except (ValueError, ArithmeticError) as error:
        decision, reason, details = STOP, str(error), {}
    return dict(decision=decision, brief_allowed=decision in (GO, SWITCH), reason=reason, **details)


def not_json(name):
    raise ValueError(name)  # NaN and Infinity are not JSON


if __name__ == "__main__":
    try:
        request = json.loads(sys.stdin.buffer.read(), parse_float=Decimal, parse_constant=not_json)
    except (ValueError, ArithmeticError, RecursionError):
        request = None
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(preflight(request), ensure_ascii=False, allow_nan=False))
