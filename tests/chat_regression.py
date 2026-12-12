"""Run with Python Playwright and Chromium installed: python tests/chat_regression.py."""
import functools
import os
import shutil
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SDK = """
const user = { id: 'test-user', user_metadata: { account_id: 'me' } };
const me = {account_id:'me', nickname:'Me'};
const friends = ['alice','bob'].map(account_id => ({account_id,nickname:account_id}));
window.world = { writes:[], uploads:[], signals:[], searches:[], offline:false, inbox:[], saved:[], events:{} };
const db = world;
function authEvent() { db.onAuth('SIGNED_IN',{user,access_token:'test'}); }
window.supabase = {createClient() {return {
  auth: {
    onAuthStateChange(fn) {db.onAuth=fn; if(sessionStorage.login) authEvent();},
    async signUp() { sessionStorage.login='1'; authEvent(); return {data:{user,session:{user}}}; },
    async signOut() {delete sessionStorage.login;db.onAuth('SIGNED_OUT',null);return {};}
  },
  rpc: async (name,args) => {
    if(name==='bootstrap') return {data:{me,friends,convs:[],requests:[]}};
    if(name==='chatter_call_signal') {db.signals.push(args);return {};}
    throw Error('Unexpected RPC '+name);
  },
  channel(topic) {
    const ch={ on(kind,filter,cb) {db.events[topic+':'+(filter.event||kind)] = cb;return ch;},
      subscribe(cb) { cb('SUBSCRIBED');return ch; }, track(){},presenceState(){return {}} };
    return ch;
  },
  removeChannel(){},
  storage:{from(bucket){ if(bucket!=='chatter-dm') throw Error('unexpected bucket');return {
    upload: async path=>{db.uploads.push(path);return {}},
    download:async path=>({data:new Blob(['media'])})
  }}},
  from(table) {
    let op='select', row, conv;
    const q=new Proxy({}, {get(_,k) {
      if(k==='then') return (resolve,reject) => Promise.resolve().then(async()=>{
        if(op==='insert') {
          db.writes.push(row);
          if(db.offline) return {error:{message:'offline'}};
          const data={...row,created_at:new Date().toISOString()};db.saved.push(data);return {data};
        }
        if(table==='messages' && op==='select') {
          const snapshot=db.saved.filter(m=>m.conv_key===conv);
          if(db.slowHistory) {db.slowHistory=false;await new Promise(r=>db.finishHistory=r);}
          return {data:snapshot.reverse()};
        }
        return {data:[]};
      }).then(resolve,reject);
      return (...args)=>{
        if(k==='insert'){op='insert';row=args[0];}
        if(k==='update') op='update';
        if(k==='eq'&&args[0]==='conv_key') conv=args[1];
        if(k==='or') db.searches.push(args[0]);
        return q;
      };
    }});
    return q;
  }
}}};
"""


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def exercise(browser, base, width):
    ctx = browser.new_context(viewport={"width": width, "height": 844}, service_workers="block")
    ctx.route("**/vendor/supabase-*.js", lambda r: r.fulfill(content_type="text/javascript", body=SDK))
    ctx.route("https://**/*", lambda r: r.abort())
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.add_init_script("window.__TEST__=true")
    page.goto(base)
    page.locator("#tab-register").click()
    for selector, value in [("#reg-acc", "tester"), ("#reg-pass", "test-12345"), ("#reg-name", "Tester")]:
        page.locator(selector).fill(value)
    page.locator("#register-form button").click()
    page.wait_for_function("!!__T.S.rt.user")

    def chat(peer):
        page.evaluate("peer=>__T.openConv([peer,'me'].sort().join('::'),peer)", peer)

    chat("alice")
    field = page.locator("#chat-input")
    field.fill("写给 Alice")
    page.get_by_role("button", name="返回", exact=True).click()
    page.wait_for_function("!__T.S.conv")
    chat("bob")
    assert field.input_value() == ""
    chat("alice")
    assert field.input_value() == "写给 Alice"
    field.fill("字" * 5001)
    page.locator("#btn-send").click()
    assert not page.evaluate("world.writes.length") and len(field.input_value()) == 5001
    page.evaluate("world.offline=true")
    field.fill("稍后发送")
    page.locator("#btn-send").click()
    page.get_by_role("button", name="重新发送").wait_for()
    msg_id = page.evaluate("world.writes[0].id")
    page.reload()
    page.wait_for_function("!!__T.S.rt.user")
    chat("alice")
    page.get_by_role("button", name="重新发送").click()
    page.wait_for_function("__T.S.out.size===0")
    assert page.evaluate("world.saved[0].id") == msg_id
    page.evaluate("""()=>{createImageBitmap=()=>new Promise((_,no)=>world.finishImage=no);}""")
    page.locator("#file-input").set_input_files({"name":"photo.png","mimeType":"image/png","buffer":b"fixture"})
    chat("bob")
    page.evaluate("""()=>{window.createImageBitmap=()=>Promise.reject(Error('fixture'));world.finishImage(Error('fixture'));}""")
    page.wait_for_function("world.saved.some(x=>x.type==='image')")
    img = page.evaluate("world.saved.find(x=>x.type==='image')")
    assert img["to_acc"] == "alice" and img["body"] == "dm:me/" + img["id"]
    assert not page.locator(".bubble.img").count()
    page.evaluate("""()=>{world.slowHistory=true;__T.openConv('bob::me','bob');}""")
    page.wait_for_function("!!world.finishHistory")
    page.evaluate("""()=>{__T.onIncoming({id:crypto.randomUUID(),from_acc:'bob',to_acc:'me',conv:'bob::me',
        type:'text',body:'刚到的消息',created_at:new Date().toISOString()});world.finishHistory();}""")
    page.get_by_text("刚到的消息", exact=True).first.wait_for()
    assert page.evaluate("__T.S.msgs.some(x=>x.body==='刚到的消息')")
    page.evaluate("""()=>{document.querySelector('#search-input').value='a_b';return __T.runSearch('a_b')}""")
    assert r'a\\_b' in page.evaluate("world.searches.at(-1)")
    assert not errors, errors
    ctx.close()
    print(f"{width}px: registration, drafts, length, durable retry, attachment recipient, concurrent history, search passed")


if __name__ == "__main__":
    handler = functools.partial(QuietHandler, directory=str(ROOT))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}/"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM") or shutil.which("chromium"))
        for width in (390, 1280):
            exercise(browser, base, width)
        # Real bundled SDK, real service worker, isolated logged-out browser.
        ctx = browser.new_context()
        p = ctx.new_page()
        p.add_init_script("window.__TEST__=true")
        p.goto(base)
        assert p.evaluate("()=>__T.getReady().then(()=>!!__T.getSb())")
        p.evaluate("()=>navigator.serviceWorker.ready")
        p.reload()
        p.wait_for_function("!!navigator.serviceWorker.controller")
        ctx.set_offline(True)
        p.reload()
        p.get_by_role("button", name="登录", exact=True).first.wait_for()
        assert p.evaluate("()=>__T.getReady().then(()=>!!__T.getSb())")
        print("Bundled SDK and offline shell passed")
        browser.close()
    server.shutdown()
