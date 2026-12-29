"""Offline tests of the generic deliverable gate; no model calls or grader access."""
import asyncio
import pathlib
import subprocess
import tempfile
import unittest
import zipfile
import json
import output_gate as gate

class _Session:
    def __init__(self, root):
        self.workdir = root
    async def exec(self, command, timeout_sec=120):
        p = subprocess.run(command, shell=True, cwd=self.workdir,
                           capture_output=True, text=True, timeout=timeout_sec)
        return {"exit_code":p.returncode,"output":p.stdout, "timed_out":False}

class OutputGateTests(unittest.TestCase):
    def test_absolute_and_relative_paths_dedup(self):
        text="Read input/task.pdf. Write final deliverable to `/app/a/output/submission.zip`. Save `output/submission.zip` and `output/model.ifc`."
        self.assertEqual(gate.paths_from_instruction(text, "/app/a"),
                         ["output/submission.zip","output/model.ifc"])
    def test_nested_output_segment(self):
        # Workdir may be an ancestor of the deliverable folder.
        text="Write `/app/files/proj/output/solution.py` and `files/proj/output/report.docx`. Read `files/proj/input/data.csv`."
        self.assertEqual(gate.paths_from_instruction(text, "/app"),
                         ["files/proj/output/solution.py","files/proj/output/report.docx"])
        text2="Save to `/filesystem/proj/output/submission.zip`."
        self.assertEqual(gate.paths_from_instruction(text2, "/filesystem"),
                         ["proj/output/submission.zip"])
    def test_no_input_or_traversal(self):
        text="Read `input/a.pdf` and `/etc/passwd`. Write `output/../../x.zip`; also see `/other/output/x.ifc`."
        self.assertEqual(gate.paths_from_instruction(text, "/app/a"),[])
    def test_empty_and_unknown(self):
        self.assertEqual(gate.paths_from_instruction("", "/app/a"),[])
        self.assertEqual(gate.paths_from_instruction("Use MCP to send the case memo", "/app/a"),[])
    def test_format_validation(self):
        with tempfile.TemporaryDirectory() as d:
            out=pathlib.Path(d)/"output";out.mkdir()
            (out/"fake.ifc").write_text("looks good")
            (out/"empty.pdf").touch()
            (out/"bad.zip").write_text("not zip")
            with zipfile.ZipFile(out/"good.zip","w") as z:z.writestr("file.txt","hello")
            (out/"valid.ifc").write_text("ISO-10303-21;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n")
            before={p.name:p.read_bytes() for p in out.iterdir()}
            res=asyncio.run(gate.audit(_Session(d),["output/fake.ifc","output/empty.pdf","output/bad.zip","output/good.zip","output/valid.ifc","output/missing.ifc"]))
            self.assertEqual(res["output/fake.ifc"],"invalid-ifc")
            self.assertEqual(res["output/empty.pdf"],"empty")
            self.assertEqual(res["output/bad.zip"],"invalid-archive")
            self.assertEqual(res["output/good.zip"],"checked")
            self.assertEqual(res["output/valid.ifc"],"checked")
            self.assertEqual(res["output/missing.ifc"],"missing")
            self.assertEqual(before,{p.name:p.read_bytes() for p in out.iterdir()})
    def test_path_escape_symlink(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as other:
            x=pathlib.Path(other)/"foreign.txt";x.write_text("private")
            p=pathlib.Path(d)/"output";p.mkdir();(p/"link.txt").symlink_to(x)
            res=asyncio.run(gate.audit(_Session(d),["output/link.txt"]))
            self.assertEqual(res["output/link.txt"],"outside-workdir")
    def test_recovery_is_bounded(self):
        self.assertFalse(gate.should_recover({"output/good.zip":"checked"},False,2000))
        self.assertTrue(gate.should_recover({"output/model.ifc":"missing"},False,2000))
        self.assertTrue(gate.should_recover({},True,2000))
        self.assertFalse(gate.should_recover({"output/missing":"missing"},True,30))
        self.assertFalse(gate.should_recover({"output/missing":"unknown"},False,5000))
    def test_final_status_only_reports_observed(self):
        msg=gate.audit_note({"output/model.ifc":"missing","output/notes.pdf":"checked","output/other.txt":"unknown"})
        self.assertIn("missing",msg)
        self.assertIn("unknown",msg)
        self.assertIn("not engineering certification",msg)
        self.assertNotIn("all deliverables passed",msg)
if __name__=="__main__": unittest.main()
