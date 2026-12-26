"""常驻 Headless Chromium 渲染池（Playwright async）。

设计目标：
- 进程级/实例级常驻 Chromium，消除逐段冷启动；
- 每次抓帧使用隔离 BrowserContext/Page，支持按需 viewport 与并发无污染；
- 透明背景 RGBA PNG 截图（1080p / 竖屏 / 任意自定义视口）；
- 拦截并统计外链 http(s) 请求（离线渲染，不执行外网抓取）；
- 页面/浏览器崩溃自动恢复、超时/取消不泄漏槽位、空闲自动回收、幂等 close；
- 无 Playwright 或 Chromium 二进制时 ``is_available()`` 返回 False，优雅降级。
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Sequence
from urllib.parse import urlparse

from clipwright.config import logger

_EXTERNAL_SCHEMES = frozenset({"http", "https", "ws", "wss", "ftp"})
_BROWSER_CACHE_PATTERNS = (
    "chromium-*/chrome-win*/chrome.exe",
    "chromium-*/chrome-linux*/chrome",
    "chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
    "chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
    "chromium_headless_shell-*/chrome-win*/headless_shell.exe",
    "chromium_headless_shell-*/chrome-win*/chrome-headless-shell.exe",
    "chromium_headless_shell-*/chrome-linux*/headless_shell",
)


def _find_chromium_executable() -> str | None:
    """定位可用的 Chromium 可执行文件（不启动驱动，纯文件系统探测）。"""
    for env_name in ("CLIPWRIGHT_CHROMIUM_PATH", "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"):
        raw = (os.environ.get(env_name) or "").strip()
        if raw and Path(raw).is_file():
            return raw

    browsers_root = (os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "").strip()
    roots: list[Path] = []
    if browsers_root:
        if browsers_root == "0":
            roots = [
                Path(__file__).resolve().parents[2]
                / "node_modules"
                / "playwright-core"
                / ".local-browsers"
            ]
        else:
            root_path = Path(browsers_root)
            if not root_path.is_dir():
                return None
            roots = [root_path]
    else:
        if os.name == "nt":
            local_app = (os.environ.get("LOCALAPPDATA") or "").strip()
            base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
            roots = [base / "ms-playwright"]
        elif sys.platform == "darwin":
            roots = [Path.home() / "Library" / "Caches" / "ms-playwright"]
        else:
            roots = [Path.home() / ".cache" / "ms-playwright"]

    for root in roots:
        if not root.is_dir():
            continue
        for pattern in _BROWSER_CACHE_PATTERNS:
            try:
                hits = sorted(root.glob(pattern))
            except OSError:
                hits = []
            if hits:
                return str(hits[-1])
        # 某些发行版目录层级略有不同：兜底扫描一层 chromium-*。
        for sub in sorted(root.glob("chromium*"), reverse=True):
            if not sub.is_dir():
                continue
            for name in ("chrome.exe", "chrome", "Chromium"):
                for cand in sub.rglob(name):
                    if cand.is_file():
                        return str(cand)
    return None


class BrowserRenderPool:
    """常驻 Headless Chromium 实例池。"""

    def __init__(
        self,
        *,
        max_pages: int = 4,
        idle_timeout: float = 60.0,
        launch_timeout: float = 30.0,
        default_timeout: float = 30.0,
        headless: bool = True,
        args: Sequence[str] | None = None,
        executable_path: str | None = None,
    ) -> None:
        if int(max_pages) < 1:
            raise ValueError("max_pages must be >= 1")
        self.max_pages = int(max_pages)
        self.idle_timeout = float(idle_timeout)
        self.launch_timeout = float(launch_timeout)
        self.default_timeout = float(default_timeout)
        self.headless = bool(headless)
        self._launch_args = list(args) if args is not None else [
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-dev-shm-usage",
            "--disable-extensions",
            "--disable-gpu",
            "--disable-sync",
            "--force-color-profile=srgb",
            "--hide-scrollbars",
            "--mute-audio",
            "--no-first-run",
        ]
        self._executable_path = executable_path

        self._playwright: Any = None
        self._browser: Any = None
        self._page: Any = None
        self._browser_pid: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._launch_task: asyncio.Task | None = None
        self._epoch = 0
        self._sem: asyncio.Semaphore | None = None
        self._sem_loop: asyncio.AbstractEventLoop | None = None
        self._active_slots = 0
        self._contexts: set[Any] = set()
        self._cleanup_tasks: set[asyncio.Task] = set()
        self._idle_handle: asyncio.TimerHandle | None = None
        self.blocked_external_requests = 0

    # ── 状态 / 能力探测 ─────────────────────────────────────

    @property
    def browser_pid(self) -> int | None:
        """常驻 Chromium 浏览器进程 PID（跨视口复用同一进程）。"""
        return self._browser_pid

    def active_slots(self) -> int:
        """当前占用的抓帧槽位数（超时/取消后应归零）。"""
        return int(self._active_slots)

    def is_available(
        self: Any = None,
        executable_path: str | os.PathLike[str] | None = None,
    ) -> bool:
        """Playwright 与 Chromium 可用性探测（无依赖/无浏览器时安全返回 False）。

        可作为类方法 ``BrowserRenderPool.is_available()`` 或实例方法
        ``pool.is_available()`` 调用；实例调用优先考虑构造参数 ``executable_path``。
        """
        if self is not None and not isinstance(self, BrowserRenderPool):
            if executable_path is None:
                executable_path = self
            self = None
        if executable_path is None and isinstance(self, BrowserRenderPool):
            executable_path = self._executable_path
        try:
            mod = importlib.import_module("playwright.async_api")
            if mod is None or not hasattr(mod, "async_playwright"):
                return False
        except Exception:
            return False
        try:
            if executable_path:
                return Path(str(executable_path)).is_file()
            return _find_chromium_executable() is not None
        except Exception:
            return False

    # ── 浏览器生命周期 ──────────────────────────────────────

    async def _query_browser_pid(self, browser: Any | None = None) -> int | None:
        browser = browser if browser is not None else self._browser
        if browser is None:
            return None
        try:
            cdp = await browser.new_browser_cdp_session()
            try:
                info = await cdp.send("SystemInfo.getProcessInfo")
                for proc in (info or {}).get("processInfo", []):
                    if isinstance(proc, dict) and proc.get("type") == "browser":
                        pid = proc.get("id")
                        if pid:
                            return int(pid)
            finally:
                try:
                    await cdp.detach()
                except Exception:
                    pass
        except Exception:
            pass
        try:
            transport = getattr(getattr(browser._impl_obj, "_connection", None), "_transport", None)
            proc = getattr(transport, "_proc", None)
            if proc is not None and getattr(proc, "pid", None):
                return int(proc.pid)
        except Exception:
            pass
        return int(id(browser))

    def _on_browser_disconnected(self, *_: Any) -> None:
        logger.debug("BrowserRenderPool: 检测到 Chromium 连接断开，将在下次抓帧时自动重启")

    @staticmethod
    async def _close_browser_quietly(browser: Any) -> None:
        if browser is None:
            return
        try:
            await asyncio.wait_for(browser.close(), timeout=3.0)
        except Exception:
            pass

    @staticmethod
    async def _stop_playwright_quietly(pw: Any) -> None:
        if pw is None:
            return
        try:
            await asyncio.wait_for(pw.stop(), timeout=3.0)
        except Exception:
            pass
        try:
            await asyncio.sleep(0)
        except Exception:
            pass

    async def _launch_browser_impl(self, epoch: int | None = None) -> Any:
        if epoch is None:
            epoch = self._epoch
        if not self.is_available():
            raise RuntimeError("BrowserRenderPool: Playwright/Chromium 不可用")
        from playwright.async_api import async_playwright

        pw: Any = self._playwright
        pw_owned = False
        pw_cleaned = False
        browser: Any = None
        try:
            if pw is None:
                pw = await async_playwright().start()
                pw_owned = True
            if self._epoch != epoch:
                if pw_owned:
                    await self._stop_playwright_quietly(pw)
                    pw_cleaned = True
                raise asyncio.CancelledError("BrowserRenderPool launch superseded")
            if pw_owned:
                self._playwright = pw
            launch_kwargs: dict[str, Any] = {
                "headless": self.headless,
                "args": list(self._launch_args),
                "timeout": int(max(1.0, self.launch_timeout) * 1000),
            }
            exe = (
                self._executable_path
                or (os.environ.get("CLIPWRIGHT_CHROMIUM_PATH") or "").strip()
                or (os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or "").strip()
            )
            if exe:
                launch_kwargs["executable_path"] = exe
            browser = await pw.chromium.launch(**launch_kwargs)
            if self._epoch != epoch:
                await self._close_browser_quietly(browser)
                browser = None
                if pw_owned:
                    if self._playwright is pw:
                        self._playwright = None
                    await self._stop_playwright_quietly(pw)
                    pw_cleaned = True
                raise asyncio.CancelledError("BrowserRenderPool launch superseded")
            pid = await self._query_browser_pid(browser)
            if self._epoch != epoch:
                await self._close_browser_quietly(browser)
                browser = None
                if pw_owned:
                    if self._playwright is pw:
                        self._playwright = None
                    await self._stop_playwright_quietly(pw)
                    pw_cleaned = True
                raise asyncio.CancelledError("BrowserRenderPool launch superseded")
            self._browser = browser
            self._browser_pid = pid
            try:
                browser.on("disconnected", self._on_browser_disconnected)
            except Exception:
                pass
            return browser
        except BaseException as exc:
            if browser is not None:
                await self._close_browser_quietly(browser)
                if self._browser is browser:
                    self._browser = None
                    self._browser_pid = None
            if pw_owned and pw is not None and not pw_cleaned:
                if self._playwright is pw:
                    self._playwright = None
                await self._stop_playwright_quietly(pw)
            if isinstance(exc, asyncio.CancelledError):
                raise
            if self._epoch != epoch:
                raise asyncio.CancelledError("BrowserRenderPool launch superseded") from exc
            await self._shutdown_browser_resources(keep_playwright=False)
            if isinstance(exc, RuntimeError):
                raise
            logger.warning("BrowserRenderPool: Chromium 启动失败: %s", exc)
            raise RuntimeError(f"BrowserRenderPool: Chromium 启动失败: {exc}") from exc

    async def _ensure_browser(self) -> Any:
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            # 事件循环切换（例如多轮 asyncio.run）：旧句柄不可跨循环 await，丢弃后重建。
            self._epoch += 1
            self._browser = None
            self._playwright = None
            self._page = None
            self._browser_pid = None
            self._launch_task = None
            self._contexts.clear()
            self._cleanup_tasks.clear()
            self._sem = None
            self._sem_loop = None
            self._idle_handle = None
        self._loop = loop

        if self._browser is not None:
            try:
                if self._browser.is_connected():
                    return self._browser
            except Exception:
                pass
            await self._shutdown_browser_resources(keep_playwright=False)

        task = self._launch_task
        if task is None or task.done() or task.get_loop() is not loop:
            task = loop.create_task(self._launch_browser_impl(self._epoch))
            self._launch_task = task

            def _consume_result(t: asyncio.Task) -> None:
                if t.cancelled():
                    return
                try:
                    t.exception()
                except (asyncio.CancelledError, Exception):
                    pass

            task.add_done_callback(_consume_result)
        # shield：抓帧超时/取消不应把半途的 Playwright/Chromium 启动打断留下孤儿驱动；
        # 让启动在后台完成，后续抓帧直接复用同一常驻实例。
        return await asyncio.shield(task)

    async def _shutdown_browser_resources(self, *, keep_playwright: bool = False) -> None:
        self._epoch += 1
        contexts = list(self._contexts)
        self._contexts.clear()
        for ctx in contexts:
            try:
                await asyncio.wait_for(ctx.close(), timeout=1.0)
            except Exception:
                pass
        page = self._page
        self._page = None
        if page is not None:
            try:
                is_closed = getattr(page, "is_closed", lambda: False)()
                if not is_closed:
                    await asyncio.wait_for(page.close(), timeout=1.0)
            except Exception:
                pass
        browser = self._browser
        self._browser = None
        self._browser_pid = None
        if browser is not None:
            try:
                await asyncio.wait_for(browser.close(), timeout=3.0)
            except Exception:
                pass
        if not keep_playwright:
            pw = self._playwright
            self._playwright = None
            if pw is not None:
                try:
                    await asyncio.wait_for(pw.stop(), timeout=3.0)
                except Exception:
                    pass
                try:
                    await asyncio.sleep(0)
                except Exception:
                    pass

    async def _drain_launch_task(self) -> None:
        task = self._launch_task
        self._launch_task = None
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(task),
                    timeout=max(0.25, self.launch_timeout + 1.0),
                )
            except asyncio.CancelledError:
                # 被等待的旧启动任务因代际失效自行取消属于预期；仅当调用方
                # 本身被取消时才继续向上传播。
                cur = asyncio.current_task()
                if cur is not None and cur.cancelling():
                    raise
            except Exception:
                pass

    async def restart(self) -> None:
        """关闭当前 Chromium 并重置池状态（下次抓帧自动拉起新实例）。"""
        self._epoch += 1
        self._cancel_idle_timer()
        await self._drain_launch_task()
        await self._shutdown_browser_resources(keep_playwright=False)

    async def close(self) -> None:
        """幂等关闭池并释放所有浏览器资源。"""
        self._epoch += 1
        self._cancel_idle_timer()
        await self._drain_launch_task()
        # 先关闭浏览器与 Playwright（browser.close 会终止任何仍在进行的慢页面
        # context.close），再收敛后台清理任务，避免取消中的协程留下未关闭管道。
        await self._shutdown_browser_resources(keep_playwright=False)
        if self._cleanup_tasks:
            pending = [t for t in self._cleanup_tasks if not t.done()]
            if pending:
                try:
                    _done, still = await asyncio.wait(pending, timeout=1.0)
                except Exception:
                    still = set(pending)
                for task in still:
                    try:
                        task.cancel()
                    except Exception:
                        pass
                if still:
                    try:
                        await asyncio.gather(*still, return_exceptions=True)
                    except Exception:
                        pass
            self._cleanup_tasks.clear()
        self._sem = None
        self._sem_loop = None

    async def __aenter__(self) -> "BrowserRenderPool":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    # ── 空闲回收 ────────────────────────────────────────────

    def _cancel_idle_timer(self) -> None:
        if self._idle_handle is not None:
            try:
                self._idle_handle.cancel()
            except Exception:
                pass
            self._idle_handle = None

    def _schedule_idle_close(self) -> None:
        self._cancel_idle_timer()
        if self.idle_timeout <= 0 or self._browser is None or self._active_slots > 0:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            self._idle_handle = loop.call_later(self.idle_timeout, self._on_idle_timeout)
        except Exception:
            pass

    def _on_idle_timeout(self) -> None:
        self._idle_handle = None
        if self._active_slots > 0 or self._browser is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._idle_shutdown())
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    async def _idle_shutdown(self) -> None:
        if self._active_slots > 0:
            return
        await self._shutdown_browser_resources(keep_playwright=False)

    # ── 并发槽位 ────────────────────────────────────────────

    def _get_semaphore(self, loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
        if self._sem is None or self._sem_loop is not loop:
            self._sem = asyncio.Semaphore(self.max_pages)
            self._sem_loop = loop
        return self._sem

    @staticmethod
    def _validate_viewport(width: Any, height: Any) -> tuple[int, int]:
        out: list[int] = []
        for name, val in (("width", width), ("height", height)):
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"viewport {name} must be a positive integer, got {val!r}")
            if isinstance(val, float) and not float(val).is_integer():
                raise ValueError(f"viewport {name} must be an integer, got {val!r}")
            iv = int(val)
            if iv <= 0:
                raise ValueError(f"viewport {name} must be positive, got {val!r}")
            out.append(iv)
        return out[0], out[1]

    # ── 页面创建 / 清理 ─────────────────────────────────────

    async def _new_isolated_page(
        self, width: int, height: int, timeout_s: float,
    ) -> tuple[Any, Any]:
        browser = await self._ensure_browser()
        context = await browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=1,
            offline=True,
        )
        self._contexts.add(context)
        try:
            async def _route(route: Any) -> None:
                url = getattr(getattr(route, "request", None), "url", "") or ""
                scheme = urlparse(url).scheme.lower()
                if scheme in _EXTERNAL_SCHEMES:
                    self.blocked_external_requests += 1
                    try:
                        await route.abort("blockedbyclient")
                    except Exception:
                        pass
                else:
                    try:
                        await route.continue_()
                    except Exception:
                        pass

            await context.route("**/*", _route)
            route_ws = getattr(context, "route_web_socket", None)
            if callable(route_ws):
                async def _ws_route(ws: Any) -> None:
                    url = getattr(ws, "url", "") or ""
                    scheme = urlparse(url).scheme.lower()
                    if scheme in _EXTERNAL_SCHEMES:
                        self.blocked_external_requests += 1
                    try:
                        await ws.close()
                    except Exception:
                        pass

                try:
                    await route_ws(lambda _url: True, _ws_route)
                except Exception:
                    pass
            page = await context.new_page()
            page.set_default_timeout(int(max(1.0, timeout_s) * 1000))
            page.set_default_navigation_timeout(int(max(1.0, timeout_s) * 1000))
            self._page = page
            return context, page
        except Exception:
            self._contexts.discard(context)
            try:
                await asyncio.wait_for(context.close(), timeout=1.0)
            except Exception:
                pass
            raise

    async def _close_context_safely(
        self, context: Any, page: Any = None, *, timeout: float = 2.0,
    ) -> None:
        try:
            await asyncio.wait_for(context.close(), timeout=timeout)
            return
        except Exception:
            pass
        if page is not None:
            try:
                await asyncio.wait_for(page.close(), timeout=min(timeout, 1.0))
            except Exception:
                pass

    def _spawn_context_cleanup(self, context: Any, page: Any = None) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _cleanup() -> None:
            await self._close_context_safely(context, page, timeout=5.0)

        task = loop.create_task(_cleanup())
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    @staticmethod
    def _is_recoverable_error(exc: BaseException) -> bool:
        if isinstance(exc, (asyncio.CancelledError, TimeoutError, FileNotFoundError, ValueError, TypeError)):
            return False
        msg = str(exc).lower()
        needles = (
            "target page, context or browser has been closed",
            "target closed",
            "browser has been closed",
            "browser closed",
            "page crashed",
            "has crashed",
            "crash",
            "connection closed",
        )
        return any(n in msg for n in needles) or type(exc).__name__ == "TargetClosedError"

    # ── 加载 / seek / 抓帧 ──────────────────────────────────

    async def _load_html(self, page: Any, html_file: str | os.PathLike[str], timeout_s: float) -> None:
        timeout_ms = int(max(1.0, timeout_s) * 1000)
        if isinstance(html_file, os.PathLike):
            path = Path(html_file)
            if not path.is_file():
                raise FileNotFoundError(str(path))
            await page.goto(path.resolve().as_uri(), wait_until="load", timeout=timeout_ms)
            return
        if isinstance(html_file, str):
            path = Path(html_file)
            if path.is_file():
                await page.goto(path.resolve().as_uri(), wait_until="load", timeout=timeout_ms)
                return
            if "<" in html_file and ">" in html_file:
                await page.set_content(html_file, wait_until="load", timeout=timeout_ms)
                return
            raise FileNotFoundError(f"HTML file not found: {html_file}")
        raise TypeError(f"unsupported html_file type: {type(html_file)!r}")

    async def _seek_page(self, page: Any, t: float) -> None:
        await page.evaluate(
            """(t) => {
              const tls = window.__timelines || {};
              const keys = Object.keys(tls);
              const tl = tls.main || (keys.length ? tls[keys[0]] : null);
              if (tl && typeof tl.seek === 'function') {
                tl.seek(t);
              }
              return true;
            }""",
            float(t),
        )
        await page.evaluate(
            """() => new Promise(resolve => {
              if (typeof requestAnimationFrame === 'function') {
                requestAnimationFrame(() => resolve(true));
              } else {
                setTimeout(() => resolve(true), 0);
              }
            })"""
        )

    async def _capture_once(
        self,
        html_file: str | os.PathLike[str],
        times: list[float],
        width: int,
        height: int,
        out_path: Path,
        *,
        transparent: bool,
        timeout_s: float,
    ) -> list[Path]:
        context: Any = None
        page: Any = None
        cancelled = False
        try:
            context, page = await self._new_isolated_page(width, height, timeout_s)
            await self._load_html(page, html_file, timeout_s)
            try:
                await page.evaluate(
                    "() => (document.fonts && document.fonts.ready)"
                    " ? document.fonts.ready.then(() => true) : true"
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

            frames: list[Path] = []
            for idx, t in enumerate(times):
                await self._seek_page(page, t)
                out_file = out_path / f"f{idx:05d}.png"
                await page.screenshot(
                    path=str(out_file),
                    full_page=False,
                    omit_background=bool(transparent),
                    type="png",
                )
                frames.append(out_file)
            return frames
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if context is not None:
                self._contexts.discard(context)
                if cancelled:
                    self._spawn_context_cleanup(context, page)
                else:
                    await self._close_context_safely(context, page, timeout=2.0)

    async def capture_frames(
        self,
        html_file: str | os.PathLike[str],
        times: Sequence[float] | Iterable[float],
        width: int = 1920,
        height: int = 1080,
        out_dir: str | os.PathLike[str] | None = None,
        *,
        transparent: bool = True,
        timeout: float | None = None,
    ) -> list[Path]:
        """按时间点序列抓帧，返回 PNG 路径列表（`f00000.png`…）。"""
        w, h = self._validate_viewport(width, height)
        ts = [max(0.0, float(t)) for t in times]
        if not ts:
            return []
        out_path = Path(out_dir) if out_dir is not None else Path(tempfile.mkdtemp(prefix="clipwright_pool_"))
        out_path.mkdir(parents=True, exist_ok=True)
        timeout_s = float(timeout) if timeout is not None and float(timeout) > 0 else self.default_timeout

        loop = asyncio.get_running_loop()
        sem = self._get_semaphore(loop)
        await sem.acquire()
        self._cancel_idle_timer()
        self._active_slots += 1
        try:
            last_exc: Exception | None = None
            for attempt in range(2):
                try:
                    return await self._capture_once(
                        html_file, ts, w, h, out_path,
                        transparent=transparent, timeout_s=timeout_s,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    if attempt == 0 and self._is_recoverable_error(exc):
                        logger.warning(
                            "BrowserRenderPool: 页面/浏览器异常，重启常驻实例后重试: %s", exc
                        )
                        await self._shutdown_browser_resources(keep_playwright=False)
                        continue
                    raise
            if last_exc is not None:
                raise last_exc
            return []
        finally:
            self._active_slots = max(0, self._active_slots - 1)
            try:
                sem.release()
            except Exception:
                pass
            self._schedule_idle_close()


# ── 进程共享池 ─────────────────────────────────────────────

_shared_pool: BrowserRenderPool | None = None


def get_shared_pool() -> BrowserRenderPool:
    """返回进程级共享 BrowserRenderPool（懒创建）。"""
    global _shared_pool
    if _shared_pool is None:
        _shared_pool = BrowserRenderPool()
    return _shared_pool


async def close_shared_pool() -> None:
    """关闭共享池（幂等；关闭后仍可按需懒重启）。"""
    pool = _shared_pool
    if pool is not None:
        await pool.close()
