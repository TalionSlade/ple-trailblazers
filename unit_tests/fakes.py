"""Test doubles: a local-filesystem task container and sample file builders."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import struct
import zipfile
import zlib


def make_pdf() -> bytes:
  return (
      b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
      b"trailer\n<< /Root 1 0 R >>\nstartxref\n9\n%%EOF\n"
  )


def make_zip(members: dict[str, str]) -> bytes:
  buf = io.BytesIO()
  with zipfile.ZipFile(buf, "w") as zf:
    for name, body in members.items():
      zf.writestr(name, body)
  return buf.getvalue()


MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def make_xlsx(with_rows: bool = True) -> bytes:
  rows = '<row r="1"><c r="A1"><v>1</v></c></row>' if with_rows else ""
  return make_zip({
      "[Content_Types].xml": "<Types/>",
      "xl/workbook.xml": (
          f'<workbook xmlns="{MAIN}"><sheets><sheet name="S" sheetId="1"/>'
          "</sheets></workbook>"
      ),
      "xl/worksheets/sheet1.xml": (
          f'<worksheet xmlns="{MAIN}"><sheetData>{rows}</sheetData></worksheet>'
      ),
  })


def make_docx(text: str = "Hello") -> bytes:
  w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
  return make_zip({
      "[Content_Types].xml": "<Types/>",
      "word/document.xml": (
          f'<w:document xmlns:w="{w}"><w:body><w:p><w:r><w:t>{text}</w:t>'
          "</w:r></w:p></w:body></w:document>"
      ),
  })


def make_png() -> bytes:
  ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
  crc = struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))
  return (
      b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + crc
      + b"\x00\x00\x00\x00IEND\xaeB`\x82"
  )


class FakeSession:
  """A `taskbridge.Session` stand-in whose container is a local directory."""

  def __init__(self, workdir: str, instruction: str, time_left=None):
    self.workdir, self.instruction = workdir, instruction
    self.cancelled = asyncio.Event()
    self.logs: list[str] = []
    self.exec_calls = 0
    self.exec_error: Exception | None = None
    self.read_delay = 0.0
    self.read_overrides: dict[str, dict] = {}
    self.read_calls: list[str] = []
    self.exec_filter = None  # callable(output) -> output, to damage stat output
    self.path_prefix = None  # directory put first on PATH (a fake `stat`)
    self.usages: list[tuple] = []
    self._left = time_left

  def time_left(self):
    return self._left

  async def log(self, text: str) -> None:
    self.logs.append(text)

  async def usage(self, model: str, input_tokens: int = 0, output_tokens: int = 0, cache_read_tokens: int = 0):
    self.usages.append((model, input_tokens, output_tokens))

  async def exec(self, command: str, timeout_sec: int = 120) -> dict:
    self.exec_calls += 1
    if self.exec_error:
      raise self.exec_error
    reply = await run_bash(command, self.workdir, self.path_prefix)
    if self.exec_filter:
      reply["output"] = self.exec_filter(reply["output"])
    return reply

  async def read_result(self, path: str) -> dict:
    self.read_calls.append(path)
    if self.read_delay:
      await asyncio.sleep(self.read_delay)
    if path in self.read_overrides:
      return self.read_overrides[path]
    return read_local(path)


async def run_bash(command: str, cwd: str, path_prefix: str | None = None) -> dict:
  env = dict(os.environ)
  if path_prefix:
    env["PATH"] = path_prefix + os.pathsep + env["PATH"]
  proc = await asyncio.create_subprocess_exec(
      "bash", "-c", command, cwd=cwd, env=env,
      stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
  )
  out, _ = await proc.communicate()
  return {"ok": True, "exit_code": proc.returncode, "output": out.decode(),
          "truncated": False, "timed_out": False}


def read_local(path: str) -> dict:
  try:
    with open(path, "rb") as f:
      data = f.read()
  except OSError as exc:
    return {"ok": False, "error": str(exc)}
  return {"ok": True, "content_b64": base64.b64encode(data).decode(),
          "size": len(data), "truncated": False}


def put(workdir: str, name: str, data: bytes | str) -> str:
  """Writes a file under `workdir` and returns its absolute path."""
  path = os.path.join(workdir, name)
  os.makedirs(os.path.dirname(path), exist_ok=True)
  with open(path, "wb") as f:
    f.write(data if isinstance(data, bytes) else data.encode())
  return path


class FakeEvaluator:
  """A WebSocket stand-in for the evaluator, answering exec and read_file.

  Passed to `taskbridge._session(ws, handler)` so the real protocol code runs.
  """

  def __init__(self, task: dict, workdir: str, read_delay: float = 0.0):
    self.task, self.workdir, self.read_delay = task, workdir, read_delay
    self.sent: list[dict] = []
    self.inbox: asyncio.Queue = asyncio.Queue()
    self.on_read = None  # called with the request when a read_file arrives
    self._tasks: list[asyncio.Task] = []

  async def recv(self):
    return json.dumps(self.task)

  def __aiter__(self):
    return self

  async def __anext__(self):
    item = await self.inbox.get()
    if item is None:
      raise StopAsyncIteration
    return item

  async def send(self, frame: str) -> None:
    msg = json.loads(frame)
    self.sent.append(msg)
    if msg["type"] in ("exec", "read_file"):
      self._tasks.append(asyncio.ensure_future(self._answer(msg)))

  async def _answer(self, msg: dict) -> None:
    if msg["type"] == "exec":
      reply = await run_bash(msg["command"], self.workdir)
    else:
      if self.on_read:
        self.on_read(msg)
      await asyncio.sleep(self.read_delay)
      reply = read_local(msg["path"])
    await self.inbox.put(json.dumps({"type": "result", "id": msg["id"], **reply}))

  def types(self) -> list[str]:
    return [m["type"] for m in self.sent]
