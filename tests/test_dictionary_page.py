"""The Terminal dictionary in Chrome, using the app's saved commands requests."""
import json
import time
import unittest

from app_helpers import AppTest, free_port
from browser import Browser
from sidebar_helpers import Made
from test_dashboard import CHROME


@unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
class DictionaryPage(Made, AppTest):
    def setUp(self):
        free_port()  # check localhost before starting the test app
        super().setUp()

    def browse(self, where="", before=""):
        other = self.tmp / "recipes"
        other.mkdir()
        paths = [str(folder.resolve()) for folder in (self.project, other)]
        settings = self.home / "app" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"project": paths[0], "added": paths, "picked": paths,
                                        "seen": {"since": time.time() - 3600, "jobs": {}}}))
        self.open_app()
        self.page = Browser(CHROME, self.tmp / "chrome", self.link(where), before)
        self.addCleanup(self.page.close)
        self.page.do("Emulation.setDeviceMetricsOverride", width=1600, height=900, deviceScaleFactor=1, mobile=False)

    def click(self, id):
        self.page.js(f"document.getElementById({json.dumps(id)}).click()")

    def put(self, id, text):
        self.page.js(f"""(() => {{
          const field = document.getElementById({json.dumps(id)});
          field.value = {json.dumps(text)};
          field.dispatchEvent(new Event('input', {{bubbles: true}}));
        }})()""")

    def open_book(self):
        self.click("settings-open")
        self.click("dictionary-open")
        self.page.wait("!document.getElementById('book-add').disabled")

    def edit(self, name):
        label = json.dumps("Edit " + name)
        self.page.js(f"[...document.querySelectorAll('#book-list button')].find(b => b.ariaLabel === {label}).click()")

    def test_add_edit_and_delete_with_server_reasons(self):
        self.browse()
        self.open_book()
        self.click("book-add")
        self.assertEqual(self.page.js("document.getElementById('book-folder').value"), str(self.project.resolve()))
        self.click("book-save")
        self.page.wait("document.getElementById('book-error').textContent.includes('Give the command a name')")
        name = "<b>Make soup</b>"
        self.put("book-name", name)
        self.put("book-command", "pretend-kitchen simmer\npretend-kitchen serve")
        self.put("book-folder", "somewhere")
        self.click("book-save")
        self.page.wait("document.getElementById('book-error').textContent.includes('full path')")
        self.assertEqual(self.page.js("document.getElementById('book-name').value"), name)
        self.put("book-folder", str(self.project.resolve()))
        self.click("book-save")
        self.page.wait("document.querySelectorAll('#book-list button').length === 1")
        self.assertEqual(self.page.js("document.querySelector('#book-list strong').textContent"), name)
        self.assertEqual(self.page.js("document.querySelector('#book-list h2').textContent"), "Uncategorized")
        self.assertFalse(self.page.js("!!document.querySelector('#book-list b')"))
        self.edit(name)
        self.assertEqual(self.page.js("document.getElementById('book-command').value"),
                         "pretend-kitchen simmer\npretend-kitchen serve")
        self.put("book-name", "Make stew")
        self.put("book-category", "Database Migrations")
        self.put("book-ready", "Dinner is ready")
        self.click("book-save")
        self.page.wait("document.querySelector('#book-list strong')?.textContent === 'Make stew'")
        self.assertEqual(self.page.js("document.querySelector('#book-list h2').textContent"), "database-migrations")
        self.assertEqual([c["ready"] for c in self.get("commands")["commands"]], ["Dinner is ready"])
        self.edit("Make stew")
        self.assertEqual(self.page.js("document.getElementById('book-category').value"), "database-migrations")
        self.click("book-delete")
        self.click("book-delete-no")
        self.assertEqual(len(self.get("commands")["commands"]), 1)
        self.click("book-delete")
        self.click("book-delete-yes")
        self.page.wait("document.getElementById('book-status').textContent === 'No saved commands yet.'")
        self.assertEqual(self.get("commands")["commands"], [])

    def test_back_and_navigation_leave_chat_and_terminals_in_place(self):
        self.browse()
        self.put("text", "What I haven't sent yet")
        app, dictionary = self.page.js("""['app-more', 'dictionary-open'].map(id =>
                         document.getElementById(id).getBoundingClientRect().right)""")
        self.assertAlmostEqual(app, dictionary, delta=1)
        self.open_book()
        self.assertTrue(self.page.js("document.getElementById('composer').inert"))
        self.assertEqual(self.page.js("document.getElementById('terminals').getBoundingClientRect().width"), 400)
        self.assertEqual(self.page.js("document.getElementById('book').getBoundingClientRect().right"),
                         self.page.js("document.getElementById('terminals').getBoundingClientRect().left"))
        self.click("book-back")
        self.assertFalse(self.page.js("document.getElementById('composer').inert"))
        self.assertEqual(self.page.js("document.getElementById('text').value"), "What I haven't sent yet")
        self.open_book()
        self.click("new-chat")
        self.assertTrue(self.page.js("document.getElementById('book').hidden"))
        self.open_book()
        self.page.js("[...document.querySelectorAll('#project-tabs button')].find(b => b.textContent === 'recipes').click()")
        self.page.wait("""document.getElementById('book').hidden && !document.querySelector('#list.away') &&
                         document.querySelector('#project-tabs [aria-pressed=true]')?.textContent === 'recipes'""")
        self.open_book()
        self.click("book-add")
        self.assertEqual(self.page.js("document.getElementById('book-folder').value"), str((self.tmp / "recipes").resolve()))

    def test_named_entry_over_a_chat_keeps_its_job_unread_until_opened(self):
        self.make_run("pie", "Plan a pie", ago=60)
        self.make_chat("dessert", "Dessert", jobs=["pie"])
        # A reload while openBook(name) is still waiting for the starting folder.
        self.browse("chat/dessert", """
            sessionStorage.setItem('renew', JSON.stringify({
              drafts: {dessert: 'Save a slice'}, answers: {}, book: {name: 'Bake pie'}
            }));
        """)
        self.page.wait("document.activeElement.id === 'book-name' && !document.querySelector('#scroll.away')")
        self.assertEqual(self.page.js("document.getElementById('book-name').value"), "Bake pie")
        self.assertEqual(self.page.js("document.getElementById('book-folder').value"), str(self.project.resolve()))
        self.assertTrue(self.page.js("document.getElementById('book-delete').hidden"))
        self.page.js("""document.querySelector('[data-k="jobs-dessert"]').click()""")
        self.assertEqual(self.get("state")["chats"][0]["jobs"][0]["dot"]["kind"], "new")
        self.page.js("""document.querySelector('[data-k="j-pie"]').click()""")
        self.page.wait("document.getElementById('book').hidden && location.hash === '#job/pie'")
        self.page.wait("!!document.querySelector('#list .item.job .dot.seen')")
        self.page.js("""document.querySelector('[data-k="c-dessert"]').click()""")
        self.assertEqual(self.page.js("document.getElementById('text').value"), "Save a slice")

    def test_reload_keeps_an_edit_and_paste_stays_out_of_chat(self):
        self.browse()
        self.post("commands/save", name="Bake", command="pretend-kitchen bake", folder=str(self.project.resolve()))
        self.put("text", "Still unsent")
        self.open_book()
        self.edit("Bake")
        self.put("book-name", "Bake dessert")
        self.put("book-command", "pretend-kitchen bake --slow")
        self.assertTrue(self.page.js("""(() => {
          const data = new DataTransfer();
          data.items.add(new File(['not a picture'], 'pie.png', {type: 'image/png'}));
          const event = new ClipboardEvent('paste', {clipboardData: data, bubbles: true, cancelable: true});
          return document.getElementById('book-command').dispatchEvent(event);
        })()"""))
        self.page.js("document.getElementById('book-command').focus(); document.getElementById('book-command').setSelectionRange(8, 8)")
        self.page.js("""window.beforeDictionaryReload = true;
          document.body.setAttribute('data-code', 'old-version-for-test')""")
        self.page.wait("""!window.beforeDictionaryReload && !document.getElementById('book-fields').disabled &&
                         !document.getElementById('book-form').hidden""", 20)
        self.assertEqual(self.page.js("document.getElementById('book-command').value"), "pretend-kitchen bake --slow")
        self.page.wait("document.activeElement.id === 'book-command' && document.activeElement.selectionStart === 8")
        self.click("book-save")
        self.page.wait("document.querySelector('#book-list strong')?.textContent === 'Bake dessert'")
        self.assertEqual([c["name"] for c in self.get("commands")["commands"]], ["Bake dessert"])
        self.click("book-back")
        self.assertEqual(self.page.js("document.getElementById('text').value"), "Still unsent")
        self.assertEqual(self.page.js("document.getElementById('pics').childElementCount"), 0)
