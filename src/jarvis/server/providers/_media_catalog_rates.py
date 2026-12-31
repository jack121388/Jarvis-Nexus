"""Compile only tariffs that are deterministic before a single text-only call."""
from decimal import Decimal, localcontext
from itertools import product

from ..values import require


_SOURCES = {"amount", "prices", "prices_by_resolution", "rules"}
_METADATA = {"unit", "currency", "free", "enabled", "discount", "limited_free", "source"}
_DIMENSIONS = {"quality", "resolution", "variant"}
_UNITS = {"image": ("image", "item", "yuan/image", "yuan/item"),
          "video": ("second", "yuan/second")}


def _amount(value):
    require(type(value) in (int, float))
    number = Decimal(str(value))
    require(number.is_finite() and 0 <= number <= 10**9 and number.as_tuple().exponent >= -10)
    return number


def _format(number):
    if number == 0:
        return "0"
    value = format(number, "f")
    return value.rstrip("0").rstrip(".") if "." in value else value


def _output(rules):
    """A text-only job consumes zero input images and one output image."""
    components = rules.get("components")
    require(isinstance(components, list) and 1 <= len(components) <= 2)
    by_key = {}
    for component in components:
        require(isinstance(component, dict))
        key = component.get("key")
        require(key in ("input_images", "output_images") and key not in by_key
                and component.get("quantity_from") == key)
        unit = component.get("unit", "image")
        require(unit in _UNITS["image"] and (not unit.startswith("yuan/") or rules["currency"] == "CNY"))
        by_key[key] = component
    require("output_images" in by_key)
    if "input_images" in by_key:
        inputs = by_key["input_images"]
        require(inputs.keys() <= {"key", "label", "quantity_from", "unit", "amount", "free_quantity"})
        _amount(inputs.get("amount"))
        _amount(inputs.get("free_quantity", 0))
    output = by_key["output_images"]
    require(output.keys() <= _SOURCES | {"key", "label", "quantity_from", "unit"})
    return output


def _table(source, choices):
    """All advertised combinations must have exactly one matching rate."""
    keys = _SOURCES.intersection(source)
    require(len(keys) == 1)
    if "amount" in keys:
        return [({}, _amount(source["amount"]))]
    if "rules" not in keys:
        prices = source[next(iter(keys))]
        require(isinstance(prices, dict) and 0 < len(prices) <= 256)
        # An upstream default might cover a different mode. Never use it.
        return [({"resolution": value}, _amount(prices.get(value)))
                for value in choices["resolution"]]
    rows = source["rules"]
    require(isinstance(rows, list) and 0 < len(rows) <= 512)
    rates, dims = {}, None
    for row in rows:
        require(isinstance(row, dict) and row.keys() <= {"when", "label", "amount"})
        when = row.get("when")
        require(isinstance(when, dict) and when and when.keys() <= _DIMENSIONS.intersection(choices))
        if dims is None:
            dims = sorted(when)
        require(sorted(when) == dims and all(type(v) is str for v in when.values()))
        key = tuple(when[k] for k in dims)
        require(key not in rates)
        rates[key] = _amount(row.get("amount"))
    table = []
    for key in product(*(choices[name] for name in dims)):
        require(key in rates)
        table.append((dict(zip(dims, key)), rates[key]))
    return table


def compile_rates(kind, rules, fields):
    require(isinstance(rules, dict) and rules.get("enabled", True) is True
            and rules.get("limited_free", False) is False)
    currency, unit = rules.get("currency"), rules.get("unit")
    require(currency in ("CNY", "USD", "POINTS"))
    if unit == "composite":
        require(kind == "image" and rules.keys() <= _METADATA | {"components"})
        source = _output(rules)
    else:
        require(unit in _UNITS[kind] and (not unit.startswith("yuan/") or currency == "CNY"))
        require(rules.keys() <= _METADATA | _SOURCES)
        source = rules
    # The tool does not establish whether a non-neutral discount has
    # already been applied. Do not discount twice or quote the list price.
    require(_amount(rules.get("discount", 1)) == 1)
    table = _table(source, {f["key"]: f["options"] for f in fields})
    if "free" in rules:
        require(type(rules["free"]) is bool and all((v == 0) == rules["free"] for _, v in table))
    rates = [{"when": when, "unit": _format(value)} for when, value in table]
    amounts = [Decimal(row["unit"]) for row in rates]
    low, high = min(amounts), max(amounts)
    span = _format(low) if low == high else f"{_format(low)}–{_format(high)}"
    suffix = "/s" if kind == "video" else " × 1"
    return {"currency": currency, "rates": rates, "price": f"{span} {currency}{suffix}"}


def sort_key(item):
    least = min(Decimal(rate["unit"]) for rate in item["rates"])
    # No exchange rate is implied between credits and fiat currencies.
    return item["kind"], least != 0, item["currency"], least, item["label"], item["key"]


def quote(item, params):
    matches = [rate["unit"] for rate in item["rates"]
               if all(params.get(k) == v for k, v in rate["when"].items())]
    require(len(matches) == 1, "所选参数没有唯一的计价规则，请刷新模型")
    unit, currency = matches[0], item["currency"]
    if item["kind"] == "video":
        duration = params["duration"]
        with localcontext() as context:
            context.prec = 32
            total = _format(Decimal(unit) * duration)
        return f"{unit} {currency}/s × {duration} s = {total} {currency}"
    return f"{unit} {currency} × 1 = {unit} {currency}"
