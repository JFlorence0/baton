"""The real dictionary and picker in Chrome with in-memory replies, without opening a port."""
import shutil
import tempfile
import unittest
from pathlib import Path

from browser import Browser
from test_dashboard import CHROME
from baton import app


@unittest.skipUnless(CHROME, "needs Chrome or Chromium to run the page (set BATON_TEST_CHROME)")
class ArgumentFields(unittest.TestCase):
    def test_dictionary_picker_and_fresh_input(self):
        tmp = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, tmp, True)  # Chrome may still be closing its profile
        p = Browser(CHROME, tmp / "chrome", "about:blank")
        self.addCleanup(p.close)
        p.do("Emulation.setDeviceMetricsOverride", width=1600, height=900, deviceScaleFactor=1, mobile=False)
        p.js("""
          window.starts = [];
          window.entry = {name:'Build', category:'local', arguments:['Device'], command:'echo "$BATON_ARG_DEVICE"', folder:'/tmp'};
          window.fetch = async (path, options) => {
            const body = options?.body && JSON.parse(options.body);
            if (path === 'api/state') return Response.json({project:'/tmp', chats:[], other:[], deleted:[], done:{count:0},
              projects:[], picked:[], news:[], plans:[], sounds:{names:[]}, login:{}, routes:[], thresholds:{}});
            if (path === 'api/commands') return Response.json({commands:[entry, {name:'Other'}], folder:'/tmp'});
            if (path === 'api/commands/save') { entry = body; return Response.json({}); }
            if (path === 'api/terminals/start') {
              starts.push(body);
              return Response.json(body.values ? {started:'one'} : {name:entry.name, required:entry.arguments});
            }
            if (path === 'api/terminals') return Response.json({terminals:[{id:'one', name:'Build', line:'Finished',
              dot:'seen', began:1, ended:2, can:['again','close'], tail:'', note:''}]});
            if (path === 'api/terminals/again') return Response.json({name:entry.name, required:entry.arguments});
            return new Promise(() => {});
          };
        """)
        p.do("Page.setDocumentContent", frameId=p.do("Page.getFrameTree")["frameTree"]["frame"]["id"], html=app.page())
        p.js("""
          window.el = id => document.getElementById(id);
          window.choose = (id, value, event='change') => {
            el(id).value = value;
            el(id).dispatchEvent(new Event(event, {bubbles:true}));
          };
          window.fields = () => [...document.querySelectorAll('#new-terminal-arguments input')];
          el('dictionary-open').click()
        """)
        p.wait("!!document.querySelector('#book-list button')")
        p.js("""document.querySelector('[aria-label="Edit Build"]').click()""")
        self.assertEqual(p.js("el('book-arguments').value"), "Device")
        p.js("choose('book-arguments', 'Simulator, Scheme', 'input')")
        self.assertIn('"$BATON_ARG_SIMULATOR"', p.js("el('book-bindings').textContent"))
        p.js("el('book-save').click()")
        p.wait("el('book-form').hidden")
        self.assertEqual(p.js("entry.arguments"), ["Simulator", "Scheme"])
        p.js("el('book-back').click(); el('new-terminal-open').click()")
        p.wait("!el('new-terminal-category').disabled")
        p.js("choose('new-terminal-category','local'); choose('new-terminal-command','Build')")
        self.assertEqual(p.js("fields().map(f=>f.labels[0].textContent)"), ["Simulator", "Scheme"])
        p.js("fields()[0].value='Duo'; el('new-terminal-start').click()")
        self.assertEqual(p.js("starts"), [])
        p.js("choose('new-terminal-category','uncategorized')")
        self.assertEqual(p.js("[fields().length, el('new-terminal-name').value]"), [0, ""])
        p.js("choose('new-terminal-name','Build Duo Debug','input'); el('new-terminal-start').click()")
        p.wait("fields().length === 2 && fields()[0] === document.activeElement")
        p.js("fields()[0].value='iPhone  Duo'; fields()[1].value='Debug'; el('new-terminal-start').click()")
        p.wait("el('new-terminal-form').hidden && !!document.querySelector('.term')")
        self.assertEqual(p.js("starts[1]"), {"project": "/tmp", "name": "Build", "values": {"Simulator": "iPhone  Duo", "Scheme": "Debug"}})
        p.js("""entry.arguments = ['OtherDevice'];
              [...document.querySelectorAll('.term button')].find(b => b.textContent === 'Run again').click()""")
        p.wait("!el('new-terminal-form').hidden && fields()[0] === document.activeElement")
        self.assertEqual(p.js("fields().map(f=>[f.dataset.argument, f.value])"), [["OtherDevice", ""]])
