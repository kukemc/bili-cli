"""Creator Center's 问问小B: subscribe before sending; never replay a write."""

from __future__ import annotations

import asyncio
import json
import re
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


async def _resolve(client, prefix: str) -> dict:
    prefix = prefix.strip().lower()
    if len(prefix) < 4:
        raise BiliError("invalid_argument", "对话 ID 至少需要 4 位。")
    matches = {}
    for page in range(5):
        data = await _page(client, page)
        for row in data.get("threads", []):
            tid = row["id"]
            if tid.lower() == prefix:
                return row
            if tid.lower().startswith(prefix):
                matches[tid] = row
        if not data.get("hasMore") or not data.get("threads"):
            break
    else:
        if not matches:
            raise BiliError("not_found", "未找到该对话。", hint="只查了最近 500 个对话，请给完整 ID。")
    if not matches:
        raise BiliError("not_found", "未找到该对话。", hint="用 bili askb threads 查看对话 ID。")
    if len(matches) > 1:
        raise BiliError("invalid_argument", "对话 ID 前缀不唯一，请提供更长的 ID。",
                        detail={"candidates": [{"thread_id": k, "title": v.get("title")} for k, v in matches.items()]})
    return next(iter(matches.values()))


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
        if first.get("type") == "error":
            raise await _rejected(client, tid, first.get("payload") or first)
        if first.get("type") != "thread-history" or not isinstance(first.get("payload"), dict):
            raise BiliError("api_error", "未收到问问小B 对话历史。")
        yield first["payload"], events


def _history_hint(tid):
    return f"不要重复发送，稍后用 bili askb history {tid} 查看回答。"


def _busy(tid):
    return BiliError("api_error", "该对话正在回答。", hint=_history_hint(tid),
                     detail={"reason": "busy", "history_with": f"bili askb history {tid}"})


async def _rejected(client, tid, payload):
    error = _busy(tid)
    if not isinstance(payload, dict):
        payload = {"message": payload}
    if payload.get("code"):
        error.detail["bili_code"] = payload["code"]
    message = payload.get("message") or payload.get("msg") or payload.get("error")
    if isinstance(message, dict):
        message = message.get("message")
    if not isinstance(message, str):
        return error
    error.detail["message"] = message
    match = re.search(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", message, re.I)
    if not match:
        return error
    blocking = match.group().lower()
    error.detail["blocking_id"] = blocking
    error.detail.pop("history_with")
    error.hint = "可能是另一个对话正在回答，稍等再试。"
    # A run ID looks like a thread ID too. Only suggest stop for a verified thread.
    with suppress(BiliError, httpx.HTTPError, asyncio.TimeoutError):
        row = await asyncio.wait_for(_resolve(client, blocking), 5)
        error.detail.update(title=row.get("title"), history_with=f"bili askb history {blocking[:8]}",
                            stop_with=f"bili askb stop {blocking[:8]}")
        error.hint = _history_hint(blocking[:8])
    return error


async def _receipt(client, tid, response):
    try:
        doc = response.json()
    except ValueError:
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    data = doc.get("data") if isinstance(doc.get("data"), dict) else doc
    code = doc.get("code")
    # Keep explicit auth, access and risk-control errors actionable.
    if response.status_code in (401, 403, 412, 429) or code in (-403, 403, 20980, -101, -111, -352, -412, -509, -799):
        return _data(response)
    if (response.status_code == 409 or data.get("accepted") is False or code
            or (not data.get("accepted") and any(k in doc for k in ("message", "msg", "error")))):
        raise await _rejected(client, tid, {**doc, **data})
    try:
        return _data(response)
    except BiliError as exc:
        exc.hint = _history_hint(tid)
        raise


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
        data = await _receipt(client, tid, receipt)
        run_id = data.get("runId")
        if not data.get("accepted") or not run_id:
            raise BiliError("api_error", "无法确认问题是否已发送。", hint=_history_hint(tid))
        # The write has happened, even if the answer times out. Don't log the conversation.
        guard.record("askb", {"thread_id": tid}, {"run_id": run_id})
        answer, thoughts, tools = [], [], Counter()
        async for event in events:
            if event.get("type") == "error" and event.get("runId") in (None, run_id):
                raise await _rejected(client, tid, event.get("payload") or event)
            if event.get("runId") != run_id:
                continue
            kind, payload = event.get("type"), event.get("payload") or {}
            if kind == "text-delta":
                answer.append(payload.get("text") or "")
            elif kind == "reasoning-delta" and reasoning:
                thoughts.append(payload.get("text") or "")
            elif kind == "tool-call" and payload.get("toolName"):
                tools[payload["toolName"]] += 1
            elif kind == "finish" and (payload.get("stepResult") or {}).get("reason") == "error":
                raise await _rejected(client, tid, {**payload, **payload["stepResult"]})
            elif kind == "finish":
                result = {"thread_id": tid, "run_id": run_id, "answer": "".join(answer), "tools": dict(tools),
                          "continue_with": f'bili askb ask --thread {tid[:8]} "<追问>"'}
                if reasoning:
                    result["reasoning"] = "".join(thoughts)
                return result, payload.get("messageId")
        raise BiliError("network_error", "回答结束前连接断开。", hint=_history_hint(tid))


def _compact_card(card):
    """Trim oversized JSON without turning nested fields into strings."""
    if output.settings.raw:
        return card

    def size(value):
        return len(json.dumps(value, ensure_ascii=False).encode())

    def trim(value, budget, depth):
        if size(value) <= budget:
            return value
        if isinstance(value, str):
            return value[:max(0, (budget - 2) // 6)]
        if not depth or not isinstance(value, (dict, list)):
            return None
        mapping = isinstance(value, dict)
        out = {} if mapping else []
        remaining = budget - 2
        for key, item in (value.items() if mapping else enumerate(value)):
            overhead = (size(key) + 2 if mapping else 0) + 2
            if remaining < overhead + 8:
                break
            part = trim(item, min(remaining - overhead, 1400), depth - 1)
            if mapping:
                out[key] = part
            else:
                out.append(part)
            remaining -= overhead + size(part)
        return out

    if size(card) <= 3000:
        return card
    return {**trim(card, 2950, 7), "truncated": True}


def _tool_card(tool, result):
    data = result if isinstance(result, dict) else {}
    card, spec = data.get("card"), data.get("spec")
    if isinstance(card, dict):
        return _compact_card({"tool": tool, "kind": card.get("type") or "card", **card})
    if isinstance(spec, dict):
        source = spec.get("data")
        values = source.get("values") if isinstance(source, dict) else source
        return _compact_card({"tool": tool, "kind": "chart", "type": "chart",
                              "title": spec.get("title") or spec.get("description"),
                              "point_count": len(values) if isinstance(values, list) else None, "spec": spec})
    return _compact_card({"tool": tool, "kind": "raw", "result": result})


async def _answer_cards(client, tid, message_id):
    params = {"threadId": tid, "agentId": "askb", "page": 0, "perPage": 50}
    data = _data(await client.get(f"{RUNTIME}/memory/thread/messages", params=params, timeout=5))
    cards = []
    for message in data.get("messages") or []:
        if message.get("role") != "assistant" or message.get("id") != message_id:
            continue
        for part in (message.get("content") or {}).get("parts") or []:
            invocation = part.get("toolInvocation") or {}
            if "result" not in invocation:
                continue
            tool = invocation.get("toolName")
            if not output.settings.raw and tool in ("askb_data_list", "askb_data_query", "skill", "mastra_workspace_execute_command"):
                continue
            cards.append(_tool_card(tool, invocation["result"]))
        break
    return cards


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
            tid = str(uuid.uuid4()) if new else (await _resolve(client, thread))["id"]
            profile = _data(await client.get(f"{API}/user/profile"))
            if not profile.get("in_allowlist"):
                raise _denied()
            if output.settings.dry_run:
                return {"dry_run": True, "new": new, "thread_id": tid, "message": question}
            guard.check("askb")
            before = [] if new else await _optional_files(client, tid)
            start = time.monotonic()
            try:
                result, message_id = await asyncio.wait_for(_exchange(client, tid, question, reasoning, timeout), timeout)
            except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
                raise BiliError("network_error", "等待问问小B 回答超时。", hint=_history_hint(tid),
                                detail={"thread_id": tid, "timeout": timeout}) from exc
            except httpx.HTTPError as exc:
                raise BiliError("network_error", "问问小B 连接中断。", hint=_history_hint(tid)) from exc
            result.update(elapsed_sec=round(time.monotonic() - start, 1), followups=[], cards=[])
            if message_id:
                # Optional suggestions must never turn a completed answer into a failed write.
                with suppress(httpx.HTTPError, BiliError):
                    res = await client.get(f"{RUNTIME}/message/followups", params={"messageId": message_id}, timeout=5)
                    result["followups"] = _data(res).get("questions") or []
                with suppress(httpx.HTTPError, BiliError, AttributeError, TypeError):
                    result["cards"] = await _answer_cards(client, tid, message_id)
            after = await _optional_files(client, tid)
            if before is not None and after:
                existing = {item["ref"] for item in before}
                added = [item for item in after if item["ref"] not in existing]
                if added:
                    result.update(files=added, files_note="文件链接约 10 分钟内有效，过期后用 link_with 重新获取。")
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
            tid = (await _resolve(client, thread))["id"]
            async with _subscribe(client, tid) as (snapshot, _):
                rows = snapshot.get("messages") or []
            records = await _optional_files(client, tid)
        messages = []
        for row in rows[-limit:]:
            parts = (row.get("content") or {}).get("parts") or []
            text = "".join(part.get("text") or "" for part in parts if part.get("type") == "text")
            # 问问小B stores the asker's turns as "signal"
            role = "user" if row.get("role") == "signal" else row.get("role")
            messages.append({"role": role, "time": row.get("createdAt"), "text": text})
        result = {"thread_id": tid, "messages": messages, "busy": bool(snapshot.get("activeRunId")),
                  "has_more": bool(snapshot.get("hasMore")) or len(rows) > limit}
        if records:
            result["files"] = records
        return result

    run(body)


@app.command()
def suggest() -> None:
    """查看首页推荐问题；视频卡的提问命令只发送问题文本。"""
    async def body():
        async with _client() as client:
            data = _data(await client.get(f"{API}/session/home_cards"))
        cards = []
        for item in (data.get("web") or {}).get("cards") or []:
            kind, question = item.get("type"), item.get("question")
            if kind not in ("text", "video") or not question:
                continue
            card = {"type": kind, "title": item.get("card_title"), "question": question,
                    "ask_with": f"bili askb ask --new {shlex.quote(question)}"}
            if kind == "video" and item.get("preset"):
                preset = item["preset"]
                card.update(preset=preset, bvid=(preset.get("args") or {}).get("bvid"),
                            note="该卡片在网页里会附带视频上下文，CLI 目前只发送问题文本。")
            cards.append(card)
        return {"cards": cards}

    run(body)


async def _file_items(client, tid):
    data = _data(await client.get(f"{RUNTIME}/files/list", params={"threadId": tid}, timeout=5))
    if not isinstance(data.get("items"), list):
        raise BiliError("api_error", "未收到问问小B 产出记录。")
    return [item for item in data["items"] if (item.get("file") or {}).get("ref")]


def _file_card(tid, item, *, thumbnail=False):
    file = item["file"]
    ref, mime = file["ref"], file.get("mime") or ""
    card = {"ref": ref, "name": file.get("name"), "mime": mime, "size": file.get("size"),
            "kind": "image" if mime.startswith("image/") else "file",
            "link_with": f"bili askb files {tid[:8]} --link {shlex.quote(ref)}"}
    thumb = item.get("thumbnail") or {}
    if thumbnail and thumb.get("url"):
        card["thumbnail_url"] = thumb["url"]
        if thumb.get("expiresAt") is not None:
            card["thumbnail_expires_at"] = thumb["expiresAt"]
    return card


async def _optional_files(client, tid):
    # Unknown baseline is not an empty baseline: don't report old attachments as new.
    with suppress(BiliError, httpx.HTTPError, AttributeError, TypeError):
        return [_file_card(tid, item) for item in await _file_items(client, tid)]
    return None


@app.command()
def files(
    thread: str,
    link: Optional[str] = typer.Option(None, "--link", help="用产出记录中的 ref 取临时链接。"),
    purpose: str = typer.Option("download", "--purpose", help="链接用途：preview 或 download。"),
) -> None:
    """列出对话的产出记录或只取链接，不下载文件。"""
    async def body():
        if purpose not in ("preview", "download"):
            raise BiliError("invalid_argument", "--purpose 只支持 preview 或 download。")
        async with _client() as client:
            tid = (await _resolve(client, thread))["id"]
            items = await _file_items(client, tid)
            if link is not None:
                item = next((i for i in items if i["file"]["ref"] == link), None)
                if item is None:
                    raise BiliError("not_found", "此对话中未找到该产出记录。", hint=f"用 bili askb files {tid} 核对 ref。")
                params = {"ref": link, "purpose": purpose}
                if item.get("messageId"):
                    params["messageId"] = item["messageId"]
                info = _data(await client.get(f"{RUNTIME}/files/link", params=params))
                if not info.get("url"):
                    raise BiliError("api_error", "问问小B 未返回文件链接。")
                result = {"ref": link, "url": info["url"], "name": info.get("name") or item["file"].get("name")}
                if info.get("expiresAt") is not None:
                    result["expires_at"] = info["expiresAt"]
                return result
            if not items:
                return {"thread_id": tid, "files": [], "note": "该对话暂无产出记录。"}
            return {"thread_id": tid, "files": [_file_card(tid, item, thumbnail=True) for item in items]}

    run(body)


async def _manage(action, thread, *, title=None, yes=False):
    async with _client() as client:
        row = await _resolve(client, thread)
        tid = row["id"]
        target = {"thread_id": tid, "title": row.get("title")}
        if action == "delete" and not yes:
            raise BiliError("invalid_argument", "删除对话不可恢复，请核对标题并用 --yes 确认。",
                            detail={**target, "delete_with": f"bili askb delete {tid} --yes"})
        if action == "rename":
            target["new_title"] = title
        if output.settings.dry_run:
            return {"dry_run": True, "action": action, **target}
        guard.check("askb_manage")
        params = {"csrf": client.cookies["bili_jct"]}
        if action == "stop":
            response = await client.post(f"{RUNTIME}/threads/abort", params=params, json={"threadId": tid})
            data = _data(response)
            if data.get("success") is False or data.get("error"):
                raise BiliError("api_error", "停止回答请求未被接受。")
            result = {"thread_id": tid, "stop_requested": True}
        else:
            params["threadId"] = tid
            url = f"{RUNTIME}/memory/thread/{action}"
            if action == "rename":
                data = _data(await client.post(url, params=params, json={"title": title}))
                if data.get("id") != tid or not data.get("title"):
                    raise BiliError("api_error", "无法确认对话是否已改名。", hint="用 bili askb threads 核对标题。")
                result = {"thread_id": tid, "title": data["title"]}
            else:
                data = _data(await client.post(url, params=params))
                if data.get("result") != "Thread deleted":
                    raise BiliError("api_error", "无法确认对话是否已删除。", hint="用 bili askb threads 核对。")
                result = {"thread_id": tid, "deleted": True}
        guard.record("askb_manage", {"action": action, "thread_id": tid}, {"ok": True})
        return result


@app.command()
def rename(thread: str, title: str) -> None:
    """给指定对话改名。"""
    async def body():
        if not title.strip():
            raise BiliError("invalid_argument", "新标题不能为空。")
        return await _manage("rename", thread, title=title.strip())

    run(body)


@app.command()
def delete(thread: str, yes: bool = typer.Option(False, "--yes", help="确认永久删除此对话。")) -> None:
    """删除指定对话（不可恢复）；不传 --yes 只提示标题和确认命令。"""
    async def body():
        return await _manage("delete", thread, yes=yes)

    run(body)


@app.command()
def stop(thread: str) -> None:
    """请求小B 停止正在生成的回答。"""
    async def body():
        return await _manage("stop", thread)

    run(body)
