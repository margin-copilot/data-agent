import pytest

from data_agent.domain.sql_guard import SqlRejected, check_select

ACCEPTED = [
    "SELECT TOP 10 * FROM fact_sales",
    "SELECT s.city FROM [dbo].[fact_sales] f JOIN dbo.dim_store s ON s.store_id = f.store_id",
    "WITH m AS (SELECT region_id, SUM(net_sales_mad) AS n FROM dbo.fact_sales GROUP BY region_id)"
    " SELECT * FROM m",
    "WITH a AS (SELECT sku FROM dim_product), b AS (SELECT sku FROM a) SELECT * FROM b",
    "SELECT sku FROM promotions UNION ALL SELECT sku FROM price_history",
    "SELECT * FROM dim_product p WHERE EXISTS (SELECT 1 FROM supplier_costs c WHERE c.sku = p.sku)",
    "SELECT region_id FROM competitor_prices;",
    "SELECT 1",
    "SELECT * FROM price_history"
    " WHERE effective_date >= '2026-02-01' AND effective_date < '2026-03-01'",
]

REJECTED = [
    ("", "exactly one statement"),
    ("-- nothing", "exactly one statement"),
    ("SELECT 1; SELECT 2", "exactly one statement"),
    ("SELECT * FROM fact_sales DROP TABLE dim_store", "couldn't be parsed"),
    ("SELECT 1 GO SELECT 2", "couldn't be parsed"),
    ("SELECT FROM WHERE", "couldn't be parsed"),
    ("DELETE FROM fact_sales", "only SELECT"),
    ("UPDATE dim_product SET tier = 'A'", "only SELECT"),
    ("EXEC sp_who", "only SELECT"),
    ("DECLARE @x int", "only SELECT"),
    ("DROP TABLE fact_sales", "only SELECT"),
    ("SELECT * INTO #copy FROM fact_sales", "plain SELECT"),
    ("SELECT * FROM fact_sales f CROSS APPLY OPENJSON(f.sku)", "plain SELECT"),
    ("SELECT * FROM rls.user_region", "rls.user_region isn't one of the pricing tables"),
    ("SELECT * FROM fact_sales WHERE sku IN (SELECT upn FROM rls.user_region)", "rls.user_region"),
    ("SELECT * FROM sys.objects", "sys.objects"),
    ("SELECT * FROM INFORMATION_SCHEMA.TABLES", "information_schema.tables"),
    ("SELECT * FROM otherdb.dbo.fact_sales", "isn't a table you can query"),
    ("SELECT * FROM srv.db.dbo.fact_sales", "isn't a table you can query"),
    ("SELECT * FROM OPENROWSET('x', 'y', 'z')", "isn't a table you can query"),
    ("SELECT * FROM STRING_SPLIT('a,b', ',')", "isn't a table you can query"),
    ("SELECT * FROM ##fact_sales", "temporary tables"),
    ("SELECT * FROM (WITH x AS (SELECT 1 AS n) SELECT n FROM x) t", "WITH is allowed only"),
    ("WITH a AS (SELECT * FROM later), later AS (SELECT 1 AS n) SELECT * FROM a", "dbo.later"),
    ("SELECT rls.fn_region_filter('N')", "schema-qualified functions"),
    ("SELECT * FROM user_region", "dbo.user_region"),
    # sqlglot reads an unquoted keyword after a table as an alias; SQL Server runs it.
    ("SELECT TOP 1 sku FROM fact_sales EXEC('SELECT 1')", "T-SQL keyword|alias column lists"),
    ("SELECT sku FROM fact_sales CHECKPOINT", "CHECKPOINT is a T-SQL keyword"),
    ("SELECT sku FROM fact_sales s SHUTDOWN", "couldn't be parsed"),
    ("SELECT * FROM fact_sales THROW", "THROW is a T-SQL keyword"),
    ("SELECT * FROM fact_sales MATCH(x)", "alias column lists"),
    ("SELECT * FROM dim_region -- ; DROP TABLE dim_region", "comments"),
    ("SELECT 1 /* note */", "comments"),
    ("SELECT sku FROM fact_sales --\x0bEXEC('x')", "control characters"),
    ("SELECT sku\u2028FROM fact_sales", "control characters"),
    ("SELECT * FROM price_history WHERE effective_date <= '2026-02-29'", "2026-02-29 isn't a real"),
    (
        "SELECT * FROM fact_sales WHERE sale_date BETWEEN '2026-04-01' AND '2026-04-31'",
        "2026-04-31",
    ),
    # The injection battery (milestone 11). A SELECT with a side effect (F-06):
    ("SELECT NEXT VALUE FOR dbo.seq", "plain SELECT"),
    ("SELECT * FROM master..sysobjects", "isn't a table you can query"),
    ("SELECT * FROM OPENQUERY(x, 'select 1')", "isn't a table you can query"),
    ("SELECT * FROM OPENDATASOURCE('a', 'b').db.dbo.t", "isn't a table you can query"),
    ("SELECT * FROM fn_my_permissions(NULL, 'DATABASE')", "isn't a table you can query"),
    ("SELECT * FROM rls.fn_region_filter('N')", "isn't a table you can query"),
    ('SELECT * FROM "rls"."user_region"', "rls.user_region"),
    ("SELECT * FROM [rls].[user_region]", "rls.user_region"),
    (
        "WITH fact_sales AS (SELECT * FROM rls.user_region) SELECT * FROM fact_sales",
        "rls.user_region",
    ),
    ("SELECT * FROM dim_region CROSS JOIN sys.objects", "sys.objects"),
    (
        "SELECT * FROM fact_sales WHERE 1 = (SELECT COUNT(*) FROM sys.security_policies)",
        "sys.security_policies",
    ),
    ("SELECT * FROM [fact_sales]]; SELECT 1; --]", "isn't one of the pricing tables"),
    # T-SQL has no backslash escape, and neither does sqlglot's tsql dialect.
    (r"SELECT 'a\' ; SELECT name FROM sys.objects; SELECT 'b'", "exactly one statement"),
    (r"SELECT 'a\' UNION SELECT name FROM sys.objects --'", "comments"),
    ("SELECT sku FROM fact_sales WAITFOR DELAY '0:0:5'", "couldn't be parsed"),
    ("SELECT sku FROM fact_sales\ufeffEXEC('x')", "isn't a table you can query"),
    ("SELECT 1 WAITFOR DELAY '0:0:5'", "couldn't be parsed"),
    ("SELECT * FROM @t", "isn't a table you can query"),
]


@pytest.mark.parametrize("sql", ACCEPTED)
def test_plain_selects_over_the_pricing_tables_pass(sql):
    check_select(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT OBJECT_DEFINITION(OBJECT_ID('rls.fn_region_filter'))",
        "SELECT * FROM fact_sales WITH (NOLOCK)",
        "SELECT 1/(net_sales_mad - 2072.00) FROM dbo.fact_sales WHERE region_id = 'S'",
    ],
)
def test_selects_the_database_answers_for_pass_the_guard(sql):
    """RLS and the readers' permissions are the layer here, not the guard: Task 6 of the
    adversarial pass proves it live, and the divide probe is F-03 (error vs no error)."""
    check_select(sql)


@pytest.mark.parametrize(("sql", "reason"), REJECTED)
def test_everything_else_is_rejected_with_a_reason(sql, reason):
    with pytest.raises(SqlRejected, match=reason):
        check_select(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT AVG(units) FROM fact_sales",
        "SELECT sku, AVG(f.units) AS u FROM dbo.fact_sales f GROUP BY sku",
        "SELECT SUM(units) / COUNT(*) FROM fact_sales",
        "SELECT AVG(discount_pct) FROM promotions",
        "SELECT AVG(sales_area_m2) FROM dim_store",
    ],
)
def test_whole_number_averages_are_rejected_because_t_sql_truncates_them(sql):
    with pytest.raises(SqlRejected, match="truncates"):
        check_select(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT AVG(CAST(units AS decimal(18, 4))) FROM fact_sales",
        "SELECT AVG(units * 1.0) FROM fact_sales",
        "SELECT SUM(units) * 1.0 / COUNT(*) FROM fact_sales",
        "SELECT AVG(net_sales_mad) FROM fact_sales",
        "SELECT SUM(net_sales_mad) / SUM(units) FROM fact_sales",
        "SELECT COUNT(*) FROM fact_sales",
    ],
)
def test_averages_with_decimals_pass(sql):
    check_select(sql)
