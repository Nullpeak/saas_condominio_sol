from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django import template


register = template.Library()


@register.filter
def clp(value):
    """Render a value as Chilean pesos, rounded to whole pesos."""
    if value is None or value == "":
        amount = Decimal("0")
    else:
        try:
            amount = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return value

    rounded = amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    grouped = f"{abs(int(rounded)):,}".replace(",", ".")
    sign = "-" if rounded < 0 else ""
    return f"{sign}${grouped}"


@register.filter
def porcentaje_aproximado(value):
    """Muestra porcentajes con hasta dos decimales sin cambiar el valor almacenado."""
    if value is None or value == "":
        return "—"
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return value

    rounded = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    formatted = f"{rounded:.2f}".rstrip("0").rstrip(".").replace(".", ",")
    prefix = "≈ " if rounded != amount else ""
    return f"{prefix}{formatted}"
