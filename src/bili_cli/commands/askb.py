"""Creator Center's 问问小B: subscribe before sending; never replay a write."""

from __future__ import annotations

import asyncio
import json
import shlex
import time
import uuid
from collections import Counter
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from typing import Optional

import httpx
import typer

from .. import config, guard, output
from ..errors import BILI_CODE_MAP, BiliError
from ..runtime import run, web_client

app = typer.Typer(
    help="创作中心「问问小B」（实验性，官方白名单内测）。适合分析自己账号和话题数据，不支持全站视频搜索。"
         "AI 生成的回答仅供参考，精确数字用 bili data。",
    no_args_is_help=True,
)
ORIGIN = "https://member.bilibili.com"
API = f"{ORIGIN}/askb/api"
RUNTIME = f"{API}/agent-runtime"
SUBSCRIBE = "https://sse.bilibili.com/askb/sse/agent-runtime/threads/subscribe"


def _client():
    cred = config.require_credential()
    if not cred.bili_jct:
        raise BiliError("auth_expired", "缺少 bili_jct。")
    client = web_client(cred, referer=f"{ORIGIN}/askb")
    client.headers["Origin"] = ORIGIN
    return client


def _denied(**detail):
    return BiliError("api_error", "问问小B 是官方白名单内测功能，该账号尚未获得权限。",
                     hint="请等待账号开放权限。", detail={"reason": "not_allowed", **detail})


def _status(response: httpx.Response) -> None:
    # Don't put a URL containing csrf in an HTTPStatusError.
    status = response.status_code
    if status == 403:
        raise _denied()
    if not response.is_success:
        code = {401: "auth_expired", 412: "risk_control", 429: "rate_limited"}.get(status, "network_error")
        raise BiliError(code, f"问问小B 返回 HTTP {status}。")


def _data(response: httpx.Response) -> dict:
    _status(response)
    try:
        doc = response.json()
    except ValueError as exc:
        raise BiliError("api_error", "问问小B 未返回 JSON。") from exc
    if not isinstance(doc, dict):
        raise BiliError("api_error", "问问小B 返回格式异常。")
    code = doc.get("code")
    if code in (-403, 403, 20980):
        raise _denied(bili_code=code)
    if code:
        raise BiliError(BILI_CODE_MAP.get(code, "api_error"), doc.get("message") or f"问问小B 错误 {code}。",
                        detail={"bili_code": code})
    return doc["data"] if isinstance(doc.get("data"), dict) else doc


async def _page(client, page=0):
    params = {"agentId": "askb", "page": page, "perPage": 100,
              "orderBy[field]": "updatedAt", "orderBy[direction]": "DESC"}
    data = _data(await client.get(f"{RUNTIME}/memory/threads", params=params))
    if not isinstance(data.get("threads"), list):
        raise BiliError("api_error", "问问小B 未返回对话列表。")
    return data


def _card(row, question=None):
    tid = row["id"]
    short = tid[:8]
    text = shlex.quote(question) if question is not None else '"<追问>"'
    card = {"id": short, "title": row.get("title"), "updated": row.get("updatedAt"),
            "ask_with": f"bili askb ask --thread {short} {text}"}
    if question is None:
        card.update(thread_id=tid, unread=row.get("unread"), history_with=f"bili askb history {short}")
    return card


async def _choice_error(question):
    recent = []
    # Suggestions are optional: even offline, the usage error takes precedence.
    with suppress(BiliError, httpx.HTTPError, asyncio.TimeoutError):
        async with _client() as client:
            rows = await asyncio.wait_for(_page(client), 5)
            recent = [_card(row, question) for row in rows.get("threads", [])[:5]]
    raise BiliError("invalid_argument", "--new 和 --thread 必须二选一。",
                    hint="用 --new 新建，或从 bili askb threads 选一个对话。",
                    detail={"recent_threads": recent, "new_with": f"bili askb ask --new {shlex.quote(question)}"})


async def _resolve(client, prefix: str) -> str:
    prefix = prefix.strip().lower()
    if len(prefix) < 4:
        raise BiliError("invalid_argument", "对话 ID 至少需要 4 位。")
    matches = {}
    for page in range(5):
        data = await _page(client, page)
        for row in data.get("threads", []):
            tid = row["id"]
            if tid.lower() == prefix:
                return tid
            if tid.lower().startswith(prefix):
                matches[tid] = row.get("title")
        if not data.get("hasMore") or not data.get("threads"):
            break
    else:
        if not matches:
            raise BiliError("not_found", "未找到该对话。", hint="只查了最近 500 个对话，请给完整 ID。")
    if not matches:
        raise BiliError("not_found", "未找到该对话。", hint="用 bili askb threads 查看对话 ID。")
    if len(matches) > 1:
        raise BiliError("invalid_argument", "对话 ID 前缀不唯一，请提供更长的 ID。",
                        detail={"candidates": [{"thread_id": k, "title": v} for k, v in matches.items()]})
    return next(iter(matches))


async def _events(response):
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            try:
                event = json.loads(line[5:])
            except ValueError:
                continue
            if isinstance(event, dict):
                yield event


@asynccontextmanager
async def _subscribe(client, tid, timeout=20):
    async with client.stream(
        "POST", SUBSCRIBE, params={"csrf": client.cookies["bili_jct"]},
        json={"threadId": tid, "withInitialHistory": {"perPage": 50}},
        headers={"Accept": "text/event-stream"}, timeout=httpx.Timeout(20, read=timeout),
    ) as response:
        _status(response)
        if "application/json" in response.headers.get("content-type", ""):
            await response.aread()
            _data(response)
            raise BiliError("api_error", "未能订阅问问小B 对话。")
        events = _events(response)
        first = await anext(events, {})
        if first.get("type") != "thread-history" or not isinstance(first.get("payload"), dict):
            raise BiliError("api_error", "未收到问问小B 对话历史。")
        yield first["payload"], events


def _history_hint(tid):
    return f"不要重复发送，稍后用 bili askb history {tid} 查看回答。"


def _busy(tid):
    return BiliError("api_error", "该对话正在回答。", hint=_history_hint(tid),
                     detail={"reason": "busy", "history_with": f"bili askb history {tid}"})


async def _exchange(client, tid, question, reasoning, timeout):
    async with _subscribe(client, tid, timeout) as (history, events):
        if history.get("activeRunId"):
            raise _busy(tid)
        offset = datetime.now().astimezone().utcoffset()
        options = {
            "memory": {"thread": {"id": tid, "title": question[:30]}},
            "requestContext": {"client_context": {"platform": "web", "timezone_offset": -int(offset.total_seconds() / 60)}},
        }
        receipt = await client.post(
            f"{RUNTIME}/send-message", params={"csrf": client.cookies["bili_jct"]},
            json={"resourceId": "", "threadId": tid, "message": question, "ifIdle": {"streamOptions": options}},
        )
        if receipt.status_code == 409:
            raise _busy(tid)
        try:
            data = _data(receipt)
        except BiliError as exc:
            if exc.code in ("network_error", "api_error") and not exc.detail.get("reason"):
                exc.hint = _history_hint(tid)
            raise
        if data.get("accepted") is False:
            raise _busy(tid)
        run_id = data.get("runId")
        if not data.get("accepted") or not run_id:
            raise BiliError("api_error", "无法确认问题是否已发送。", hint=_history_hint(tid))
        # The write has happened, even if the answer times out. Don't log the conversation.
        guard.record("askb", {"thread_id": tid}, {"run_id": run_id})
        answer, thoughts, tools = [], [], Counter()
        async for event in events:
            if event.get("runId") != run_id:
                continue
            kind, payload = event.get("type"), event.get("payload") or {}
            if kind == "text-delta":
                answer.append(payload.get("text") or "")
            elif kind == "reasoning-delta" and reasoning:
                thoughts.append(payload.get("text") or "")
            elif kind == "tool-call" and payload.get("toolName"):
                tools[payload["toolName"]] += 1
            elif kind == "error" or (kind == "finish" and (payload.get("stepResult") or {}).get("reason") == "error"):
                raise BiliError("api_error", "问问小B 回答失败。", hint=_history_hint(tid))
            elif kind == "finish":
                result = {"thread_id": tid, "run_id": run_id, "answer": "".join(answer), "tools": dict(tools),
                          "continue_with": f'bili askb ask --thread {tid[:8]} "<追问>"'}
                if reasoning:
                    result["reasoning"] = "".join(thoughts)
                return result, payload.get("messageId")
        raise BiliError("network_error", "回答结束前连接断开。", hint=_history_hint(tid))


@app.command()
def ask(
    question: str = typer.Argument(..., help="问题（会保存到账号的非公开对话历史）。"),
    new: bool = typer.Option(False, "--new", help="新建对话。"),
    thread: Optional[str] = typer.Option(None, "--thread", help="继续对话：完整 ID 或至少 4 位的唯一前缀。"),
    reasoning: bool = typer.Option(False, "--reasoning", help="附上小B 返回的思考过程。"),
    timeout: int = typer.Option(150, "--timeout", min=1, help="等待回答的秒数；超时不会重发。"),
) -> None:
    """向问问小B 提问。--new 与 --thread 必须二选一。"""
    async def body():
        if new == (thread is not None):
            await _choice_error(question)
        if not question.strip():
            raise BiliError("invalid_argument", "问题不能为空。")
        async with _client() as client:
            tid = str(uuid.uuid4()) if new else await _resolve(client, thread)
            profile = _data(await client.get(f"{API}/user/profile"))
            if not profile.get("in_allowlist"):
                raise _denied()
            if output.settings.dry_run:
                return {"dry_run": True, "new": new, "thread_id": tid, "message": question}
            guard.check("askb")
            start = time.monotonic()
            try:
                result, message_id = await asyncio.wait_for(_exchange(client, tid, question, reasoning, timeout), timeout)
            except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
                raise BiliError("network_error", "等待问问小B 回答超时。", hint=_history_hint(tid),
                                detail={"thread_id": tid, "timeout": timeout}) from exc
            except httpx.HTTPError as exc:
                raise BiliError("network_error", "问问小B 连接中断。", hint=_history_hint(tid)) from exc
            result.update(elapsed_sec=round(time.monotonic() - start, 1), followups=[])
            if message_id:
                # Optional suggestions must never turn a completed answer into a failed write.
                with suppress(httpx.HTTPError, BiliError):
                    res = await client.get(f"{RUNTIME}/message/followups", params={"messageId": message_id}, timeout=5)
                    result["followups"] = _data(res).get("questions") or []
            return result

    run(body, deadline=timeout + guard.MAX_AUTO_WAIT + 90)


@app.command()
def threads(limit: int = typer.Option(10, "--limit", min=1, max=100)) -> None:
    """最近对话（含网页端），按更新时间倒序。"""
    async def body():
        async with _client() as client:
            page = await _page(client)
            return {"threads": [_card(row) for row in page["threads"][:limit]], "total": page.get("total")}

    run(body)


@app.command()
def history(
    thread: str = typer.Argument(..., help="完整对话 ID 或至少 4 位的唯一前缀。"),
    limit: int = typer.Option(10, "--limit", min=1, max=50),
) -> None:
    """只看最近消息，不标已读。"""
    async def body():
        async with _client() as client:
            tid = await _resolve(client, thread)
            async with _subscribe(client, tid) as (snapshot, _):
                rows = snapshot.get("messages") or []
        messages = []
        for row in rows[-limit:]:
            parts = (row.get("content") or {}).get("parts") or []
            text = "".join(part.get("text") or "" for part in parts if part.get("type") == "text")
            # 问问小B stores the asker's turns as "signal"
            role = "user" if row.get("role") == "signal" else row.get("role")
            messages.append({"role": role, "time": row.get("createdAt"), "text": text})
        return {"thread_id": tid, "messages": messages, "busy": bool(snapshot.get("activeRunId")),
                "has_more": bool(snapshot.get("hasMore")) or len(rows) > limit}

    run(body)
