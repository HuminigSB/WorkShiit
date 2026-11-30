from django import template

register = template.Library()


@register.filter
def hm(minutes):
    """480 -> '8h00'."""
    if minutes is None or minutes == "":
        return "—"
    minutes = int(minutes)
    sign = "-" if minutes < 0 else ""
    minutes = abs(minutes)
    return f"{sign}{minutes // 60}h{minutes % 60:02d}"


@register.filter
def signed_hm(minutes):
    """Balance with explicit sign: 75 -> '+1h15', -30 -> '−0h30'."""
    if minutes is None or minutes == "":
        return "—"
    minutes = int(minutes)
    if minutes == 0:
        return "0h00"
    sign = "+" if minutes > 0 else "−"
    minutes = abs(minutes)
    return f"{sign}{minutes // 60}h{minutes % 60:02d}"


@register.filter
def balance_class(minutes):
    if minutes is None or minutes == "":
        return "text-slate-400"
    minutes = int(minutes)
    if minutes > 0:
        return "text-emerald-600"
    if minutes < 0:
        return "text-rose-600"
    return "text-slate-500"
