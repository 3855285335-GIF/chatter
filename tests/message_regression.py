"""Exercise history snapshots against live changes and multi-tab writes, using only localhost."""
import functools
import os
import shutil
import threading
from http.server import ThreadingHTTPServer

from playwright.sync_api import sync_playwright

from chat_regression import QuietHandler, ROOT, SDK

MESSAGES = r"""
const originalClient = window.supabase.createClient;
window.supabase.createClient = (...args) => {
  const client = originalClient(...args);
  const originalChannel = client.channel.bind(client), listeners = [];
  client.channel = (...args) => {
    const channel = originalChannel(...args), on = channel.on.bind(channel);
    channel.on = (kind, filter, cb) => {
      if (kind === 'postgres_changes' && filter.table === 'messages') listeners.push({filter, cb});
      return on(kind, filter, cb);
    };
    return channel;
  };
  const makeRow = (n, from='alice') => ({
    id: '00000000-0000-4000-8000-' + String(n).padStart(12,'0'), type: 'text',
    from_acc: from, to_acc: from==='alice'?'me':'alice', conv_key:'alice::me',
    body: 'message '+n, created_at:new Date(Date.UTC(2026,1,1,0,0,n)).toISOString(),
  });
  world.saved = Array.from({length:100}, (_,i)=>makeRow(i+1));
  world.event = (eventType, row) => {
    for (const {filter,cb} of listeners) {
      const [column, value] = filter.filter.split('=eq.');
      if (row[column]===value && (filter.event==='*' || filter.event===eventType)) cb({eventType,new:row});
    }
  };
  world.recall = n => {
    const row = world.saved.find(row=>row.id===makeRow(n).id);
    Object.assign(row,{type:'recalled',body:''}); world.event('UPDATE',{...row});
  };
  world.insertOwn = n => {
    const row=makeRow(n,'me'); world.saved.push(row); world.event('INSERT',row);
  };
  const originalFrom = client.from.bind(client);
  client.from = table => {
    if (table!=='messages') return originalFrom(table);
    let conv, after=false, cursor, limit, ascending=false;
    const q={
      select(){return q;}, eq(col,x){if(col==='conv_key')conv=x;return q;},
      order(col,dir){ascending=dir.ascending;return q;}, limit(count){limit=count;return q;},
      or(expr){[,after,cursor]=expr.match(/^created_at\.(lt|gt)\.([^,]+),/);return q;},
      then(ok,err) {
        const result = world.saved.filter(row=>row.conv_key===conv &&
          (!cursor || (after==='gt'?row.created_at>cursor:row.created_at<cursor)))
          .sort((a,b)=>(ascending?1:-1)*a.created_at.localeCompare(b.created_at))
          .slice(0,limit).map(row=>({...row}));
        let wait = Promise.resolve();
        if (world.pauseHistory) {
          world.pauseHistory=false;
          wait=new Promise(resolve=>world.resumeHistory=()=>{delete world.resumeHistory;resolve()});
        }
        return wait.then(()=>({data:result})).then(ok,err);
      }
    };
    return q;
  };
  return client;
};
"""


def exercise(browser, base):
    ctx = browser.new_context(service_workers="block", viewport={"width": 390, "height": 844})
    ctx.add_init_script("window.__TEST__=true;sessionStorage.login='1'")
    ctx.route("https://**/*", lambda route: route.abort())
    ctx.route("**/vendor/supabase-*.js", lambda route: route.fulfill(
        content_type="application/javascript", body=SDK + MESSAGES))
    page = ctx.new_page()
    page.set_default_timeout(6000)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base)
    page.wait_for_function("!!__T.S.rt.user")
    page.locator('.app-nav [data-tab="contacts"]').click()
    alice = page.locator('.friend-item[data-acc="alice"] .act-chat')
    page.evaluate("world.pauseHistory=true")
    alice.click()
    page.wait_for_function("!!world.resumeHistory")
    page.evaluate("()=>{world.recall(95);world.resumeHistory()}")
    page.wait_for_function("__T.S.msgs.length===40")
    assert page.locator(".msg[data-id$='095'] .recalled").count() == 1

    # Unloaded changes should never move the history boundary.
    page.evaluate("world.recall(1)")
    assert page.locator(".msg[data-id$='001']").count() == 0
    page.evaluate("()=>{world.pauseHistory=true;document.querySelector('#chat-messages').scrollTop=0}")
    page.wait_for_function("!!world.resumeHistory")
    page.evaluate("()=>{world.recall(40);world.resumeHistory()}")
    page.wait_for_function("__T.S.msgs.length===80")
    assert page.locator(".msg[data-id$='040'] .recalled").count() == 1
    assert page.locator(".msg[data-id$='060']").count() == 1

    # A second device's outgoing message must appear through the sender subscription.
    page.evaluate("world.insertOwn(101)")
    page.locator(".msg.mine[data-id$='101']").wait_for()
    # A delayed duplicate cannot un-recall an already visible row.
    page.evaluate("""()=>{const r=world.saved.find(x=>x.id.endsWith('101'));
      const old={...r}; world.recall(101); world.event('INSERT',old);}""")
    assert page.locator(".msg[data-id$='101'] .recalled").count() == 1
    page.get_by_role("button", name="返回", exact=True).click()
    page.wait_for_function("!__T.S.conv")
    page.evaluate("world.recall(98)")
    recalled = page.evaluate("""()=>JSON.parse(localStorage.getItem('ch2m:test-user:alice::me'))
      .find(x=>x.id.endsWith('098'))""")
    assert recalled["type"] == "recalled" and not recalled["body"]
    assert not errors, errors
    ctx.close()
    print("Delayed snapshots, gap-free older history, second-device sends and cached recalls passed")


def exercise_drafts(browser, base):
    ctx = browser.new_context(service_workers="block")
    ctx.add_init_script("sessionStorage.login='1'; window.__TEST__=true")
    ctx.route("https://**/*", lambda r: r.abort())
    ctx.route("**/vendor/supabase-*.js", lambda r: r.fulfill(content_type="text/javascript", body=SDK))
    a, b = ctx.new_page(), ctx.new_page()

    def open_chat(page):
        page.locator('.app-nav [data-tab="contacts"]').click()
        page.locator('.friend-item[data-acc="alice"] .act-chat').click()

    def close_chat(page):
        page.get_by_role("button", name="返回", exact=True).click()
        page.wait_for_function("!__T.S.conv")

    for page in (a, b):
        page.set_default_timeout(6500)
        page.goto(base)
        page.wait_for_function("!!__T.S.rt.user")

    a.evaluate("localStorage.setItem('chDraft:test-user:alice::me', JSON.stringify('旧版草稿'))")
    for page in (a,b):
        open_chat(page)
        assert page.locator("#chat-input").input_value() == "旧版草稿"

    # Leaving an untouched or stale sibling tab must never save its editor.
    a.locator("#chat-input").fill("刚在 A 写的")
    close_chat(b)
    open_chat(b)
    assert b.locator("#chat-input").input_value() == "刚在 A 写的"

    # Delay the persistence boundary that clears the composer after sending.
    a.evaluate("""()=>{const save=outbox.save;outbox.save=async(...args)=>{
        await new Promise(done=>world.releaseDraft=done);
        outbox.save=save;return save(...args);
    }}""")
    a.locator("#btn-send").click()
    a.wait_for_function("!!world.releaseDraft")
    b.locator("#chat-input").fill("B 新编辑")
    b.locator("#chat-input").fill("刚在 A 写的")
    a.evaluate("world.releaseDraft()")
    a.wait_for_function("__T.S.out.size===0")
    assert a.locator("#chat-input").input_value() == ""
    close_chat(a)
    open_chat(a)
    assert a.locator("#chat-input").input_value() == "刚在 A 写的"
    close_chat(b)
    open_chat(b)
    assert b.locator("#chat-input").input_value() == "刚在 A 写的"
    b.locator("#btn-send").click()
    b.wait_for_function("world.writes.length===1 && __T.S.out.size===0")
    close_chat(b)
    open_chat(b)
    assert b.locator("#chat-input").input_value() == ""
    ctx.close()
    print("Two tabs: legacy draft, untouched back, late send and same-text newer draft passed")


if __name__ == "__main__":
    handler = functools.partial(QuietHandler, directory=str(ROOT))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM") or shutil.which("chromium"))
            exercise(browser, f"http://127.0.0.1:{server.server_port}/")
            exercise_drafts(browser, f"http://127.0.0.1:{server.server_port}/")
            browser.close()
        server.shutdown()
