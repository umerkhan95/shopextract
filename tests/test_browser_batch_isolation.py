"""#168: a browser batch must not carry one URL's cookies to another."""
import asyncio
import http.server
import threading

import pytest

from shopextract._url_safety import ValidatingProxy
from shopextract.extractors._browser import (
    StealthLevel, iter_each_isolated, get_browser_config, get_crawl_config,
)



@pytest.fixture
def cookie_server():
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Cookie") or ""))
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            if self.path.startswith("/a"):
                self.send_header("Set-Cookie", "cur=USD; Path=/")
            self.end_headers()
            self.wfile.write(b"<html><body>" + b"x" * 400 + b"</body></html>")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], seen
    server.shutdown()


async def test_each_url_gets_its_own_browser(cookie_server, monkeypatch):
    monkeypatch.setenv('SHOPEXTRACT_ALLOW_PRIVATE_URLS', '1')
    port, seen = cookie_server
    level = StealthLevel.STANDARD
    urls = [f"http://127.0.0.1:{port}/a", f"http://127.0.0.1:{port}/b"]
    async with ValidatingProxy() as proxy:
        results = [item async for item in iter_each_isolated(
            urls, browser_config=get_browser_config(level),
            run_config=get_crawl_config(stealth_level=level, proxy_config=proxy.crawl4ai_config),
            stealth_level=level, concurrency=1)]
    assert [r is not None for _, r in results] == [True, True]
    by_path = dict(seen)
    assert "cur=USD" not in by_path["/b"], by_path


class FakeCrawler:
    """Counts live browsers; every crawl takes a moment so overlap is visible."""
    live = peak = started = closed = 0
    fail = ()

    def __init__(self, **kw):
        pass

    async def __aenter__(self):
        type(self).live += 1
        type(self).started += 1
        type(self).peak = max(type(self).peak, type(self).live)
        return self

    async def __aexit__(self, *a):
        type(self).live -= 1
        type(self).closed += 1
        return False

    async def arun(self, url, config):
        await asyncio.sleep(0.01)
        if url in type(self).fail:
            raise RuntimeError("no page")
        return url


@pytest.fixture
def fake(monkeypatch):
    import shopextract.extractors._browser as browser
    FakeCrawler.live = FakeCrawler.peak = FakeCrawler.started = FakeCrawler.closed = 0
    FakeCrawler.fail = ()
    monkeypatch.setattr(browser, "AsyncWebCrawler", FakeCrawler)
    monkeypatch.setattr(browser, "get_crawler_strategy", lambda *a: None)
    return FakeCrawler


def _run(urls, **kw):
    level = StealthLevel.STANDARD
    return iter_each_isolated(urls, browser_config=None, run_config=None, stealth_level=level, **kw)


async def test_failed_browser_yields_none_and_the_rest_continue(fake):
    fake.fail = ("u1",)
    async def collect():
        return dict([item async for item in _run(["u0", "u1", "u2"], concurrency=2)])
    out = await asyncio.wait_for(collect(), timeout=5)  # a dead worker would hang the consumer
    assert out == {"u0": "u0", "u1": None, "u2": "u2"}


async def test_never_more_live_browsers_than_the_limit(fake):
    out = [item async for item in _run([f"u{i}" for i in range(20)], concurrency=3)]
    assert len(out) == 20
    assert fake.peak <= 3
    assert fake.live == 0 and fake.started == fake.closed == 20


async def test_slow_consumer_stops_new_crawls(fake):
    """Backpressure: unconsumed results cap how many pages exist at once."""
    gen = _run([f"u{i}" for i in range(50)], concurrency=2)
    await gen.__anext__()
    await asyncio.sleep(0.3)  # consumer idle; workers must stall, not run ahead
    assert fake.started <= 2 + 2 + 1
    await gen.aclose()


async def test_early_exit_closes_every_browser(fake):
    async for _ in _run([f"u{i}" for i in range(50)], concurrency=3):
        break
    await asyncio.sleep(0.05)
    assert fake.live == 0
    assert fake.started == fake.closed
    assert fake.started < 50
    # No worker task may outlive the generator (a worker parked on a full queue would).
    leftover = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    assert leftover == []


async def test_control_one_shared_browser_does_leak(cookie_server, monkeypatch):
    """Positive control: the instrument above must see a leak when one browser is shared."""
    from crawl4ai import AsyncWebCrawler
    monkeypatch.setenv('SHOPEXTRACT_ALLOW_PRIVATE_URLS', '1')
    port, seen = cookie_server
    level = StealthLevel.STANDARD
    async with ValidatingProxy() as proxy:
        config = get_crawl_config(stealth_level=level, proxy_config=proxy.crawl4ai_config)
        async with AsyncWebCrawler(config=get_browser_config(level)) as crawler:
            await crawler.arun(url=f"http://127.0.0.1:{port}/a", config=config)
            await crawler.arun(url=f"http://127.0.0.1:{port}/b", config=config)
    assert "cur=USD" in dict(seen)["/b"]
