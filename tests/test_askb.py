import asyncio
import json
import shlex
import uuid

import httpx
import pytest
from bilibili_api import Credential
from typer.testing import CliRunner

from bili_cli import config, runtime
from bili_cli.main import app

TID = "abcd1234-1222-4333-8444-555555555555"
OTHER = "abcd4321-1222-4333-8444-555555555555"


def event(kind, run="ours", **payload):
    return {"type": kind, "runId": run, "payload": payload}


class Stream(httpx.AsyncByteStream):
    def __init__(self, server):
        self.server = server

    async def __aiter__(self):
        yield b": heartbeat\n\n"
        self.server.snapshot_read = True
        yield ("data: " + json.dumps(event("thread-history", None, **self.server.snapshot)) + "\n\n").encode()
        for item in self.server.events:
            if item == "stall":
                await asyncio.Event().wait()
            yield ("data: " + json.dumps(item) + "\n\n").encode()
        pytest.fail("must close the stream after history or finish")

    async def aclose(self):
        self.server.closed = True


class Server:
    def __init__(self):
        self.calls = []
        self.pages = [[{"id": TID, "title": "最近", "updatedAt": "today", "unread": True}], [{"id": OTHER}]]
        self.snapshot = {"messages": []}
        self.snapshot_read = self.closed = False
        self.profile = {"code": 0, "data": {"in_allowlist": True}}
        self.receipt = {"accepted": True, "runId": "ours"}
        self.events = [event("text-delta", text="甲"), event("finish", messageId="message")]

    def __call__(self, request):
        path = request.url.path.split("/")[-1]
        self.calls.append(path)
        if path == "threads":
            assert request.method == "GET" and request.url.params["orderBy[direction]"] == "DESC"
            page = int(request.url.params["page"])
            return httpx.Response(200, json={"threads": self.pages[page], "hasMore": page + 1 < len(self.pages)})
        if path == "profile":
            return httpx.Response(200, json=self.profile)
        if path == "followups":
            assert request.url.params["messageId"] == "message" and self.closed
            return httpx.Response(200, json={"questions": ["然后呢？"]})
        assert request.method == "POST" and request.url.params["csrf"] == "csrf-test"
        body = json.loads(request.content)
        if path == "subscribe":
            assert request.headers["accept"] == "text/event-stream"
            self.tid = body["threadId"]
            return httpx.Response(200, stream=Stream(self), headers={"Content-Type": "text/event-stream"})
        assert path == "send-message" and self.snapshot_read and body["threadId"] == self.tid
        assert body["ifIdle"]["streamOptions"]["memory"]["thread"] == {"id": self.tid, "title": body["message"][:30]}
        if isinstance(self.receipt, httpx.Response):
            return self.receipt
        return httpx.Response(200, json=self.receipt)


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("BILI_CLI_HOME", str(tmp_path))
    monkeypatch.delenv("BILI_CLI_STATE_DIR", raising=False)
    monkeypatch.delenv("BILI_CLI_NO_RATE_LIMIT", raising=False)
    config.save_credential(Credential(sessdata="dummy", bili_jct="csrf-test", dedeuserid="1"))
    server = Server()
    monkeypatch.setattr(runtime, "http_client", lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(server), **kw))
    return server


def invoke(*args, error=None, dry=False):
    result = CliRunner().invoke(app, (["--dry-run"] if dry else []) + ["askb", *args])
    doc = json.loads(result.stdout)
    if error:
        assert result.exit_code != 0 and doc["error"]["code"] == error, doc
        return doc["error"]
    assert result.exit_code == 0, doc
    return doc["data"]


@pytest.mark.parametrize("flags", [[], ["--new", "--thread", "abcd"]])
def test_choose_only_reads_recent(server, flags):
    question = "什么 '标题' $x?"
    server.pages[0] *= 7
    detail = invoke("ask", question, *flags, error="invalid_argument")["detail"]
    assert server.calls == ["threads"] and len(detail["recent_threads"]) == 5
    assert shlex.split(detail["new_with"])[-1] == question
    card = detail["recent_threads"][0]
    assert card["id"] == TID[:8] and card["updated"] == "today"
    assert shlex.split(card["ask_with"])[-2:] == [TID[:8], question]


def test_threads(server):
    card = invoke("threads", "--limit", "1")["threads"][0]
    assert card["thread_id"] == TID and card["unread"]
    assert card["history_with"] == "bili askb history abcd1234"
    assert server.calls == ["threads"]


@pytest.mark.parametrize("prefix,code", [("abc", "invalid_argument"), ("abcd", "invalid_argument"), ("ffff", "not_found")])
def test_resolve_errors(server, prefix, code):
    error = invoke("ask", "问题", "--thread", prefix, error=code)
    if prefix == "abcd":
        assert [x["thread_id"] for x in error["detail"]["candidates"]] == [TID, OTHER]
    assert set(server.calls) <= {"threads"}


@pytest.mark.parametrize("flags", [[], ["--reasoning"]])
def test_answer(server, flags, tmp_path):
    server.events = [event("text-delta", "other", text="错"), event("finish", "other"),
                     event("reasoning-delta", text="思"), event("reasoning-delta", text="考"),
                     event("tool-call", toolName="stats"), event("tool-call", toolName="stats"),
                     event("tool-call", "other", toolName="wrong"), event("text-delta", text="乙"), *server.events]
    data = invoke("ask", "问题", "--thread", "ABCD4", *flags)
    assert server.calls == ["threads", "threads", "profile", "subscribe", "send-message", "followups"]
    assert data["thread_id"] == OTHER and data["run_id"] == "ours"
    assert data["answer"] == "乙甲" and data["tools"] == {"stats": 2} and data["followups"] == ["然后呢？"]
    assert data.get("reasoning") == ("思考" if flags else None)
    assert "问题" not in (tmp_path / "audit.log").read_text()
    invoke("ask", "问题", "--new", error="rate_limited")
    assert server.calls.count("send-message") == 1


@pytest.mark.parametrize("active", [True, False])
def test_busy(server, active):
    server.snapshot["activeRunId"] = "running" if active else None
    server.receipt = {"accepted": False}
    err = invoke("ask", "问题", "--thread", TID, error="api_error")
    assert err["detail"] == {"reason": "busy", "history_with": f"bili askb history {TID}"}
    assert server.calls.count("send-message") == int(not active) and server.closed
    assert f"history {TID}" in err["hint"]


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize("profile", [{"data": {"in_allowlist": False}}, {"code": -403}])
def test_denied(server, profile, dry):
    server.profile = profile
    err = invoke("ask", "问题", "--new", error="api_error", dry=dry)
    assert err["detail"]["reason"] == "not_allowed" and "白名单" in err["message"]
    if "code" in profile:
        assert err["detail"]["bili_code"] == -403
    assert server.calls == ["profile"]


def test_page_cap(server):
    server.pages = [server.pages[0]] * 6
    err = invoke("history", "ffff", error="not_found")
    assert server.calls == ["threads"] * 5 and "500" in err["hint"]


def test_send_denied(server):
    server.receipt = httpx.Response(403)
    err = invoke("ask", "问题", "--new", error="api_error")
    assert err["detail"]["reason"] == "not_allowed" and "权限" in err["hint"]


def test_timeout_no_resend(server, tmp_path):
    server.events = ["stall"]
    err = invoke("ask", "问题", "--new", "--timeout", "1", error="network_error")
    assert server.calls == ["profile", "subscribe", "send-message"] and server.closed
    assert uuid.UUID(server.tid).version == 4 and f"history {server.tid}" in err["hint"]
    assert json.loads((tmp_path / "audit.log").read_text())["action"] == "askb"


def test_uncertain_receipt(server):
    server.receipt = httpx.Response(502)
    err = invoke("ask", "问题", "--new", error="network_error")
    assert f"history {server.tid}" in err["hint"] and "csrf-test" not in str(err)
    assert server.calls.count("send-message") == 1


def test_preview(server, tmp_path):
    assert invoke("ask", "问题", "--new", dry=True)["message"] == "问题"
    assert server.calls == ["profile"] and not (tmp_path / "audit.log").exists()


def test_history(server):
    server.snapshot = {"messages": [{"role": "assistant"},
        {"role": "signal", "content": {"parts": [{"type": "text", "text": "问题"}]}},
        {"role": "assistant", "createdAt": "now", "content": {"parts": [
        {"type": "text", "text": "A"}, {"type": "reasoning", "text": "hidden"}, {"type": "text", "text": "B"}]}}]}
    data = invoke("history", "abcd1", "--limit", "2")
    assert data["messages"] == [{"role": "user", "time": None, "text": "问题"},
                                {"role": "assistant", "time": "now", "text": "AB"}]
    assert data["has_more"]
    assert server.closed and server.calls == ["threads", "threads", "subscribe"]
