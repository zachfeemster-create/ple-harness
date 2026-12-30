"""Lightweight output-contract checks for PLE.

Only the task's visible instruction drives candidate paths. Nothing reads
grader code, development artifacts, or task IDs. The check is read-only;
format checks are not substantive engineering or safety validation.
"""
from __future__ import annotations

import asyncio
import json
import posixpath
import re
import shlex

_SUFFIXES = "zip|ifc|pdf|docx|xlsx|pptx|csv|json|txt|md|py|dwg|dxf|png|jpg|jpeg|svg|html|xml|rvt|step|stp|stl|obj|tsv|yaml|yml"
# Capture explicit output/submission paths and no bare file names. Paths in
# absolute form must be beneath the provided workdir; relative paths must not
# traverse out. Treat candidates as hints, not a complete output contract.
_PATH = re.compile(r"(?<![\w./-])(?:/)?(?:[\w.\-]+/)+(?:[\w.\-]+)\.(?:" + _SUFFIXES + r")\b", re.I)
MAX_PATHS=32

def paths_from_instruction(instruction: str, workdir: str) -> list[str]:
    if not isinstance(instruction,str) or not isinstance(workdir,str):
        return []
    root=posixpath.normpath(workdir)
    result=[]
    for match in _PATH.finditer(instruction):
        path=match.group()
        if ".." in path.split("/") or "." in path.split("/"):
            continue
        if path.startswith("/"):
            if root=="/": relative=path[1:]
            elif path.startswith(root.rstrip("/")+"/"):relative=path[len(root.rstrip("/")+"/"):]
            else:continue
        else:relative=path
        # Deliverable folders are not always at the workdir root: tasks may
        # nest them (files/<project>/output/solution.py) with the workdir
        # set to an ancestor. Accept an output/submission/deliverables
        # segment anywhere in the relative path, but never an input tree.
        segments=relative.split("/")
        if "input" in segments or "inputs" in segments:
            continue
        if not any(s in ("output","submission","deliverables") for s in segments[:-1]):
            continue
        if relative not in result:
            result.append(relative)
        if len(result)>=MAX_PATHS:break
    return result

# Executed exclusively inside the task container, through the normal
# evaluator protocol. Bounded, read-only, stdlib only.
_REMOTE = r"""
import json, pathlib, sys, zipfile
root=pathlib.Path.cwd().resolve()
out={}
for name in json.loads(sys.argv[1]):
    try:
        p=(root/name).resolve()
        if not p.is_relative_to(root):
            out[name]='outside-workdir';continue
        if not p.exists():
            out[name]='missing';continue
        if not p.is_file():
            out[name]='not-file';continue
        if p.stat().st_size==0:
            out[name]='empty';continue
        ext=p.suffix.lower()
        if ext in ('.zip','.docx','.xlsx','.pptx'):
            try:
                with zipfile.ZipFile(p) as z:
                    infos=z.infolist()
                    # Bounded inspection; do not inflate unbounded archives.
                    if not infos or len(infos)>2000 or sum(x.file_size for x in infos)>256*1024*1024:
                        out[name]='unknown';continue
                    if z.testzip() is not None:
                        out[name]='invalid-archive';continue
                    if ext!='.zip':
                        marker={'.docx':'word/document.xml','.xlsx':'xl/workbook.xml','.pptx':'ppt/presentation.xml'}[ext]
                        if marker not in z.namelist():
                            out[name]='invalid-archive';continue
            except (OSError,RuntimeError,zipfile.BadZipFile,NotImplementedError):
                out[name]='invalid-archive';continue
        elif ext=='.ifc':
            with p.open('rb') as f:
                first=f.read(128).lstrip()
                f.seek(max(0,p.stat().st_size-1024))
                tail=f.read().strip()
            if not first.startswith(b'ISO-10303-21;') or not tail.endswith(b'END-ISO-10303-21;'):
                out[name]='invalid-ifc';continue
        elif ext=='.pdf':
            with p.open('rb') as f:
                first=f.read(8)
                f.seek(max(0,p.stat().st_size-4096))
                tail=f.read()
            if not first.startswith(b'%PDF-') or b'%%EOF' not in tail:
                out[name]='invalid-pdf';continue
        elif ext=='.json':
            if p.stat().st_size>16*1024*1024:
                out[name]='unknown';continue
            try:json.loads(p.read_text(encoding='utf-8'))
            except (ValueError,UnicodeError):out[name]='invalid-json';continue
        elif ext=='.py':
            if p.stat().st_size>2*1024*1024:
                out[name]='unknown';continue
            # Validate syntax in the task container's interpreter, without
            # importing, running, or writing bytecode for the deliverable.
            try:compile(p.read_bytes(),name,'exec')
            except (SyntaxError,ValueError,UnicodeError):out[name]='invalid-python';continue
        out[name]='checked'
    except (OSError,ValueError,RuntimeError):
        out[name]='unknown'
print(json.dumps(out))
"""

async def audit(session, paths: list[str]) -> dict[str,str]:
    paths=paths[:MAX_PATHS]
    if not paths:return {}
    command="python3 -c "+shlex.quote(_REMOTE)+" "+shlex.quote(json.dumps(paths))
    unknown=dict.fromkeys(paths,"unknown")
    try:
        res=await asyncio.wait_for(session.exec(command,timeout_sec=30),40)
        if res.get("exit_code")!=0 or res.get("timed_out"):return unknown
        output=res.get("output","")
        data=json.loads(output.strip().splitlines()[-1])
        if not isinstance(data,dict):return unknown
        allowed={"checked","missing","empty","not-file","invalid-archive","invalid-ifc","invalid-pdf","invalid-json","invalid-python","outside-workdir","unknown"}
        return {k:data.get(k) if data.get(k) in allowed else "unknown" for k in paths}
    except (Exception, asyncio.TimeoutError):
        return unknown

def should_recover(status:dict[str,str], interrupted:bool, remaining:float|None)->bool:
    # One bounded recovery pass at most, never spin on unavailable validation.
    if remaining is not None and remaining<180:return False
    return bool(interrupted or any(v not in ("checked","unknown","outside-workdir") for v in status.values()))

def audit_note(status:dict[str,str])->str:
    if not status:return ""
    return ("Independent file check (candidate paths from the visible task instruction; "
            "not engineering certification):\n"+ "\n".join(
                f"- {path}: {value}" for path,value in status.items()))
