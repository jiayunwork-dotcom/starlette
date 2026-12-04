from __future__ import annotations

import threading
from collections.abc import Sequence

import anyio
import httpx
import pytest

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Host, Mount, Route, Router
from starlette.types import Message, Receive, Scope, Send
from tests.types import TestClientFactory

REPORT_ORIGIN = "https://partner.example.org"
OTHER_ORIGIN = "https://other.example.org"


def report_endpoint(request: Request) -> PlainTextResponse:
    return PlainTextResponse("report", status_code=200)


def internal_endpoint(request: Request) -> PlainTextResponse:
    return PlainTextResponse("internal", status_code=200)


def build_app(
    *,
    allow_methods: Sequence[str] = ("GET",),
    allow_headers: Sequence[str] = (),
    allow_credentials: bool = False,
    expose_headers: Sequence[str] = (),
    max_age: int = 600,
) -> Starlette:
    return Starlette(
        routes=[
            Route(
                "/reports",
                endpoint=report_endpoint,
                methods=["GET", "POST"],
                cors_origins=[REPORT_ORIGIN],
            ),
            Route("/internal", endpoint=internal_endpoint),
        ],
        middleware=[
            Middleware(
                CORSMiddleware,
                route_origins=True,
                allow_methods=allow_methods,
                allow_headers=allow_headers,
                allow_credentials=allow_credentials,
                expose_headers=expose_headers,
                max_age=max_age,
            )
        ],
    )


# ---------------------------------------------------------------------------
# Route configuration
# ---------------------------------------------------------------------------


def test_route_cors_origins_fixed_at_construction() -> None:
    origins = [REPORT_ORIGIN]
    route = Route("/reports", endpoint=report_endpoint, cors_origins=origins)
    assert route.cors_origins == (REPORT_ORIGIN,)

    # Mutating the original sequence must not affect the route.
    origins.append("https://mutated.example.org")
    assert route.cors_origins == (REPORT_ORIGIN,)


def test_route_cors_origins_defaults_to_empty() -> None:
    route = Route("/reports", endpoint=report_endpoint)
    assert route.cors_origins == ()


def test_route_cors_origins_wildcard_raises() -> None:
    with pytest.raises(ValueError):
        Route("/reports", endpoint=report_endpoint, cors_origins=["*"])
    with pytest.raises(ValueError):
        Route("/reports", endpoint=report_endpoint, cors_origins=[REPORT_ORIGIN, "*"])


# ---------------------------------------------------------------------------
# Preflight requests
# ---------------------------------------------------------------------------


def test_preflight_allowed_origin_and_method(test_client_factory: TestClientFactory) -> None:
    client = test_client_factory(build_app(allow_methods=["GET", "POST"], allow_headers=["X-Example"]))

    response = client.options(
        "/reports",
        headers={
            "Origin": REPORT_ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "X-Example",
        },
    )
    assert response.status_code == 200
    assert response.text == "OK"
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN
    assert "POST" in response.headers["access-control-allow-methods"]
    assert response.headers["access-control-allow-headers"] == (
        "Accept, Accept-Language, Content-Language, Content-Type, X-Example"
    )
    assert response.headers["vary"] == ("Origin, Access-Control-Request-Method, Access-Control-Request-Headers")


def test_preflight_matches_origin_exactly(test_client_factory: TestClientFactory) -> None:
    client = test_client_factory(build_app(allow_methods=["GET"]))

    # The trailing slash makes this a different origin string.
    response = client.options(
        "/reports",
        headers={"Origin": REPORT_ORIGIN + "/", "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
    assert response.text == "Disallowed CORS origin"

    response = client.options(
        "/reports",
        headers={"Origin": OTHER_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
    assert response.text == "Disallowed CORS origin"


def test_preflight_route_without_cors_origins_denied(test_client_factory: TestClientFactory) -> None:
    client = test_client_factory(build_app(allow_methods=["GET"]))

    response = client.options(
        "/internal",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
    assert response.text == "Disallowed CORS origin"


def test_preflight_method_not_in_allow_methods_denied(test_client_factory: TestClientFactory) -> None:
    # Default allow_methods is GET only.
    client = test_client_factory(build_app())

    response = client.options(
        "/reports",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "POST"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
    assert response.text == "Disallowed CORS method"


def test_preflight_headers_checked_against_allow_headers(test_client_factory: TestClientFactory) -> None:
    client = test_client_factory(build_app(allow_methods=["GET", "POST"], allow_headers=["X-Example"]))

    response = client.options(
        "/reports",
        headers={
            "Origin": REPORT_ORIGIN,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "X-Nope",
        },
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
    assert response.text == "Disallowed CORS headers"


def test_preflight_unknown_path_denied(test_client_factory: TestClientFactory) -> None:
    client = test_client_factory(build_app(allow_methods=["GET"]))

    response = client.options(
        "/missing",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
    assert response.text == "Disallowed CORS origin"


def test_preflight_405_route_denied(test_client_factory: TestClientFactory) -> None:
    app = Starlette(
        routes=[Route("/reports", endpoint=report_endpoint, methods=["GET"], cors_origins=[REPORT_ORIGIN])],
        middleware=[Middleware(CORSMiddleware, route_origins=True, allow_methods=["GET", "POST"])],
    )
    client = test_client_factory(app)

    # The path matches but no route accepts POST, so dispatch would yield 405.
    response = client.options(
        "/reports",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "POST"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
    assert response.text == "Disallowed CORS origin"


def test_preflight_slash_redirect_denied(test_client_factory: TestClientFactory) -> None:
    app = Starlette(
        routes=[Route("/reports/", endpoint=report_endpoint, cors_origins=[REPORT_ORIGIN])],
        middleware=[Middleware(CORSMiddleware, route_origins=True)],
    )
    client = test_client_factory(app)

    # Dispatching "/reports" would produce a redirect-slashes response.
    response = client.options(
        "/reports",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


def test_preflight_first_matching_route_wins(test_client_factory: TestClientFactory) -> None:
    app = Starlette(
        routes=[
            Route("/reports", endpoint=report_endpoint, methods=["GET", "POST"], cors_origins=[REPORT_ORIGIN]),
            Route("/reports", endpoint=internal_endpoint, methods=["POST"], cors_origins=[OTHER_ORIGIN]),
        ],
        middleware=[Middleware(CORSMiddleware, route_origins=True, allow_methods=["GET", "POST"])],
    )
    client = test_client_factory(app)

    response = client.options(
        "/reports",
        headers={"Origin": OTHER_ORIGIN, "Access-Control-Request-Method": "POST"},
    )
    assert response.status_code == 400

    response = client.options(
        "/reports",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "POST"},
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN

    # The first route also handles GET; the second route's origins never win.
    response = client.options(
        "/reports",
        headers={"Origin": OTHER_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


def test_preflight_through_mount_with_inner_router(test_client_factory: TestClientFactory) -> None:
    app = Starlette(
        routes=[
            Mount(
                "/api",
                routes=[Route("/reports", endpoint=report_endpoint, cors_origins=[REPORT_ORIGIN])],
            )
        ],
        middleware=[Middleware(CORSMiddleware, route_origins=True)],
    )
    client = test_client_factory(app)

    response = client.options(
        "/api/reports",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN

    response = client.options(
        "/api/reports",
        headers={"Origin": OTHER_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


def test_preflight_mounted_plain_asgi_app_denied(test_client_factory: TestClientFactory) -> None:
    async def mounted_app(scope: Scope, receive: Receive, send: Send) -> None:  # pragma: no cover
        response = PlainTextResponse("mounted")
        await response(scope, receive, send)

    app = Starlette(
        routes=[Mount("/mounted", app=mounted_app)],
        middleware=[Middleware(CORSMiddleware, route_origins=True)],
    )
    client = test_client_factory(app)

    response = client.options(
        "/mounted/reports",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


def test_preflight_nested_mount_of_plain_asgi_app_denied(test_client_factory: TestClientFactory) -> None:
    async def mounted_app(scope: Scope, receive: Receive, send: Send) -> None:  # pragma: no cover
        response = PlainTextResponse("mounted")
        await response(scope, receive, send)

    app = Starlette(
        routes=[Mount("/api", routes=[Mount("/plain", app=mounted_app)])],
        middleware=[Middleware(CORSMiddleware, route_origins=True)],
    )
    client = test_client_factory(app)

    response = client.options(
        "/api/plain/reports",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


def test_preflight_through_host(test_client_factory: TestClientFactory) -> None:
    router = Router(
        routes=[
            Host(
                "api.example.org",
                app=Router([Route("/reports", endpoint=report_endpoint, cors_origins=[REPORT_ORIGIN])]),
            )
        ]
    )
    app = CORSMiddleware(router, route_origins=True)
    client = test_client_factory(app, base_url="http://api.example.org")

    response = client.options(
        "/reports",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN

    client = test_client_factory(app, base_url="http://www.example.org")
    response = client.options(
        "/reports",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


def test_preflight_does_not_run_endpoint_or_read_body(anyio_backend_name: str) -> None:
    called = False
    receive_called = False

    async def endpoint(request: Request) -> PlainTextResponse:  # pragma: no cover
        nonlocal called
        called = True
        return PlainTextResponse("never")

    async def failing_receive() -> Message:  # pragma: no cover
        nonlocal receive_called
        receive_called = True
        raise AssertionError("preflight must not read the request body")

    async def collect() -> dict[str, object]:
        result: dict[str, object] = {}

        async def send(message: Message) -> None:
            if message["type"] == "http.response.start":
                result["status"] = message["status"]
                result["headers"] = message["headers"]

        app = CORSMiddleware(
            Router([Route("/reports", endpoint=endpoint, cors_origins=[REPORT_ORIGIN])]),
            route_origins=True,
        )
        scope = {
            "type": "http",
            "method": "OPTIONS",
            "path": "/reports",
            "headers": [
                (b"origin", REPORT_ORIGIN.encode()),
                (b"access-control-request-method", b"GET"),
            ],
        }
        await app(scope, failing_receive, send)
        return result

    result = anyio.run(collect, backend=anyio_backend_name)
    assert result["status"] == 200
    assert called is False
    assert receive_called is False


def test_preflight_credentials_and_max_age_settings_apply(test_client_factory: TestClientFactory) -> None:
    client = test_client_factory(build_app(allow_methods=["GET"], allow_credentials=True, max_age=120))

    response = client.options(
        "/reports",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN
    assert response.headers["access-control-allow-credentials"] == "true"
    assert response.headers["access-control-max-age"] == "120"


def test_preflight_mirrors_requested_headers_when_wildcard_allowed(
    test_client_factory: TestClientFactory,
) -> None:
    client = test_client_factory(build_app(allow_methods=["GET"], allow_headers=["*"]))

    response = client.options(
        "/reports",
        headers={
            "Origin": REPORT_ORIGIN,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "X-Custom, X-Other",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN
    assert response.headers["access-control-allow-headers"] == "X-Custom, X-Other"


def test_plain_asgi_app_without_router_denies_preflight_and_strips_header(
    test_client_factory: TestClientFactory,
) -> None:
    async def plain_app(scope: Scope, receive: Receive, send: Send) -> None:
        response = PlainTextResponse(
            "plain",
            headers={"Access-Control-Allow-Origin": "https://leak.example.org"},
        )
        await response(scope, receive, send)

    wrapped = CORSMiddleware(plain_app, route_origins=True)
    client = test_client_factory(wrapped)

    response = client.options(
        "/",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers

    response = client.get("/", headers={"Origin": REPORT_ORIGIN})
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
    assert response.headers["vary"] == "Origin"


# ---------------------------------------------------------------------------
# Actual (non-preflight) requests
# ---------------------------------------------------------------------------


def test_actual_request_authorized_origin_gets_header(test_client_factory: TestClientFactory) -> None:
    client = test_client_factory(build_app(allow_methods=["GET"], expose_headers=["X-Status"]))

    response = client.get("/reports", headers={"Origin": REPORT_ORIGIN})
    assert response.status_code == 200
    assert response.text == "report"
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN
    assert response.headers["access-control-expose-headers"] == "X-Status"
    assert response.headers["vary"] == "Origin"


def test_actual_request_unauthorized_origin_header_removed(test_client_factory: TestClientFactory) -> None:
    client = test_client_factory(build_app(allow_methods=["GET"]))

    response = client.get("/reports", headers={"Origin": OTHER_ORIGIN})
    assert response.status_code == 200
    assert response.text == "report"
    assert "access-control-allow-origin" not in response.headers
    assert response.headers["vary"] == "Origin"


def test_actual_request_route_without_origins_never_authorized(test_client_factory: TestClientFactory) -> None:
    client = test_client_factory(build_app(allow_methods=["GET"]))

    response = client.get("/internal", headers={"Origin": REPORT_ORIGIN})
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
    assert response.headers["vary"] == "Origin"


def test_actual_request_404_and_405_keep_status_without_header(test_client_factory: TestClientFactory) -> None:
    client = test_client_factory(build_app(allow_methods=["GET"]))

    response = client.get("/missing", headers={"Origin": REPORT_ORIGIN})
    assert response.status_code == 404
    assert "access-control-allow-origin" not in response.headers
    assert response.headers["vary"] == "Origin"

    response = client.delete("/reports", headers={"Origin": REPORT_ORIGIN})
    assert response.status_code == 405
    assert "access-control-allow-origin" not in response.headers
    assert response.headers["vary"] == "Origin"


def test_options_without_request_method_header_is_dispatched(test_client_factory: TestClientFactory) -> None:
    endpoint_calls = []

    def options_endpoint(request: Request) -> PlainTextResponse:
        endpoint_calls.append(True)
        return PlainTextResponse("opts-ok", status_code=202)

    app = Starlette(
        routes=[
            Route(
                "/reports",
                endpoint=options_endpoint,
                methods=["OPTIONS"],
                cors_origins=[REPORT_ORIGIN],
            )
        ],
        middleware=[Middleware(CORSMiddleware, route_origins=True, allow_methods=["OPTIONS"])],
    )
    client = test_client_factory(app)

    # OPTIONS with Origin but no Access-Control-Request-Method is an actual
    # request and must be dispatched to the endpoint normally.
    response = client.options("/reports", headers={"Origin": REPORT_ORIGIN})
    assert response.status_code == 202
    assert response.text == "opts-ok"
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN
    assert endpoint_calls == [True]

    # The same request as a preflight is intercepted and never reaches it.
    response = client.options(
        "/reports",
        headers={"Origin": REPORT_ORIGIN, "Access-Control-Request-Method": "OPTIONS"},
    )
    assert response.status_code == 200
    assert response.text == "OK"
    assert endpoint_calls == [True]


def test_actual_request_endpoint_set_header_is_stripped_when_denied(
    test_client_factory: TestClientFactory,
) -> None:
    def leaky_endpoint(request: Request) -> PlainTextResponse:
        return PlainTextResponse(
            "internal",
            headers={"Access-Control-Allow-Origin": "https://evil.example.org"},
        )

    app = Starlette(
        routes=[Route("/internal", endpoint=leaky_endpoint)],
        middleware=[Middleware(CORSMiddleware, route_origins=True)],
    )
    client = test_client_factory(app)

    response = client.get("/internal", headers={"Origin": "https://evil.example.org"})
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
    assert response.headers["vary"] == "Origin"


def test_actual_request_method_must_be_in_allow_methods(test_client_factory: TestClientFactory) -> None:
    app = Starlette(
        routes=[
            Route(
                "/reports",
                endpoint=report_endpoint,
                methods=["GET", "POST"],
                cors_origins=[REPORT_ORIGIN],
            )
        ],
        middleware=[Middleware(CORSMiddleware, route_origins=True, allow_methods=["GET"])],
    )
    client = test_client_factory(app)

    response = client.post("/reports", headers={"Origin": REPORT_ORIGIN})
    assert response.status_code == 200
    assert response.text == "report"
    assert "access-control-allow-origin" not in response.headers
    assert response.headers["vary"] == "Origin"

    response = client.get("/reports", headers={"Origin": REPORT_ORIGIN})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN


def test_actual_request_without_origin_untouched(test_client_factory: TestClientFactory) -> None:
    def header_endpoint(request: Request) -> PlainTextResponse:
        return PlainTextResponse(
            "report",
            headers={"Access-Control-Allow-Origin": "https://endpoint.example.org"},
        )

    app = Starlette(
        routes=[Route("/reports", endpoint=header_endpoint, cors_origins=[REPORT_ORIGIN])],
        middleware=[Middleware(CORSMiddleware, route_origins=True)],
    )
    client = test_client_factory(app)

    response = client.get("/reports")
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://endpoint.example.org"
    assert "vary" not in response.headers


def test_actual_request_existing_vary_is_extended(test_client_factory: TestClientFactory) -> None:
    def vary_endpoint(request: Request) -> PlainTextResponse:
        return PlainTextResponse("report", headers={"Vary": "Accept-Encoding"})

    app = Starlette(
        routes=[Route("/reports", endpoint=vary_endpoint, cors_origins=[REPORT_ORIGIN])],
        middleware=[Middleware(CORSMiddleware, route_origins=True)],
    )
    client = test_client_factory(app)

    response = client.get("/reports", headers={"Origin": REPORT_ORIGIN})
    assert response.headers["vary"] == "Accept-Encoding, Origin"
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN


def test_actual_request_credentials_header_applied(test_client_factory: TestClientFactory) -> None:
    client = test_client_factory(build_app(allow_methods=["GET"], allow_credentials=True))

    allowed = client.get("/reports", headers={"Origin": REPORT_ORIGIN})
    assert allowed.headers["access-control-allow-credentials"] == "true"
    assert allowed.headers["access-control-allow-origin"] == REPORT_ORIGIN

    denied = client.get("/reports", headers={"Origin": OTHER_ORIGIN})
    assert denied.headers["access-control-allow-credentials"] == "true"
    assert "access-control-allow-origin" not in denied.headers


def test_actual_request_through_mount(test_client_factory: TestClientFactory) -> None:
    app = Starlette(
        routes=[
            Mount(
                "/api",
                routes=[Route("/reports", endpoint=report_endpoint, cors_origins=[REPORT_ORIGIN])],
            )
        ],
        middleware=[Middleware(CORSMiddleware, route_origins=True)],
    )
    client = test_client_factory(app)

    response = client.get("/api/reports", headers={"Origin": REPORT_ORIGIN})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN

    response = client.get("/api/reports", headers={"Origin": OTHER_ORIGIN})
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


def test_global_allow_origins_and_regex_ignored_in_route_mode(test_client_factory: TestClientFactory) -> None:
    app = Starlette(
        routes=[Route("/reports", endpoint=report_endpoint, cors_origins=[REPORT_ORIGIN])],
        middleware=[
            Middleware(
                CORSMiddleware,
                route_origins=True,
                allow_origins=["https://global.example.org", "*"],
                allow_origin_regex="https://.*",
            )
        ],
    )
    client = test_client_factory(app)

    # Globally configured origins do not authorize a route that lists none of
    # them in its own cors_origins.
    response = client.get("/reports", headers={"Origin": "https://global.example.org"})
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers

    response = client.options(
        "/reports",
        headers={"Origin": "https://global.example.org", "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers

    response = client.get("/reports", headers={"Origin": REPORT_ORIGIN})
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN


def test_route_mode_works_when_wrapping_starlette_app(test_client_factory: TestClientFactory) -> None:
    app = Starlette(routes=[Route("/reports", endpoint=report_endpoint, cors_origins=[REPORT_ORIGIN])])
    wrapped = CORSMiddleware(app, route_origins=True)
    client = test_client_factory(wrapped)

    response = client.get("/reports", headers={"Origin": REPORT_ORIGIN})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN


def test_route_mode_works_when_wrapping_router(test_client_factory: TestClientFactory) -> None:
    router = Router(routes=[Route("/reports", endpoint=report_endpoint, cors_origins=[REPORT_ORIGIN])])
    wrapped = CORSMiddleware(router, route_origins=True)
    client = test_client_factory(wrapped)

    response = client.get("/reports", headers={"Origin": REPORT_ORIGIN})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN


def test_mode_disabled_keeps_global_behavior(test_client_factory: TestClientFactory) -> None:
    # Without route_origins, per-route cors_origins has no effect and the
    # global allow_origins list is used as before.
    app = Starlette(
        routes=[Route("/reports", endpoint=report_endpoint, cors_origins=[REPORT_ORIGIN])],
        middleware=[Middleware(CORSMiddleware, allow_origins=["https://global.example.org"])],
    )
    client = test_client_factory(app)

    response = client.get("/reports", headers={"Origin": "https://global.example.org"})
    assert response.headers["access-control-allow-origin"] == "https://global.example.org"

    response = client.get("/reports", headers={"Origin": REPORT_ORIGIN})
    assert "access-control-allow-origin" not in response.headers


# ---------------------------------------------------------------------------
# Route ordering / concurrency
# ---------------------------------------------------------------------------


def test_inflight_request_keeps_selected_route_when_order_changes(
    test_client_factory: TestClientFactory,
) -> None:
    entered = threading.Event()
    release = threading.Event()
    result: dict[str, httpx.Response] = {}

    async def slow_endpoint(request: Request) -> JSONResponse:
        entered.set()
        release.wait(timeout=10)
        return JSONResponse({"ok": True})

    routes = [
        Mount(
            "/v1",
            routes=[Route("/reports", endpoint=slow_endpoint, cors_origins=[REPORT_ORIGIN])],
        )
    ]
    app = Starlette(
        routes=routes,
        middleware=[Middleware(CORSMiddleware, route_origins=True)],
    )
    client = test_client_factory(app)

    def worker() -> None:
        result["response"] = client.get("/v1/reports", headers={"Origin": REPORT_ORIGIN})

    thread = threading.Thread(target=worker)
    thread.start()
    assert entered.wait(timeout=10)

    # While the endpoint is awaiting, replace the router's route order with a
    # route that would not authorize this origin.
    app.router.routes[0] = Mount(
        "/v1",
        routes=[Route("/reports", endpoint=report_endpoint, cors_origins=[OTHER_ORIGIN])],
    )
    release.set()
    thread.join(timeout=10)

    response = result["response"]
    assert response.status_code == 200
    # The dispatched request keeps its original authorization decision.
    assert response.headers["access-control-allow-origin"] == REPORT_ORIGIN

    # New requests are matched against the new order.
    new_response = client.get("/v1/reports", headers={"Origin": REPORT_ORIGIN})
    assert "access-control-allow-origin" not in new_response.headers


def test_concurrent_requests_judged_independently(test_client_factory: TestClientFactory) -> None:
    client = test_client_factory(build_app(allow_methods=["GET"]))

    responses: dict[str, httpx.Response] = {}

    def fetch(name: str, origin: str) -> None:
        responses[name] = client.get("/reports", headers={"Origin": origin})

    partner = threading.Thread(target=fetch, args=("partner", REPORT_ORIGIN))
    other = threading.Thread(target=fetch, args=("other", OTHER_ORIGIN))
    partner.start()
    other.start()
    partner.join(timeout=10)
    other.join(timeout=10)

    assert responses["partner"].headers["access-control-allow-origin"] == REPORT_ORIGIN
    assert "access-control-allow-origin" not in responses["other"].headers
