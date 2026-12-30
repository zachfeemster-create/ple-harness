"""Offline regression for source deliverables, bounded inspection, and recovery."""
import asyncio
import os
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import harness
import output_gate as gate
import taskbridge
from test_recovery_loop import Session, Relay

class GenericFidelity(unittest.TestCase):
    def test_python_syntax_is_checked_without_execution(self):
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d); out=root/'output'; out.mkdir()
            (out/'valid.py').write_text("from pathlib import Path\nPath('SIDE_EFFECT').touch()\n")
            (out/'broken.py').write_text("def invalid(:\n")
            s=Session(d,"")
            result=asyncio.run(gate.audit(s,["output/valid.py","output/broken.py"]))
            self.assertEqual(result["output/valid.py"],"checked")
            self.assertEqual(result["output/broken.py"],"invalid-python")
            self.assertFalse((root/'SIDE_EFFECT').exists())
            self.assertFalse((out/'__pycache__').exists())
            self.assertTrue(gate.should_recover(result,False,900))

    def test_oversize_json_is_not_reported_verified(self):
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d); out=root/'output'; out.mkdir()
            with (out/'large.json').open("wb") as f: f.truncate(16*1024*1024+1)
            result=asyncio.run(gate.audit(Session(d,""),["output/large.json"]))
            self.assertEqual(result["output/large.json"],"unknown")

    def test_recovery_without_fresh_answer_is_explicit(self):
        with tempfile.TemporaryDirectory() as d:
            s=Session(d,"Create output/report.json",3600)
            calls=[]
            async def runner(argv,session,**kw):
                calls.append(kw)
                if len(calls)==1:
                    await kw["on_line"](json.dumps({"type":"message_end","message":{"role":"assistant","stopReason":"stop","content":[{"type":"text","text":"Completed."}]}}).encode())
                return taskbridge.Finished(0,"",False)
            with patch.dict(os.environ,{"HOME":d}),patch.object(taskbridge,"Relay",Relay),patch.object(harness,"configure",return_value=("model","fake")),patch.object(taskbridge,"run_process",side_effect=runner):
                result=asyncio.run(harness.solve(s))
            self.assertEqual(len(calls),2)
            self.assertIn("Recovery did not produce a fresh assistant answer",result)
            self.assertIn("output/report.json: missing",result)
            self.assertNotEqual(result.splitlines()[0],"Completed.")
