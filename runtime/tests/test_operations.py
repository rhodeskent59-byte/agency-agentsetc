import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from runtime import operations, routine
from runtime.worker import Queue, run_once

class OperationsTests(unittest.TestCase):
    def test_draft_uses_only_supplied_scope_and_names_missing(self):
        x=operations.execute("sales-draft",'{"offer":"Equipment records","scope":"One site"}')
        self.assertEqual(x["tool"],"sales-intake")
        self.assertEqual(x["missing"],["deliverable","authorization"])
        self.assertIn("One site",x["draft"])
        self.assertFalse(x["sent"])
    def test_evidence_distinguishes_duplicate_and_missing(self):
        x=operations.execute("evidence-review",'{"required":["serial","location","photo"],"observed":["serial","photo","photo"]}')
        self.assertEqual(x["missing"],["location"])
        self.assertEqual(x["duplicates"],["photo"])
        self.assertFalse(x["certified"])
    def test_no_commands_or_extra_fields(self):
        with self.assertRaises(ValueError):
            operations.execute("sales-draft",'{"offer":"x","send":true}')
        with self.assertRaises(ValueError):
            operations.execute("evidence-review",'{"required":[],"observed":"not a list"}')
    def test_queue_invokes_real_tool_after_approval(self):
        with tempfile.TemporaryDirectory() as d:
            q=Queue(Path(d)/"jobs")
            j=q.submit("draft","sales-draft",'{"offer":"Documentation","scope":"One site"}',"offline","")
            self.assertFalse(run_once(q,"offline","",5))
            q.review("draft",j["digest"],True)
            self.assertTrue(run_once(q,"offline","",5))
            self.assertEqual(json.loads(q.read("draft")["output"])["tool"],"sales-intake")
    def test_routine_is_idempotent_per_business_date(self):
        with tempfile.TemporaryDirectory() as d:
            db=Path(d)/"routine.sqlite"
            a=routine.run(db,date(2026,12,8))
            b=routine.run(db,date(2026,12,8))
            self.assertEqual(a,b)
            self.assertEqual(a["status"],"pass")
            for e in a["checks"]:
                self.assertEqual(e["audit"],["submitted","approved","claimed","done"])
            self.assertEqual(Queue(db).status(),{"done":2})
