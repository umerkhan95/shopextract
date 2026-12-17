"""End to end: real sockets, public extract(), cookie-driven prices (#154 #161 #163)."""
import http.server
import json
import threading
from unittest.mock import AsyncMock, patch

import pytest

from shopextract._extract import extract
from shopextract._models import Platform


def product_page(n, cookie):
    usd = "cur=usd" in cookie
    price, currency = (f"{n}9.00", "USD") if usd else (f"{n}.50", "EUR")
    data = {"@type": "Product", "name": f"Item {n}", "sku": f"S{n}",
            "description": f"A long enough description for item {n}",
            "image": f"https://example.com/i{n}.png",
            "offers": {"price": price, "priceCurrency": currency, "availability": "InStock"}}
    return ("<html><head><title>Item %d</title><script type=\"application/ld+json\">%s</script>"
            "</head><body></body></html>" % (n, json.dumps(data))).encode()


@pytest.fixture
def shop(monkeypatch):
    monkeypatch.setenv("SHOPEXTRACT_ALLOW_PRIVATE_URLS", "1")
    monkeypatch.setattr("shopextract._extract.browser_allowed", lambda: False)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            cookie = (self.headers.get("Cookie") or "").lower()
            kind, _, n = self.path.strip("/").partition("/")
            if kind == "g":  # gate: sets consent and sends the client to the page
                self.send_response(302)
                self.send_header("Location", f"/c/{n}")
                self.send_header("Set-Cookie", "consent=1; Path=/")
                self.end_headers()
                return
            if kind == "c" and "consent=1" not in cookie:  # page refuses without consent
                self.send_response(302)
                self.send_header("Location", f"/g/{n}")
                self.end_headers()
                return
            body = product_page(int(n), cookie)
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie", "cur=usd; Path=/")  # every page tries to switch currency
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


async def run(base, paths):
    found = [base + p for p in paths]
    with patch("shopextract._extract._try_api_extraction", AsyncMock(return_value=None)), \
         patch("shopextract._discover.discover", AsyncMock(return_value=found)):
        return await extract(base + "/", platform=Platform.GENERIC, max_urls=50)


def currencies(result):
    return sorted({(str(p.currency), str(p.price)) for p in result.products})


async def test_every_product_keeps_its_own_price_when_each_page_sets_a_currency_cookie(shop):
    result = await run(shop, [f"/p/{n}" for n in range(1, 13)])
    assert len(result.products) == 12
    assert {str(p.currency) for p in result.products} == {"EUR"}, currencies(result)


async def test_cookie_gated_redirect_loop_still_loads_every_product(shop):
    result = await run(shop, [f"/c/{n}" for n in range(1, 7)])
    assert len(result.products) == 6
    assert {str(p.currency) for p in result.products} == {"EUR"}, currencies(result)
