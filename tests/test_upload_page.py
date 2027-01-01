"""Run the page's upload and terminal renderers with a fake DOM and API."""
import re
import shutil
import subprocess
import unittest
from pathlib import Path


PAGE = Path(__file__).resolve().parents[1] / "baton" / "app.html"
NODE = shutil.which("node")
DOM = r"""
const assert = require("node:assert/strict");
class Element {
  constructor(tag) {
    this.tag = tag;
    this.attrs = {};
    this.children = [];
    this.style = {};
    this.classList = { toggle() {} };
    this.hidden = false;
  }
  setAttribute(name, value) {
    this.attrs[name] = String(value);
    if (name === "id") this.id = value;
    if (name === "hidden") this.hidden = true;
  }
  getAttribute(name) { return this.attrs[name]; }
  addEventListener(name, fn) { this[name] = fn; }
  appendChild(child) { this.children.push(child); }
  replaceChildren(...children) { this.children = children; }
  set textContent(text) { this.replaceChildren(String(text)); }
  get textContent() { return this.children.map(c => c instanceof Element ? c.textContent : c).join(""); }
  contains(node) { return node === this || this.children.some(c => c instanceof Element && c.contains(node)); }
  remove() {}
  all(tag) {
    return this.children.flatMap(c => c instanceof Element ? [...(c.tag === tag ? [c] : []), ...c.all(tag)] : []);
  }
}
const document = { createElement: tag => new Element(tag), createTextNode: String, activeElement: null };
const at = "/fake/project", S = { project: at }, view = { chat: "chat &/one" };
let moving = false;
const requests = [];
function fetch(path, options) {
  requests.push([path, options.method, JSON.parse(options.body)]);
  return Promise.resolve({ok: true, json: () => Promise.resolve({})});
}
function refresh() { return Promise.resolve(); }
function trouble(text) { assert.equal(text, ""); }
function say(el, text) { el.textContent = text; }
function inStep() { return {}; }
function brief(t) { return "time " + t; }
function live(how, t) { return h("span", {"data-live": how, text: t}); }
const upload = {
  id: "message #1", kind: "upload", mark: "shown-mark",
  name: "cover.webp", file: "~/Downloads/cover.webp",
  type: "image/webp", size: 12345, width: 800, height: 600,
  to: "s3://fake-bucket/blog/cover.webp",
  public: "https://example.invalid/blog/cover.webp"
};
function draw(state, fields) {
  return message({...upload, state, ...fields}).make();
}
"""


@unittest.skipUnless(NODE, "needs Node.js to run the page script against fakes")
class UploadPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        page = PAGE.read_text(encoding="utf-8")
        multiline = ("h", "add", "terminalCard", "call", "act", "message", "uploadCard")
        inline = ("told", "currentProject", "length", "plural")
        functions = [re.search(rf"^  function {name}\(.*?^  }}$", page, re.M | re.S)[0] for name in multiline]
        functions.extend(re.search(rf"^  function {name}\(.*$", page, re.M)[0] for name in inline)
        cls.script = "\n".join([DOM, *functions, ""])

    def run_js(self, test):
        got = subprocess.run([NODE, "--unhandled-rejections=strict", "-"], input=self.script + test,
                             text=True, capture_output=True, timeout=10)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)

    def test_card_details_and_live_link(self):
        self.run_js(r"""
const ready = draw("ready");
assert.equal(ready.all("img")[0].attrs.src, "api/upload/picture?chat=chat%20%26%2Fone&message=message%20%231");
assert.equal(ready.all("img")[0].attrs.alt, "cover.webp");
for (const detail of [upload.file, upload.type, "12345 bytes", "800 × 600 px", upload.to, upload.public]) {
  assert.ok(ready.textContent.includes(detail), detail);
}
assert.equal(ready.all("a").length, 0);
const [link] = draw("live").all("a");
assert.equal(link.attrs.href, upload.public);
assert.equal(link.textContent, upload.public);
assert.deepEqual(requests, []);
""")

    def test_states_and_clicks(self):
        self.run_js(r"""
(async () => {
  const cases = [
    ["ready", false, "Nothing is sent until you press Upload. Anyone with the address can see it.",
      [["Upload", "upload"], ["Don't upload", "decline"]]],
    ["uploading", false, "Uploading", []],
    ["verifying", true, "Uploaded. Checking the public address", []],
    ["exists", false, "A different file is already there. Replacing it can't be undone here.",
      [["Replace it", "replace"], ["Keep the old one", "decline"]]],
    ["live", true, "✓ Uploaded and live", []],
    ["failed", false, "✕ Upload failed", [["Try again", "upload"]]],
    ["failed", true, "✕ Uploaded, but not confirmed live", [["Try again", "upload"], ["Check again", "check"]]],
    ["declined", false, "Not uploaded", [["Upload after all", "upload"]]]
  ];
  for (const [state, sent, status, actions] of cases) {
    const error = "Fake AWS error\n<details>";
    const card = draw(state, {sent, error});
    const buttons = card.all("button");
    assert.equal(card.all("div").find(el => el.attrs.role === "status").textContent, status);
    assert.equal(card.textContent.includes(error), state === "failed");
    assert.deepEqual(buttons.map(b => b.textContent), actions.map(([label]) => label), state);
    assert.deepEqual(requests, [], state);
    for (const [i, [, action]] of actions.entries()) {
      buttons[i].click({isTrusted: false});
      assert.deepEqual(requests, []);
      buttons[i].click({isTrusted: true});
      assert.ok(buttons.every(b => b.disabled));
      assert.deepEqual(requests.splice(0), [["api/chat/upload", "POST",
        {project: at, chat: view.chat, message: upload.id, do: action, mark: upload.mark}]]);
      await new Promise(setImmediate);
      assert.ok(buttons.every(b => !b.disabled));
    }
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_finished_program_terminal_has_end_time_without_run_again(self):
        self.run_js(r"""
const card = terminalCard("upload-terminal");
const data = {name: "Upload cover.webp", line: "", dot: "live", began: 10, note: "", tail: ""};
const buttons = () => card.all("button").filter(b => !b.hidden).map(b => b.textContent);
card._draw({...data, can: ["stop"]});
assert.match(card.textContent, /Running for/);
card._draw({...data, ended: 25, can: ["close"]});
assert.doesNotMatch(card.textContent, /Running for/);
assert.match(card.textContent, /Ran 15s · ended time 25/);
assert.deepEqual(buttons(), ["Show output", "Close", "Send to chat"]);
card._draw({...data, ended: 25, can: ["again", "close"]});
assert.match(card.textContent, /Ran 15s · ended time 25/);
assert.ok(buttons().includes("Run again"));
""")
