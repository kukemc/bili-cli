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
        self.messages = httpx.Response(200, json={"messages": []})
        self.suggestions = []
        self.files = {"code": 0, "data": {"items": []}}
        self.link = {"code": 0, "data": {"url": "https://example.org/file", "expiresAt": 1234567890000}}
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
        if path == "list":
            assert request.method == "GET" and set(request.url.params) == {"threadId"}
            return httpx.Response(200, json=self.files.pop(0) if isinstance(self.files, list) else self.files)
        if path == "link":
            assert request.method == "GET" and "csrf" not in request.url.params
            self.link_params = dict(request.url.params)
            return httpx.Response(200, json=self.link)
        if path == "home_cards":
            assert request.method == "GET" and not request.url.query
            return httpx.Response(200, json={"data": {"web": {"cards": self.suggestions}}})
        if path == "messages":
            assert request.method == "GET" and self.closed
            assert dict(request.url.params) == {"threadId": self.tid, "page": "0", "perPage": "50", "agentId": "askb"}
            return self.messages
        if path == "followups":
            assert request.url.params["messageId"] == "message" and self.closed
            return httpx.Response(200, json={"questions": ["然后呢？"]})
        assert request.method == "POST" and request.url.params["csrf"] == "csrf-test"
        if path in ("rename", "delete"):
            assert request.url.params["threadId"] == TID
            if path == "delete":
                assert not request.content
                return httpx.Response(200, json={"result": "Thread deleted"})
            assert json.loads(request.content) == {"title": "新标题"}
            return httpx.Response(200, json={"id": TID, "title": "新标题"})
        body = json.loads(request.content)
        if path == "abort":
            assert body == {"threadId": TID}
            return httpx.Response(200, json={"success": True})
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


def invoke(*args, error=None, dry=False, raw=False):
    flags = (["--dry-run"] if dry else []) + (["--raw"] if raw else [])
    result = CliRunner().invoke(app, [*flags, "askb", *args])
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
    assert server.calls == ["threads", "threads", "profile", "list", "subscribe", "send-message", "followups", "messages", "list"]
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
    assert server.closed and server.calls == ["threads", "threads", "subscribe", "list"]


@pytest.mark.parametrize("args,path,expected", [
    (["rename", "abcd1", "新标题"], "rename", {"title": "新标题"}),
    (["delete", "abcd1", "--yes"], "delete", {"deleted": True}),
    (["stop", "abcd1"], "abort", {"stop_requested": True}),
])
def test_manage(server, tmp_path, args, path, expected):
    preview = invoke(*args, dry=True)
    assert preview["dry_run"] and preview["title"] == "最近" and preview["thread_id"] == TID
    assert server.calls == ["threads", "threads"] and not (tmp_path / "audit.log").exists()
    assert invoke(*args) == {"thread_id": TID, **expected}
    assert json.loads((tmp_path / "audit.log").read_text())["params"]["action"] == args[0]
    invoke(*args, error="rate_limited")
    assert server.calls.count(path) == 1


def test_delete_confirmation(server):
    err = invoke("delete", "abcd1", error="invalid_argument")
    assert err["detail"] == {"thread_id": TID, "title": "最近", "delete_with": f"bili askb delete {TID} --yes"}
    invoke("rename", TID, "  ", error="invalid_argument")
    assert server.calls == ["threads", "threads"]


def test_suggest(server):
    preset = {"id": "review", "args": {"bvid": "BVtest", "avid": "123"}}
    server.suggestions = [{"type": "scheduled_task", "question": "跳过"},
                          {"type": "text", "card_title": "画像", "question": "粉丝 '兴趣'？"},
                          {"type": "video", "card_title": "稿件", "question": "复盘", "preset": preset}]
    text, video = invoke("suggest")["cards"]
    assert shlex.split(text["ask_with"]) == ["bili", "askb", "ask", "--new", text["question"]]
    assert text["title"] == "画像" and video["preset"] == preset and video["bvid"] == "BVtest"
    assert "只发送问题文本" in video["note"] and server.calls == ["home_cards"]


def test_cards(server):
    def part(tool, result):
        return {"toolInvocation": {"toolName": tool, "result": result}}

    def message(mid, role, *parts):
        return {"id": mid, "role": role, "content": {"parts": list(parts)}}

    link = part("linkcard", {"card": {"type": "link", "title": "详情", "url": "https://example.org"}})
    chart = part("render_chart", {"spec": {"title": "播放", "data": {"values": [1, 2, 3]}}})
    large = part("render_preset_chart", {"spec": {"description": "趋势", "data": {"values": [1] * 5000}}})
    server.messages = httpx.Response(200, json={"messages": [message("old", "assistant", link),
        message("message", "user", link), message("message", "assistant", link, chart, large)]})
    cards = invoke("ask", "问题", "--new")["cards"]
    assert len(cards) == 3
    assert cards[0] == {"tool": "linkcard", "kind": "link", "type": "link", "title": "详情", "url": "https://example.org"}
    assert cards[1] == {"tool": "render_chart", "kind": "chart", "type": "chart", "title": "播放", "point_count": 3,
                        "spec": {"title": "播放", "data": {"values": [1, 2, 3]}}}
    assert cards[2]["title"] == "趋势" and cards[2]["point_count"] == 5000
    assert cards[2]["truncated"] and 0 < len(cards[2]["spec"]["data"]["values"]) < 5000
    assert len(json.dumps(cards[2], ensure_ascii=False).encode()) <= 3000


@pytest.mark.parametrize("raw", [False, True])
def test_generic_tools(server, raw):
    tools = [("show_aicover", {"card": {"type": "cover", "url": "image"}}),
             ("show_data_auth_card", {"card": {"type": "auth", "id": 1}}),
             ("show_scheduled_task_card", {"card": {"type": "scheduled_task_confirmation", "id": 2}}),
             ("other_tool", {"nested": [{"more": {"text": "字" * 5000}}]})]
    queries = [(tool, "x" * 5000) for tool in ("askb_data_query", "askb_data_list", "skill")]
    parts = [{"toolInvocation": {"toolName": tool, "result": result}} for tool, result in tools + queries]
    server.messages = httpx.Response(200, json={"messages": [
        {"id": "message", "role": "assistant", "content": {"parts": parts}}]})
    cards = invoke("ask", "问题", "--new", raw=raw)["cards"]
    for (tool, result), card in zip(tools[:3], cards):
        assert card == {"tool": tool, "kind": result["card"]["type"], **result["card"]}
    assert cards[3]["kind"] == "raw" and cards[3]["tool"] == "other_tool"
    if raw:
        assert cards[3]["result"] == tools[3][1]
        assert [(card["tool"], card["result"]) for card in cards[4:]] == queries
    else:
        assert len(cards) == 4 and cards[3]["truncated"]
        assert len(json.dumps(cards[3], ensure_ascii=False).encode()) <= 3000


def test_messages_failure_keeps_answer(server):
    server.messages = httpx.Response(502)
    result = invoke("ask", "问题", "--new")
    assert result["answer"] == "甲" and result["cards"] == [] and result["followups"]
    assert server.calls.count("send-message") == 1


def test_files_empty_and_errors(server):
    data = invoke("files", "abcd1")
    assert data["thread_id"] == TID and not data["files"] and data["note"]
    invoke("files", TID, "--link", "missing", error="not_found")
    invoke("files", TID, "--link", "missing", "--purpose", "other", error="invalid_argument")
    assert "link" not in server.calls
    server.files = {"code": -101}
    invoke("files", TID, error="not_logged_in")


def test_files_and_link(server):
    server.files["data"]["items"] = [
        {"file": {"ref": "img 1", "name": "图.png", "mime": "image/png"}, "messageId": "m1",
         "thumbnail": {"url": "https://example.org/thumb", "expiresAt": 1234567890000}},
        {"threadId": TID, "file": {"ref": "doc", "name": "表.csv", "mime": "text/csv", "size": 140},
         "createdAt": "2026-12-30T00:00:00Z"},
    ]
    image, doc = invoke("files", TID)["files"]
    assert image["kind"] == "image" and image["thumbnail_expires_at"] == 1234567890000
    assert image["thumbnail_url"] == "https://example.org/thumb" and doc["kind"] == "file" and doc["size"] == 140
    assert shlex.split(image["link_with"])[-1] == "img 1"
    info = invoke("files", TID, "--link", "img 1", "--purpose", "preview")
    assert server.link_params == {"ref": "img 1", "messageId": "m1", "purpose": "preview"}
    assert info == {"ref": "img 1", "url": "https://example.org/file", "expires_at": 1234567890000, "name": "图.png"}
    server.link["data"].update(name="新.csv", purpose="download", contentMode="attachment", mime="text/csv")
    assert invoke("files", TID, "--link", "doc")["name"] == "新.csv"
    assert server.link_params == {"ref": "doc", "purpose": "download"}
    server.link = {"code": 12345, "message": "链接失败"}
    invoke("files", TID, "--link", "doc", error="api_error")
    assert set(server.calls) == {"threads", "list", "link"}


@pytest.mark.parametrize("mode", ["409", "refused", "code", "message", "event", "finish"])
def test_blocking_thread(server, mode):
    message = f"Another conversation is active: {TID}"
    if mode == "409":
        server.receipt = httpx.Response(409, json={"message": message})
    elif mode == "refused":
        server.receipt = {"accepted": False, "message": message}
    elif mode == "code":
        server.receipt = {"code": 1234, "message": message}
    elif mode == "message":
        server.receipt = {"message": message}
    elif mode == "event":
        server.events = [event("error", None, message=message)]
    else:
        server.events = [event("finish", stepResult={"reason": "error", "error": {"message": message}})]
    detail = invoke("ask", "问题", "--new", error="api_error")["detail"]
    assert detail["reason"] == "busy" and detail["message"] == message
    assert detail["blocking_id"] == TID and detail["title"] == "最近"
    assert detail["history_with"] == "bili askb history abcd1234" and detail["stop_with"] == "bili askb stop abcd1234"
    assert server.calls.count("send-message") == 1 and "abort" not in server.calls


def test_unknown_blocking_id(server):
    message = "请先等待上一个对话完成（1e680bc1-876d-4f24-a3ae-563b1171ff8c）"
    server.receipt = {"accepted": False, "message": message}
    err = invoke("ask", "问题", "--new", error="api_error")
    assert err["detail"] == {"reason": "busy", "message": message, "blocking_id": "1e680bc1-876d-4f24-a3ae-563b1171ff8c"}
    assert "另一个对话" in err["hint"] and server.calls.count("send-message") == 1 and "abort" not in server.calls


def _outputs(*refs):
    return {"data": {"items": [{"file": {"ref": ref, "mime": "text/csv", "size": 123, "name": "表.csv"}} for ref in refs]}}


def test_file_delta(server):
    server.files = [_outputs("old"), _outputs("old", "new")]
    data = invoke("ask", "问题", "--thread", TID)
    assert data["files"] == [{"ref": "new", "mime": "text/csv", "name": "表.csv", "size": 123, "kind": "file",
                              "link_with": "bili askb files abcd1234 --link new"}]
    assert "10 分钟" in data["files_note"]
    server.files = _outputs("old", "new")
    assert [item["ref"] for item in invoke("history", TID)["files"]] == ["old", "new"]


def test_new_thread_files(server):
    server.files = _outputs("new")
    data = invoke("ask", "问题", "--new")
    assert data["files"][0]["ref"] == "new" and server.calls.count("list") == 1


@pytest.mark.parametrize("responses", [[_outputs("old"), _outputs("old")],
                                       [{"code": 1234}, _outputs("old")], [_outputs("old"), {"code": 1234}]])
def test_no_file_delta_or_query_failure(server, responses):
    server.files = responses.copy()
    data = invoke("ask", "问题", "--thread", TID)
    assert data["answer"] == "甲" and "files" not in data and "files_note" not in data
    assert server.calls.count("send-message") == 1
