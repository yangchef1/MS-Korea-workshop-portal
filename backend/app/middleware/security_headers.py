"""보안 응답 헤더 미들웨어."""
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Container Apps 인그레스가 TLS를 종료하고 HTTP 요청은 HTTPS로 리다이렉트한다.
# 브라우저가 이후 요청도 HTTPS로만 보내도록 HSTS를 1년간 적용한다.
SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
}

# API 응답(참가자 계정 정보 CSV 포함)이 브라우저나 프록시에 캐시되지 않도록 한다.
API_HEADERS = {
    "Cache-Control": "no-store",
}


class SecurityHeadersMiddleware:
    """모든 HTTP 응답에 보안 헤더를 추가하는 ASGI 미들웨어.

    인증 실패(401/403)와 CORS preflight 응답에도 헤더가 붙도록
    가장 바깥 미들웨어로 등록한다.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        extra_headers = dict(SECURITY_HEADERS)
        if scope["path"].startswith("/api/"):
            extra_headers.update(API_HEADERS)

        async def send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in extra_headers.items():
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_with_security_headers)
