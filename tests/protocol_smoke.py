"""Run the actual serve.py/Relay/WebSocket subprocess path at zero inference cost.
The stand-in Pi deliberately leaves a file missing on pass one; the second
pass writes a synthetic JSON deliverable. This is not a PLE dev-set run.
"""
import asyncio
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import websockets

ROOT=pathlib.Path(__file__).resolve().parents[1]
STUB='''#!/usr/bin/env python3
import sys,os,json,urllib.request
if "--list-models" in sys.argv:
    print("anthropic fake")
    sys.exit(0)
prompt=sys.stdin.read()
cmd="mkdir -p output; printf '# incomplete\\n' > output/script.py"
if "RECOVERY PASS:" in prompt and "output/result.json: missing" in prompt:
    cmd="mkdir -p output; printf '{\\\"ok\\\":true}\\n' > output/result.json"
body=json.dumps({"command":cmd,"timeout_sec":20}).encode()
with urllib.request.urlopen(urllib.request.Request(os.environ["TASK_RELAY_URL"]+"/exec",data=body,headers={"Content-Type":"application/json"}),timeout=25) as r:
    res=json.load(r)
assert res["exit_code"]==0
print(json.dumps({"type":"message_end","message":{"role":"assistant","stopReason":"stop","content":[{"type":"text","text":"Synthetic task attempt finished."}]}}),flush=True)
'''

async def smoke():
    with tempfile.TemporaryDirectory(prefix="ple-protocol-smoke-") as _d:
        root=pathlib.Path(_d);home=root/"home";home.mkdir()
        bind=root/"bin";bind.mkdir()
        pi=bind/"pi";pi.write_text(STUB);pi.chmod(0o755)
        work=root/"work";work.mkdir()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
        env={**os.environ,"PATH":str(bind)+":"+os.environ["PATH"],
             "HOME":str(home),"PORT":str(port),"MODEL_NAME":"fake",
             "ANTHROPIC_BASE_URL":"http://127.0.0.1:1",
             "ANTHROPIC_API_KEY":"non-secret-test-placeholder",
             "NO_PROXY":"127.0.0.1,localhost"}
        proc=await asyncio.create_subprocess_exec(sys.executable,str(ROOT/"serve.py"),
             env=env,cwd=str(ROOT),stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        try:
            line=await asyncio.wait_for(proc.stdout.readline(),15)
            assert b"listening" in line, line
            async with websockets.connect(f"ws://127.0.0.1:{port}",proxy=None) as ws:
                await ws.send(json.dumps({"type":"task","instruction":"Write `output/result.json` with a JSON result.","workdir":str(work),"limits":{"agent_timeout_sec":600},"mcp_servers":[]}))
                logs=[];execs=0
                while True:
                    m=json.loads(await asyncio.wait_for(ws.recv(),60))
                    if m["type"]=="exec":
                        execs+=1
                        p=subprocess.run(m["command"],shell=True,cwd=work,capture_output=True,text=True,timeout=40)
                        await ws.send(json.dumps({"type":"result","id":m["id"],"ok":True,"exit_code":p.returncode,"output":p.stdout+p.stderr,"timed_out":False,"truncated":False}))
                    elif m["type"]=="log":logs.append(m.get("text",""))
                    elif m["type"]=="done":
                        assert "output/result.json: checked" in m["final_message"],m
                        assert json.loads((work/"output/result.json").read_text())=={"ok":True}
                        assert len([x for x in logs if "One bounded recovery pass" in x])==1
                        assert execs==4,execs
                        print("PASS: actual serve.py, websocket, relay, subprocess, gate and one recovery; 4 task commands, 0 inference calls")
                        break
                    elif m["type"]=="error":raise RuntimeError(m)
        finally:
            proc.terminate()
            await asyncio.wait_for(proc.wait(),10)

if __name__=="__main__":asyncio.run(smoke())
