# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Pi coding agent harness (`@earendil-works/pi-coding-agent`).

Runs one headless Pi session per task. Pi runs in the serve container while the
task's files live in the task container. `task-tools.ts` replaces Pi's built-in
`read`, `write`, `edit`, and `bash` tools with versions that operate on the task
container through `taskbridge.Relay`, and the task's MCP servers are proxied
through the same relay. Pi's agent loop handles model calls, tool execution,
retries, and conversation compaction, returning its last response as the final
message.

The model is configured from the environment variables set by the evaluator in
`models.json` for each task. Claude and Gemini models use their native APIs
under Pi's built-in provider names (`anthropic` and `google`) so Pi's catalog
supplies their limits, thinking support, and image input capabilities. Any other
model uses the OpenAI-compatible `MODEL_BASE_URL` and `MODEL_API_KEY` under a
custom `model` provider with `UNKNOWN_MODEL` limits.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
from typing import Any

import taskbridge
import output_gate

HERE = pathlib.Path(__file__).resolve().parent
# npm ci, from package-lock.json
PI = shutil.which("pi") or str(HERE / "node_modules" / ".bin" / "pi")
# pi's --thinking level: off, minimal, low, medium, high, xhigh or max
THINKING = "max"
# stop pi this long before the deadline (less on short tasks) so its answer
# arrives
STOP_BEFORE_SEC = 90
RECOVERY_RESERVE_SEC = 900
CATALOG_TIMEOUT_SEC = 30
# Request features the Google Cloud route for Claude refuses. pi leaves them
# out, and the Anthropic API works without them too.
COMPAT = {
    "supportsStrictTools": False,
    "supportsMidConvoEffort": False,
    "supportsMidConvoSystemMessages": False,
    "supportsMidConvoToolChanges": False,
}
# A model pi's catalog does not know gets these limits; tune them for yours.
UNKNOWN_MODEL = {"input": ["text"], "contextWindow": 128000, "maxTokens": 16384}
NOTE = (
    "You are an execution agent for an offline, graded engineering task. Your tools operate on the task container at {workdir}. "
    "The primary outcome is the exact requested deliverable files, not a description of a solution. "
    "PHASE 1 — READ AND PLAN: Read the complete task instruction; inspect the supplied files and available task MCP tools. Identify every mandatory deliverable, exact destination, format and acceptance test. "
    "PHASE 2 — PRODUCE EARLY: Create an initial valid deliverable at the required path before spending the run on optional research or refinements. If the task asks for submission.zip, actually create the ZIP. If the task asks for an IFC, PDF or other generated output, run the generator and save the generated file; a script alone is not a substitute unless the instructions explicitly say so. "
    "PHASE 3 — VERIFY AND IMPROVE: Check calculations, units, assumptions, referenced drawings and constraints. Use actual input data and run available validators or tests. If a generator script is itself the deliverable, execute it with the specified interface and verify its generated result and independent constraints; do not assume a locally generated file is the graded artifact. For tasks involving connected apps, prefer the supplied MCP tools and verified accessible records over guessing API credentials or chasing unrelated resources. Make incremental improvements while preserving the required deliverables. "
    "PHASE 4 — CLOSE: Before the task ends, check that EACH required path exists, is nonempty, has the required type and is readable. For ZIPs, test the archive and inspect its entries; for generated models, confirm the actual generated file exists. Re-read the task's output contract. Reserve time for these checks and a concise final answer naming files and what was verified. "
    "Treat safety, applicable standards, feasibility and other hard requirements as gates. Resolve conflicting requirements against the supplied project record; never certify an unverified design. Improve efficiency or cost only while preserving hard constraints. Use known dimensions and units, retain unresolved uncertainty explicitly. "
    "If blocked, produce the best honest partial deliverable instead of using the entire remaining run on investigation. Never claim a file or check succeeded without verifying it. Do not ask the participant routine clarification questions. "
)


def provider() -> tuple[str, dict[str, Any]]:
  """Returns the Pi provider name and its `models.json` entry.

  Returns:
    A tuple of `(provider_name, provider_config)`.
  """
  if os.environ.get("ANTHROPIC_BASE_URL"):
    return "anthropic", {
        "baseUrl": os.environ["ANTHROPIC_BASE_URL"],
        "api": "anthropic-messages",
        "apiKey": "$ANTHROPIC_API_KEY",
        "compat": COMPAT,
    }
  if os.environ.get("GOOGLE_GEMINI_BASE_URL"):
    return "google", {
        "baseUrl": os.environ["GOOGLE_GEMINI_BASE_URL"] + "/v1beta",
        "api": "google-generative-ai",
        "apiKey": "$GEMINI_API_KEY",
    }
  return "model", {
      "baseUrl": os.environ["MODEL_BASE_URL"],
      "api": "openai-completions",
      "apiKey": "$MODEL_API_KEY",
  }


def in_catalog(name: str, model: str, env: dict[str, str]) -> bool:
  """Checks whether Pi's built-in model catalog recognizes `model`.

  If the probe hangs beyond `CATALOG_TIMEOUT_SEC` or fails, returns `False` so
  the model is configured explicitly with `UNKNOWN_MODEL` limits.

  Args:
    name: Provider name (`anthropic`, `google`, or `model`).
    model: Model identifier string.
    env: Subprocess environment variables for the Pi CLI probe.

  Returns:
    `True` if `(name, model)` appears in `pi --list-models`, else `False`.
  """
  try:
    out = subprocess.run(
        [PI, "--offline", "--list-models", model],
        env=env,
        capture_output=True,
        text=True,
        timeout=CATALOG_TIMEOUT_SEC,
        check=False,
    ).stdout
  except (subprocess.TimeoutExpired, OSError):
    return False
  return any(line.split()[:2] == [name, model] for line in out.splitlines())


def configure(
    agent_dir: pathlib.Path,
    relay: taskbridge.Relay,
    session: taskbridge.Session,
    env: dict[str, str],
) -> tuple[str, str]:
  """Writes Pi's model, settings, and MCP configuration files for a task.

  Args:
    agent_dir: Directory where Pi reads its configuration files.
    relay: Local HTTP relay for the task container and its MCP servers.
    session: Active task session.
    env: Environment dictionary passed to Pi subprocesses.

  Returns:
    A tuple of `(provider_name, model_name)`.
  """
  model = os.environ["MODEL_NAME"]
  name, config = provider()
  models = agent_dir / "models.json"
  # `pi --list-models` reads the provider here
  models.write_text(json.dumps({"providers": {name: config}}))
  if not in_catalog(name, model, env):
    config["models"] = [{"id": model, "name": model, **UNKNOWN_MODEL}]
    models.write_text(json.dumps({"providers": {name: config}}))
  settings = {
      "defaultProjectTrust": "never",
      "quietStartup": True,
      "cacheWarming": "off",
      "httpIdleTimeoutMs": 3600000,
      "retry": {"maxRetries": 6, "maxAgentDelayMs": 60000},
  }
  (agent_dir / "settings.json").write_text(json.dumps(settings))
  servers = {
      s["name"]: {"url": relay.mcp_url(s["name"]), "timeout": 300}
      for s in session.mcp_servers
  }
  (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": servers}))
  return name, model


class Run:
  """Tracks JSON stream events from a single Pi subprocess run."""

  def __init__(self, session: taskbridge.Session, model: str):
    self.session, self.model, self.replies = session, model, 0
    self.last_reason = None
    self.text_replies = 0

  async def on_event(self, event: dict[str, Any]) -> None:
    """Processes a parsed JSON event from Pi, updating final message and usage.

    Args:
      event: Decoded JSON event dictionary from Pi's stdout stream.
    """
    kind, message = event.get("type"), event.get("message") or {}
    if kind == "message_end" and message.get("role") == "assistant":
      self.replies += 1
      self.last_reason = message.get("stopReason")
      text = "\n".join(
          b.get("text", "")
          for b in message.get("content") or []
          if b.get("type") == "text"
      )
      if text.strip():
        self.text_replies += 1
        self.session.final_message = text.strip()
      if message.get("stopReason") == "error":
        await self.session.log(
            f"pi: model error: {message.get('errorMessage')}"
        )
      # input_tokens counts cached prompt tokens too
      u = message.get("usage") or {}
      await self.session.usage(
          self.model,
          input_tokens=u.get("input", 0)
          + u.get("cacheRead", 0)
          + u.get("cacheWrite", 0),
          output_tokens=u.get("output", 0),
          cache_read_tokens=u.get("cacheRead", 0),
      )
    elif kind == "tool_execution_start":
      await self.session.log(
          f"pi: {event.get('toolName')} {json.dumps(event.get('args'))[:300]}"
      )
    elif kind in ("auto_retry_start", "compaction_start"):
      await self.session.log(f"pi: {kind} {json.dumps(event)[:300]}")

  async def on_line(self, line: bytes) -> None:
    """Parses a raw stdout line from Pi as JSON and forwards it to `on_event`.

    Args:
      line: Raw line bytes emitted by Pi.
    """
    try:
      event = json.loads(line)
    except ValueError:
      return
    if isinstance(event, dict):
      await self.on_event(event)


async def solve(session: taskbridge.Session) -> str:
  """Runs Pi on a single task and returns the final response.

  Creates an isolated temporary agent home, configures tools and MCP servers to
  communicate through `taskbridge.Relay`, and feeds the task instruction on
  standard input.

  Args:
    session: Active task session.

  Returns:
    The final message produced by Pi.

  Raises:
    RuntimeError: If Pi exits before the model produces any assistant reply.
  """
  with tempfile.TemporaryDirectory(
      prefix="pi-",
      dir=os.environ.get("HOME") or None,
      ignore_cleanup_errors=True,
  ) as scratch:
    agent_dir, work = (
        pathlib.Path(scratch) / "agent",
        pathlib.Path(scratch) / "work",
    )
    agent_dir.mkdir()
    work.mkdir()
    async with taskbridge.Relay(session) as relay:
      env = relay.env()
      env.update(
          PI_CODING_AGENT_DIR=str(agent_dir),
          PI_OFFLINE="1",
          PI_SKIP_VERSION_CHECK="1",
          PI_TELEMETRY="0",
          NODE_NO_WARNINGS="1",
          TASK_WORKDIR=session.workdir,
      )
      name, model = await asyncio.to_thread(
          configure, agent_dir, relay, session, env
      )
      argv = [
          PI,
          "--print",
          "--mode",
          "json",
          "--no-session",
          "-nc",
          "-ns",
          "-np",
          "-na",
          "-e",
          str(HERE / "task-tools.ts"),
          "--provider",
          name,
          "--model",
          model,
          "--thinking",
          THINKING,
          "--append-system-prompt",
          NOTE.format(workdir=session.workdir),
      ]
      candidates = output_gate.paths_from_instruction(session.instruction, session.workdir)
      run = Run(session, model)
      # Preserve a bounded late-stage budget; the runner shrinks reserve for
      # short tasks. A successful first pass incurs no extra model request.
      done = await taskbridge.run_process(
          argv,
          session,
          env=env,
          cwd=str(work),
          on_line=run.on_line,
          stdin=session.instruction.encode(),
          stop_before_sec=RECOVERY_RESERVE_SEC,
          log_prefix="pi: ",
      )
      status = dict.fromkeys(candidates,"unknown")
      left = session.time_left()
      if not session.cancelled.is_set() and (left is None or left > 45):
        status = await output_gate.audit(session, candidates)
      incomplete = bool(done.stopped or done.code != 0 or not run.replies
                        or run.last_reason in ("toolUse","toolCalls","error","length"))
      recovery_no_answer = False
      if not session.cancelled.is_set() and output_gate.should_recover(
          status, incomplete, session.time_left()):
        # Restart using the original instruction and observed output status
        # only, never the grader or historical dev artifacts. The existing
        # task workdir remains intact. Failure to confirm is not success.
        report = output_gate.audit_note(status) or "No explicit file paths were identified; re-read all deliverables and application actions."
        await session.log("One bounded recovery pass: " + report[:1500])
        recovery_prompt = (
            session.instruction + "\n\nRECOVERY PASS: The initial attempt may be incomplete.\n"
            + report + "\nInspect your existing files and actual application state first. "
            "Do not invent completion or replace a valid output unnecessarily. "
            "Finish actual required artifacts/actions, verify the exact paths and formats, "
            "and honestly report unresolved constraints. If the task requests a generated model, produce it; if it grades the generator, verify the generator runs and produces the required model. "
            "Prioritize completing the requested work within the remaining time."
        )
        text_before_recovery = run.text_replies
        done = await taskbridge.run_process(
            argv, session, env=env, cwd=str(work), on_line=run.on_line,
            stdin=recovery_prompt.encode(), stop_before_sec=STOP_BEFORE_SEC,
            log_prefix="pi-recovery: ",
        )
        recovery_no_answer = run.text_replies == text_before_recovery
        left=session.time_left()
        if not session.cancelled.is_set() and (left is None or left>45):
          status=await output_gate.audit(session,candidates)
        else:
          status=dict.fromkeys(candidates,"unknown")
      if not run.replies:
        raise RuntimeError(f"pi exited with {done.code} before the model answered: {done.stderr[-2000:]}")
      result=session.final_message or "(pi stopped without a final message)"
      if recovery_no_answer:
        result = "Recovery did not produce a fresh assistant answer. Treat the earlier completion claim as unverified."
      if done.stopped or done.code != 0:
        result += "\nRun ended before normal completion; the output may be partial."
      report=output_gate.audit_note(status)
      if report:
        result += "\n\n" + report
      return result
