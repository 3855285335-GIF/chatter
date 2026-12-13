"""Local browser regressions for conversations, dialogs and media permissions."""
import base64
import functools
import os
import shutil
import threading
from http.server import ThreadingHTTPServer

from playwright.sync_api import expect, sync_playwright

from chat_regression import QuietHandler, ROOT, SDK

PIXEL = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAOz+z04AAAAASUVORK5CYII=")


def run(browser, base, width):
    ctx = browser.new_context(viewport={"width": width, "height": 740}, service_workers="block",
                              permissions=["camera", "microphone"])
    ctx.route("**/vendor/supabase-*.js", lambda r: r.fulfill(content_type="text/javascript", body=SDK))
    image_requests = []

    def external(route):
        if route.request.url == "https://cdn.example.test/picture":
            image_requests.append(route.request.url)
            if len(image_requests) > 1:
                route.fulfill(content_type="image/png", body=PIXEL)
            else:
                route.fulfill(status=503, body="Try again")
            return
        route.abort()

    ctx.route("https://**/*", external)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script("sessionStorage.login='1'; window.__TEST__=true;")
    page.goto(base)
    page.wait_for_function("!!__T.S.rt.user")
    page.get_by_role("button", name="通讯录").click()
    alice = page.locator('.friend-item[data-acc="alice"] .act-chat')
    alice.focus()
    page.keyboard.press("Enter")
    expect(page.locator("#chat-back")).to_be_focused()
    composer = page.get_by_role("textbox", name="消息", exact=True)
    send = page.get_by_role("button", name="发送", exact=True)
    expect(send).to_be_disabled()
    composer.fill("甲乙")
    composer.evaluate("e => e.setSelectionRange(1, 1)")
    page.locator("#btn-emoji").click()
    first_emoji = page.locator("#emoji-panel button").first
    expect(first_emoji).to_be_focused()
    first_emoji.press("Enter")
    expect(composer).to_have_value("甲😀乙")
    expect(composer).to_be_focused()
    composer.press("End")
    composer.press("Shift+Enter")
    composer.press("Z")
    composer.dispatch_event("keydown", {"key": "Enter", "isComposing": True})
    assert page.evaluate("world.writes.length === 0")
    expect(composer).to_have_value("甲😀乙\nZ")
    composer.press("Enter")
    page.wait_for_function("world.saved.some(m=>m.body==='甲😀乙\\nZ')")
    expect(send).to_be_disabled()

    # The mock endpoint fails once; retry must remain on the ordinary image button.
    page.evaluate("""()=>__T.onIncoming({id:crypto.randomUUID(),type:'image',body:'https://cdn.example.test/picture',
      from_acc:'alice',to_acc:'me',conv:__T.S.conv,created_at:new Date().toISOString()})""")
    image = page.locator(".bubble.img")
    assert image_requests == []
    expect(image).to_have_accessible_name("点按加载外部图片（cdn.example.test）")
    image.focus()
    image.press("Enter")
    expect(image).to_have_accessible_name("重新加载图片")
    assert len(image_requests) == 1
    image.press("Enter")
    page.wait_for_function("document.querySelector('.bubble.img img').naturalWidth === 1")
    image.press("Enter")
    expect(page.get_by_role("dialog", name="图片预览")).to_be_visible()
    expect(page.get_by_role("button", name="关闭", exact=True)).to_be_focused()
    page.keyboard.press("Escape")
    expect(image).to_be_focused()
    image.press("Enter")
    page.evaluate("history.back()")
    expect(page.locator("#lightbox")).to_be_hidden()
    expect(composer).to_be_visible()
    page.locator(".message-actions").first.click()
    expect(page.locator("#msg-menu-cancel")).to_be_focused()
    page.keyboard.press("Escape")
    expect(page.locator("#msg-menu")).to_be_hidden()

    # No background invite or missed-call record when cancelling before devices become available.
    page.evaluate("""() => {
      const request = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
      navigator.mediaDevices.getUserMedia = constraints => new Promise((ok,no) => {
        window.finishPermission = () => request(constraints).then(stream => {
          window.lastStream = stream; ok(stream);
        }, no);
      });
    }""")
    page.locator("#btn-video-call").click()
    expect(page.locator("#call-ui")).to_be_visible()
    page.locator("#btn-mute").click()
    expect(page.locator("#btn-mute")).to_have_attribute("aria-pressed", "true")
    page.locator("#btn-hangup").click()
    page.evaluate("finishPermission()")
    page.wait_for_function("lastStream.getTracks().every(t=>t.readyState==='ended')")
    assert page.evaluate("world.signals.length === 0 && !world.writes.some(m=>m.type==='call')")

    # Releasing a recording key during permission acquisition must re-arm the next press.
    composer.fill("只写给 Alice")
    page.locator("#btn-audio-toggle").click()
    record = page.locator("#btn-audio")
    record.focus()
    page.keyboard.down("Space")
    expect(page.locator("#record-overlay")).to_be_visible()
    page.keyboard.up("Space")
    expect(page.locator("#record-overlay")).to_be_hidden()
    page.evaluate("finishPermission()")
    page.wait_for_function("lastStream.getTracks().every(t=>t.readyState==='ended')")
    page.keyboard.down("Space")
    expect(page.locator("#record-overlay")).to_be_visible()
    page.keyboard.press("Escape")
    page.keyboard.up("Space")
    expect(page.locator("#record-overlay")).to_be_hidden()
    page.evaluate("finishPermission()")
    page.wait_for_function("lastStream.getTracks().every(t=>t.readyState==='ended')")
    assert not page.evaluate("world.writes.some(m=>m.type==='voice')")

    page.locator("#chat-back").click()
    page.locator('.friend-item[data-acc="bob"] .act-chat').click()
    expect(composer).to_be_visible()
    expect(composer).to_have_value("")
    page.locator("#chat-back").click()
    alice.click()
    expect(composer).to_have_value("只写给 Alice")
    assert not errors, errors
    ctx.close()
    print(f"{width}px: keyboard compose, image opt-in/retry, modal Back/Escape, delayed camera/mic cancellation and drafts passed")


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(ROOT)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as pw:
            b = pw.chromium.launch(executable_path=os.getenv("CHROMIUM") or shutil.which("chromium"),
                                   args=["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"])
            for size in (360, 1280):
                run(b, f"http://127.0.0.1:{server.server_port}/", size)
            b.close()
    finally:
        server.shutdown()
