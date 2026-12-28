"""Adding pictures in the page itself, in a real browser: drop, paste, pick, shrink, refuse, remove, send and see."""
import struct
import unittest

from browser import Browser
from picture_helpers import SMALL, PictureTest, png
from test_dashboard import CHROME

THUMBS = "document.querySelectorAll('#pics .pic').length"
SAYS = "document.getElementById('pics-say').textContent"
SEND = "document.getElementById('send').click()"


def size(data):
    return struct.unpack(">II", data[16:24])


@unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
class InThePage(PictureTest):
    def setUp(self):
        super().setUp()
        self.page = None

    def tearDown(self):
        if self.page:
            self.page.close()
        super().tearDown()

    def browse(self, where=""):
        self.open_app()
        self.page = Browser(CHROME, self.tmp / "chrome", self.link(where))

    def file(self, name, data):
        path = self.tmp / name
        path.write_bytes(data)
        return path

    def kept(self):
        """The one chat's id, and its pictures as they were saved, in the order they were added."""
        [chat] = self.get("state")["chats"]
        self.settled(chat["id"])
        return chat["id"], [(self.home / "chats" / chat["id"] / name).read_bytes() for name in self.names(chat["id"])]

    def test_drop_paste_and_pick_all_reach_the_model(self):
        self.scenario(chat=["Three pictures."])
        self.browse()
        self.assertTrue(self.page.drop([self.file("one.png", png())]))
        self.page.wait(THUMBS + " === 1")
        self.assertTrue(self.page.js("document.getElementById('drop-here').hidden"))
        self.assertTrue(self.page.paste([("image.png", "image/png", png(2, 2))]))
        self.page.wait(THUMBS + " === 2")
        self.page.pick("document.getElementById('add-pics')", [self.file("three.jpg", SMALL["jpg"])])
        self.page.wait(THUMBS + " === 3")
        self.page.wait("[].every.call(document.querySelectorAll('#pics img'), function (i) { return i.naturalWidth > 0; })")
        self.page.js(SEND)  # no words at all
        self.page.wait("document.querySelectorAll('.you .shots img').length === 3 && " + THUMBS + " === 0")
        chat, kept = self.kept()
        self.assertEqual(kept, [png(), png(2, 2), SMALL["jpg"]])  # small ones arrive exactly as they were
        self.assertEqual(self.given(self.calls("chat")[0]), self.names(chat))
        self.page.wait("[].every.call(document.querySelectorAll('.you img'), function (i) { return i.naturalWidth > 0; })")
        self.page.js("document.querySelector('.you .see').click()")
        self.page.wait("document.getElementById('full').open && document.querySelector('#full img').naturalWidth === 8")
        self.page.js("document.getElementById('full').click()")
        self.page.wait("!document.getElementById('full').open")

    def test_each_refusal_says_why_and_the_good_ones_stay(self):
        self.browse()
        for name, data, says in (("logo.svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>', "is an SVG"), ("photo.heic", b"\0\0\0\x18ftypheic" + b"\0" * 60, "HEIC"),
                                 ("notes.png", b"just words", "isn't a PNG, JPEG, WebP or GIF"), ("cut.png", png()[:40], "damaged")):
            self.page.drop([self.file(name, data)])
            self.assertIn(says, self.page.wait(f"{SAYS}.indexOf({name!r}) >= 0 && {SAYS}"), name)
        folder = self.tmp / "folder.png"
        folder.mkdir()
        self.page.drop([folder])
        self.page.wait(SAYS + ".indexOf('folder.png') >= 0")
        self.assertEqual(self.page.js(THUMBS), 0)
        self.page.drop([self.file(f"{n}.png", png(n + 1, 1)) for n in range(9)])
        self.page.wait(SAYS + ".indexOf('at most 8') >= 0 && " + THUMBS + " === 8")
        self.page.js("document.querySelector('#pics .drop').click()")
        self.page.wait(THUMBS + " === 7 && " + SAYS + " === ''")

    def test_a_large_one_is_shrunk_before_it_is_sent(self):
        self.scenario(chat=["Big."])
        self.browse()
        self.page.drop([self.file("wide.png", png(3000, 1500))])
        self.page.wait(THUMBS + " === 1")
        small = png(1900, 900)
        self.page.drop([self.file("fits.png", small)])
        self.page.wait(THUMBS + " === 2")
        self.page.js(SEND)
        self.page.wait("document.querySelectorAll('.you .shots img').length === 2")
        _, (wide, fits) = self.kept()
        self.assertEqual((size(wide), fits), ((2000, 1000), small))

    def test_a_picture_too_heavy_as_png_becomes_a_jpeg_under_the_limit(self):
        self.scenario(chat=["Noisy."])
        self.browse()
        made = self.page.js("(function () { var c = document.createElement('canvas'), g = c.getContext('2d'); c.width = 1500; c.height = 1500;"
                            " var d = g.createImageData(1500, 1500); for (var i = 0; i < d.data.length; i += 65536) crypto.getRandomValues(d.data.subarray(i, i + 65536));"
                            " for (i = 3; i < d.data.length; i += 4) d.data[i] = 255; g.putImageData(d, 0, 0);"
                            " return new Promise(function (done) { c.toBlob(function (b) { var t = new DataTransfer(); t.items.add(new File([b], 'noise.png', { type: 'image/png' }));"
                            " document.getElementById('main').dispatchEvent(new DragEvent('drop', { dataTransfer: t, bubbles: true, cancelable: true })); done(b.size); }); }); })()")
        self.assertGreater(made, 2_500_000)
        self.page.wait(THUMBS + " === 1")
        self.page.js(SEND)
        self.page.wait("document.querySelectorAll('.you .shots img').length === 1")
        _, [kept] = self.kept()
        self.assertTrue(kept.startswith(b"\xff\xd8\xff"))
        self.assertLessEqual(len(kept), 2_500_000)

    def test_pasting_text_still_pastes_text(self):
        self.browse()
        self.assertFalse(self.page.paste(text="hello"))
        self.assertFalse(self.page.paste([("image.png", "image/png", png())], text="A1\tB1"))  # cells from a spreadsheet
        self.assertEqual(self.page.js(THUMBS), 0)
        self.assertTrue(self.page.paste([("shot.png", "image/png", png())], text="shot.png"))  # a file copied in Finder
        self.page.wait(THUMBS + " === 1")

    def test_straight_to_baton_and_a_jobs_question(self):
        self.scenario(claude=["needs_decision", "ok"])
        self.browse()
        self.page.js("document.getElementById('direct').click(); document.getElementById('text').value = 'feature: match this'")
        self.page.drop([self.file("one.png", png())])
        self.page.wait(THUMBS + " === 1")
        self.page.js(SEND)
        chat = self.page.wait("location.hash.indexOf('#chat/') === 0 && location.hash.slice(6)")
        [report] = self.until(chat, "report")
        self.assertEqual(self.given(self.calls("claude")[0]), self.names(chat))
        self.page.wait("[].some.call(document.querySelectorAll('.jc-links .link'), function (b) { return b.textContent === 'Full report' && (b.click(), true); })")
        self.page.wait("!!document.querySelector('#job .answer-box') && !document.querySelector('#scroll.away')")
        self.page.wait("!!document.querySelector('#job .shots img')")  # the job shows what it was given
        self.page.drop([self.file("two.png", png(4, 4))])
        self.page.wait("document.querySelectorAll('.answer-box .pic').length === 1")
        self.page.js("[].filter.call(document.querySelectorAll('.btn'), function (b) { return b.textContent === 'Send answer'; })[0].click()")
        self.until(chat, "report", 2)
        self.assertEqual(self.given(self.calls("claude")[1]), self.names(chat)[1:])
        self.assertEqual(len(self.names(chat)), 2)


del PictureTest
if __name__ == "__main__":
    unittest.main()
