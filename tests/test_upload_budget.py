from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any

import anyio
import pytest

from starlette.applications import Starlette
from starlette.datastructures import UploadBudget, UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import Mount
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from tests.types import TestClientFactory

BOUNDARY = "budgetboundary"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def multipart_body(
    files: list[tuple[str, str, bytes, str]] | None = None,
    fields: list[tuple[str, str]] | None = None,
    boundary: str = BOUNDARY,
) -> bytes:
    """Build a raw multipart/form-data request body."""
    chunks: list[bytes] = []
    for name, value in fields or []:
        chunks.append(f"--{boundary}\r\n".encode("latin-1"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("latin-1"))
        chunks.append(value.encode("utf-8") + b"\r\n")
    for name, filename, payload, content_type in files or []:
        chunks.append(f"--{boundary}\r\n".encode("latin-1"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode("latin-1"))
        chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("latin-1"))
        chunks.append(payload + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("latin-1"))
    return b"".join(chunks)


def single_file_body(
    payload: bytes,
    *,
    name: str = "file",
    filename: str = "upload.txt",
    content_type: str = "text/plain",
    boundary: str = BOUNDARY,
) -> bytes:
    return multipart_body(
        files=[(name, filename, payload, content_type)],
        boundary=boundary,
    )


def split_file_payload(
    payload: bytes,
    first_len: int,
    *,
    name: str = "file",
    filename: str = "upload.txt",
    content_type: str = "text/plain",
    boundary: str = BOUNDARY,
) -> tuple[bytes, bytes]:
    """Split a single-file multipart body after ``first_len`` payload bytes."""
    head = (
        f"--{boundary}\r\n".encode("latin-1")
        + f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode("latin-1")
        + f"Content-Type: {content_type}\r\n\r\n".encode("latin-1")
    )
    tail = b"\r\n" + f"--{boundary}--\r\n".encode("latin-1")
    return head + payload[:first_len], payload[first_len:] + tail


def make_scope(content_type: str | None = f"multipart/form-data; boundary={BOUNDARY}") -> Scope:
    headers: list[tuple[bytes, bytes]] = []
    if content_type is not None:
        headers.append((b"content-type", content_type.encode("latin-1")))
    return {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": "/",
        "raw_path": b"/",
        "root_path": "",
        "scheme": "http",
        "query_string": b"",
        "headers": headers,
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }


def fixed_receive(body: bytes) -> Receive:
    async def receive() -> Message:
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


def parking_receive(
    first_chunk: bytes,
    second_chunk: bytes,
    parked: anyio.Event,
    release: anyio.Event | None = None,
) -> Receive:
    """Receive ``first_chunk`` once, then park (signalling ``parked``) until
    ``release`` is set or the containing cancel scope is cancelled."""
    calls = 0

    async def receive() -> Message:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": first_chunk, "more_body": True}
        parked.set()
        if release is not None:
            await release.wait()
        else:
            await anyio.sleep_forever()
        return {"type": "http.request", "body": second_chunk, "more_body": False}

    return receive


def disconnect_after_first_chunk_receive(first_chunk: bytes) -> Receive:
    calls = 0

    async def receive() -> Message:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": first_chunk, "more_body": True}
        return {"type": "http.disconnect"}

    return receive


async def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    with anyio.fail_after(timeout):
        while not predicate():
            await anyio.sleep(0.01)


def budget_echo_app(budget: UploadBudget) -> ASGIApp:
    """App that parses with the budget, reports occupancy and file contents,
    then closes the request (returning all quota)."""

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        form = await request.form(upload_budget=budget)
        used_during_parse = budget.used_bytes
        files: list[dict[str, Any]] = []
        for key, value in form.multi_items():
            if isinstance(value, UploadFile):
                content = await value.read()
                files.append(
                    {
                        "key": key,
                        "filename": value.filename,
                        "size": value.size,
                        "content": content.decode("latin-1"),
                    }
                )
        await request.close()
        response = JSONResponse({"used": used_during_parse, "files": files})
        await response(scope, receive, send)

    return app


def budget_keep_app(budget: UploadBudget, holder: dict[str, Any]) -> ASGIApp:
    """App that parses with the budget but deliberately keeps the form open."""

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        form = await request.form(upload_budget=budget)
        holder["request"] = request
        holder["form"] = form
        response = JSONResponse({"used": budget.used_bytes})
        await response(scope, receive, send)

    return app


# ---------------------------------------------------------------------------
# UploadBudget construction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [-1, -100, 1.0, 1.5, 10.0, "10", b"10", True, False, None, object()])
def test_upload_budget_rejects_illegal_max_bytes(value: Any) -> None:
    with pytest.raises(ValueError):
        UploadBudget(value)


@pytest.mark.parametrize("value", [0, 1, 1024, 10**9])
def test_upload_budget_accepts_non_negative_integers(value: int) -> None:
    budget = UploadBudget(value)
    assert budget.max_bytes == value
    assert budget.used_bytes == 0


def test_upload_budget_used_bytes_is_read_only_state() -> None:
    budget = UploadBudget(10)
    assert budget.used_bytes == 0
    # The public surface is the constructor plus `used_bytes`.
    assert not hasattr(budget, "acquire")


# ---------------------------------------------------------------------------
# Accounting and refund semantics at the UploadFile level
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_upload_file_budget_reserve_and_close_refunds_once() -> None:
    budget = UploadBudget(100)
    session = budget._register_session()
    stream: SpooledTemporaryFile[bytes] = SpooledTemporaryFile(max_size=1024 * 1024)
    upload = UploadFile(
        file=stream,  # type: ignore[arg-type]
        size=0,
        filename="a.txt",
        budget=budget,
        budget_session=session,
    )

    await upload.write(b"a" * 10)
    assert budget.used_bytes == 10
    await upload.write(b"b" * 20)
    assert budget.used_bytes == 30
    # Empty writes reserve nothing.
    await upload.write(b"")
    assert budget.used_bytes == 30

    await upload.close()
    assert budget.used_bytes == 0
    # Repeated close refunds only once.
    await upload.close()
    assert budget.used_bytes == 0

    await budget._release(0)
    budget._unregister_session(session)


@pytest.mark.anyio
async def test_form_close_and_request_close_refund_each_file_once() -> None:
    budget = UploadBudget(100)
    request = Request(make_scope(), fixed_receive(single_file_body(b"x" * 12)))
    form = await request.form(upload_budget=budget)
    upload = form["file"]
    assert isinstance(upload, UploadFile)
    assert budget.used_bytes == 12

    await upload.close()
    assert budget.used_bytes == 0
    # Interleaved closes: FormData.close and Request.close both reach the same
    # idempotent UploadFile.close.
    await form.close()
    assert budget.used_bytes == 0
    await form.close()
    await request.close()
    assert budget.used_bytes == 0


@pytest.mark.anyio
async def test_form_context_manager_shares_and_returns_budget() -> None:
    budget = UploadBudget(64)
    payload = b"hello budget"
    request = Request(make_scope(), fixed_receive(single_file_body(payload)))

    async with request.form(upload_budget=budget) as form:
        assert budget.used_bytes == len(payload)
        upload = form["file"]
        assert isinstance(upload, UploadFile)
        assert await upload.read() == payload
        # Files returned by a completed parse are no longer writable.
        with pytest.raises(ValueError):
            await upload.write(b"more")

    # Exiting the form context closed every file and returned the quota.
    assert budget.used_bytes == 0


@pytest.mark.anyio
async def test_await_style_form_also_seals_files() -> None:
    budget = UploadBudget(64)
    request = Request(make_scope(), fixed_receive(single_file_body(b"abc")))
    form = await request.form(upload_budget=budget)
    upload = form["file"]
    assert isinstance(upload, UploadFile)
    with pytest.raises(ValueError, match="not allowed after the form has been parsed"):
        await upload.write(b"x")
    await form.close()


@pytest.mark.anyio
async def test_multiple_files_accounted_and_closed_individually() -> None:
    budget = UploadBudget(100)
    body = multipart_body(
        files=[
            ("file", "a.txt", b"abc", "text/plain"),
            ("file", "b.txt", b"xxxxx", "text/plain"),
        ]
    )
    request = Request(make_scope(), fixed_receive(body))
    form = await request.form(upload_budget=budget)
    uploads = form.getlist("file")
    assert len(uploads) == 2
    assert all(isinstance(item, UploadFile) for item in uploads)
    first_upload = uploads[0]
    assert isinstance(first_upload, UploadFile)
    assert budget.used_bytes == 8

    await first_upload.close()
    assert budget.used_bytes == 5
    await form.close()
    assert budget.used_bytes == 0


@pytest.mark.anyio
async def test_multipart_field_bytes_are_not_counted() -> None:
    budget = UploadBudget(100)
    body = multipart_body(
        files=[("file", "a.txt", b"abc", "text/plain")],
        fields=[("note", "x" * 100), ("other", "value")],
    )
    request = Request(make_scope(), fixed_receive(body))
    form = await request.form(upload_budget=budget)
    assert form["note"] == "x" * 100
    assert form["other"] == "value"
    # Only the 3 file payload bytes count, not the 100+ field bytes/framing.
    assert budget.used_bytes == 3
    await request.close()
    assert budget.used_bytes == 0


@pytest.mark.anyio
async def test_budget_without_content_type_yields_empty_form() -> None:
    budget = UploadBudget(10)
    request = Request(make_scope(None), fixed_receive(b""))
    form = await request.form(upload_budget=budget)
    assert len(form) == 0
    assert budget.used_bytes == 0


@pytest.mark.anyio
async def test_zero_byte_file_fits_zero_budget_and_refunds_nothing() -> None:
    budget = UploadBudget(0)
    body = single_file_body(b"")
    request = Request(make_scope(), fixed_receive(body))
    form = await request.form(upload_budget=budget)
    assert budget.used_bytes == 0
    upload = form["file"]
    assert isinstance(upload, UploadFile)
    assert upload.size == 0
    assert await upload.read() == b""
    await form.close()
    assert budget.used_bytes == 0


@pytest.mark.anyio
async def test_memory_and_disk_share_quota_and_rollover_does_not_recount() -> None:
    # Larger than MultiPartParser.spool_max_size (1MB), so the spooled file
    # rolls over to disk; the budget must still count the payload once.
    payload = b"z" * (1024 * 1024 + 123)
    budget = UploadBudget(4 * 1024 * 1024)
    request = Request(make_scope(), fixed_receive(single_file_body(payload)))
    form = await request.form(upload_budget=budget)
    assert budget.used_bytes == len(payload)
    upload = form["file"]
    assert isinstance(upload, UploadFile)
    assert await upload.read() == payload
    await form.close()
    assert budget.used_bytes == 0


@pytest.mark.anyio
async def test_two_requests_share_one_budget_object() -> None:
    budget = UploadBudget(100)
    request_a = Request(make_scope(), fixed_receive(single_file_body(b"a" * 10)))
    request_b = Request(
        make_scope(),
        fixed_receive(single_file_body(b"b" * 20, name="g", filename="b.txt")),
    )

    form_a = await request_a.form(upload_budget=budget)
    assert budget.used_bytes == 10
    form_b = await request_b.form(upload_budget=budget)
    assert budget.used_bytes == 30

    await form_a.close()
    assert budget.used_bytes == 20
    await form_b.close()
    assert budget.used_bytes == 0


# ---------------------------------------------------------------------------
# Limit enforcement
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_exact_budget_fit_is_accepted() -> None:
    payload = b"<file content>"  # 14 bytes
    budget = UploadBudget(len(payload))
    request = Request(make_scope(), fixed_receive(single_file_body(payload)))
    form = await request.form(upload_budget=budget)
    assert budget.used_bytes == len(payload)
    await form.close()
    assert budget.used_bytes == 0


@pytest.mark.anyio
async def test_single_form_over_budget_raises_413_and_releases_all() -> None:
    budget = UploadBudget(10)
    request = Request(make_scope(), fixed_receive(single_file_body(b"<file content>")))
    with pytest.raises(HTTPException) as exc_info:
        await request.form(upload_budget=budget)
    assert exc_info.value.status_code == 413
    # The rejected form closed all of its files and returned its reservation.
    assert budget.used_bytes == 0


def test_budget_exceeded_through_starlette_returns_413(
    test_client_factory: TestClientFactory,
) -> None:
    budget = UploadBudget(10)
    starlette_app = Starlette(routes=[Mount("/", app=budget_echo_app(budget))])
    client = test_client_factory(starlette_app)
    response = client.post(
        "/",
        content=single_file_body(b"x" * 20),
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"},
    )
    assert response.status_code == 413
    assert budget.used_bytes == 0


def test_budget_exceeded_raw_app_raises_http_exception(
    test_client_factory: TestClientFactory,
) -> None:
    budget = UploadBudget(10)
    client = test_client_factory(budget_echo_app(budget))
    with pytest.raises(HTTPException) as exc_info:
        client.post(
            "/",
            content=single_file_body(b"x" * 20),
            headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"},
        )
    assert exc_info.value.status_code == 413
    assert budget.used_bytes == 0


# ---------------------------------------------------------------------------
# Shared usage through the repository's multipart file fixtures
# ---------------------------------------------------------------------------


def test_budget_form_upload_with_tmpdir_file(tmpdir: Path, test_client_factory: TestClientFactory) -> None:
    budget = UploadBudget(1024)
    payload = b"<budget file content>"
    path = os.path.join(tmpdir, "budget_upload.txt")
    with open(path, "wb") as file:
        file.write(payload)

    client = test_client_factory(budget_echo_app(budget))
    with open(path, "rb") as upload:
        response = client.post("/", files={"test": upload})

    assert response.status_code == 200
    data = response.json()
    assert data["used"] == len(payload)
    assert data["files"] == [
        {
            "key": "test",
            "filename": "budget_upload.txt",
            "size": len(payload),
            "content": payload.decode(),
        }
    ]
    # The app called Request.close(), so the quota is fully returned.
    assert budget.used_bytes == 0


def test_budget_form_with_text_fields_and_file(tmpdir: Path, test_client_factory: TestClientFactory) -> None:
    budget = UploadBudget(1024)
    payload = b"file-bytes"
    path = os.path.join(tmpdir, "mixed.txt")
    with open(path, "wb") as file:
        file.write(payload)

    client = test_client_factory(budget_echo_app(budget))
    with open(path, "rb") as upload:
        response = client.post(
            "/",
            data={"note": "a" * 100, "other": "value"},
            files={"test": upload},
        )

    assert response.status_code == 200
    data = response.json()
    # Text fields are parsed normally but never draw budget.
    assert data["used"] == len(payload)
    assert data["files"][0]["content"] == payload.decode()
    assert budget.used_bytes == 0


def test_same_budget_shared_by_two_sequential_requests(tmpdir: Path, test_client_factory: TestClientFactory) -> None:
    budget = UploadBudget(100)
    app = Starlette(routes=[Mount("/", app=budget_echo_app(budget))])
    path1 = os.path.join(tmpdir, "one.txt")
    path2 = os.path.join(tmpdir, "two.txt")
    with open(path1, "wb") as file:
        file.write(b"12345")
    with open(path2, "wb") as file:
        file.write(b"abcdefgh")

    # A persistent client keeps one event loop/portal across requests, which is
    # the scope in which an UploadBudget is shared.
    with test_client_factory(app) as client:
        with open(path1, "rb") as upload1, open(path2, "rb") as upload2:
            response1 = client.post("/", files={"test": upload1})
            response2 = client.post("/", files={"test": upload2})

    assert response1.status_code == 200
    assert response2.status_code == 200
    assert response1.json()["used"] == 5
    assert response2.json()["used"] == 8
    assert budget.used_bytes == 0


def test_returned_files_keep_quota_until_explicitly_closed(
    tmpdir: Path, test_client_factory: TestClientFactory
) -> None:
    budget = UploadBudget(100)
    holder: dict[str, Any] = {}
    app = Starlette(routes=[Mount("/", app=budget_keep_app(budget, holder))])
    path = os.path.join(tmpdir, "kept.txt")
    payload = b"keep me open"
    with open(path, "wb") as file:
        file.write(payload)

    with test_client_factory(app) as client:
        with open(path, "rb") as upload:
            response = client.post("/", files={"test": upload})
        assert response.status_code == 200
        assert response.json()["used"] == len(payload)
        # The form was returned and the app did not close it: quota stays used.
        assert budget.used_bytes == len(payload)

        assert client.portal is not None
        client.portal.call(holder["form"].close)
        assert budget.used_bytes == 0


# ---------------------------------------------------------------------------
# Concurrent parsing, eviction and the "returned files cannot be evicted" rule
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_budget_evicts_other_parsing_form_to_fit_newcomer() -> None:
    budget = UploadBudget(10)
    payload_a = b"0123456789"  # 10 bytes total; 6 arrive in the first chunk
    first_a, second_a = split_file_payload(payload_a, 6)
    parked_a = anyio.Event()
    done_a = anyio.Event()
    receive_a = parking_receive(first_a, second_a, parked_a)
    request_a = Request(make_scope(), receive_a)
    outcome_a: dict[str, Any] = {}

    async def parse_a() -> None:
        try:
            outcome_a["form"] = await request_a.form(upload_budget=budget)
        except BaseException as exc:  # captured for the assertions below
            outcome_a["exc"] = exc
        finally:
            done_a.set()

    payload_b = b"BBBBBB"  # 6 bytes; with A holding 6 the budget (10) is tight
    request_b = Request(
        make_scope(),
        fixed_receive(single_file_body(payload_b, name="g", filename="b.txt")),
    )

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(parse_a)
        # Poll until A's first chunk has been reserved; the first poll may
        # yield before A's task is scheduled.
        await wait_until(lambda: budget.used_bytes == 6)

        form_b = await request_b.form(upload_budget=budget)
        upload_b = form_b["g"]
        assert isinstance(upload_b, UploadFile)
        assert await upload_b.read() == payload_b
        assert budget.used_bytes == 6
        await form_b.close()
        await done_a.wait()

    # The parked form was evicted with HTTPException(413); the newcomer won.
    assert "form" not in outcome_a
    evicted = outcome_a.get("exc")
    assert isinstance(evicted, HTTPException)
    assert evicted.status_code == 413
    assert budget.used_bytes == 0


@pytest.mark.anyio
async def test_returned_completed_form_cannot_be_evicted() -> None:
    budget = UploadBudget(10)
    # Form A completed and its files are still open, holding 8 bytes.
    form_a = await Request(make_scope(), fixed_receive(single_file_body(b"12345678"))).form(upload_budget=budget)
    assert budget.used_bytes == 8

    # Form B asks for 5 more bytes: vacating other *parsing* forms cannot help
    # because A has already been returned and is not an active session.
    request_b = Request(make_scope(), fixed_receive(single_file_body(b"12345")))
    with pytest.raises(HTTPException) as exc_info:
        await request_b.form(upload_budget=budget)
    assert exc_info.value.status_code == 413

    # A's files were left untouched and still hold their quota.
    assert budget.used_bytes == 8
    await form_a.close()
    assert budget.used_bytes == 0


@pytest.mark.anyio
async def test_applicant_rejected_only_when_evicting_others_is_insufficient() -> None:
    budget = UploadBudget(10)
    # Current applicant B has already reserved 8 bytes and has 5 more in a
    # later chunk; another parsing form A holds 1 byte and is parked.
    first_b, second_b = split_file_payload(b"B" * 13, 8, name="b", filename="b.txt")
    parked_b = anyio.Event()
    release_b = anyio.Event()
    receive_b = parking_receive(first_b, second_b, parked_b, release_b)
    request_b = Request(make_scope(), receive_b)
    outcome_b: dict[str, Any] = {}
    done_b = anyio.Event()

    async def parse_b() -> None:
        try:
            outcome_b["form"] = await request_b.form(upload_budget=budget)
        except BaseException as exc:
            outcome_b["exc"] = exc
        finally:
            done_b.set()

    # A holds one byte via a completed first chunk and then parks.
    first_a, second_a = split_file_payload(b"A", 1)
    parked_a = anyio.Event()
    receive_a = parking_receive(first_a, second_a, parked_a)
    request_a = Request(make_scope(), receive_a)
    outcome_a: dict[str, Any] = {}

    async def parse_a() -> None:
        try:
            outcome_a["form"] = await request_a.form(upload_budget=budget)
        except BaseException as exc:
            outcome_a["exc"] = exc

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(parse_a)
        await parked_a.wait()
        await wait_until(lambda: budget.used_bytes == 1)

        task_group.start_soon(parse_b)
        await parked_b.wait()
        await wait_until(lambda: budget.used_bytes == 9)

        # Deliver B's remaining chunk: its 5 new bytes cannot fit even if A
        # is vacated (B already holds 8; 8 + 5 > 10). The budget rejects B
        # without evicting the still-parked A.
        release_b.set()
        await done_b.wait()

        rejected = outcome_b.get("exc")
        assert isinstance(rejected, HTTPException)
        assert rejected.status_code == 413
        assert "form" not in outcome_b
        # A was left alone and is still parsing.
        assert "form" not in outcome_a and "exc" not in outcome_a
        assert budget.used_bytes == 1  # only A's byte remains charged

        task_group.cancel_scope.cancel()

    # Group cancellation tears down parked A and its cleanup returns its byte.
    await wait_until(lambda: budget.used_bytes == 0)
    assert budget.used_bytes == 0


# ---------------------------------------------------------------------------
# Re-entrancy and budget identity on a single Request
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_reentrant_budgeted_form_call_raises_runtime_error() -> None:
    budget = UploadBudget(1000)
    first_chunk, second_chunk = split_file_payload(b"z" * 10, 5)
    parked = anyio.Event()
    receive = parking_receive(first_chunk, second_chunk, parked)
    request = Request(make_scope(), receive)
    outcome: dict[str, Any] = {}

    async def first_parse() -> None:
        try:
            outcome["form"] = await request.form(upload_budget=budget)
        except BaseException as exc:
            outcome["exc"] = exc

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(first_parse)
        await parked.wait()
        await wait_until(lambda: budget.used_bytes == 5)

        with pytest.raises(RuntimeError, match="already in progress"):
            await request.form(upload_budget=budget)
        # A re-entrant call without a budget is also rejected because the
        # in-progress parse carries a budget.
        with pytest.raises(RuntimeError, match="already in progress"):
            await request.form()

        task_group.cancel_scope.cancel()

    await wait_until(lambda: budget.used_bytes == 0)


@pytest.mark.anyio
async def test_reentrant_budgeted_call_during_unbudgeted_parse_raises_runtime_error() -> None:
    first_chunk, second_chunk = split_file_payload(b"z" * 10, 5)
    parked = anyio.Event()
    receive = parking_receive(first_chunk, second_chunk, parked)
    request = Request(make_scope(), receive)

    async def first_parse() -> None:
        await request.form()

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(first_parse)
        await parked.wait()
        with pytest.raises(RuntimeError, match="already in progress"):
            await request.form(upload_budget=UploadBudget(100))
        task_group.cancel_scope.cancel()


@pytest.mark.anyio
async def test_completed_form_reuses_same_budget_and_rejects_other() -> None:
    budget = UploadBudget(100)
    request = Request(make_scope(), fixed_receive(single_file_body(b"abc")))

    form1 = await request.form(upload_budget=budget)
    form2 = await request.form(upload_budget=budget)
    assert form2 is form1

    with pytest.raises(ValueError, match="different UploadBudget"):
        await request.form(upload_budget=UploadBudget(100))

    # A repeated call without a budget keeps the legacy caching behavior.
    form3 = await request.form()
    assert form3 is form1

    await form1.close()
    assert budget.used_bytes == 0


@pytest.mark.anyio
async def test_budget_after_an_unbudgeted_parse_is_rejected() -> None:
    request = Request(make_scope(), fixed_receive(single_file_body(b"abc")))
    await request.form()
    with pytest.raises(ValueError, match="different UploadBudget"):
        await request.form(upload_budget=UploadBudget(100))
    await request.close()


@pytest.mark.anyio
async def test_unbudgeted_form_caching_keeps_legacy_behavior() -> None:
    request = Request(make_scope(), fixed_receive(single_file_body(b"abc")))
    form1 = await request.form()
    form2 = await request.form()
    assert form2 is form1
    await request.close()


@pytest.mark.anyio
async def test_urlencoded_form_ignores_budget() -> None:
    budget = UploadBudget(100)
    body = b"some=data&second=value"
    request = Request(make_scope("application/x-www-form-urlencoded"), fixed_receive(body))
    form = await request.form(upload_budget=budget)
    assert form["some"] == "data"
    assert form["second"] == "value"
    assert budget.used_bytes == 0
    await request.close()


# ---------------------------------------------------------------------------
# Failure cleanup: disconnect
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_disconnect_after_file_bytes_closes_files_and_refunds() -> None:
    budget = UploadBudget(100)
    first_chunk, _second = split_file_payload(b"d" * 7, 7)
    receive = disconnect_after_first_chunk_receive(first_chunk)
    request = Request(make_scope(), receive)

    with pytest.raises(ClientDisconnect):
        await request.form(upload_budget=budget)
    assert budget.used_bytes == 0
