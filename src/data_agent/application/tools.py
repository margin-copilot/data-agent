"""The margin tools as structured results for the orchestrator's fast lane (D-047): the same tested
queries as the model's margin and margin_change tools, with the refusal label set by code (D-013).
Rows map to the shared contracts by column name."""

import asyncio

from margin_copilot_shared.contracts import (
    MarginChangeRequest,
    MarginChangeResult,
    MarginFigures,
    MarginRequest,
    MarginResult,
)

from data_agent.application.run_sql import SqlTool
from data_agent.domain.refusal import refusal_for


def _records(columns: list[str], rows: list[tuple]) -> list[dict]:
    return [dict(zip(columns, row, strict=True)) for row in rows]


def _figures(record: dict) -> MarginFigures | None:
    """A period with no sales has a null net_sales_mad: no figure."""
    if record["net_sales_mad"] is None:
        return None
    return MarginFigures(**{name: record[name] for name in MarginFigures.model_fields})


async def margin_result(sql: SqlTool, asked: MarginRequest) -> MarginResult:
    visible, (columns, rows) = await asyncio.gather(
        sql.visible_regions(),
        sql.margin_rows(asked.start, asked.end, asked.region, asked.category, None),
    )
    figures = _figures(_records(columns, rows)[0]) if rows else None
    refusal = refusal_for([asked.region], figures is not None, visible)
    return MarginResult(refusal=refusal) if refusal else MarginResult(figures=figures)


async def margin_change_result(sql: SqlTool, asked: MarginChangeRequest) -> MarginChangeResult:
    visible, sections = await asyncio.gather(
        sql.visible_regions(),
        sql.margin_change_rows(
            asked.before_start,
            asked.before_end,
            asked.after_start,
            asked.after_end,
            asked.region,
            asked.category,
        ),
    )
    periods = {record["period"]: _figures(record) for record in _records(*sections["category"])}
    before, after = periods.get("before"), periods.get("after")
    # Both months or none: a why with a month missing goes the model's way (the fast lane's rule).
    refusal = refusal_for([asked.region], before is not None and after is not None, visible)
    if refusal:
        return MarginChangeResult(refusal=refusal)
    return MarginChangeResult(
        before=before,
        after=after,
        products=_records(*sections["products"]),
        cost_changes=_records(*sections["cost changes"]),
        promotions=_records(*sections["promotions"]),
        price_changes=_records(*sections["price changes"]),
    )
