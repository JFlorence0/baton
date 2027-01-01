"""The app's page in a real browser: installing it, staying signed in, an update that keeps what you haven't sent."""
import json
import unittest

from browser import Browser
from picture_helpers import png
from test_dashboard import CHROME
from test_update import UpdateTest

INSTALL = "!document.getElementById('install').hidden"
HOW = "document.getElementById('install-how').hidden ? '' : document.getElementById('install-how').textContent"
OFFER = "(function () { var e = new Event('beforeinstallprompt', { cancelable: true }); e.prompt = function () { window.asked = true; }; window.dispatchEvent(e); return e.defaultPrevented; })()"
READY = "document.readyState === 'complete' && !document.querySelector('#composer.away')"


@unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
class PageTest(UpdateTest):
    def setUp(self):
        super().setUp()
        self.page = None

    def tearDown(self):
        if self.page:
            self.page.close()
        super().tearDown()

    def browse(self, address=None, before=""):
        self.page = Browser(CHROME, self.tmp / "chrome", address or self.link(), before)
        return self.page


class Installing(PageTest):
    def test_chrome_finds_nothing_that_stops_installing(self):
        self.open_app()
        page = self.browse()
        found = page.do("Page.getAppManifest")
        self.assertEqual((found["errors"], found["url"]), ([], f"http://{self.host}/manifest.webmanifest"))
        self.assertEqual(json.loads(found["data"])["name"], "Baton")
        errors = [e["errorId"] for e in page.do("Page.getInstallabilityErrors")["installabilityErrors"]]
        self.assertEqual(errors, [])
        page.wait(INSTALL)  # Chrome itself offers it
        self.assertEqual(page.js(HOW), "")

    def test_the_button_is_there_only_while_chrome_offers_it(self):
        self.open_app()
        page = self.browse(before="window.addEventListener('beforeinstallprompt', function (e) { if (e.isTrusted) e.stopImmediatePropagation(); });")
        self.assertFalse(page.js(INSTALL))
        self.assertIn("Install page as app", page.wait(HOW))
        self.assertTrue(page.js(OFFER))
        self.assertEqual((page.js(INSTALL), page.js(HOW)), (True, ""))
        page.js("document.getElementById('install').click()")
        self.assertTrue(page.js("window.asked"))
        page.js("window.dispatchEvent(new Event('appinstalled'))")
        self.assertEqual((page.js(INSTALL), page.js(HOW)), (False, ""))
        page.do("Page.reload")
        page.wait(READY)
        self.assertEqual((page.js(INSTALL), page.js(HOW)), (False, ""))  # remembered
        page.js(OFFER)
        self.assertTrue(page.js(INSTALL))  # Chrome offers again, so it was removed

    def test_no_page_is_kept_for_offline(self):
        self.open_app()
        page = self.browse()
        self.assertEqual(page.js("navigator.serviceWorker.getRegistrations().then(function (r) { return r.length; })"), 0)
        self.assertEqual(page.js("caches.keys().then(function (k) { return k.length; })"), 0)


class SignedIn(PageTest):
    def test_it_lasts_across_restarts_of_chrome_and_baton(self):
        self.open_app()
        page = self.browse()
        self.assertEqual(page.js("[location.href, document.cookie]"), [f"http://{self.host}/", ""])
        page.session = None
        page.do("Browser.close")
        page.proc.wait(20)
        self.close_app()
        self.open_app()
        page = self.browse(f"http://{self.host}/")  # no code this time
        self.assertTrue(page.wait("document.getElementById('list').textContent"))

    def test_signing_out_is_said_in_the_open_page_and_signing_in_mends_it(self):
        self.open_app()
        page = self.browse()
        page.js("document.getElementById('text').value = 'half a thought'")
        self.baton("app", "--sign-out")
        page.wait("/Run `baton app`/.test(document.getElementById('trouble-says').textContent) && document.getElementById('trouble').classList.contains('on')")
        page.do("Page.navigate", url=f"http://{self.host}/")
        page.wait("/signed out/.test(document.body.textContent)")
        page.do("Target.createTarget", url=self.link())  # another tab, as `baton app` opens it
        page.wait("!!document.getElementById('composer')", 15)  # it looks again by itself


class Route(PageTest):
    def test_the_choice_goes_with_send_and_goes_back_to_auto(self):
        self.open_app()
        self.post("project/add", path=str(self.project))
        self.post("project", path=str(self.project.resolve()))
        page = self.browse()
        page.wait(READY)
        page.js("var real = window.fetch; window.posted = []; window.refuse = true; window.fetch = function (path, more) {"
                " if (path !== 'api/chat/send') return real(path, more); posted.push(JSON.parse(more.body));"
                " return Promise.resolve(new Response(JSON.stringify(refuse ? { error: 'Not now' } : {}), { status: refuse ? 400 : 200 })); }")
        page.js("function put(id, value) { var e = document.getElementById(id); e.value = value;"
                " e.dispatchEvent(new Event(e.tagName === 'SELECT' ? 'change' : 'input')); }"
                " put('route-mode', 'prefer_qwen'); put('local-limit', '3'); put('text', 'hello')")
        chosen = "[document.getElementById('route-mode').value, document.getElementById('local-limit').value]"
        send = "document.getElementById('composer').requestSubmit()"
        page.js(send)
        page.wait("posted.length === 1 && !document.getElementById('send').disabled")
        self.assertEqual(page.js("posted[0].policy"), {"mode": "prefer_qwen", "local_limit_seconds": 180})
        self.assertEqual(page.js(chosen), ["prefer_qwen", "3"])  # not sent, so it stays
        page.js("refuse = false; " + send)
        page.wait("posted.length === 2 && document.getElementById('route-mode').value === ''")
        self.assertEqual(page.js(chosen), ["", ""])
        page.wait("!document.getElementById('send').disabled")
        page.js("document.getElementById('text').value = 'again'; " + send)
        page.wait("posted.length === 3")
        self.assertFalse(page.js("'policy' in posted[2]"))  # plain Auto is the request as it was
        page.do("Emulation.setDeviceMetricsOverride", width=390, height=800, deviceScaleFactor=1, mobile=True)
        self.assertTrue(page.js("document.getElementById('route-row').scrollWidth <= document.getElementById('route-row').clientWidth"))


class Updating(PageTest):
    def restart(self, page):
        page.wait("/Update ready/.test(document.getElementById('update-says').textContent)")
        old = page.js("document.body.getAttribute('data-code')")
        page.js("document.getElementById('restart').click()")
        page.wait(f"document.body.getAttribute('data-code') !== '{old}' && {READY}", 25)

    def test_the_open_chat_the_words_and_the_pictures_stay(self):
        self.scenario(chat=["One.", "Two."])
        self.open_app()
        self.post("project/add", path=str(self.project))
        self.post("project", path=str(self.project.resolve()))
        first = self.post("chat/send", text="First chat")["chat"]
        self.post("chat/send", text="Second chat")
        page = self.browse(self.link(f"chat/{first}"))  # not the one a fresh page would open
        page.js("var t = document.getElementById('text'); t.value = 'not sent\\nyet'; t.focus(); t.setSelectionRange(3, 3)")
        page.paste([("image.png", "image/png", png(3, 2))])
        page.wait("document.querySelectorAll('#pics .pic').length === 1")
        page.js("document.getElementById('direct').click()")
        self.change("app.html", "\n<!-- changed -->\n")
        self.restart(page)
        self.assertEqual(page.js("[document.getElementById('text').value, document.getElementById('text').selectionStart, document.getElementById('direct').checked, location.hash]"),
                         ["not sent\nyet", 3, True, f"#chat/{first}"])
        page.wait("document.querySelectorAll('#pics .pic').length === 1 && document.querySelector('#pics img').naturalWidth === 3")
        self.assertEqual(page.js("document.querySelector('#chat-head h1').textContent"), "First chat")
        self.assertIsNone(page.js("sessionStorage.getItem('renew')"))
        self.assertFalse(page.js("document.getElementById('trouble').classList.contains('on')"))
        page.js("document.getElementById('direct').click(); document.getElementById('send').click()")
        page.wait("document.querySelectorAll('.you .shots img').length === 1")  # and it can still be sent
        self.assertEqual([m["text"] for m in self.get(f"chat?id={first}")["messages"] if m["kind"] == "you"], ["First chat", "not sent\nyet"])

    def test_a_half_written_answer_and_a_new_chat_stay(self):
        self.scenario(claude=["needs_decision"])
        self.open_app()
        self.post("project/add", path=str(self.project))
        self.post("project", path=str(self.project.resolve()))
        chat = self.post("chat/send", text="feature: add a timer", direct=True)["chat"]
        page = self.browse(self.link(f"chat/{chat}"))
        page.wait("!!document.querySelector('.answer-box textarea')", 20)
        page.js("document.querySelector('.answer-box textarea').value = 'Blue, I'")
        page.js("document.getElementById('new-chat').click()")
        page.wait(READY + " && !location.hash")
        page.js("document.getElementById('text').value = 'A new idea'")
        self.change()
        self.restart(page)
        self.assertEqual(page.js("[document.getElementById('text').value, location.hash]"), ["A new idea", ""])
        page.js("Array.from(document.querySelectorAll('#list .item.chat .open'))[0].click()")
        page.wait("(document.querySelector('.answer-box textarea') || {}).value === 'Blue, I'")

    def test_the_lists_and_the_search_stay_as_they_were(self):
        self.scenario(chat=["One.", "Two."])
        self.open_app()
        self.post("project/add", path=str(self.project))
        self.post("project", path=str(self.project.resolve()))
        for text in ("First chat", "Second chat"):
            self.post("chat/send", text=text)
        page = self.browse(self.link("chats"))
        page.js("document.getElementById('search-open').click()")
        for box, text in (("search", "first"), ("all-search", "second")):
            page.js(f"var b = document.getElementById('{box}'); b.value = '{text}'; b.dispatchEvent(new Event('input'))")
        found = "[...document.querySelectorAll('#list .hit .title, #all-list .title')].map(e => e.textContent).join()"
        page.wait(found + " === 'First chat,Second chat'")
        self.change("app.html", "\n<!-- changed -->\n")
        self.restart(page)
        page.wait(found + " === 'First chat,Second chat'")
        self.assertEqual(page.js("[location.hash, document.getElementById('search').value, document.getElementById('all-search').value]"), ["#chats", "first", "second"])

    def test_code_that_does_not_start_is_said_with_its_reason(self):
        self.open_app()
        page = self.browse()
        self.change("card.py", "\ndef half(:\n")
        page.wait("/Update ready/.test(document.getElementById('update-says').textContent)")
        page.js("document.getElementById('restart').click()")
        page.wait("/old version keeps running: SyntaxError in card.py/.test(document.getElementById('update-says').textContent)", 25)
        self.assertEqual(page.js("[document.getElementById('restart').hidden, document.getElementById('restart').textContent]"), [False, "Try again"])


if __name__ == "__main__":
    unittest.main()
