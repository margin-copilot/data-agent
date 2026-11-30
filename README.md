# Margin Copilot: data-agent

Margin Copilot data agent: answers questions about Riad Market's sales data with read-only SQL, run as the signed-in user.

Part of **Margin Copilot**, a secure multi-agent pricing assistant on Azure, built as a personal learning project.

**Start here:** [margin-copilot/docs](https://github.com/margin-copilot/docs) explains how the whole system works and how the repos fit together.

## Contract

- A2A JSON-RPC at `/` (`SendMessage`), agent card at `/.well-known/agent-card.json`.
- `POST /warm` (D-044): runs the region query below as the caller, which resumes a paused database, and answers 204 with no body whatever happens (failures are logged by type). The orchestrator calls it after sign-in.
- `POST /tools/margin` and `POST /tools/margin-change` (D-047): the `margin` and `margin_change` tools below as structured JSON for the orchestrator's fast lane, with no model. They run the same tested queries and the region query at once, as the caller.
  - Bodies are the shared contracts: `MarginRequest` (`start`, `end`, `region`, `category`) and `MarginChangeRequest` (`before_start`, `before_end`, `after_start`, `after_end`, `region`, `category`); no other field.
  - 200: `MarginResult` or `MarginChangeResult`. `refusal` is set by code (`domain/refusal.py`): `no_access` for a region the database hides from the caller, `no_data` when there are no sales (for `margin-change`, when either period has none). A refusal carries no figures and no rows.
  - 400 `{"error": "invalid request"}` for a body that breaks the contract; 413 `{"error": "request too large"}` over 4,096 bytes; 502 `{"error": "query failed"}` for any database failure (including an account the database doesn't know) or rows the contract can't carry (over 50 in a section, an extra column, NaN or infinity, too many digits, a name over 80 characters). The cause goes to the log by type only. A failed token exchange for the database answers 500. The fast lane falls back to the model on any of these.
- Every call except the card needs a bearer token addressed to this service, with scope `access_as_user`, from an app on `ALLOWED_CALLERS`. In practice that's the orchestrator's OBO token.
- The reply is one data part in the shared `AgentReply` contract: `{"answer": "...", "refusal": null}`, where `refusal` can also be `out_of_scope`, `no_access` or `no_data`. A failure is a JSON-RPC error with the fixed message `data-agent failed`; the cause goes only to the log.
- Skill `sales-data`: gpt-5-mini on Microsoft Foundry (reasoning effort medium), through Agent Framework, answers with three tools:
  - `margin(start, end, region?, category?, sku?)`: net sales, cost of goods and margin % from one tested query, with checked arguments bound as parameters. The model uses it for every margin figure.
  - `margin_change(before_start, before_end, after_start, after_end, region, category)`: why a category's margin changed in one region, in one call: the figure for both periods, each product's change (worst first), and the supplier cost changes (with the product's tier), promotions and price changes behind them (a change dated the first day of the "before" period is in force in both, so it's left out). Each section is a parameterized query; the five run at the same time, each on its own connection as the user. Overlapping or backward periods and unknown regions or categories are rejected with a reason the model can act on. It has no store filter.
  - `run_sql`: one SELECT, parsed with sqlglot and checked against the eight pricing tables (`domain/sql_guard.py`); impossible dates such as 2026-02-29 are rejected before running, and so is `NEXT VALUE FOR` (a SELECT that advances a sequence). So are averages and divisions of whole-number columns (`units`, `sales_area_m2`, `discount_pct`, `supplier_funded_pct`) without a cast: T-SQL computes them as integers and drops the fraction.
  - All three run on Azure SQL with the caller's OBO token, on their own connection (pooling off), with a 30-second timeout and at most 200 rows.
  - The model sees rows, the guard's reason, errors raised before any row is read (syntax, unknown names, and the other compile errors listed in `adapters/outbound/azure_sql.py`, such as ORDER BY in a subquery without TOP or a type clash: they only name what the query wrote), or `query failed`. Never the text of errors raised while reading rows, which can reveal rows that row-level security hides.
  - Every error raised while executing the query or fetching its rows, except those listed compile errors, is `ReadFailed`: runtime errors (divide by zero, conversions), timeouts and mid-query disconnects included; a failed connection or cursor isn't. The `data_agent.query` span carries `margin.sql.failed = "ReadFailed"` (other failures carry their own type). Error vs no error is still one bit per query about hidden rows, so security-signals can count them.
- Before the model runs, one query as the user finds the regions row-level security lets them see. The model reports which regions the question is about and whether it found the figures asked for; `domain/refusal.py` turns those facts into the refusal label, the same way every time; they never appear in the answer text. `out_of_scope` waits for the orchestrator's scope rules (milestone 7).

## Configuration

Names in `.env.example`. `ADAPTERS=azure|fake` (no default). Azure mode needs every one of: `TENANT_ID`, `CLIENT_ID` (this app registration), `AZURE_CLIENT_ID` (its managed identity, which also calls the model), `ALLOWED_CALLERS`, `PUBLIC_URL` (the URL in the agent card), `SQL_SERVER`, `SQL_DATABASE`, `FOUNDRY_PROJECT_ENDPOINT`, `FOUNDRY_MODEL`.

## Run and test

```bash
uv sync
uv run pytest -q
ADAPTERS=fake uv run uvicorn --factory data_agent.main:create_app --port 8000
```

Fake mode answers `fake data-agent answers as user <oid>` with no model and no database. How identity and data access work: [security model](https://github.com/margin-copilot/docs/blob/main/security-model.md).

## Deploy

A push to `main` runs the tests, publishes `ghcr.io/margin-copilot/data-agent:sha-<commit>` after a check that the SQL driver loads in the image, runs the evals gate on that commit, then deploys the image to the container app through GitHub OIDC (no stored Azure secret). The deploy waits up to 5 minutes for the new revision to be ready and serve all traffic, or fails while the old revision keeps serving. The app has internal ingress only, so there is no smoke call from the runner: its deploy is checked only by the readiness probe and the wait. Runs on `main` go one at a time: a push waits until the running one has finished, and a newer waiting run replaces an older waiting one, so the latest commit ends up live. Other branches and pull requests get no Azure token. Repository secrets: `AZURE_CLIENT_ID` (this repo's deploy identity), `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `AZURE_RESOURCE_GROUP`, `CONTAINER_APP_NAME`. The infra repo creates the app and the identity; how it all fits: [docs](https://github.com/margin-copilot/docs).

## License

MIT. See [LICENSE](LICENSE).
