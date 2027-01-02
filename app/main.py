"""FastAPI app wiring. Routes and middleware only - no route logic here."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.admin_panel import routes as admin_panel_routes
from app.api import (
    companies,
    company_backers,
    company_discovery,
    company_people,
    company_research,
    company_signals,
    domain_queries,
    funding_rounds,
    health,
    register_discoveries,
    visa_sponsors,
    web,
)
from app.core.database import engine
from app.core.errors import AppError, error_body
from app.core.logging import RequestLoggingMiddleware, configure_logging
from app.core.redis import shutdown_redis_pool, startup_redis_pool
from app.core.service_auth import install_service_auth
from app.core.service_auth_keys import build_binding
from app.core.settings import settings
from app.pipelines.founder_customers.api import product_routes as product_reads
from app.pipelines.founder_customers.api import routes as customer_searches
from app.pipelines.industry_explore.api import routes as industries
from app.pipelines.job_seeker.api import routes as opportunities
from app.pipelines.people_search.api import routes as people_searches

configure_logging()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    install_service_auth(build_binding(settings.service_auth_trusted_issuers))
    await startup_redis_pool()
    yield
    install_service_auth(None)
    await shutdown_redis_pool()
    await engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        title="IntroLee Sourcing",
        description="Everything that fetches the outside world.",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(RequestLoggingMiddleware)

    app.include_router(health.router)
    app.include_router(admin_panel_routes.router)
    app.include_router(company_research.router)
    app.include_router(company_discovery.router)
    app.include_router(customer_searches.router)
    app.include_router(product_reads.router)
    app.include_router(people_searches.router)
    app.include_router(industries.router)
    app.include_router(opportunities.router)
    app.include_router(company_signals.router)
    app.include_router(funding_rounds.router)
    app.include_router(company_backers.router)
    app.include_router(domain_queries.router)
    app.include_router(register_discoveries.router)
    app.include_router(companies.router)
    app.include_router(visa_sponsors.router)
    app.include_router(web.router)
    # Always mounted: without configured keys every people route
    # answers 503, so a public probe sees a refusal, not an absent route.
    app.include_router(company_people.router)

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(exc.code, exc.message, exc.details),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return JSONResponse(status_code=exc.status_code, content=error_body("http_error", detail))

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=error_body(
                "validation_error", "Request validation failed", {"errors": exc.errors()}
            ),
        )

    @app.exception_handler(Exception)
    async def handle_unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled exception")
        return JSONResponse(
            status_code=500,
            content=error_body("internal_error", "An unexpected error occurred"),
        )

    return app


app = create_app()
