"""The Terminals layout and Git card in Chrome, with controllable Git replies."""
import json
import unittest

from app_helpers import AppTest
from browser import Browser
from test_dashboard import CHROME

PANEL = "document.getElementById('terminals')"
BUTTON = "document.getElementById('show-terminals')"
DETAILS = "document.getElementById('git-details')"
GIT = "document.getElementById('git-card')"


@unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
class PanelTest(AppTest):
    page = None

    def tearDown(self):
        if self.page:
            self.page.close()
        super().tearDown()

    def browse(self, hold_git=False):
        second = self.tmp / "recipes"
        second.mkdir()
        projects = [str(folder.resolve()) for folder in (self.project, second)]
        settings = self.home / "app" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"project": projects[0], "added": projects, "picked": projects}))
        self.open_app()
        git = {
            "project": projects[0], "at": 1700000000, "repo": True, "why": None,
            "branch": {"name": "bread", "detached": False, "commits": 3},
            "uncommitted": {"count": 25, "more": 5, "inner": True, "files": [
                {"path": f"bread/<b>{i}</b>.txt", "how": "modified"} for i in range(20)
            ]},
            "unpushed": {"count": None, "why": "No remote branches are known locally."},
            "others": {"main": "main", "why": None, "more": 1,
                       "branches": [{"name": "cakes", "commits": 2, "changed": 4}]},
            "pushed": {"at": None, "what": None, "why": "No push is on record here."},
        }
        other_git = dict(git, project=projects[1], branch={"name": "pie", "detached": False, "commits": 0},
                         uncommitted={"count": 0, "more": 0, "inner": False, "files": []},
                         unpushed={"count": 0, "why": None}, pushed={"at": 1700000000, "what": "origin/pie", "why": None},
                         others={"main": "main", "why": None, "more": 0, "branches": []})
        before = f"""
          window.gitReplies = {json.dumps(dict(zip(projects, (git, other_git))))};
          window.heldProjects = new Set({json.dumps(projects if hold_git else [])});
          window.releaseGit = {{}};
          window.gitRequests = [];
          window.stateReplies = 0;
          const fetchFromApp = window.fetch.bind(window);
          window.fetch = function (path, options) {{
            const url = new URL(path, location.href);
            if (url.pathname === '/api/git') {{
              const project = url.searchParams.get('project');
              window.gitRequests.push(project);
              const reply = () => new Response(JSON.stringify(window.gitReplies[project]));
              if (window.heldProjects.has(project)) return new Promise(resolve => {{
                window.releaseGit[project] = () => {{ delete window.releaseGit[project]; resolve(reply()); }};
              }});
              return Promise.resolve(reply());
            }}
            if (url.pathname === '/api/project' && window.heldProjects.size) return new Promise(resolve => {{
              window.releaseProjectSwitch = () => resolve(fetchFromApp(path, options));
            }});
            return fetchFromApp(path, options).then(response => {{
              if (url.pathname === '/api/state') window.stateReplies++;
              return response;
            }});
          }};
        """
        self.page = Browser(CHROME, self.tmp / "chrome", self.link(), before)
        self.page.wait("!document.querySelector('#list.away') && !document.getElementById('send').disabled")
        return projects

    def size(self, width, height=900):
        self.page.do("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)
        self.page.wait(f"innerWidth === {width} && innerHeight === {height}")

    def test_columns_at_wide_widths_and_the_drawer_at_narrow_widths(self):
        self.browse()
        for theme in ("light", "dark"):
            self.page.do("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": theme}])
            for width in (1600, 1360, 1200, 500):
                with self.subTest(theme=theme, width=width):
                    self.size(width)
                    wide = width >= 1360
                    chat_left = 300 if width >= 1200 else 0
                    self.assertEqual(self.page.js("""
                      ['side', 'main', 'terminals', 'show-terminals'].map(id => {
                        const r = document.getElementById(id).getBoundingClientRect();
                        return [r.left, r.width];
                      })
                    """)[:3], [[0, chat_left], [chat_left, width - chat_left - (400 if wide else 0)],
                               [width - 400, 400] if wide else [0, 0]])
                    self.assertEqual(self.page.js(BUTTON + ".offsetWidth > 0"), not wide)
                    if not wide:
                        self.page.js(BUTTON + ".click()")
                        self.assertEqual(self.page.js(PANEL + ".getBoundingClientRect().left"), width - 400)
                        self.assertEqual(self.page.js("document.getElementById('main').getBoundingClientRect().right"), width)
                        self.assertEqual(self.page.js(BUTTON + ".getAttribute('aria-expanded')"), "true")
                        self.page.js(BUTTON + ".click()")
                        self.assertEqual(self.page.js(PANEL + ".offsetWidth"), 0)
                        self.page.js(BUTTON + ".click()")
                        self.page.press("Escape", "Escape", 27)
                        self.assertEqual(self.page.js(f"[{PANEL}.offsetWidth, document.activeElement.id]"), [0, "show-terminals"])
                    else:
                        self.assertEqual(self.page.js(f"getComputedStyle({PANEL}).backgroundColor"),
                                         "rgb(11, 11, 11)" if theme == "dark" else "rgb(249, 249, 249)")

    def test_the_drawer_closes_when_the_keyboard_moves_into_the_chat_under_it(self):
        self.browse()
        self.page.js("""(() => { const t = document.getElementById('text'); t.value = 'a draft';
          t.dispatchEvent(new Event('input', { bubbles: true })); })()""")
        for width in (500, 1200):
            with self.subTest(width=width):
                self.size(width)
                self.page.js(BUTTON + ".click()")
                self.assertEqual(self.page.js("document.activeElement.id"), "terminals-heading")
                self.page.press("Tab", "Tab", 9, modifiers=8)
                self.assertEqual(self.page.js(f"[document.activeElement.id, {PANEL}.offsetWidth, "
                                              f"{BUTTON}.getAttribute('aria-expanded')]"), ["send", 0, "false"])

    def test_details_scroll_as_text_and_stay_open_across_refreshes(self):
        project, _ = self.browse()
        self.size(1360, 450)
        self.page.wait(f"{GIT}.textContent.includes('bread')")
        self.assertEqual(self.page.js(f"{GIT}.parentElement.firstElementChild.id"), "git-card")
        for words in ("Not known", "No remote branches are known locally.", "No push is on record here.", "25 files"):
            self.assertIn(words, self.page.js(GIT + ".textContent"))
        self.page.js(DETAILS + ".querySelector('summary').click()")
        self.assertIn("bread/<b>0</b>.txt", self.page.js(DETAILS + ".textContent"))
        self.assertFalse(self.page.js(DETAILS + ".querySelector('li b') !== null"))
        self.assertIn("2 commits", self.page.js(DETAILS + ".textContent"))
        self.assertIn("4 changed files", self.page.js(DETAILS + ".textContent"))
        self.page.js("document.getElementById('terminals-scroll').scrollTop = 200")
        self.assertEqual(self.page.js("['terminals-scroll', 'scroll'].map(id => document.getElementById(id).scrollTop)"), [200, 0])
        self.page.js(f"window.gitReplies[{json.dumps(project)}].uncommitted.count = 26")
        self.page.wait(f"{GIT}.textContent.includes('26 files')")
        self.assertEqual(self.page.js(f"[{DETAILS}.open, document.getElementById('terminals-scroll').scrollTop]"), [True, 200])

    def assert_loading_git(self):
        self.assertTrue(self.page.js(f"{GIT}.checkVisibility()"))
        self.assertFalse(self.page.js("document.getElementById('git-status').checkVisibility()"))
        self.assertEqual(self.page.js("""
          [...document.querySelectorAll('#git-summary dt, #git-summary dd')]
            .filter(el => el.checkVisibility()).map(el => el.innerText)
        """), ["Branch", "Loading…", "Commits", "Loading…", "Uncommitted", "Loading…",
               "Commits not pushed", "Loading…", "Last pushed from this Mac", "Loading…"])
        self.assertTrue(self.page.js(f"{DETAILS}.querySelector('summary').checkVisibility()"))
        self.assertEqual(self.page.js(f"{DETAILS}.querySelector('summary').innerText"), "Details")
        self.assertFalse(self.page.js(f"{DETAILS}.open"))
        self.page.js(f"{DETAILS}.querySelector('summary').click()")
        self.assertEqual(self.page.js("""
          [...document.querySelectorAll('#git-detail-rows > div > *')]
            .filter(el => el.checkVisibility()).map(el => el.innerText)
        """), ["Uncommitted files", "Loading…", "Other branches", "Loading…"])

    def test_polling_waits_for_visibility_and_discards_an_old_project_reply(self):
        first, second = map(json.dumps, self.browse(hold_git=True))
        self.size(1200)
        self.page.wait("window.stateReplies >= 2")
        self.assertEqual(self.page.js("window.gitRequests"), [])
        self.page.js(BUTTON + ".click()")
        self.page.wait(f"!!window.releaseGit[{first}]")
        self.assert_loading_git()
        states = self.page.js("window.stateReplies")
        self.page.wait(f"window.stateReplies > {states}")
        self.assertEqual(self.page.js("window.gitRequests.length"), 1)
        self.page.js(f"window.releaseGit[{first}]()")
        self.page.wait(f"{DETAILS}.innerText.includes('bread/<b>0</b>.txt')")
        self.page.wait(f"!!window.releaseGit[{first}]")  # hold the first project's refresh across the switch
        self.page.js("[...document.querySelectorAll('#project-tabs button')].find(b => b.textContent === 'recipes').click()")
        self.page.wait("!!window.releaseProjectSwitch")
        self.assertFalse(self.page.js(f"window.gitRequests.includes({second})"))
        self.assert_loading_git()
        self.assertNotIn("bread", self.page.js(f"{GIT}.textContent"))
        self.assertNotIn("cakes", self.page.js(f"{GIT}.textContent"))
        loading = self.page.js(f"{GIT}.innerText")
        self.page.js("window.releaseProjectSwitch()")
        self.page.wait(f"!!window.releaseGit[{second}]")
        self.assertEqual(self.page.js(f"{GIT}.innerText"), loading)
        self.page.js(f"window.releaseGit[{second}]()")
        self.page.wait(f"{GIT}.innerText.includes('origin/pie')")
        values = "[...document.querySelectorAll('#git-summary dd')].map(el => el.innerText)"
        summary = self.page.js(values)
        self.assertEqual(summary[:4], ["pie", "0 commits", "0 files", "0 commits"])
        self.assertRegex(summary[4], r"^[A-Z][a-z]{2} \d{2} [A-Z][a-z]{2} \d{2}:\d{2}\norigin/pie$")
        self.assertTrue(self.page.js(f"{DETAILS}.open"))
        details = self.page.js(f"{DETAILS}.innerText")
        self.assertIn("No uncommitted files.", details)
        self.assertIn("No other branches with commits outside main.", details)
        self.assertNotIn("Loading…", details)
        self.page.js(f"new Promise(done => {{ window.releaseGit[{first}](); setTimeout(done, 100); }})")
        self.assertEqual(self.page.js(values), summary)
        self.assertEqual(self.page.js(f"{DETAILS}.innerText"), details)
