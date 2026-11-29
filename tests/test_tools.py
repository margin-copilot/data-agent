"""The margin tools over HTTP (D-047): the tested queries as structured JSON, run as the caller."""

import json
from datetime import date
from decimal import Decimal

import httpx
import pytest
import sqlglot
from margin_copilot_shared.contracts import (
    CostChange,
    MarginChangeRequest,
    MarginChangeResult,
    MarginFigures,
    MarginRequest,
    MarginResult,
    PriceChange,
    ProductChange,
    PromotionRow,
)
from margin_copilot_shared.security.context import RequestContext, current_request, request_scope
from margin_copilot_shared.security.obo import OboFailed
from margin_copilot_shared.testing.issuer import LocalIssuer

from data_agent.adapters.inbound.a2a_server import create_a2a_app
from data_agent.adapters.outbound.analyst import FakeAnalyst
from data_agent.adapters.outbound.azure_sql import AzureSqlRunner
from data_agent.application.run_sql import (
    CHANGE_COSTS,
    CHANGE_PRICES,
    CHANGE_PRODUCTS,
    CHANGE_PROMOTIONS,
    CHANGE_TOTALS,
    MARGIN,
    VISIBLE_REGIONS,
    NoDatabaseAccess,
    QueryError,
    SqlTool,
)
from data_agent.application.tools import margin_change_result, margin_result
from data_agent.main import create_app
from tests.fakes import FakeRunner
from tests.test_azure_sql import FakeDriver
from tests.test_margin_change import COSTS, PRICES, PROMOTIONS, TOTALS

DATA_AGENT = "data-agent-client-id"
ORCHESTRATOR = "orchestrator-client-id"
URL = "http://data-agent/"
OCTOBER = MarginRequest(
    start=date(2026, 10, 1), end=date(2026, 10, 31), region="N", category="Dairy"
)
CHANGE = MarginChangeRequest(
    before_start=date(2026, 9, 1),
    before_end=date(2026, 9, 30),
    after_start=date(2026, 10, 1),
    after_end=date(2026, 10, 31),
    region="N",
    category="Dairy",
)
FIGURES = (["net_sales_mad", "cogs_mad", "margin_pct"], [(1100.00, 865.70, 21.3)])
PRODUCTS = (
    [
        "sku",
        "product_name",
        "net_sales_before_mad",
        "margin_before_pct",
        "net_sales_after_mad",
        "margin_after_pct",
        "margin_change_pp",
    ],
    [("DAI-004", "Lben 1 L", 400.00, 27.5, 380.00, 2.9, -24.6)],
)


class PrefixRunner:
    """Answers each query by the tested SQL it starts with; records params and the caller."""

    def __init__(self, regions=("N",), answers=None, error=None):
        self.answers = {
            VISIBLE_REGIONS: (["region_id"], [(region,) for region in regions]),
            "SELECT " + MARGIN: FIGURES,
            CHANGE_TOTALS: TOTALS,
            CHANGE_PRODUCTS: PRODUCTS,
            CHANGE_COSTS: COSTS,
            CHANGE_PROMOTIONS: PROMOTIONS,
            CHANGE_PRICES: PRICES,
        } | (answers or {})
        self.error, self.params, self.oids = error, [], []

    async def query(self, sql, max_rows, params=()):
        self.params.append(params)
        self.oids.append(current_request().caller.oid)
        if self.error and sql != VISIBLE_REGIONS:
            raise self.error
        return next(answer for prefix, answer in self.answers.items() if sql.startswith(prefix))


def as_caller(issuer, oid="north-mgr"):
    """Unit calls run outside a request: give them one so the runner can record the caller."""
    token = issuer.issue(audience=DATA_AGENT, azp=ORCHESTRATOR, oid=oid)
    validator = issuer.validator(audience=DATA_AGENT, allowed_callers=frozenset({ORCHESTRATOR}))
    return request_scope(RequestContext(caller=validator.validate(token), token=token))


@pytest.fixture
def issuer():
    return LocalIssuer()


async def test_margin_figures_come_from_the_tested_query_as_numbers(issuer):
    runner = PrefixRunner()
    with as_caller(issuer):
        result = await margin_result(SqlTool(runner), OCTOBER)
    assert result.refusal is None
    assert result.figures.margin_pct == Decimal("21.3")
    assert result.figures.net_sales_mad == Decimal("1100.00")
    assert runner.params == [(), (date(2026, 10, 1), date(2026, 10, 31), "N", "Dairy")]


async def test_a_region_the_user_cant_see_is_no_access_without_figures(issuer):
    with as_caller(issuer):
        result = await margin_result(SqlTool(PrefixRunner(regions=("S",))), OCTOBER)
    assert result == MarginResult(refusal="no_access")


async def test_no_sales_is_no_data(issuer):
    empty = {"SELECT " + MARGIN: (FIGURES[0], [(None, None, None)])}
    with as_caller(issuer):
        result = await margin_result(SqlTool(PrefixRunner(answers=empty)), OCTOBER)
    assert result == MarginResult(refusal="no_data")


async def test_margin_change_sections_come_back_structured(issuer):
    with as_caller(issuer):
        result = await margin_change_result(SqlTool(PrefixRunner()), CHANGE)
    assert result.refusal is None
    assert result.before.margin_pct == Decimal("24.1")
    assert result.after.margin_pct == Decimal("21.3")
    assert result.products[0].margin_change_pp == Decimal("-24.6")
    assert result.cost_changes[0].tier == "B"
    assert result.cost_changes[0].effective_from == date(2026, 10, 1)
    assert result.promotions[0].supplier_funded_pct == 0
    assert result.price_changes == []


async def test_margin_change_for_a_hidden_region_is_no_access(issuer):
    with as_caller(issuer):
        result = await margin_change_result(SqlTool(PrefixRunner(regions=())), CHANGE)
    assert result == MarginChangeResult(refusal="no_access")
    assert result.products == result.cost_changes == result.promotions == []


async def test_a_month_without_sales_is_no_data(issuer):
    """The contract needs both months; the fast lane then falls back for a why question."""
    one_month = {CHANGE_TOTALS: (TOTALS[0], [("before", None, None, None), TOTALS[1][1]])}
    with as_caller(issuer):
        result = await margin_change_result(SqlTool(PrefixRunner(answers=one_month)), CHANGE)
    assert result == MarginChangeResult(refusal="no_data")


def serve(issuer, runner):
    validator = issuer.validator(audience=DATA_AGENT, allowed_callers=frozenset({ORCHESTRATOR}))
    app = create_a2a_app(FakeAnalyst(), validator, URL, tools=SqlTool(runner))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=URL)


def bearer(issuer, oid="north-mgr", audience=DATA_AGENT, azp=ORCHESTRATOR):
    return {"Authorization": f"Bearer {issuer.issue(audience=audience, azp=azp, oid=oid)}"}


MARGIN_BODY = OCTOBER.model_dump(mode="json")
CHANGE_BODY = CHANGE.model_dump(mode="json")


async def test_the_tools_run_as_the_caller(issuer):
    runner = PrefixRunner()
    async with serve(issuer, runner) as http:
        margin = await http.post("/tools/margin", json=MARGIN_BODY, headers=bearer(issuer))
        change = await http.post(
            "/tools/margin-change", json=CHANGE_BODY, headers=bearer(issuer, oid="other")
        )
    assert margin.status_code == change.status_code == 200
    assert MarginResult.model_validate_json(margin.content).figures.margin_pct == Decimal("21.3")
    assert MarginChangeResult.model_validate_json(change.content).cost_changes[0].tier == "B"
    assert runner.oids == ["north-mgr"] * 2 + ["other"] * 6


@pytest.mark.parametrize("path", ["/tools/margin", "/tools/margin-change"])
async def test_the_tool_routes_need_the_orchestrators_token(issuer, path):
    async with serve(issuer, PrefixRunner()) as http:
        assert (await http.post(path, json=MARGIN_BODY)).status_code == 401
        cli = bearer(issuer, azp="cli-client-id")
        assert (await http.post(path, json=MARGIN_BODY, headers=cli)).status_code == 403
        other = bearer(issuer, audience=ORCHESTRATOR)
        assert (await http.post(path, json=MARGIN_BODY, headers=other)).status_code == 401


@pytest.mark.parametrize(
    "path, body",
    [
        ("/tools/margin", MARGIN_BODY | {"sku": "DAI-002"}),
        ("/tools/margin", MARGIN_BODY | {"end": "2026-09-30"}),
        ("/tools/margin", MARGIN_BODY | {"region": "X"}),
        ("/tools/margin-change", CHANGE_BODY | {"store": "N01"}),
        ("/tools/margin-change", CHANGE_BODY | {"after_end": "2026-09-30"}),
        ("/tools/margin-change", CHANGE_BODY | {"region": "X"}),
    ],
)
async def test_a_bad_tool_request_is_400(issuer, path, body):
    runner = PrefixRunner()
    async with serve(issuer, runner) as http:
        response = await http.post(path, json=body, headers=bearer(issuer))
    assert response.status_code == 400 and response.json() == {"error": "invalid request"}
    assert runner.params == []


@pytest.mark.parametrize(
    "body",
    [
        json.dumps(MARGIN_BODY | {"region": "N' OR 1=1 --"}),
        json.dumps(MARGIN_BODY | {"category": "Dairy'; DROP TABLE fact_sales; --"}),
        json.dumps(MARGIN_BODY | {"start": "2026-10-01; SELECT 1"}),
        json.dumps(MARGIN_BODY | {"end": "2026-02-29"}),
        json.dumps(MARGIN_BODY | {"region": ["N", "S"]}),
        json.dumps(MARGIN_BODY | {"sku": "DAI-002' OR '1'='1"}),
        "region=N' OR 1=1 --",
    ],
    ids=["region", "category", "start", "impossible end", "region list", "extra sku", "not json"],
)
async def test_tool_bodies_that_arent_the_contract_reach_no_database(issuer, body):
    runner = FakeRunner()
    async with serve(issuer, runner) as http:
        response = await http.post("/tools/margin", content=body, headers=bearer(issuer))
    assert (response.status_code, response.json()) == (400, {"error": "invalid request"})
    assert runner.queries == []


async def test_a_tool_request_over_4_kb_is_413(issuer):
    body = MARGIN_BODY | {"pad": "x" * 4_096}
    async with serve(issuer, PrefixRunner()) as http:
        response = await http.post("/tools/margin", json=body, headers=bearer(issuer))
    assert response.status_code == 413 and response.json() == {"error": "request too large"}


TOO_MANY = {CHANGE_PROMOTIONS: (PROMOTIONS[0], PROMOTIONS[1] * 51)}  # over the contract's 50


@pytest.mark.parametrize(
    "runner",
    [
        PrefixRunner(error=QueryError("Invalid column name 'secret-row-value'.")),
        PrefixRunner(error=NoDatabaseAccess()),
        PrefixRunner(answers=TOO_MANY),
    ],
    ids=["query error", "no database access", "rows over the contract"],
)
async def test_a_failed_query_is_a_502_with_a_fixed_message(issuer, runner, caplog):
    async with serve(issuer, runner) as http:
        response = await http.post("/tools/margin-change", json=CHANGE_BODY, headers=bearer(issuer))
    assert response.status_code == 502 and response.json() == {"error": "query failed"}
    assert "secret-row-value" not in caplog.text and "P-2610-N-07" not in caplog.text


SECRET = "secret-row-value"
PRODUCT_ROW = PRODUCTS[1][0]


@pytest.mark.parametrize(
    ("path", "answers"),
    [
        ("/tools/margin", {"SELECT " + MARGIN: (FIGURES[0], [(float("nan"), 865.70, 21.3)])}),
        ("/tools/margin", {"SELECT " + MARGIN: (FIGURES[0], [(1100.00, Decimal("Infinity"), 1)])}),
        ("/tools/margin", {"SELECT " + MARGIN: (FIGURES[0], [(Decimal("1e17"), 865.70, 21.3)])}),
        (
            "/tools/margin-change",
            {CHANGE_PRODUCTS: ([*PRODUCTS[0], "note"], [(*PRODUCT_ROW, SECRET)])},
        ),
        (
            "/tools/margin-change",
            {CHANGE_PRODUCTS: (PRODUCTS[0], [("DAI-004", SECRET + "x" * 80, *PRODUCT_ROW[2:])])},
        ),
        (
            "/tools/margin-change",
            {CHANGE_PRODUCTS: (PRODUCTS[0], [(*PRODUCT_ROW[:6], float("-inf"))])},
        ),
    ],
    ids=["nan", "infinity", "oversized money", "extra field", "oversized name", "minus infinity"],
)
async def test_rows_that_break_the_result_contract_are_a_502(issuer, path, answers, caplog):
    """The result models are the boundary: no row they refuse leaves the agent, or its value."""
    body = MARGIN_BODY if path == "/tools/margin" else CHANGE_BODY
    async with serve(issuer, PrefixRunner(answers=answers)) as http:
        response = await http.post(path, json=body, headers=bearer(issuer))
    assert (response.status_code, response.json()) == (502, {"error": "query failed"})
    assert SECRET not in caplog.text


class FailingObo:
    def exchange(self, user_token, scopes):
        raise OboFailed("invalid_grant secret-obo-detail", error_codes=(50013,))


async def test_a_failed_token_exchange_on_a_tool_route_is_a_bare_500(issuer):
    """The exchange runs before the runner's QueryFailed mapping, so it isn't the 502: the server's
    own fixed 500, with no exception text."""
    runner = AzureSqlRunner("srv", "riad", FailingObo(), connect=FakeDriver().connect)
    validator = issuer.validator(audience=DATA_AGENT, allowed_callers=frozenset({ORCHESTRATOR}))
    app = create_a2a_app(FakeAnalyst(), validator, URL, tools=SqlTool(runner))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=URL) as http:
        response = await http.post("/tools/margin", json=MARGIN_BODY, headers=bearer(issuer))
    assert (response.status_code, response.text) == (500, "Internal Server Error")


async def test_fake_mode_serves_no_tool_routes(issuer, monkeypatch):
    monkeypatch.setenv("ADAPTERS", "fake")
    monkeypatch.setattr("data_agent.main.LocalIssuer", lambda: issuer)
    headers = bearer(issuer, audience="data-agent", azp="orchestrator")
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=URL) as http:
        assert (await http.post("/warm", headers=headers)).status_code == 204  # the token works
        response = await http.post("/tools/margin", json=MARGIN_BODY, headers=headers)
    assert response.status_code == 404


def selected_columns(sql: str) -> list[str]:
    return sqlglot.parse_one(sql.replace("?", "NULL"), read="tsql").named_selects


@pytest.mark.parametrize(
    ("sql", "fields"),
    [
        (CHANGE_TOTALS, ["period", *MarginFigures.model_fields]),
        (CHANGE_PRODUCTS, list(ProductChange.model_fields)),
        (CHANGE_COSTS, list(CostChange.model_fields)),
        (CHANGE_PROMOTIONS, list(PromotionRow.model_fields)),
        (CHANGE_PRICES, list(PriceChange.model_fields)),
    ],
    ids=["totals", "products", "costs", "promotions", "prices"],
)
def test_each_change_query_selects_exactly_its_contract_fields(sql, fields):
    """The contracts forbid extra fields: a column added to a query would turn every fast why
    into a 502 and a silent slow-path answer, which no fixture above would notice."""
    assert selected_columns(sql) == fields


async def test_the_fast_margin_query_selects_exactly_the_figures():
    runner = FakeRunner()
    await SqlTool(runner).margin_rows(OCTOBER.start, OCTOBER.end, "N", "Dairy", None)
    assert selected_columns(runner.queries[0][0]) == list(MarginFigures.model_fields)
