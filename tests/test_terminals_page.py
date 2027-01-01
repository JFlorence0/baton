"""The terminal cards in Chrome, with made-up saved commands that really run."""
import json
import tempfile
import unittest
from pathlib import Path

from browser import Browser
from terminal_helpers import TerminalTest
from test_dashboard import CHROME
from baton import app

CARD = "document.querySelector('.term')"


@unittest.skipUnless(CHROME, "needs Chrome or Chromium")
class DockerReminderPage(unittest.TestCase):
    def test_poll_and_answer_on_one_card(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "app.html"
        path.write_text(app.page(), encoding="utf-8")
        page = Browser(CHROME, path.parent / "chrome", path.as_uri(), """
          const running = {line:'Running', dot:'live', began:1, can:['stop'], tail:'', note:''};
          window.shop = {...running, id:'two', name:'Shop'};
          window.posts = [];
          window.polls = 0;
          window.fetch = async (path, options) => {
            if (path === 'api/state') return Response.json({project:'/tmp', chats:[], other:[], deleted:[], done:{count:0},
              projects:[], picked:[], news:[], plans:[], sounds:{names:[]}, login:{}, routes:[], thresholds:{}});
            if (path === 'api/terminals') {
              polls++;
              return Response.json({terminals:[{...running, id:'one', name:'Docker'}, shop]});
            }
            if (path.startsWith('api/terminals/')) {
              posts.push([path, JSON.parse(options.body).id]);
              if (path.endsWith('/stop')) return Response.json({error:'Stop failed'}, {status:400});
              Object.assign(shop, {ask_docker:false, dot:'live'});
              return Response.json({});
            }
            return new Promise(() => {});
          };
        """)
        self.addCleanup(page.close)
        page.do("Emulation.setDeviceMetricsOverride", width=1600, height=900, deviceScaleFactor=1, mobile=False)
        page.wait("document.querySelectorAll('.term').length === 2")
        page.js("""
          window.card = document.querySelector('.term[data-id="two"]');
          window.button = text => [...card.querySelectorAll('button')].find(b => !b.hidden && b.textContent === text);
          Object.assign(shop, {ask_docker:true, dot:'asks'});
        """)
        page.wait("!!button('Stop Docker')")
        self.assertEqual(page.js("card.querySelector('[role=status]').innerText"), "Docker has been running for an hour. Do you still need it?")
        self.assertTrue(page.js("card.matches('.attention') && !!document.querySelector('#show-terminals-dot.asks')"))
        self.assertFalse(page.js("!!button('Stop') || !!document.querySelector('.term[data-id=one] [role=group]')"))
        page.js("button('Stop Docker').click()")
        page.wait("card.querySelector('[role=alert]').textContent === 'Stop failed'")
        page.js("button('Keep running').focus(); window.before = polls")
        page.wait("polls > before")
        self.assertTrue(page.js("button('Keep running') === document.activeElement"))
        page.js("document.activeElement.click()")
        page.wait("!!button('Stop') && !button('Keep running')")
        self.assertEqual(page.js("posts"), [["api/terminals/stop", "two"], ["api/terminals/keep", "two"]])
        self.assertTrue(page.js("button('Show output') === document.activeElement && !card.matches('.attention')"))
        self.assertFalse(page.js("!!card.querySelector('[role=alert]').textContent"))


@unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
class TerminalsPage(TerminalTest):
    page = None

    def tearDown(self):
        if self.page:
            self.page.close()
        super().tearDown()

    def browse(self, width=1600):
        self.page = Browser(CHROME, self.tmp / "chrome", self.link())
        self.size(width)
        self.page.wait("!document.querySelector('#list.away') && !document.getElementById('send').disabled")

    def size(self, width):
        self.page.do("Emulation.setDeviceMetricsOverride", width=width, height=900, deviceScaleFactor=1, mobile=False)
        self.page.wait(f"innerWidth === {width}")

    def click(self, id):
        self.page.js(f"document.getElementById({json.dumps(id)}).click()")

    def press_on_card(self, words):
        find = f"[...{CARD}.querySelectorAll('button')].find(b => b.textContent === {json.dumps(words)} && !b.hidden)"
        self.page.wait(f"!!({CARD} && {find})", 15)
        self.page.js(find + ".click()")

    def card_says(self, words):
        self.page.wait(f"!!{CARD} && {CARD}.textContent.includes({json.dumps(words)})", 15)

    def check_badge(self, project):
        badge = f"{CARD}.querySelector('.term-project')"
        self.assertEqual(self.page.js(f"[{badge}.textContent, {badge}.title]"), [project.name, str(project.resolve())])
        self.assertTrue(self.page.js(f"""(() => {{
          const name = {CARD}.querySelector('h3').getBoundingClientRect();
          const tag = {badge}.getBoundingClientRect();
          return name.width > 0 && tag.width > 0 && name.right <= tag.left && name.top === tag.top;
        }})()"""))

    def type_name(self, name):
        if self.page.js("document.getElementById('new-terminal-form').hidden"):
            self.click("new-terminal-open")
        self.page.js(f"""(() => {{ const field = document.getElementById('new-terminal-name');
          field.value = {json.dumps(name)}; field.dispatchEvent(new Event('input', {{bubbles: true}})); }})()""")
        self.click("new-terminal-start")

    def test_an_undefined_name_offers_to_add_it(self):
        self.browse()
        self.click("new-terminal-open")
        self.assertEqual(self.page.js("document.activeElement.id"), "new-terminal-name")
        self.page.press("Escape", "Escape", 27)
        self.assertEqual(self.page.js("[document.getElementById('new-terminal-form').hidden, document.activeElement.id]"),
                         [True, "new-terminal-open"])
        self.type_name("<i>Bake</i>")
        self.page.wait("!!document.querySelector('#new-terminal-says button')")
        self.assertIn("No command is saved as “<i>Bake</i>”.", self.page.js("document.getElementById('new-terminal-says').textContent"))
        self.assertFalse(self.page.js("!!document.querySelector('#new-terminal-says i')"))
        self.page.js("document.querySelector('#new-terminal-says button').click()")
        self.page.wait("document.activeElement.id === 'book-name'")
        self.assertEqual(self.page.js("document.getElementById('book-name').value"), "<i>Bake</i>")
        self.assertEqual(self.folders(), [])

    def test_browsing_a_category_requires_a_command_and_start(self):
        for name, category in (("Bake", "Kitchen Prep"), ("Whisk", "Kitchen Prep"), ("Shop", "")):
            self.post("commands/save", name=name, category=category, command="echo " + name,
                      folder=str(self.project.resolve()))
        self.browse()
        self.click("new-terminal-open")
        self.page.wait("!document.getElementById('new-terminal-category').disabled")

        def choose(id, value):
            self.page.js(f"""(() => {{ const picker = document.getElementById({json.dumps(id)});
              picker.value = {json.dumps(value)}; picker.dispatchEvent(new Event('change', {{bubbles: true}})); }})()""")

        options = "[...document.getElementById('new-terminal-command').options].slice(1).map(o => o.value)"
        choose("new-terminal-category", "uncategorized")
        self.assertEqual(self.page.js(options), ["Shop"])
        choose("new-terminal-command", "Shop")
        choose("new-terminal-category", "kitchen-prep")
        self.assertEqual(self.page.js(options), ["Bake", "Whisk"])
        self.assertEqual(self.page.js("document.getElementById('new-terminal-name').value"), "")
        self.click("new-terminal-start")
        choose("new-terminal-command", "Whisk")
        self.assertEqual(self.folders(), [])
        self.click("new-terminal-start")
        self.card_says("Finished")
        self.card_says("Whisk")
        self.assertEqual(len(self.folders()), 1)

    def test_a_running_command_with_live_output_then_stop_run_again_and_close(self):
        self.save("Bake", "echo '<b>warming</b>'; while [ ! -f go ]; do sleep 0.1; done; echo baked; sleep 30")
        self.browse()
        self.type_name("bake")
        self.card_says("Running for ")
        elapsed = f"{CARD}.querySelector('[data-live]').textContent"
        before = self.page.js(elapsed)
        self.assertRegex(before, r"^\d+s$")
        self.page.wait(f"{elapsed} !== {json.dumps(before)}", 15)
        self.assertTrue(self.page.js("document.getElementById('new-terminal-form').hidden"))
        self.assertTrue(self.page.js(f"!!{CARD}.querySelector('.dot.live')"))
        self.press_on_card("Show output")
        output = f"{CARD}.querySelector('.term-output').textContent"
        self.page.wait(f"{output}.includes('<b>warming</b>')", 15)
        self.assertFalse(self.page.js(f"!!{CARD}.querySelector('b')"))
        self.assertIn("while [ ! -f go ]", self.page.js(f"{CARD}.querySelector('.term-command').textContent"))
        (self.project / "go").write_text("")
        self.page.wait(f"{output}.includes('baked')", 15)
        self.type_name("Bake")
        self.page.wait("document.getElementById('new-terminal-says').textContent.includes('already running')")
        self.assertEqual(self.page.js("document.querySelectorAll('.term').length"), 1)
        first = self.page.js(f"{CARD}.dataset.id")
        self.note(self.home / "terminals" / first)
        self.press_on_card("Stop")
        self.card_says("Stopped")
        self.press_on_card("Run again")
        self.page.wait(f"!!{CARD} && {CARD}.dataset.id !== {json.dumps(first)}", 15)
        self.card_says("Running")
        self.note(self.home / "terminals" / self.page.js(f"{CARD}.dataset.id"))
        self.press_on_card("Stop")
        self.card_says("Stopped")
        self.press_on_card("Close")
        self.page.wait("!document.querySelector('.term') && document.activeElement.id === 'new-terminal-open'", 15)
        self.assertEqual(self.folders(), [])

    def test_a_failure_shows_its_lines_and_is_sent_to_the_message_box_without_sending(self):
        terminal = self.start("Burn", "echo smoke; echo '<b>fire</b>'; exit 3")
        self.until(terminal, "Failed with exit code 3")
        self.browse(1200)
        self.page.wait("!!document.querySelector('#show-terminals .dot.asks')", 15)
        self.assertIn("needs a look", self.page.js("document.getElementById('show-terminals').textContent"))
        self.click("show-terminals")
        self.card_says("Failed with exit code 3")
        self.assertIn("<b>fire</b>", self.page.js(f"{CARD}.querySelector('.term-tail').textContent"))
        self.page.js("""window.posted = []; const real = window.fetch;
          window.fetch = (path, options) => { if (options && options.method === 'POST') window.posted.push(String(path));
            return real(path, options); };
          document.getElementById('text').value = 'Why did this happen?';""")
        self.press_on_card("Send to chat")
        self.page.wait("document.getElementById('text').value.includes('fire') && document.activeElement.id === 'text'")
        words = self.page.js("document.getElementById('text').value")
        self.assertTrue(words.startswith("Why did this happen?\n\nLast lines of the terminal “Burn”:\n"), words)
        self.assertIn("smoke\n<b>fire</b>", words)
        self.assertNotIn("exit 3", words)
        self.assertEqual(self.page.js("window.posted"), [])
        self.assertEqual(self.page.js("document.getElementById('terminals').offsetWidth"), 0)

    def test_late_and_failed_answers_are_not_shown_where_they_no_longer_belong(self):
        terminal = self.start("Whisk", "echo frothy")
        self.until(terminal, "Finished")
        self.browse()
        # A path that's held is answered only when the test lets it go, and a broken one fails as a lost connection does.
        self.page.js("""window.hold = null; window.held = null; window.broken = false; window.unchanged = 0;
          const real = window.fetch.bind(window);
          window.fetch = (path, options) => {
            const output = String(path).startsWith('api/terminals/output');
            if (output && window.broken) return Promise.reject(new TypeError('connection lost'));
            if (window.hold && String(path).startsWith(window.hold)) {
              window.hold = null;
              return new Promise(done => { window.held = () => done(real(path, options)); });
            }
            if (output && String(path).includes('since=')) window.unchanged++;
            return real(path, options);
          };""")
        self.press_on_card("Show output")
        about = f"{CARD}.querySelector('.term-command').nextElementSibling.textContent"
        self.page.wait(f"{CARD}.querySelector('.term-output').textContent.includes('frothy')", 15)
        self.page.js("window.broken = true")
        self.page.wait(f"{about} === 'connection lost'", 15)
        self.page.js("window.broken = false")
        self.page.wait(f"window.unchanged > 0 && {about} === ''", 15)

        self.page.js("window.hold = 'api/terminals/output?id='")
        self.press_on_card("Send to chat")
        self.page.wait("!!window.held")
        self.click("new-chat")
        self.page.js("location.hash = '#chats'; dispatchEvent(new PopStateEvent('popstate'))")
        self.page.wait("!document.getElementById('all').hidden && !document.querySelector('#all.away')")
        self.page.js("window.held()")
        self.card_says("so nothing was added")
        self.assertEqual(self.page.js("document.getElementById('text').value"), "")

        self.page.js("window.held = null; window.hold = 'api/terminals/start'")
        self.type_name("Nothing by this name")
        self.page.wait("!!window.held")
        self.page.press("Escape", "Escape", 27)
        self.page.js("window.held()")
        self.page.wait("!document.getElementById('new-terminal-start').disabled")
        self.assertEqual(self.page.js("document.getElementById('new-terminal-says').textContent"), "")

    def test_send_to_chat_from_all_chats_and_the_same_cards_in_every_project(self):
        other = self.tmp / "recipes"
        other.mkdir()
        (other / ".baton.json").write_text((self.project / ".baton.json").read_text())
        self.post("project/add", path=str(other.resolve()))
        self.post("project", path=str(self.project.resolve()))
        self.post("project/pick", path=str(other.resolve()), on=True)
        working = self.project / "kitchen"
        working.mkdir()
        terminal = self.start("Whisk", "echo frothy; sleep 300", folder=str(working.resolve()))
        self.until(terminal, "Running")
        self.save("Whisk", "true", was="Whisk", folder=str(other.resolve()))
        self.browse()
        self.card_says("Running for ")
        self.check_badge(self.project)
        self.page.js("[...document.querySelectorAll('#project-tabs button')].find(b => b.textContent === 'recipes').click()")
        self.page.wait("document.querySelector('#project-tabs [aria-pressed=true]')?.textContent === 'recipes' && !document.querySelector('#list.away')")
        self.assertEqual(self.page.js("[...document.querySelectorAll('.term')].map(c => c.dataset.id)"), [terminal])
        self.check_badge(self.project)
        self.assertIn("Whisk", self.page.js(f"{CARD}.querySelector('h3').textContent"))
        self.assertTrue(self.page.js(f"!!{CARD}.querySelector('.dot.live')"))
        self.press_on_card("Show output")
        self.page.wait(f"{CARD}.querySelector('.term-output').textContent.includes('frothy')")
        self.page.js("location.hash = '#chats'; dispatchEvent(new PopStateEvent('popstate'))")
        self.page.wait("!document.getElementById('all').hidden && !document.querySelector('#all.away')")
        self.press_on_card("Send to chat")
        self.page.wait("document.getElementById('all').hidden && document.activeElement.id === 'text'")
        self.assertIn("frothy", self.page.js("document.getElementById('text').value"))
        self.press_on_card("Stop")
        self.card_says("Stopped")
        self.check_badge(self.project)
        self.press_on_card("Run again")
        self.card_says("Finished")
        self.assertNotEqual(self.page.js(f"{CARD}.dataset.id"), terminal)
        self.check_badge(other)
        self.press_on_card("Close")
        self.page.wait(f"!{CARD}")


if __name__ == "__main__":
    unittest.main()
