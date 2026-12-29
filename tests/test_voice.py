"""Talking instead of typing, in the page itself, in a real browser with a pretend recognizer. No test uses a microphone."""
import json
import unittest

from app_helpers import wait_for
from browser import Browser
from test_chats import ChatTest
from test_dashboard import CHROME

# What it says is up to the test: Mic.say("words") for unsettled ones, Mic.say("words", true) for settled ones.
PRETEND = """
(function () {
  var Mic = window.Mic = Object.assign({ made: [], asked: [], installs: [], local: 'available', levels: ['dictation', 'command'], install: true, fail: '', fast: 1 }, window.MIC);
  function Pretend() { Mic.made.push(this); this.results = []; this.state = 'new'; }
  Pretend.prototype = { processLocally: false, quality: 'command', phrases: null,
    start: function () {
      var me = this; me.state = 'on';
      setTimeout(function () { if (me.state !== 'on') return; var fail = Mic.hintless && me.phrases ? 'phrases-not-supported' : Mic.fail; if (fail) me.finish(fail); else me.onstart && me.onstart({}); }, 0);
    },
    stop: function () { this.state = 'stopping'; },
    abort: function () { this.state = 'aborted'; },
    finish: function (error) { this.state = 'off'; if (error && this.onerror) this.onerror({ error: error }); if (this.onend) this.onend({}); } };
  Pretend.available = function (o) {
    Mic.asked.push(o);
    return Promise.resolve(!o.processLocally ? 'available' : Mic.levels.indexOf(o.quality) < 0 ? 'unavailable' : Mic.local);
  };
  Pretend.install = function (o) { Mic.installs.push(o); return new Promise(function (done, fail) { Mic.installed = function (ok) { Mic.local = ok ? 'available' : Mic.local; done(ok); }; Mic.refused = function () { fail(new DOMException('', 'NotAllowedError')); }; }); };
  Object.defineProperty(Mic, 'now', { get: function () { return Mic.made[Mic.made.length - 1]; } });
  Mic.say = function () {  // (words, settled, words, settled, ...): what's still open, as it is from now on
    var r = Mic.now, open = [];
    for (var i = 0; i < arguments.length; i += 2) { var one = [{ transcript: arguments[i] }]; one.isFinal = !!arguments[i + 1]; open.push(one); }
    r.results = r.results.filter(function (x) { return x.isFinal; }).concat(open);
    r.onresult && r.onresult({ results: r.results });
  };
  window.SpeechRecognition = window.webkitSpeechRecognition = Mic.gone ? undefined : Pretend;
  window.SpeechRecognitionPhrase = function (phrase, boost) { this.phrase = phrase; this.boost = boost; };
  var later = window.setTimeout;
  window.setTimeout = function (f, ms) { return later(f, ms >= 3000 ? ms / Mic.fast : ms); };
  if (Mic.gone) { delete window.SpeechRecognition; delete window.webkitSpeechRecognition; }
})();
"""
BOX = "document.getElementById('text')"
TEXT = BOX + ".value"
NOTE = "document.querySelector('#composer .voice-say').textContent"
MIC = "document.querySelector('#composer .mic')"
LISTENING = NOTE + ".indexOf('Listening') === 0 && " + MIC + ".textContent === 'Stop'"
IDLE = MIC + ".textContent === 'Talk'"
UNSETTLED = "(document.querySelector('.ghost span') || {}).textContent || ''"
ANSWER = "document.querySelector('.answer-box textarea')"


def click(text, where="#composer"):
    return f"[].filter.call(document.querySelectorAll('{where} button'), function (b) {{ return b.textContent === {json.dumps(text)}; }})[0].click()"


@unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
class Voice(ChatTest):
    def setUp(self):
        super().setUp()
        self.page = None

    def tearDown(self):
        if self.page:
            self.page.close()
        super().tearDown()

    def browse(self, where="", **mic):
        if not self.app:
            self.open_app()
        self.page = Browser(CHROME, self.tmp / "chrome", self.link(where), f"window.MIC = {json.dumps(mic)};" + PRETEND)
        return self.page

    def talk(self, **mic):
        page = self.browse(**mic)
        page.js(MIC + ".click()")
        page.wait(LISTENING)
        return page

    def text(self, want):
        self.assertEqual(self.page.js(TEXT), want)

    def at(self, where, end=None):
        self.page.js(f"{BOX}.setSelectionRange({where}, {where if end is None else end})")

    def cursor(self):
        return self.page.js(f"[{BOX}.selectionStart, {BOX}.selectionEnd]")

    def refreshed(self):
        """Wait until the page has asked for news twice more, and drawn it."""
        self.page.js("(function () { var real = window.fetch; window.news = 0; window.fetch = function (p) { if (p === 'api/state') window.news++; return real.apply(window, arguments); }; })()")
        self.page.wait("window.news >= 3")

    def test_words_appear_as_you_speak_and_settle_in_place(self):
        page = self.talk()
        self.assertEqual(page.js("[Mic.now.processLocally, Mic.now.continuous, Mic.now.interimResults, Mic.now.lang, Mic.now.quality]"), [True, True, True, page.js("navigator.language"), "dictation"])
        self.assertEqual(page.js("Mic.now.phrases.map(function (p) { return p.phrase; })"),
                         ["Baton", "Claude", "Codex", "Grok", self.project.name, *json.loads((self.project / ".baton.json").read_text())["routes"]])
        for words in ("fix", "fix the", "fix the bat on"):
            page.js(f"Mic.say({json.dumps(words)})")
            self.text(words)
            self.assertEqual(page.js(UNSETTLED), words)
        page.js("Mic.say('Fix the button.', true)")
        self.text("Fix the button.")
        self.assertEqual((page.js(UNSETTLED), page.js(f"getComputedStyle({BOX}).color === getComputedStyle(document.body).color")), ("", True))
        page.js("Mic.say(' Then', false, ' run', false)")  # Chrome gives a steady and a shaky part
        self.text("Fix the button. Then run")
        page.js("Mic.say(' Then run', true, ' the tests')")
        self.text("Fix the button. Then run the tests")
        self.assertEqual(page.js(UNSETTLED), "the tests")
        page.js(MIC + ".click()")  # the last words may still settle after you stop
        page.wait(IDLE)
        self.assertEqual((page.js(NOTE), page.js("Mic.now.state")), ("", "stopping"))
        page.js("Mic.say('the tests.', true); Mic.now.finish()")
        self.text("Fix the button. Then run the tests.")
        self.assertEqual((page.js("Mic.made.length"), self.get("state")["chats"]), (1, []))  # it never sends by itself

    def test_the_hints_are_gentle_and_never_double(self):  # else Chrome writes the names by itself in the pauses
        config = json.loads((self.project / ".baton.json").read_text())
        config["routes"]["codex"] = next(iter(config["routes"].values()))
        (self.project / ".baton.json").write_text(json.dumps(config))
        page = self.talk()
        words = page.js("Mic.now.phrases.map(function (p) { return p.phrase.toLowerCase(); })")
        self.assertEqual((words.count("codex"), len(words)), (1, len(set(words))))
        self.assertLessEqual(page.js("Math.max.apply(null, Mic.now.phrases.map(function (p) { return p.boost; }))"), 1)

    def test_it_adds_at_the_cursor_and_you_can_edit_around_it(self):
        page = self.browse()
        page.js(f"{TEXT} = 'Hello world'")
        self.at(6)
        page.js(MIC + ".click()")
        page.wait(LISTENING)
        page.js("Mic.say('big')")
        self.text("Hello big world")
        self.at(0)
        page.do("Input.insertText", text="Oh. ")  # before it
        self.text("Oh. Hello big world")
        self.assertEqual(self.cursor(), [4, 4])
        page.js("Mic.say('big and wide')")
        self.text("Oh. Hello big and wide world")
        self.assertEqual(self.cursor(), [4, 4])  # it stays where you put it
        self.at(28)
        page.do("Input.insertText", text="!")  # after it
        page.js("Mic.say('big, wide', true)")
        self.text("Oh. Hello big, wide world!")
        self.assertEqual(self.cursor(), [26, 26])
        page.js("Mic.say('Bye')")  # the next phrase goes where the cursor is now
        self.text("Oh. Hello big, wide world! Bye")
        page.press("Backspace", "Backspace", 8)  # in the unsettled words: they're yours from here on
        self.text("Oh. Hello big, wide world! By")
        page.js("Mic.say('Bye now')")
        self.text("Oh. Hello big, wide world! By now")
        page.js("Mic.say('Bye now.', true)")
        self.text("Oh. Hello big, wide world! By now.")
        self.at(4, 9)  # selected text isn't written over
        page.js("Mic.say('there', true)")
        self.text("Oh. Hello there big, wide world! By now.")

    def test_when_the_browser_stops_it_carries_on_without_losing_or_repeating(self):
        page = self.talk()
        page.js("Mic.say('one two', true); Mic.say('three')")
        page.js("window.old = Mic.now; Mic.now.finish('no-speech')")  # it never settled "three"
        page.wait("Mic.made.length === 2 && " + LISTENING)
        page.js("old.onresult({ results: old.results }); old.onend({})")  # a straggler
        self.text("one two three")
        page.js("Mic.say('four'); Mic.say('four', true); Mic.now.finish()")
        page.js("Mic.say('five', true)")
        self.text("one two three four five")
        self.assertEqual(page.js("[Mic.made.length, Mic.now.processLocally]"), [3, True])
        page.js("Mic.fail = 'aborted'; Mic.now.finish('aborted')")  # one that never gets going isn't tried forever
        page.wait(IDLE + " && " + NOTE + ".indexOf('keeps ending') > 0", 15)
        self.assertLess(page.js("Mic.made.length"), 12)
        self.text("one two three four five")

    def test_a_minute_of_silence_stops_it(self):
        page = self.browse(fast=60)
        page.js(MIC + ".click()")
        page.wait(LISTENING)
        page.js("Mic.say('still here')")
        page.wait(IDLE + " && " + NOTE + ".indexOf('minute of silence') > 0", 5)
        self.text("still here")

    def test_a_refresh_leaves_the_box_alone_while_you_talk_or_type(self):
        page = self.talk()
        page.js("Mic.say('keep this', true); Mic.say('and')")
        self.at(4)
        page.js("window.box = " + BOX + "; 0")
        self.start_outside()  # something to redraw for
        self.refreshed()
        self.text("keep this and")
        self.assertEqual((self.cursor(), page.js("document.activeElement === box"), page.js(LISTENING), page.js(UNSETTLED)), ([4, 4], True, True, "and"))

    def test_a_refresh_leaves_an_answer_alone_and_you_can_talk_there_too(self):
        self.scenario(claude=["needs_decision", "ok"])
        self.open_app()
        job = self.start_outside()
        wait_for(lambda: self.saved(job)["status"] == "needs_decision", what="its question")
        page = self.browse("job/" + job)
        page.wait("!!" + ANSWER)
        page.press("l", "KeyL", 76, modifiers=10)
        note = "document.querySelector('#job .voice-say').textContent"
        page.wait(note + ".indexOf('Listening') === 0")
        page.js("Mic.say('Use the'); window.box = " + ANSWER + "; 0")
        self.assertEqual(self.baton("dismiss", job)[0], 0)  # saves the job again, so its page changes
        page.wait("document.getElementById('job').textContent.indexOf('dismissed') > 0")
        self.refreshed()
        self.assertEqual(page.js(f"[{ANSWER} === box, box.value, box.selectionStart, document.activeElement === box]"), [True, "Use the", 7, True])
        self.assertIn("Listening", page.js(note))
        page.js("Mic.say('Use the first one'); " + click("Send answer", "#job"))
        self.assertEqual(page.js("Mic.now.state"), "aborted")
        wait_for(lambda: self.saved(job)["status"] == "done", what="the job")
        self.assertEqual([a["answer"] for a in self.saved(job)["answers"]], ["Use the first one"])

    def test_sending_stops_it_and_sends_what_is_in_the_box(self):
        self.scenario(chat=["Sure."])
        page = self.talk()
        page.js("Mic.say('What does', true); Mic.say('this do')")
        page.press("Enter", "Enter", 13)
        page.wait(IDLE + " && location.hash.indexOf('#chat/') === 0")
        self.assertEqual(page.js("Mic.now.state"), "aborted")
        page.js("Mic.say('this do?', true)")  # too late
        [chat] = self.get("state")["chats"]
        self.settled(chat["id"])
        self.assertEqual(self.messages(chat["id"], "you")[0]["text"], "What does this do")
        self.text("")

    def test_another_chat_or_project_stops_it_and_escape_keeps_the_text(self):
        self.scenario(chat=["One.", "Two."])
        self.open_app()
        first, second = self.say("first"), self.say("second")
        other = self.other_project()
        self.post("project/add", path=str(other))
        page = self.browse("chat/" + first)

        def start(words):
            page.js(MIC + ".click()")
            page.wait(LISTENING)
            page.js(f"Mic.say({json.dumps(words)})")
        start("for the first")
        page.js(f"document.querySelector('[data-k=\"c-{second}\"]').click()")
        self.assertEqual((page.js("Mic.now.state"), page.js(IDLE), page.js(NOTE)), ("aborted", True, ""))
        page.wait(f"location.hash === '#chat/{second}' && !document.querySelector('#composer.away')")
        self.text("")
        start("for the second")
        page.press("Escape", "Escape", 27)
        self.assertEqual((page.js("Mic.now.state"), page.js(IDLE)), ("stopping", True))
        self.text("for the second")
        page.js(f"document.querySelector('[data-k=\"c-{first}\"]').click()")
        page.wait(f"location.hash === '#chat/{first}' && !document.querySelector('#composer.away')")
        self.text("for the first")
        start("more")
        page.js("document.querySelector('[data-tab=dashboard]').click()")
        self.assertEqual(page.js("Mic.now.state"), "aborted")
        page.js("document.querySelector('[data-tab=work]').click()")
        start("again")
        self.post("project", path=str(other.resolve()))  # as another tab would
        page.wait("Mic.now.state === 'aborted' && " + IDLE)

    def test_a_missing_language_pack_is_asked_about_once(self):
        page = self.browse(local="downloadable", levels=["command"])  # what Chrome says of English on this Mac
        page.js(MIC + ".click()")
        page.wait(NOTE + ".indexOf('download a language pack') > 0")
        self.assertEqual(page.js("[Mic.installs.length, Mic.made.length]"), [0, 0])
        page.js(click("Not now"))
        self.assertEqual(page.js("[Mic.installs.length, Mic.made.length]"), [0, 0])
        page.js(MIC + ".click()")
        page.wait(NOTE + ".indexOf('download a language pack') > 0")
        page.js(click("Download it"))
        page.wait(NOTE + ".indexOf('Downloading') === 0 && Mic.installs.length === 1")
        page.js("Mic.refused()")
        page.wait(NOTE + ".indexOf('Press Talk to try again') > 0")
        page.js(MIC + ".click()")
        page.wait("Mic.installs.length === 2")  # not asked again
        self.assertEqual(page.js("Mic.installs[1]"), {"langs": [page.js("navigator.language")], "processLocally": True, "quality": "command"})
        page.js("Mic.installed(true)")
        page.wait(LISTENING)
        self.assertEqual(page.js("[Mic.made.length, Mic.now.processLocally, Mic.now.quality]"), [1, True, "command"])

    def test_nothing_goes_online_without_your_yes_and_the_choice_is_kept(self):
        page = self.browse(local="unavailable")
        page.js(MIC + ".click()")
        page.wait(NOTE + ".indexOf('Google') > 0")
        self.assertEqual(page.js("[Mic.made.length, document.getElementById('voice-online').checked]"), [0, False])
        page.js(click("Keep it off"))
        page.do("Page.reload")
        page.wait("document.readyState === 'complete' && !document.querySelector('#composer.away') && " + IDLE)
        page.js(MIC + ".click()")
        page.wait(NOTE + ".indexOf(\"that's off\") > 0")
        self.assertEqual(page.js("[Mic.made.length, document.querySelectorAll('#composer .voice-say button').length]"), [0, 0])
        page.js("document.getElementById('voice-online').click(); " + MIC + ".click()")
        page.wait(LISTENING)
        self.assertIn("online: your voice goes to Google", page.js(NOTE))
        self.assertEqual(page.js("[Mic.now.processLocally, Mic.now.phrases]"), [False, None])  # your project's name isn't sent along
        page.js("document.getElementById('voice-online').click()")
        self.assertEqual(page.js("Mic.now.state"), "aborted")
        page.js("Mic.local = 'available'; document.getElementById('voice-online').click(); " + MIC + ".click()")
        page.wait(LISTENING)
        self.assertTrue(page.js("Mic.now.processLocally"))  # a yes is only for when this computer can't
        page.js("document.getElementById('voice-online').click(); Mic.now.finish('service-not-allowed')")
        page.wait(NOTE + ".indexOf(\"that's off\") > 0")
        self.assertEqual(page.js("Mic.made.filter(function (r) { return !r.processLocally; }).length"), 1)
        self.assertNotIn("voice", (self.home / "app" / "settings.json").read_text())

    def test_the_first_yes_starts_it_online(self):
        page = self.browse(local="unavailable")
        page.js(MIC + ".click()")
        page.wait(NOTE + ".indexOf('Google') > 0")
        page.js(click("Listen online"))
        page.wait(LISTENING)
        self.assertEqual(page.js("[Mic.now.processLocally, document.getElementById('voice-online').checked]"), [False, True])
        page.js("Mic.say('hi', true); Mic.now.finish()")
        self.assertEqual(page.js("[Mic.made.length, Mic.now.processLocally]"), [2, False])

    def test_each_problem_is_said_plainly_and_the_text_stays(self):
        page = self.browse()
        for error, says in (("not-allowed", "microphone is blocked"), ("audio-capture", "No working microphone"), ("language-not-supported", "couldn't listen to")):
            page.js(f"{TEXT} = 'mine'; Mic.fail = ''; {MIC}.click()")
            page.wait(LISTENING)
            page.js(f"Mic.now.finish('{error}')")
            page.wait(f"{NOTE}.indexOf({json.dumps(says)}) >= 0 && {IDLE}")
            self.text("mine")
        page.js("document.getElementById('voice-online').click(); Mic.local = 'unavailable'; " + MIC + ".click()")
        page.wait(LISTENING)
        page.js("Mic.now.finish('network')")
        page.wait(NOTE + ".indexOf('online speech service') > 0")
        page.js("Mic.local = 'available'; Mic.hintless = true; " + MIC + ".click()")
        page.wait(LISTENING)
        self.assertIsNone(page.js("Mic.now.phrases"))  # it goes on without the hints

    def test_a_browser_that_cannot_has_no_button(self):
        page = self.browse(gone=True)
        self.assertEqual(page.js("[document.querySelectorAll('.mic').length, document.getElementById('voice').hidden]"), [0, True])
        self.assertIn("can't turn speech into text", page.js(NOTE))
        page.press("l", "KeyL", 76, modifiers=10)
        self.assertEqual(page.js("/^Mac/.test(navigator.platform)"), "Dictation" in page.js(NOTE))

    def test_the_language_can_be_changed_and_the_shortcut_is_shown(self):
        page = self.browse()
        self.assertIn("Control+Shift+L", page.js(MIC + ".title"))
        page.js("var l = document.getElementById('voice-lang'); l.value = 'ja-JP'; l.dispatchEvent(new Event('change'))")
        page.press("l", "KeyL", 76, modifiers=10)
        page.wait(LISTENING)
        self.assertEqual(page.js("Mic.now.lang"), "ja-JP")
        page.js("Mic.say('\u3053\u3093', true); Mic.say('\u306b\u3061\u306f')")
        self.text("\u3053\u3093\u306b\u3061\u306f")  # no spaces between phrases
        page.press("l", "KeyL", 76, modifiers=10)
        page.wait(IDLE)


del ChatTest
if __name__ == "__main__":
    unittest.main()
