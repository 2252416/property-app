"""Shared filter -> SQL WHERE builder for the property sales dashboard.

Every section (KPIs, trend, suburb finder, suburb chart, map, detail
table) builds its WHERE clause here so the filters always mean the same
thing everywhere. An empty suburb / property-type selection means
"include all" -- it adds no condition at all.
"""

from dataclasses import dataclass, field
from datetime import date

from psycopg import sql


DATA_START_DATE = date(2026, 1, 1)


@dataclass
class SalesFilters:
    suburbs: list[str] = field(default_factory=list)  # empty = all
    property_types: list[str] = field(default_factory=list)  # empty = all
    date_from: date = field(default_factory=lambda: DATA_START_DATE)
    price_min: float | None = None
    price_max: float | None = None


def build_where(
    filters: SalesFilters, *, include_suburb: bool = True, named: bool = False
) -> tuple[sql.Composable, list | dict]:
    """Return (where_sql, params) for public.sale_detail.

    ``include_suburb=False`` is used by the suburb finder, which ranks
    suburbs against each other and so must ignore the suburb selection
    while still respecting property type, date and price.
    NULL contract_date / purchase_price rows are excluded only when the
    corresponding range filter is actually narrowing the data; the
    caller passes None bounds for "no limit".
    """
    # (condition template, value) pairs; placeholders are filled in
    # either positionally (%s) or by name (%(name)s) because psycopg
    # cannot mix the two styles in one call.
    clauses: list[tuple[str, str, object]] = []
    if include_suburb and filters.suburbs:
        clauses.append(("suburbs", "UPPER(suburb::text) = ANY({})",
                        [s.upper() for s in filters.suburbs]))
    if filters.property_types:
        clauses.append(
            ("property_types", "UPPER(property_type::text) = ANY({})",
             [t.upper() for t in filters.property_types])
        )
    clauses.append(("date_from", "contract_date >= {}", filters.date_from))
    if filters.price_min is not None:
        clauses.append(("price_min", "purchase_price >= {}", filters.price_min))
    if filters.price_max is not None:
        clauses.append(("price_max", "purchase_price <= {}", filters.price_max))

    conditions = [
        sql.SQL(template.format(f"%({name})s" if named else "%s"))
        for name, template, _ in clauses
    ]
    parameters: list | dict = (
        {name: value for name, _, value in clauses}
        if named
        else [value for _, _, value in clauses]
    )

    if not conditions:
        return sql.SQL("TRUE"), ({} if named else [])
    return sql.SQL(" AND ").join(conditions), parameters
