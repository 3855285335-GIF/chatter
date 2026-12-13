"""Local Chromium checks for account lifecycle, private drafts, and remote media."""
import base64
import functools
import os
import shutil
import threading
from http.server import ThreadingHTTPServer

from playwright.sync_api import expect, sync_playwright

from chat_regression import QuietHandler, ROOT, SDK

# A mocked authentication provider shares one session across real same-origin tabs.
# Keep the application's localStorage, IndexedDB, DOM and all navigation untouched.
ACCOUNT_SDK = SDK + """
const ordinaryClient = window.supabase.createClient;
const makeSession = () => localStorage.fixtureLogin ? { user, access_token:'test' } : null;
window.supabase.createClient = (...args) => {
  const client = ordinaryClient(...args);
  client.auth = {
    onAuthStateChange(notify) {
      notify('INITIAL_SESSION', makeSession());
      window.addEventListener('storage', event => {
        if (event.key !== 'fixtureLogin') return;
        if (sessionStorage.fixtureDelayLogout && !event.newValue) {
          world.finishLogout = () => notify('SIGNED_OUT', null);
        } else notify(event.newValue ? 'SIGNED_IN' : 'SIGNED_OUT', makeSession());
      });
      db.onAuth = notify;
    },
    async signUp() {
      localStorage.fixtureLogin = '1';
      const session = makeSession();
      db.onAuth('SIGNED_IN', session);
      return { data: { user, session } };
    },
    async signOut() {
      if (world.rejectLogout) return { error: {message:'Fixture offline'} };
      localStorage.removeItem('fixtureLogin');
      db.onAuth('SIGNED_OUT', null);
      return {};
    },
    async getSession() { return {data: {session: makeSession()}}; }
  };
  const originalRpc = client.rpc;
  client.rpc = async (name, args) => {
    if (name === 'heartbeat') return {data:null};
    if (name === 'friends_seen') return {data:[{account_id:'alice',online:true}]};
    if (name !== 'bootstrap') return originalRpc(name,args);
    if (sessionStorage.fixtureBootstrap === 'offline')
      return {data:null,error:{code:'',message:'Failed to fetch'},status:0};
    if (sessionStorage.fixtureBootstrap === 'denied')
      return {data:null,error:{code:'42501',message:'Permission denied'},status:403};
    return {data:{me:{...me,devices:['unneeded-private-field']},
      friends:friends.map(p=>({...p,avatar_url:'https://media.example.test/avatar.png'})),convs:[],requests:[]}};
  };
  return client;
};
"""
PIXEL = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAOz+z04AAAAASUVORK5CYII=")
CACHE = "ch2:test-user"


def chat_with_alice(page):
    page.get_by_role("button", name="通讯录").click()
    page.locator('.friend-item[data-acc="alice"] .act-chat').click()
    expect(page.locator("#chat-input")).to_be_visible()


def run(browser, base):
    ctx = browser.new_context(service_workers="block")
    ctx.set_default_timeout(5000)
    ctx.route("**/vendor/supabase-*.js", lambda r: r.fulfill(content_type="text/javascript", body=ACCOUNT_SDK))
    requests = []

    def external(route):
        requests.append((route.request.url, route.request.headers.get("referer")))
        if route.request.url == "https://media.example.test/old-image.png":
            route.fulfill(content_type="image/png", body=PIXEL)
        else:
            route.abort()

    ctx.route("https://**/*", external)
    a, b = ctx.new_page(), ctx.new_page()
    errors = []
    for page in (a, b):
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(base)
    a.locator("#tab-register").click()
    for selector, value in [("#reg-acc", "fixture"), ("#reg-name", "测试"), ("#reg-pass", "test-only-pass")]:
        a.locator(selector).fill(value)
    a.locator("#register-form button[type=submit]").click()

    for page in (a, b):
        expect(page.locator("#me-acc")).to_have_text("@me")
    expect(a.locator("#reg-pass")).to_have_value("")
    a.wait_for_function("key=>localStorage.getItem(key)", arg=CACHE)
    assert "unneeded-private-field" not in a.evaluate("key=>localStorage.getItem(key)", CACHE)

    # Simulate a failed write and a separate unfinished draft via ordinary UI.
    chat_with_alice(b)
    b.evaluate("world.offline=true")
    b.locator("#chat-input").fill("一条待发消息")
    b.locator("#btn-send").click()
    b.get_by_role("button", name="重新发送").wait_for()
    b.locator("#chat-input").fill("一条私密草稿")
    expect(b.locator("#chat-input")).to_have_value("一条私密草稿")
    assert queued_count(b) == 1

    # A transport failure may show prior data. A successful call-channel join
    # must not clear the stale-data banner. Attachments request consent first.
    a.evaluate("sessionStorage.fixtureBootstrap='offline'")
    a.reload()
    expect(a.locator("#banner")).to_contain_text("暂时无法同步")
    a.evaluate("""world.saved.push({id:crypto.randomUUID(),from_acc:'alice',to_acc:'me',conv_key:'alice::me',
      type:'image',body:'https://media.example.test/old-image.png',created_at:new Date().toISOString()})""")
    chat_with_alice(a)
    expect(a.locator("#chat-input")).to_have_value("一条私密草稿")
    picture = a.get_by_role("button", name="点按加载外部图片（media.example.test）")
    expect(picture).to_be_visible()
    assert requests == [], requests
    picture.click()
    a.wait_for_function("document.querySelector('.bubble.img img')?.naturalWidth === 1")
    assert requests == [("https://media.example.test/old-image.png", None)]

    # An authorization failure must hide old history even if cached. Retain
    # unsent work so the same account can retry after permission is restored.
    a.evaluate("sessionStorage.fixtureBootstrap='denied'")
    a.reload()
    retry = a.get_by_role("button", name="重新连接")
    expect(retry).to_be_visible()
    expect(a.locator("#app-view")).to_be_hidden()
    assert not a.evaluate("key=>localStorage.getItem(key)", CACHE)
    assert queued_count(a) == 1
    logout = a.get_by_role("button", name="退出此设备")
    a.evaluate("world.rejectLogout=true")
    logout.click()
    expect(a.locator(".toast")).to_contain_text("退出失败")
    expect(logout).to_be_enabled()
    assert a.evaluate("localStorage.fixtureLogin") == "1"
    assert queued_count(a) == 1
    a.evaluate("world.rejectLogout=false;delete sessionStorage.fixtureBootstrap")
    retry.click()
    expect(a.locator("#me-acc")).to_have_text("@me")
    chat_with_alice(a)
    expect(a.locator("#chat-input")).to_have_value("一条私密草稿")
    expect(a.get_by_role("button", name="重新发送")).to_be_visible()

    # Explicitly deliver the provider's sibling-tab notification after tab A
    # clears storage; tab B still has its in-memory composer and history then.
    b.evaluate("sessionStorage.fixtureDelayLogout='1'")
    a.evaluate("sessionStorage.fixtureBootstrap='denied'")
    a.reload()
    a.on("dialog", lambda dialog: dialog.accept())
    a.get_by_role("button", name="退出此设备").click()
    expect(a.locator("#auth-view")).to_be_visible()
    b.wait_for_function("typeof world.finishLogout==='function'")
    b.evaluate("world.finishLogout()")
    for page in (a, b):
        expect(page.locator("#auth-view")).to_be_visible()
        expect(page.locator("#chat-messages")).to_be_empty()
        expect(page.locator("#chat-input")).to_have_value("")
    b.wait_for_function("async()=>!(await outbox.list('test-user')).length")
    assert not b.evaluate("Object.keys(localStorage).some(k=>k.includes('test-user'))")
    assert not errors, errors
    ctx.close()


def queued_count(page):
    return page.evaluate("async()=>(await outbox.list('test-user')).length")


if __name__ == "__main__":
    h = functools.partial(QuietHandler, directory=str(ROOT))
    with ThreadingHTTPServer(("127.0.0.1", 0), h) as http:
        threading.Thread(target=http.serve_forever, daemon=True).start()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM") or shutil.which("chromium"))
            run(browser, f"http://127.0.0.1:{http.server_port}/")
            browser.close()
        http.shutdown()
    print("Two-tab logout, protected offline recovery, denied bootstrap, and external media consent passed.")
