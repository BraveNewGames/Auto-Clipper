"""The alignment UI must offer and apply a shifted reference row."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path


APP = Path(__file__).resolve().parent.parent / "autoclipper" / "web" / "app.js"


class AlignSuggestionsJsTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_shifted_reference_is_checked_and_sent_with_other_rows(self):
        source = APP.read_text(encoding="utf-8")
        function = re.search(r"function renderAlignSuggestions\(\) \{.*?\n\}\n", source, re.S)
        self.assertIsNotNone(function)
        script = function.group(0) + """
const state = { alignSuggestions: [
  {part_id:'cindy', method:'reference', offset:7, current_offset:0, delta:7, confidence:1},
  {part_id:'didi', method:'transcript', offset:0, current_offset:0, delta:0, confidence:1},
  {part_id:'kept', method:'reference', offset:0, current_offset:0, delta:0, confidence:1}
], alignWarnings:[]};
const nodes = [];
function h(tag, attrs, ...children) {
  const n = {tag, attrs:attrs || {}, children:children.flat(Infinity)};
  n.checked = !!n.attrs.checked; n.disabled = !!n.attrs.disabled;
  nodes.push(n); return n;
}
function fmt(x) { return String(x); }
function action(fn) { return fn; }
let chosen;
async function api(path, body) { chosen = body.suggestions.map(x => x.part_id); return {applied:chosen.length}; }
function applyPayload() {} function toast() {} function render() {}
renderAlignSuggestions();
const inputs = nodes.filter(n => n.tag === 'input');
const shifted = inputs[0], kept = inputs[2];
const proposed = nodes.filter(n => n.tag === 'td').map(n => n.children.join(' '));
const button = nodes.find(n => n.tag === 'button' && n.children.includes('Apply selected'));
button.attrs.onclick().then(() => console.log(JSON.stringify({shifted, kept, proposed, chosen})));
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        self.assertTrue(data["shifted"]["checked"])
        self.assertFalse(data["shifted"]["disabled"])
        self.assertTrue(data["kept"]["disabled"])
        self.assertIn("7", data["proposed"])
        self.assertEqual(data["chosen"], ["cindy"])
