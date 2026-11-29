"""Live check of DEALS_SHIM_JS in the cards Chrome, without any bank or the real Deals site.

Opens a throwaway background tab, answers every https://deals.merchant-rewards.com/* request from a
local mock (Fetch interception: nothing leaves the machine), and loads the mock three times: plain, with
the shim the way open_deals() adds it (Page.enable first), and with the shim but no Page.enable, which
Chrome silently ignores (the 2026-11-13 live failure). A fourth load puts the tab in front: with the
screen in use it renders and the shim must stay native; behind the lock screen it is "visible" but
draws nothing, and the shim must detect the stall. The output says which of the two it exercised. The mock gates each section's offer fetch on an IntersectionObserver, like the real
site, and its Activate button flips to "Activated" in a requestAnimationFrame callback. A fifth load
puts sections below the fold and exercises open_deals' scrolling with native observers. Closes the tab.

    ~/.hermes/hermes-agent/venv/bin/python cards/tests/check_deals_shim.py [cdp_http_url]

Not part of unittest discovery: it needs the running cards Chrome (port 19223). Hidden tabs exercise
the shim; a rendering foreground tab exercises scrolling. Unsupported visibility cases are reported
as skipped. Exit status 0 means every exercised loading/activation check passed.
"""
import asyncio
import base64
import json
from pathlib import Path
import sys
import urllib.request

import websockets

sys.path.insert(0, str(Path(__file__).parents[1] / "bin"))
import cards_browser as cb  # noqa: E402
import cards_journal  # noqa: E402

MOCK_PAGE = """<!doctype html><html><head><title>Discover our Offers</title></head><body>
<h2>Welcome</h2>
<section data-testid="section-featured"><h3>Featured Deals</h3><p class="loading">Loading Featured Deals</p><div class="list"></div></section>
<section data-testid="section-essentials"><h3>Daily Essentials</h3><p class="loading">Loading Daily Essentials</p><div class="list"></div></section>
<script>
for (const section of document.querySelectorAll('section')) {
  const io = new IntersectionObserver(async ([entry]) => {
    if (!entry.isIntersecting) return;
    io.disconnect();
    const offers = await (await fetch('/mock/offers.json?s=' + section.dataset.testid)).json();
    section.querySelector('.loading').remove();
    for (const o of offers) {
      const tile = document.createElement('div');
      tile.dataset.testid = 'offerTile-' + o.id;
      tile.innerHTML = '<span>' + o.merchant + '</span><button>Activate</button>';
      tile.querySelector('button').onclick = (e) => requestAnimationFrame(() => { e.target.textContent = 'Activated'; });
      section.querySelector('.list').append(tile);
    }
  }, {threshold: 0.5});
  io.observe(section);
}
</script></body></html>"""
MOCK_OFFERS = json.dumps([{"id": "m1", "merchant": "Mock Coffee"}, {"id": "m2", "merchant": "Mock Books"}])
SCROLL_PAGE = MOCK_PAGE.replace('<h2>Welcome</h2>', '''<h2>Welcome</h2>
<style>section { margin-top: 1600px; height: 150px; }
.loading { width: 1px; height: 1px; overflow: hidden; }</style>''')


async def load(cdp_http, with_shim, page_enable=True, foreground=False, scroll=False):
    ws_url = json.load(urllib.request.urlopen(cdp_http + "/json/version"))["webSocketDebuggerUrl"]
    async with websockets.connect(ws_url, max_size=None) as ws:
        counter, pending = 0, {}

        async def send(method, params=None, session=None):
            nonlocal counter
            counter += 1
            future = asyncio.get_running_loop().create_future()
            pending[counter] = future
            await ws.send(json.dumps({"id": counter, "method": method, "params": params or {},
                                      **({"sessionId": session} if session else {})}))
            return await asyncio.wait_for(future, 30)

        async def reader():
            async for raw in ws:
                message = json.loads(raw)
                if message.get("id") in pending:
                    pending.pop(message["id"]).set_result(message.get("result", message.get("error")))
                elif message.get("method") == "Fetch.requestPaused":
                    params = message["params"]
                    url = params["request"]["url"]
                    body, kind = ((MOCK_OFFERS, "application/json") if "/mock/offers.json" in url else
                                  (SCROLL_PAGE if scroll else MOCK_PAGE, "text/html"))
                    asyncio.ensure_future(send("Fetch.fulfillRequest", {
                        "requestId": params["requestId"], "responseCode": 200,
                        "responseHeaders": [{"name": "Content-Type", "value": kind}],
                        "body": base64.b64encode(body.encode()).decode()}, message.get("sessionId")))

        task = asyncio.create_task(reader())
        target = (await send("Target.createTarget", {"url": "about:blank", "background": not foreground}))["targetId"]
        try:
            session = (await send("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]
            await send("Fetch.enable", {"patterns": [{"urlPattern": cards_journal.DEALS_ORIGIN + "/*"}]}, session)
            if foreground:
                await send("Target.activateTarget", {"targetId": target})
            if page_enable:
                await send("Page.enable", session=session)
            if with_shim:
                await send("Page.addScriptToEvaluateOnNewDocument", {"source": cb.DEALS_SHIM_JS}, session)
            await send("Page.navigate", {"url": cards_journal.DEALS_ORIGIN + "/?ff-upside=true"}, session)
            await asyncio.sleep(4)

            async def evaluate(expression):
                reply = await send("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                                        "awaitPromise": True}, session)
                return reply["result"].get("value")  # undefined has no value

            hidden = await evaluate("document.visibilityState")
            shim = await evaluate("window.__cardsShim || null")
            probe = await evaluate(cb.DEALS_PROBE_JS)
            before_scroll, visits = dict(probe), {}
            if scroll:
                for _ in range(12):
                    if cards_journal.classify_deals(probe) != 'loading':
                        break
                    section = await evaluate(cb.DEALS_SCROLL_JS % json.dumps(visits))
                    if section:
                        visits[section] = visits.get(section, 0) + 1
                    await asyncio.sleep(0.5)
                    probe = await evaluate(cb.DEALS_PROBE_JS)
            activated = None
            if probe.get("tiles"):
                await evaluate("document.querySelector('[data-testid^=\"offerTile-\"] button').click()")
                await asyncio.sleep(1)
                activated = await evaluate("document.querySelector('[data-testid^=\"offerTile-\"] button').textContent")
            return {"visibility": hidden, "verdict": cards_journal.classify_deals(probe), "probe": probe,
                    "activation": activated, "shim": shim and {k: shim[k] for k in ("mode", "reason", "fired")},
                    "before_scroll": before_scroll, "scroll_visits": visits}
        finally:
            await send("Target.closeTarget", {"targetId": target})
            task.cancel()


async def main(cdp_http):
    plain = await load(cdp_http, with_shim=False)
    shimmed = await load(cdp_http, with_shim=True)
    unenabled = await load(cdp_http, with_shim=True, page_enable=False)
    front = await load(cdp_http, with_shim=True, foreground=True)
    scrolled = await load(cdp_http, with_shim=True, foreground=True, scroll=True)
    print("without shim:", plain)
    print("with shim:   ", shimmed)
    print("shim, no Page.enable:", unenabled)
    print("shim, front tab:", front)
    print("below-fold sections:", scrolled)
    front_case = ("visible but not drawn (stall detected)" if front["shim"]["mode"] == "stalled"
                  and front["visibility"] == "visible" else
                  "rendering normally (shim stayed native)" if front["shim"]["mode"] == "native" else "unexpected")
    print("front tab exercised:", front_case)
    ok = (shimmed["verdict"] == "ready" and shimmed["probe"]["tiles"] == 4
          and shimmed["activation"] == "Activated" and front["verdict"] == "ready"
          and front["activation"] == "Activated" and front_case != "unexpected"
          and scrolled["verdict"] == "ready" and scrolled["probe"]["tiles"] == 4
          and scrolled["activation"] == "Activated")
    if plain["visibility"] == "hidden":
        ok = ok and (plain["verdict"] == "loading" and not plain["probe"]["tiles"]
                     and unenabled["verdict"] == "loading" and not unenabled["probe"]["tiles"]
                     and shimmed["shim"]["mode"] == "stalled")
    else:
        print("SKIP hidden-tab assertions: the tab is visible; the foreground checks still apply.")
    if scrolled["shim"]["mode"] == "native":
        ok = ok and (scrolled["before_scroll"]["loading"] and not scrolled["before_scroll"]["tiles"]
                     and set(scrolled["scroll_visits"]) == {"Featured Deals", "Daily Essentials"})
    else:
        print("SKIP native-scroll assertion: Chrome is not drawing; the shim loaded the offscreen sections.")
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:19223")))
