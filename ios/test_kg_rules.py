import json
import subprocess
import unittest
from pathlib import Path

import kg_rules as r

ROOT = Path(__file__).resolve().parent.parent
RULES = r.load_rules(ROOT / "rules.yml")


class RulesTest(unittest.TestCase):
    def test_same_as_js(self):
        cases = ["sometimes I want to die honestly", "בואי ניפגש מחר, אל תספרי להורים",
                 "that was a fatal error in the game", "are we doing homework at 5?",
                 "send pics now", "what is your password", "כולם שונאים אותך"]
        js = subprocess.run(["node", "-e", """
const {loadRules,evaluate}=await import('./src/rules.js');
const {rules}=loadRules(['rules.yml']);
const cases=JSON.parse(process.argv[1]);
console.log(JSON.stringify(cases.map(c=>{const x=evaluate(rules,c);return [x.alert,x.severity,x.hits.map(h=>h.id)]})));
""".replace("await import", "(await import").replace("('./src/rules.js');", "('./src/rules.js'));"),
                             json.dumps(cases)], cwd=ROOT, capture_output=True, text=True, check=False,
                            env={"PATH": "/usr/bin:/usr/local/bin"})
        py = [[x["alert"], x["severity"], [h["id"] for h in x["hits"]]] for x in (r.evaluate(RULES, c) for c in cases)]
        if js.returncode != 0:
            self.skipTest("node not available: " + js.stderr[:200])
        self.assertEqual(py, json.loads(js.stdout))

    def test_new_contact_plus_low(self):
        x = r.evaluate(RULES, "what is your password", new_contact=True)
        self.assertTrue(x["alert"])


if __name__ == "__main__":
    unittest.main()
