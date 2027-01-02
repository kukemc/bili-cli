"""Bilibili's new "multipart" upload API (web uploader, 2026-12).

Reverse-engineered from the 2026-12-26 upload page JS + a successful capture:

  1. POST https://member.bilibili.com/upload/multipart/new
       {"profile":"ugcfx/bup","name":<file name>,"size":<bytes>,"init_params":{}}
     -> data: {uri, upload_token, biz_id (= cid), filename, chunk_size, threads, retry, retry_delay, timeout}

  2. for part n in 1..ceil(size/chunk_size):
       POST https://member.bilibili.com/upload/multipart/part
         {"uri": uri, "upload_token": token, "part_number": n}
       -> data.reqs: [{url, method, cdn_name}]      several signed CDN URLs per part

  3. PUT the chunk bytes to one of those URLs (they are S3-presigned, no extra auth header).

  4. afterwards the usual submit (/x/vu/web/add/v3 via VideoUploader._submit): the video entry's
     `filename` is preuploadInfo["filename"] and its `cid` is preuploadInfo["biz_id"].

The old upos path (`upload_lines`) stays available as `--uploader upos`.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import httpx

from .errors import BiliError

BASE = "https://member.bilibili.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Referer": "https://member.bilibili.com/platform/upload/video/frame",
    "Origin": "https://member.bilibili.com",
}


def cookies_from(cred) -> dict[str, str]:
    return {
        key: value
        for key, value in {
            "SESSDATA": cred.sessdata,
            "bili_jct": cred.bili_jct,
            "DedeUserID": cred.dedeuserid,
            "buvid3": getattr(cred, "buvid3", None),
            "buvid4": getattr(cred, "buvid4", None),
        }.items()
        if value
    }


def _pick_route(reqs: list[dict[str, Any]]) -> dict[str, Any]:
    """Prefer the Alibaba CDN route (luffy_jscs_alia); it is the one that worked in production."""
    for route in reqs:
        if "alia" in str(route.get("cdn_name") or "").lower():
            return route
    return reqs[0]


def _make_clients(cred, timeout):
    """Two clients: the API one carries the login cookies, the CDN one carries none.

    `multipart/new` and `part` need SESSDATA, but their response gives signed CDN URLs on a
    different host — those requests must never see our login cookie.
    """
    api = httpx.AsyncClient(headers=HEADERS, cookies=cookies_from(cred), timeout=timeout)
    cdn = httpx.AsyncClient(headers=HEADERS, timeout=timeout)
    return api, cdn


async def upload_pages(pages, cred, *, stall_timeout: float = 60.0, on_progress=None) -> list[dict[str, Any]]:
    """Upload every page through the multipart API and return the `videos` entries for _submit()."""
    timeout = httpx.Timeout(max(stall_timeout or 60.0, 30.0), connect=20.0)
    videos: list[dict[str, Any]] = []
    api, cdn = _make_clients(cred, timeout)
    async with api, cdn:
        for page in pages:
            info = await _new_upload(api, Path(page.path))
            await _upload_file_parts(api, cdn, Path(page.path), info, stall_timeout, on_progress)
            videos.append(
                {
                    "title": page.title,
                    "desc": page.description,
                    "filename": info["filename"],
                    "cid": info["biz_id"],
                }
            )
    return videos


async def _new_upload(client: httpx.AsyncClient, path: Path) -> dict[str, Any]:
    size = path.stat().st_size
    resp = await client.post(
        f"{BASE}/upload/multipart/new",
        json={"profile": "ugcfx/bup", "name": path.name, "size": size, "init_params": {}},
    )
    if resp.status_code != 200:
        raise BiliError("network_error", f"multipart/new 返回 HTTP {resp.status_code}: {resp.text[:200]}")
    body = resp.json()
    if body.get("code") not in (0, None) or not body.get("data"):
        raise BiliError("api_error", f"multipart/new 失败：{body.get('code')} {str(body.get('message'))[:200]}")
    info = body["data"]
    for field in ("uri", "upload_token", "biz_id", "filename", "chunk_size"):
        if not info.get(field):
            raise BiliError("api_error", f"multipart/new 缺少字段 {field}：{sorted(info)}")
    return info


async def _upload_file_parts(client, cdn, path: Path, info: dict, stall_timeout: float, on_progress) -> None:
    chunk_size = int(info["chunk_size"])
    size = path.stat().st_size
    total = (size + chunk_size - 1) // chunk_size
    threads = max(1, min(int(info.get("threads") or 4), 8))
    retries = max(1, min(int(info.get("retry") or 3), 6))
    delay = float(info.get("retry_delay") or 3)
    sem = asyncio.Semaphore(threads)
    done = 0
    lock = asyncio.Lock()
    etags: dict[int, str] = {}

    async def one(number: int) -> None:
        nonlocal done
        async with sem:
            with open(path, "rb") as fh:
                fh.seek((number - 1) * chunk_size)
                chunk = fh.read(chunk_size)
            last: Exception | None = None
            for attempt in range(1, retries + 1):
                try:
                    pr = await client.post(
                        f"{BASE}/upload/multipart/part",
                        json={"uri": info["uri"], "upload_token": info["upload_token"], "part_number": number},
                    )
                    pdata = pr.json() if pr.status_code == 200 else None
                    reqs = (pdata or {}).get("data", {}).get("reqs") if isinstance(pdata, dict) else None
                    if not reqs:
                        raise RuntimeError(f"part {number}: no routes ({pr.status_code} {pr.text[:150]})")
                    route = _pick_route(reqs)
                    url = str(route.get("url") or "")
                    if not url.startswith("https://"):
                        raise RuntimeError(f"part {number}: 拒绝非 https 的 CDN 地址：{url[:80]!r}")
                    r = await cdn.request(
                        (route.get("method") or "PUT").upper(), url, content=chunk,
                        headers=route.get("headers") or {},
                    )
                    if r.status_code >= 400:
                        raise RuntimeError(f"part {number}: CDN HTTP {r.status_code} {r.text[:120]}")
                    etag = r.headers.get("etag")
                    if not etag:
                        raise RuntimeError(f"part {number}: PUT 响应没有 etag，无法合片")
                    async with lock:
                        etags[number] = etag
                        done += 1
                        if on_progress:
                            on_progress(done, total)
                    return
                except Exception as exc:  # noqa: BLE001
                    last = exc
                    if attempt < retries:
                        await asyncio.sleep(delay)
            raise BiliError(
                "network_error", f"分片 {number}/{total} 上传失败：{last}",
                hint="新 multipart 通道连续失败；确认网络后重试，或用 --uploader upos 走旧线路。",
            )

    tasks = [asyncio.create_task(one(n)) for n in range(1, total + 1)]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        # one part failed: cancel the rest and wait until they are really gone, otherwise they keep
        # uploading after the caller has already released the upload lock
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    parts = [{"part_number": n, "etag": etags[n]} for n in range(1, total + 1)]
    cr = await client.post(
        f"{BASE}/upload/multipart/complete",
        json={
            "uri": info["uri"],
            "upload_token": info["upload_token"],
            "parts": parts,
            "upload_params": {"biz_id": info["biz_id"], "profile": "ugcfx/bup"},
        },
    )
    if cr.status_code != 200:
        raise BiliError("network_error", f"multipart/complete 返回 HTTP {cr.status_code}: {cr.text[:200]}")
    cbody = cr.json() if cr.content else {}
    if cbody.get("code") not in (0, None):
        raise BiliError("api_error", f"multipart/complete 失败：{cbody.get('code')} {str(cbody.get('message'))[:200]}")


async def submit_with_retry(uploader, videos, cover_url, attempts: int = 5, delay: float = 5.0):
    """add/v3 answers 21615 ('网络繁忙') when the multipart upload has not settled yet; retry with backoff."""
    last: Exception | None = None
    for i in range(attempts):
        try:
            return await uploader._submit(videos, cover_url)
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "code", None)
            if code != 21615 or i == attempts - 1:
                raise
            last = exc
            await asyncio.sleep(delay * (i + 1))
    raise last  # pragma: no cover
