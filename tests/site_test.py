"""Browser test of the public site (site/index.html), served over http like GitHub Pages.

1. Without a translation server in config.json the page says so and shows no translation.
2. With one (the project's server contract: POST /translate, LibreTranslate format), text, screenshot and live
   modes translate through it; when it is down, the page says so and shows no fake result.
The OCR library is served from local npm copies (NPM env var) because CDNs may be unreachable in CI sandboxes.
Run:  NPM=/path/to/node_modules python tests/site_test.py
"""
import asyncio
import json
import os
import sys
import urllib.parse
from pathlib import Path

from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from gameshots import choices_scene, dialogue_scene  # noqa: E402

NPM = Path(os.environ.get("NPM", "/tmp/tnpm/node_modules"))
AR = {"Press start to continue": "اضغط ابدأ للمتابعة", "Open the gate": "افتح البوابة"}
state = {"server_fail": False, "server": 0, "configured": True}
SERVER = "http://127.0.0.1:9/tr"           # never reached: requests to it are answered by fake_server below


async def fake_config(route):
    cfg = {"translate_url": SERVER if state["configured"] else "", "service_name": "خادم الاختبار"}
    await route.fulfill(status=200, content_type="application/json", body=json.dumps(cfg))


async def fake_server(route):
    """The project's translation server (server/translate_proxy.py contract)."""
    url = route.request.url
    if url.endswith("/health"):
        return await route.fulfill(status=503 if state["server_fail"] else 200, content_type="application/json",
                                   body='{"ok":true}', headers={"access-control-allow-origin": "*"})
    if route.request.method == "OPTIONS":
        return await route.fulfill(status=204, headers={"access-control-allow-origin": "*",
                                                        "access-control-allow-headers": "content-type",
                                                        "access-control-allow-methods": "POST"})
    state["server"] += 1
    if state["server_fail"]:
        return await route.fulfill(status=502, body='{"error":"upstream_error"}', headers={"access-control-allow-origin": "*"})
    q = json.loads(route.request.post_data)["q"]
    from conftest import fake_ar
    out = "\n".join(AR.get(x, fake_ar(x)) if x else x for x in q.split("\n"))
    await route.fulfill(status=200, content_type="application/json", headers={"access-control-allow-origin": "*"},
                        body=json.dumps({"translatedText": out, "detectedLanguage": {"language": "en"},
                                         "engine": "LibreTranslate"}, ensure_ascii=False))


async def local_cdn(route):
    url = route.request.url
    name = url.split("?")[0].rsplit("/", 1)[-1]
    if "traineddata" in url:
        path = NPM / "@tesseract.js-data/eng/4.0.0_best_int/eng.traineddata.gz"
    elif "tesseract.js-core" in url:
        path = NPM / "tesseract.js-core" / name
    else:
        path = NPM / "tesseract.js/dist" / name
    if not path.exists():
        return await route.fulfill(status=404, body="missing " + name)
    ctype = "application/wasm" if name.endswith(".wasm") else "application/javascript" if name.endswith(".js") else "application/octet-stream"
    await route.fulfill(status=200, body=path.read_bytes(), content_type=ctype, headers={"access-control-allow-origin": "*"})


FONT_DIR = ROOT / "arabize/assets/fonts"
FONT_CSS = "".join(
    f"@font-face{{font-family:'{fam}';font-weight:{w};src:url(https://fonts.gstatic.com/local/{f}) format('truetype')}}"
    for fam, w, f in [("Alexandria", 700, "Alexandria-Bold.ttf"), ("Alexandria", 500, "Alexandria-Bold.ttf"),
                      ("IBM Plex Sans Arabic", 400, "IBMPlexSansArabic-Regular.ttf"), ("IBM Plex Sans Arabic", 500, "IBMPlexSansArabic-Medium.ttf"),
                      ("IBM Plex Sans Arabic", 700, "IBMPlexSansArabic-Bold.ttf"), ("Readex Pro", 700, "ReadexPro-Bold.ttf"),
                      ("Readex Pro", 500, "ReadexPro-Regular.ttf"), ("Tajawal", 700, "Tajawal-Bold.ttf"), ("Cairo", 700, "Cairo-Bold.ttf"),
                      ("Noto Naskh Arabic", 700, "NotoNaskhArabic-Bold.ttf")])


async def local_fonts(route):
    """Google Fonts stand-in: the same families, served from the app's bundled copies."""
    url = route.request.url
    if "fonts.googleapis.com" in url:
        return await route.fulfill(status=200, body=FONT_CSS, content_type="text/css", headers={"access-control-allow-origin": "*"})
    path = FONT_DIR / url.rsplit("/", 1)[-1]
    await route.fulfill(status=200, body=path.read_bytes(), content_type="font/ttf", headers={"access-control-allow-origin": "*"})


def serve_site():
    import functools
    import threading
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "site")))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_address[1]}/"


async def main():
    import PIL.Image
    base = serve_site()
    img, _ = dialogue_scene()
    PIL.Image.fromarray(img[:, :, ::-1]).save("/tmp/game_dialogue.png")
    img2, _ = choices_scene()
    PIL.Image.fromarray(img2[:, :, ::-1]).save("/tmp/game_choices.png")
    ok = True
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path="/usr/bin/google-chrome", args=["--no-sandbox"])
        # --- no server set up: the page says so, and no translation appears
        state["configured"] = False
        ctx = await b.new_context(viewport={"width": 1280, "height": 900})
        await ctx.route("**/config.json", fake_config)
        await ctx.route("**/fonts.googleapis.com/**", local_fonts)
        await ctx.route("**/fonts.gstatic.com/**", local_fonts)
        pg = await ctx.new_page()
        await pg.add_init_script("sessionStorage.setItem('ag_intro','1')")
        await pg.goto(base + "#tr")
        await pg.wait_for_timeout(800)
        chip = await pg.text_content("#engine")
        await pg.click(".mode[data-m=text]")
        await pg.fill("#input", "Open the gate")
        await pg.click("#tbtn")
        await pg.wait_for_selector("#modal.on", timeout=8000)
        body = await pg.text_content("#modal")
        out0 = await pg.input_value("#output")
        print("not configured:", chip, "|", body[:80], "| output:", repr(out0))
        ok &= "غير مهيأة" in chip and "غير مهيأة" in body and out0 == ""
        await ctx.close()
        state["configured"] = True
        for name, vp in (("mobile", (390, 844)), ("desktop", (1280, 900))):
            ctx = await b.new_context(viewport={"width": vp[0], "height": vp[1]})
            await ctx.route("**/config.json", fake_config)
            await ctx.route(SERVER + "/**", fake_server)
            await ctx.route("**/cdn.jsdelivr.net/**", local_cdn)
            await ctx.route("**/tessdata.projectnaptha.com/**", local_cdn)
            await ctx.route("**/fonts.googleapis.com/**", local_fonts)
            await ctx.route("**/fonts.gstatic.com/**", local_fonts)
            pg = await ctx.new_page()
            errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            await pg.add_init_script("sessionStorage.setItem('ag_intro','1')")
            await pg.goto(base + "#tr")
            await pg.wait_for_timeout(800)
            chip = await pg.text_content("#engine")
            print(name, "engine chip:", chip)
            ok &= "متصلة" in chip
            # --- text mode, through the project's server
            await pg.click(".mode[data-m=text]")
            await pg.fill("#input", "Press start to continue\n\nOpen the gate")
            await pg.click("#tbtn")
            await pg.wait_for_function("!document.getElementById('tbtn').disabled", timeout=15000)
            out = await pg.input_value("#output")
            print(name, "text:", repr(out), "|", await pg.text_content("#status"))
            ok &= out == "اضغط ابدأ للمتابعة\n\nافتح البوابة"
            # --- the server fails: an error, never a made-up translation
            state["server_fail"] = True
            await pg.fill("#input", "A brand new line of dialogue")
            await pg.click("#tbtn")
            await pg.wait_for_selector("#modal.on", timeout=20000)
            out2 = await pg.input_value("#output")
            print(name, "server down:", repr(out2), "|", await pg.text_content("#status"))
            ok &= out2 == ""
            await pg.evaluate("document.querySelector('#modal.on') && document.querySelector('#modal.on button').click()")
            state["server_fail"] = False
            # --- screenshot OCR in the browser
            await pg.click(".mode[data-m=shot]")
            await pg.set_input_files("#fileImg", "/tmp/game_dialogue.png")
            await pg.wait_for_function("document.getElementById('shotLabel').textContent==='أعد القراءة' || document.querySelector('#modal.on')", timeout=120000)
            await pg.wait_for_timeout(800)
            cards = await pg.evaluate("[...document.querySelectorAll('.bk')].map(c=>c.className.replace('bk ','')+' | '+(c.querySelector('.who')?c.querySelector('.who').textContent:'')+' | '+c.querySelector('.og').textContent)")
            print(name, "ocr cards:", cards)
            print(name, "status:", await pg.text_content("#status"), "| boxes:", await pg.evaluate("document.querySelectorAll('.bx').length"))
            ok &= any("lighthouse" in c.lower() for c in cards) and any("dawn" in c.lower() for c in cards)
            await pg.wait_for_timeout(600)
            layer = await pg.evaluate("[document.getElementById('lyQuest').classList.contains('on'), document.getElementById('lyQuest').textContent, document.getElementById('pInfo').textContent]")
            print(name, "quest layer:", layer)
            if name == "desktop":       # wide screens: quest in its own layer
                ok &= layer[0] and "المهمة" in layer[1] and layer[2] == "1 / 1"
            else:                       # phones: no room for side layers, everything plays as subtitles
                ok &= not layer[0] and layer[2] == "1 / 2"
            await pg.evaluate("document.getElementById('cinema').scrollIntoView()")
            await pg.wait_for_timeout(1500)
            await (await pg.query_selector("#cinema")).screenshot(path=f"/tmp/site-{name}-cinema.png")
            await pg.screenshot(path=f"/tmp/site-{name}-shot.png")
            await pg.set_input_files("#fileImg", "/tmp/game_choices.png")
            await pg.wait_for_function("document.querySelectorAll('.bk.choice li').length>0", timeout=120000)
            await pg.wait_for_timeout(500)
            print(name, "choices:", await pg.evaluate("[...document.querySelectorAll('.bk.choice li .og')].map(x=>x.textContent)"))
            # --- live mode: a fake "shared screen" shows the dialogue scene, then the choices scene
            if name == "desktop":
                import base64
                d1 = base64.b64encode(open("/tmp/game_dialogue.png", "rb").read()).decode()
                d2 = base64.b64encode(open("/tmp/game_choices.png", "rb").read()).decode()
                await pg.evaluate("""([a,b])=>{
                  const cv=document.createElement('canvas');cv.width=1920;cv.height=1080;const x=cv.getContext('2d');
                  const load=s=>new Promise(r=>{const i=new Image();i.onload=()=>r(i);i.src='data:image/png;base64,'+s});
                  window.__scenes=Promise.all([load(a),load(b)]);window.__show=async k=>{const im=(await window.__scenes)[k];x.drawImage(im,0,0)};
                  setInterval(()=>{x.fillStyle='rgba(0,0,0,0.0)';x.fillRect(0,0,1,1)},200);
                  window.__show(0);
                  navigator.mediaDevices.getDisplayMedia=async()=>cv.captureStream(5);}""", [d1, d2])
                await pg.click(".mode[data-m=live]")
                await pg.click("#lvScreen")
                await pg.wait_for_function("document.querySelectorAll('#lvLast li').length>=1", timeout=120000)
                first = await pg.evaluate("document.querySelector('#lvLast li').textContent")
                g0 = state["server"]
                await pg.wait_for_timeout(3000)   # same screen: nothing new should be translated
                same_ok = await pg.evaluate("document.querySelectorAll('#lvLast li').length") == 1 and state["server"] == g0
                await pg.evaluate("window.__show(1)")
                await pg.wait_for_function("document.querySelectorAll('#lvLast li').length>=2", timeout=120000)
                second = await pg.evaluate("document.querySelector('#lvLast li').textContent")
                print(name, "live 1st:", first[:90], "| unchanged screen re-translated:", not same_ok, "| 2nd:", second[:90])
                ok &= "lighthouse" in first.lower() and same_ok and "leave me alone" in second.lower()
                await pg.screenshot(path=f"/tmp/site-{name}-live.png")
                await pg.click("#lvStop")
                await pg.click(".mode[data-m=shot]")
            # --- appearance: 3D icons, fonts, templates
            fam = await pg.evaluate("document.fonts.check('700 20px \"Alexandria\"') && document.fonts.check('16px \"IBM Plex Sans Arabic\"')")
            tiles = await pg.evaluate("document.querySelectorAll('.i3d svg rect').length")
            print(name, "fonts loaded:", fam, "| 3D tile layers:", tiles)
            ok &= fam and tiles > 20
            await pg.evaluate("location.hash='#sc'")
            await pg.wait_for_timeout(700)
            n_tpl = await pg.evaluate("document.querySelectorAll('#tpls .tpl').length")
            # Arabic words animated one by one must still read right-to-left
            await pg.click("#subAnimC button[data-k=rise]")
            await pg.wait_for_timeout(1500)
            order = await pg.evaluate("(()=>{const w=[...document.querySelectorAll('#miniSub .w')];return w.length>1?w[0].getBoundingClientRect().right>w[w.length-1].getBoundingClientRect().right:null})()")
            print(name, "arabic word order right-to-left:", order)
            ok &= order is True
            await pg.click("#tpls .tpl[data-id=tv]")
            await pg.wait_for_timeout(900)
            st = await pg.evaluate("[getComputedStyle(document.getElementById('miniSub')).fontFamily, document.getElementById('miniSub').dataset.bg, JSON.parse(localStorage.getItem('ag_set')).tpl]")
            print(name, "templates:", n_tpl, "| after TV:", st)
            ok &= n_tpl == 8 and "Readex Pro" in st[0] and st[1] == "bar" and st[2] == "tv"
            await pg.screenshot(path=f"/tmp/site-{name}-look.png", full_page=True)
            await pg.click("#tpls .tpl[data-id=dialogue]")
            await pg.wait_for_timeout(400)
            print(name, "errors:", errs)
            ok &= not errs
            await ctx.close()
        await b.close()
    print("ALL OK" if ok else "FAILURES")


if __name__ == "__main__":
    asyncio.run(main())
