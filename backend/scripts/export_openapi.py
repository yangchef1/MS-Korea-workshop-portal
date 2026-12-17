"""FastAPI OpenAPI 명세를 JSON으로 내보낸다.

배포 환경에서는 /openapi.json을 노출하지 않으므로(ENABLE_API_DOCS=false),
URSA 스캔용 명세(msswagger 업로드)는 이 스크립트로 생성한다.

사용법 (app 패키지가 있는 backend/ 폴더에서 실행):
    python scripts/export_openapi.py --server-url https://<backend-fqdn> --output openapi.json
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.getcwd())

from app.main import app  # noqa: E402

# /api/* 인증은 FastAPI 의존성이 아닌 AuthMiddleware가 처리하므로 명세에 직접 추가한다.
_BEARER_SCHEME = {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}


def build_spec(server_url: str | None) -> dict:
    """OpenAPI 명세를 생성하고 서버 주소와 인증 정보를 추가한다."""
    spec = app.openapi()
    if server_url:
        spec["servers"] = [{"url": server_url.rstrip("/")}]

    spec.setdefault("components", {}).setdefault("securitySchemes", {})[
        "bearerAuth"
    ] = _BEARER_SCHEME
    for path, operations in spec.get("paths", {}).items():
        if not path.startswith("/api/"):
            continue
        for operation in operations.values():
            operation.setdefault("security", [{"bearerAuth": []}])
    return spec


def main() -> None:
    parser = argparse.ArgumentParser(description="Export the OpenAPI spec as JSON.")
    parser.add_argument("--server-url", help="API base URL for the spec's servers entry")
    parser.add_argument("--output", help="Output file path (default: stdout)")
    args = parser.parse_args()

    content = json.dumps(build_spec(args.server_url), ensure_ascii=False, indent=2) + "\n"
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(content)
    else:
        # 콘솔 인코딩(예: Windows cp949)과 무관하게 UTF-8로 출력한다.
        sys.stdout.buffer.write(content.encode("utf-8"))


if __name__ == "__main__":
    main()
