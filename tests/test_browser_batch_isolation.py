"""#168: a browser batch must not carry one URL's cookies to another."""
import http.server
import threading

import pytest

from shopextract._url_safety import ValidatingProxy
from shopextract.extractors._browser import (
    StealthLevel, arun_each_isolated, get_browser_config, get_crawl_config,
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
        results = await arun_each_isolated(
            urls, browser_config=get_browser_config(level),
            run_config=get_crawl_config(stealth_level=level, proxy_config=proxy.crawl4ai_config),
            stealth_level=level, concurrency=1)
    assert [r is not None for r in results] == [True, True]
    by_path = dict(seen)
    assert "cur=USD" not in by_path["/b"], by_path


async def test_failed_browser_yields_none_and_keeps_order(monkeypatch):
    import shopextract.extractors._browser as browser

    class Boom:
        def __init__(self, **kw): pass
        async def __aenter__(self): raise RuntimeError("no browser")
        async def __aexit__(self, *a): return False
    monkeypatch.setattr(browser, "AsyncWebCrawler", Boom)
    level = StealthLevel.STANDARD
    out = await arun_each_isolated(["http://x/1", "http://x/2"], browser_config=get_browser_config(level),
                                   run_config=None, stealth_level=level)
    assert out == [None, None]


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
