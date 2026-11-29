"""POST /tools/margin and /tools/margin-change (D-047): the margin tools for the orchestrator's fast
lane, run as the caller with no model. They sit behind the app's token middleware. A failure is a
fixed message: database text, and rows that break the contract, can carry hidden values."""

import logging
from collections.abc import Awaitable, Callable

from margin_copilot_shared.contracts import MarginChangeRequest, MarginRequest
from pydantic import BaseModel, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from data_agent.application.run_sql import QueryFailed, SqlTool
from data_agent.application.tools import margin_change_result, margin_result

MAX_BODY = 4_096
log = logging.getLogger(__name__)


def tool_routes(sql: SqlTool) -> list[Route]:
    def endpoint(
        contract: type[BaseModel], run: Callable[[SqlTool, BaseModel], Awaitable[BaseModel]]
    ) -> Callable[[Request], Awaitable[JSONResponse]]:
        async def serve(request: Request) -> JSONResponse:
            body = await request.body()
            if len(body) > MAX_BODY:
                return JSONResponse({"error": "request too large"}, status_code=413)
            try:
                asked = contract.model_validate_json(body)
            except ValidationError:
                return JSONResponse({"error": "invalid request"}, status_code=400)
            try:
                result = await run(sql, asked)
            except (QueryFailed, ValidationError) as error:  # the type only: no row values
                log.warning("tool failed: %s", type(error).__name__)
                return JSONResponse({"error": "query failed"}, status_code=502)
            return JSONResponse(result.model_dump(mode="json"))

        return serve

    return [
        Route("/tools/margin", endpoint(MarginRequest, margin_result), methods=["POST"]),
        Route(
            "/tools/margin-change",
            endpoint(MarginChangeRequest, margin_change_result),
            methods=["POST"],
        ),
    ]
