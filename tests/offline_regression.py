"""Check the production shell with Chromium, controlled HTTP failures and two site scopes."""
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
MIME = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript",
    ".png": "image/png", ".webmanifest": "application/manifest+json",
}


class Release:
    def __init__(self):
        self.version = 1
        self.fail = None
        self.slow = None
        self.unblock = threading.Event()
        self.gate_closed = False
        self.gate_reached = threading.Event()
        self.gate_open = threading.Event()


class PagesHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        split = urlsplit(self.path)
        parts = split.path.strip("/").split("/", 1)
        release = self.server.releases.get(parts[0])
        if release is None:
            self.send_error(404)
            return
        asset = parts[1] if len(parts) == 2 else "index.html"
        if self.headers.get("Authorization"):
            self.reply(b"private response fixture", "text/plain")
            return
        if asset == "api":
            self.reply(b"private API fixture", "text/plain")
            return
        if asset == "gate.js":
            if release.gate_closed:
                release.gate_reached.set()
                release.gate_open.wait(10)
            self.reply(b"", "text/javascript")
            return
        if release.fail == asset:
            self.send_error(503)
            return
        if release.slow == asset:
            release.unblock.wait(12)
        path = ROOT / asset
        if path.suffix not in MIME or not path.is_file():
            self.send_error(404)
            return
        data = path.read_bytes()
        if asset == "index.html":
            data = data.replace(b"<html ", f'<html data-release="{release.version}" '.encode(), 1)
            if release.version == 2:
                data = data.replace(b'<script src="vendor/', b'<script src="gate.js"></script><script src="vendor/', 1)
        if asset == "outbox.js":
            data += f'\nwindow.testOutboxRelease = {release.version};'.encode()
        self.reply(data, MIME[path.suffix])

    def reply(self, data, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, fmt, *args):
        pass


def assert_release(page, url, version, timeout=10000):
    response = page.goto(url, wait_until="domcontentloaded", timeout=timeout)
    assert response and response.status == 200
    assert page.evaluate("""() => [document.documentElement.dataset.release, window.testOutboxRelease,
        typeof window.supabase?.createClient]""") == [str(version), version, "function"]
    page.locator("#tab-login").wait_for()


def cached_shell(page, scope):
    return page.evaluate("""async scope => {
        const key = (await caches.keys()).find(k => k.startsWith('chatter-shell:' + scope + ':'));
        const cache = await caches.open(key);
        return (await cache.keys()).map(r=>r.url).sort();
    }""", scope)


def check(browser, base, releases):
    ctx = browser.new_context()
    page = ctx.new_page()
    scope = base + "chatter/"
    other = base + "other/"
    for url in (other, scope):
        assert_release(page, url, 1)
        page.evaluate("() => navigator.serviceWorker.ready")
        page.wait_for_function("!!navigator.serviceWorker.controller")
    expected = sorted(scope + f for f in ["index.html", "outbox.js", "vendor/supabase-2.49.10.js",
                                         "manifest.webmanifest", "icon-192.png", "icon-512.png"])
    assert cached_shell(page, scope) == expected
    assert cached_shell(page, other) == [u.replace(scope, other) for u in expected]
    # A normal deployment that changes application files without changing the worker.
    release = releases["chatter"]
    release.version = 2
    assert_release(page, scope, 2)

    # An interrupted deployment must leave both the HTML and its dependencies usable.
    release.version = 3
    release.fail = "outbox.js"
    assert_release(page, scope, 2)
    release.fail = None
    release.slow = "icon-512.png"
    release.gate_closed = True
    try:
        response = page.goto(scope, wait_until="commit", timeout=7500)
        assert response.status == 200
        assert release.gate_reached.wait(5), "The cached document failed to open while refresh was pending"
        release.slow = None
        release.unblock.set()
        # While the old document's parser is paused, finish the slow refresh.
        page.wait_for_function("""async () => {
          const url = new URL('index.html', location.href).href;
          const response = await caches.match(url);
          return response && (await response.text()).includes('data-release="3"');
        }""")
    finally:
        release.slow = None
        release.unblock.set()
        release.gate_closed = False
        release.gate_open.set()
    page.wait_for_load_state("domcontentloaded")
    assert page.evaluate("[document.documentElement.dataset.release, window.testOutboxRelease]") == ["2", 2]
    # The next launch can use the new complete release without any network.
    ctx.set_offline(True)
    assert_release(page, scope, 3)
    ctx.set_offline(False)
    assert page.evaluate("""async () => (await fetch('index.html',
        {headers:{Authorization:'Bearer test'}, cache:'no-store'})).text()""") == "private response fixture"
    assert page.evaluate("async () => (await fetch('api')).text()") == "private API fixture"

    ctx.set_offline(True)
    assert_release(page, scope + "?utm_source=homescreen#messages", 3)
    assert_release(page, scope + "index.html?from=home", 3)
    assert page.evaluate("""async () => {
        try { await fetch('api', {cache:'no-store'}); return false; } catch { return true; }
    }"""), "API responses must not become available offline"
    assert cached_shell(page, scope) == expected
    assert_release(page, other, 1)
    ctx.close()
    print("Verified two isolated scopes, live updates, failed and stalled deployments, offline routes and API exclusion")


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 0), PagesHandler)
    server.releases = {"chatter": Release(), "other": Release()}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM") or shutil.which("chromium"))
            check(browser, f"http://127.0.0.1:{server.server_port}/", server.releases)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
