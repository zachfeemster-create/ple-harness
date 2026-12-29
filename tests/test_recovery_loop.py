"""Exercise harness.solve against local fake model subprocess boundaries.

No model request is made. The gate executes the actual read-only checks on
temporary deliverables, and recovery is triggered from runtime observations.
"""
import asyncio
import os
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import harness
import taskbridge

class Session:
    def __init__(self,d, prompt, remaining=3600):
        self.workdir=d; self.instruction=prompt; self.final_message=""; self.mcp_servers=[]
        self.remaining=remaining; self.logs=[];self.cancelled=asyncio.Event()
    async def exec(self,cmd,timeout_sec=120):
        p=subprocess.run(cmd,shell=True,cwd=self.workdir,capture_output=True,text=True,timeout=timeout_sec)
        return {"exit_code":p.returncode,"output":p.stdout}
    async def log(self,text):self.logs.append(text)
    async def usage(self,*a,**kw):pass
    def time_left(self):return self.remaining

class Relay:
    def __init__(self,s):pass
    async def __aenter__(self):return self
    async def __aexit__(self,*a):pass
    def env(self):return {}

class RecoveryLoopTest(unittest.TestCase):
    def run_case(self, first_good, first_stopped=False, remaining=3600):
        with tempfile.TemporaryDirectory() as d:
            s=Session(d,"Generate `output/model.ifc` and save it.", remaining)
            calls=[]
            async def runner(argv,session,**kw):
                calls.append(kw)
                out=pathlib.Path(d)/"output";out.mkdir(exist_ok=True)
                if first_good or len(calls)>1:
                    (out/"model.ifc").write_text("ISO-10303-21;\nEND-ISO-10303-21;\n")
                else:
                    (out/"solution.py").write_text("# script, not delivery")
                await kw["on_line"](json.dumps({"type":"message_end","message":{"role":"assistant","stopReason":"stop","content":[{"type":"text","text":"Completed work."}]}}).encode())
                return taskbridge.Finished(-1 if first_stopped and len(calls)==1 else 0,"",first_stopped and len(calls)==1)
            with patch.dict(os.environ,{"HOME":d}),patch.object(taskbridge,"Relay",Relay),patch.object(harness,"configure",return_value=("anthropic","fake")),patch.object(taskbridge,"run_process",side_effect=runner):
                result=asyncio.run(harness.solve(s))
            return result,calls,s.logs
    def test_no_recovery_when_file_exists(self):
        text,calls,logs=self.run_case(True)
        self.assertEqual(len(calls),1)
        self.assertIn("output/model.ifc: checked",text)
    def test_missing_generated_file_triggers_one_real_check_then_rescue(self):
        text,calls,logs=self.run_case(False)
        self.assertEqual(len(calls),2)
        self.assertIn(b"output/model.ifc: missing",calls[1]["stdin"])
        self.assertIn("output/model.ifc: checked",text)
        self.assertGreater(calls[0]["stop_before_sec"],calls[1]["stop_before_sec"])
    def test_short_deadline_does_not_loop(self):
        text,calls,logs=self.run_case(False,remaining=50)
        self.assertEqual(len(calls),1)
        self.assertIn("output/model.ifc: missing",text)
if __name__=="__main__":unittest.main()
