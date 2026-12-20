from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import get_settings
from app.dependencies import Services
from app.logs import configure_logging
from app.routers import assistant, products, search


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    services = Services.start(settings)
    app.state.services = services
    try:
        yield
    finally:
        services.close()


app = FastAPI(title="Retail Search Platform", lifespan=lifespan)
app.include_router(products.router)
app.include_router(search.router)
app.include_router(assistant.router)
