"""Azure Workshop Management Portal FastAPI 애플리케이션."""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import admin_subscriptions, auth, templates, workshops
from app.config import settings
from app.exceptions import AppError
from app.middleware.auth import AuthMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.utils.logging import configure_logging

configure_logging(log_format=settings.log_format, log_level=settings.log_level)

logger = logging.getLogger(__name__)

# CORS 허용 오리진: 환경변수에서 콤마 구분 파싱 + 로컬 개발용 기본값
_LOCAL_ORIGINS = [
    "http://localhost:5173",
    "http://localhost:4280",
    "http://localhost:3000",
]
_env_origins = [
    o.strip()
    for o in (settings.allowed_origins or "").split(",")
    if o.strip()
]
_ALLOWED_ORIGINS = list(set(_LOCAL_ORIGINS + _env_origins))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """애플리케이션 시작/종료 이벤트를 관리한다."""
    logger.info(
        "Starting %s v%s (subscription: %s)",
        settings.app_name,
        settings.app_version,
        settings.azure_subscription_id,
    )

    yield

    # Gracefully close async Azure SDK sessions to suppress aiohttp warnings
    try:
        from app.services.storage import storage_service
        await storage_service.table_service_client.close()
    except Exception:
        logger.warning("Failed to close Table Storage client", exc_info=True)

    logger.info("Shutting down application")


# API 문서(/docs, /redoc, /openapi.json)는 ENABLE_API_DOCS=true인 로컬 개발에서만 노출한다.
app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="Azure Workshop Management Portal",
    lifespan=lifespan,
    docs_url="/docs" if settings.enable_api_docs else None,
    redoc_url="/redoc" if settings.enable_api_docs else None,
    openapi_url="/openapi.json" if settings.enable_api_docs else None,
)

app.add_middleware(AuthMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# 마지막에 등록한 미들웨어가 가장 바깥에서 실행된다 (401/403, CORS 응답에도 헤더 적용).
app.add_middleware(SecurityHeadersMiddleware)

app.include_router(auth.router, prefix="/api", tags=["Auth"])
app.include_router(workshops.router, prefix="/api", tags=["Workshops"])
app.include_router(templates.router, prefix="/api", tags=["Templates"])
app.include_router(admin_subscriptions.router, prefix="/api", tags=["Subscriptions"])


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError):
    """AppError를 일관된 JSON 응답으로 변환하는 글로벌 핸들러."""
    logger.warning(
        "AppError: %s - %s",
        exc.code,
        exc.message,
        extra={
            "path": request.url.path,
            "method": request.method,
            "error_code": exc.code,
            "status_code": exc.status_code,
        },
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=exc.to_dict(),
    )


_INTERNAL_ERROR_RESPONSE = {
    "error": "INTERNAL_ERROR",
    "message": "An unexpected error occurred. Please try again later.",
}


@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception):
    """예상치 못한 예외를 처리하고 클라이언트에 일반적인 에러 응답을 반환한다."""
    logger.exception(
        "Unhandled exception on %s %s",
        request.method,
        request.url.path,
        exc_info=exc,
    )
    return JSONResponse(status_code=500, content=_INTERNAL_ERROR_RESPONSE)


@app.get("/health")
async def health_check():
    """헬스 체크 엔드포인트.

    의존 서비스(인증, Table Storage) 연결을 확인한다.
    인증 없이 공개되므로 상태값만 반환하고, 실패 원인은 로그에만 남긴다.
    """
    all_ok = True

    # Azure credential check
    try:
        from app.services.credential import get_azure_credential

        get_azure_credential()
    except Exception:
        all_ok = False
        logger.warning("Health check: Azure credential unavailable", exc_info=True)

    # Table Storage connectivity check
    try:
        from app.services.storage import storage_service

        await storage_service.list_all_workshops()
    except Exception:
        all_ok = False
        logger.warning("Health check: Table Storage unreachable", exc_info=True)

    return {"status": "healthy" if all_ok else "degraded"}


UVICORN_LOG_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "access": {
            "()": "uvicorn.logging.AccessFormatter",
            "fmt": "%(asctime)s - %(levelname)s - %(client_addr)s - \"%(request_line)s\" %(status_code)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
        "default": {
            "fmt": "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
    },
    "handlers": {
        "access": {
            "class": "logging.StreamHandler",
            "formatter": "access",
            "stream": "ext://sys.stdout",
        },
        "default": {
            "class": "logging.StreamHandler",
            "formatter": "default",
            "stream": "ext://sys.stderr",
        },
    },
    "loggers": {
        "uvicorn.access": {
            "handlers": ["access"],
            "level": "INFO",
            "propagate": False,
        },
        "uvicorn.error": {
            "handlers": ["default"],
            "level": "INFO",
            "propagate": False,
        },
    },
}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        log_config=UVICORN_LOG_CONFIG,
    )

