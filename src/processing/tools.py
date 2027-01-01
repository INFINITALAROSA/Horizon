"""Built-in tools available to enrichment blocks."""

import asyncio
import os
from dataclasses import dataclass
from datetime import timezone
import logging
from pathlib import Path
import threading
from time import monotonic
from typing import Any

from ddgs import DDGS

from ..common.links import http_link
from ..models import ContentItem
from .history import HistorySearchTool

logger = logging.getLogger(__name__)

# True daemon threads avoid both asyncio default-executor starvation and ThreadPoolExecutor atexit hangs.
_SEARCH_THREAD_SLOTS = threading.Semaphore(24)
_LOOP_SEARCH_THREADS: dict[int, set[threading.Thread]] = {}
_LOOP_THREADS_LOCK = threading.Lock()


def _ensure_bounded_loop_drain(loop: asyncio.AbstractEventLoop) -> set[threading.Thread]:
    key = id(loop)
    with _LOOP_THREADS_LOCK:
        bucket = _LOOP_SEARCH_THREADS.get(key)
        if bucket is not None:
            return bucket
        bucket = set()
        _LOOP_SEARCH_THREADS[key] = bucket

    orig_shutdown = loop.shutdown_default_executor

    async def _shutdown_with_bounded_search_drain(*args: Any, **kwargs: Any) -> None:
        try:
            with _LOOP_THREADS_LOCK:
                pending = list(_LOOP_SEARCH_THREADS.pop(key, ()))
            if pending:
                deadline = monotonic() + 0.5
                for t in pending:
                    rem = deadline - monotonic()
                    if rem <= 0:
                        break
                    await asyncio.to_thread(t.join, rem)
        finally:
            await orig_shutdown(*args, **kwargs)

    loop.shutdown_default_executor = _shutdown_with_bounded_search_drain  # type: ignore[method-assign]
    return bucket


def _run_in_daemon_thread(loop: asyncio.AbstractEventLoop, query: str, timeout: float) -> asyncio.Future[list[dict[str, str]]]:
    fut: asyncio.Future[list[dict[str, str]]] = loop.create_future()
    if not _SEARCH_THREAD_SLOTS.acquire(blocking=False):
        fut.set_exception(asyncio.TimeoutError("web_search daemon thread slots exhausted"))
        return fut

    bucket = _ensure_bounded_loop_drain(loop)

    def _deliver_result(res: list[dict[str, str]]) -> None:
        if not fut.done():
            fut.set_result(res)

    def _deliver_exc(exc: BaseException) -> None:
        if not fut.done():
            fut.set_exception(exc)

    def _worker() -> None:
        me = threading.current_thread()
        try:
            res = _search_links(query, timeout)
            try:
                loop.call_soon_threadsafe(_deliver_result, res)
            except RuntimeError:
                pass
        except BaseException as exc:
            try:
                loop.call_soon_threadsafe(_deliver_exc, exc)
            except RuntimeError:
                pass
        finally:
            with _LOOP_THREADS_LOCK:
                bucket.discard(me)
            _SEARCH_THREAD_SLOTS.release()

    t = threading.Thread(target=_worker, name="horizon-ddgs", daemon=True)
    with _LOOP_THREADS_LOCK:
        bucket.add(t)
    try:
        t.start()
    except BaseException:
        with _LOOP_THREADS_LOCK:
            bucket.discard(t)
        _SEARCH_THREAD_SLOTS.release()
        raise
    return fut


@dataclass(frozen=True)
class ToolResult:
    request_id: str
    block_id: str
    tool: str
    results: list[dict[str, str]]


def _search_links(query: str, timeout: float) -> list[dict[str, str]]:
    """Up to three results the summarizer can link.

    Some ``ddgs`` backends (brave) answer with relative ``/go/v1/...`` redirects, so ask for
    more. Backends are picked at random, so one retry usually reaches another. The retry gets
    only the time left: a search thread abandoned at the deadline still delays the run's end.
    """
    deadline, left = monotonic() + timeout, timeout
    for _ in range(2):
        found = DDGS(timeout=max(1, int(left))).text(query, max_results=10) or []
        linked = [{**r, "href": link} for r in found if (link := http_link(r.get("href", "")))]
        left = deadline - monotonic()
        if linked or not found or left <= 0:
            return linked[:3]
    return []


class WebSearchTool:
    name = "web_search"
    default_timeout_sec = 8.0

    def __init__(self) -> None:
        self._consecutive_timeouts = 0

    @staticmethod
    def validate_arguments(arguments: dict[str, Any]) -> None:
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("web_search requires a non-empty query")

    async def execute(self, arguments: dict[str, Any]) -> list[dict[str, str]]:
        self.validate_arguments(arguments)
        query = arguments["query"]
        try:
            max_timeouts = int(os.getenv("HORIZON_WEB_SEARCH_MAX_TIMEOUTS", "6"))
        except ValueError:
            max_timeouts = 6
        if max_timeouts > 0 and self._consecutive_timeouts >= max_timeouts:
            logger.warning(
                "web_search circuit breaker open (%d consecutive timeouts); skipping %r",
                self._consecutive_timeouts,
                query,
            )
            return []
        try:
            timeout_sec = max(0.1, float(os.getenv("HORIZON_WEB_SEARCH_TIMEOUT", self.default_timeout_sec)))
        except ValueError:
            timeout_sec = self.default_timeout_sec
        loop = asyncio.get_running_loop()
        try:
            raw = await asyncio.wait_for(
                _run_in_daemon_thread(loop, query.strip(), timeout_sec),
                timeout=timeout_sec,
            )
            self._consecutive_timeouts = 0
        except asyncio.TimeoutError:
            self._consecutive_timeouts += 1
            logger.warning("web_search timed out after %.1fs for %r", timeout_sec, query)
            return []
        except Exception as exc:
            logger.warning("web_search failed for %r: %s", query, exc)
            return []
        return [
            {
                "title": str(result.get("title", "")),
                "url": result["href"],
                "text": str(result.get("body", "")),
            }
            for result in raw
        ]


class ToolRegistry:
    """Small allowlisted registry for executable profile tools."""

    def __init__(self, summaries_dir: Path | None = None):
        self._tools = {
            WebSearchTool.name: WebSearchTool(),
            HistorySearchTool.name: HistorySearchTool(summaries_dir),
        }

    @property
    def names(self) -> set[str]:
        return set(self._tools)

    def validate_arguments(self, tool: str, arguments: dict[str, Any]) -> None:
        """Raise ValueError if the tool would reject these arguments."""
        self._tools[tool].validate_arguments(arguments)

    async def execute(
        self,
        request_id: str,
        block_id: str,
        tool: str,
        arguments: dict[str, Any],
        current_item: ContentItem | None = None,
    ) -> ToolResult:
        try:
            implementation = self._tools[tool]
        except KeyError as exc:
            raise ValueError(f"Unknown enrichment tool: {tool}") from exc
        if isinstance(implementation, HistorySearchTool) and current_item is not None:
            results = await implementation.execute(
                arguments,
                before=current_item.published_at.astimezone(timezone.utc).date(),
                exclude_url=str(current_item.url),
            )
        else:
            results = await implementation.execute(arguments)
        return ToolResult(
            request_id=request_id,
            block_id=block_id,
            tool=tool,
            results=results,
        )
