"""REST API: applications send activities, start an extraction and read the OCEL 2.0 log.

    DYNOCEL_API_KEYS="shop:<secret>:orders" dynocel serve --specs . --state output

Every `*.yaml` in --specs is one mapping, addressed by its `mapping` name. Commands that read the source
run as a separate `dynocel` process: same behaviour as the command line, and a failing or very large
extraction cannot take the service down. Run a single server process per state folder.
"""
from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Union

from . import activities, engine, review, trace

try:
    from fastapi import Depends, FastAPI, HTTPException, Query, Request
    from fastapi import Path as InPath
    from fastapi.responses import FileResponse, JSONResponse
    from fastapi.security import APIKeyHeader
    from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
except ImportError as e:
    raise engine.SpecError('serve needs FastAPI: pip install "dynocel[server]"') from e

log = logging.getLogger("uvicorn.error")
KEYS_ENV = "DYNOCEL_API_KEYS"
MAX_BODY = 5 * 1024 * 1024
MAX_BATCH = 1000
TIMEOUT = int(os.environ.get("DYNOCEL_TIMEOUT", "300"))
NAME = r"^[A-Za-z0-9_-]{1,64}$"
PID = r"^[0-9a-f]{10}$"


# ---- API keys ----------------------------------------------------------------
@dataclass(frozen=True)
class Key:
    name: str
    secret: str
    mappings: frozenset      # {"*"} = all

    def allows(self, mapping: str) -> bool:
        return "*" in self.mappings or mapping in self.mappings


def parse_keys(text: str) -> List[Key]:
    """`name:secret:mapping,mapping` entries separated by `;`. `*` = every mapping."""
    keys = []
    for i, entry in enumerate(filter(None, (e.strip() for e in text.split(";"))), 1):
        parts = [p.strip() for p in entry.split(":")]
        # never put the entry itself in the message: it contains the secret
        if len(parts) != 3 or not all(parts):
            raise engine.SpecError(f"{KEYS_ENV}: entry {i} must look like name:secret:mapping,mapping")
        if len(parts[1]) < 16:
            raise engine.SpecError(f"{KEYS_ENV}: the secret of entry {i} is shorter than 16 characters")
        keys.append(Key(parts[0], parts[1], frozenset(m.strip() for m in parts[2].split(","))))
    if not keys:
        raise engine.SpecError(f"{KEYS_ENV} is not set, for example: shop:<at least 16 random characters>:orders")
    return keys


# ---- request bodies ----------------------------------------------------------
class Activity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: str = Field(description="Activity type listed in the spec", examples=["ticket.created"])
    occurred_at: AwareDatetime = Field(description="When it happened, with a time zone")
    data: Dict[str, Any] = Field(description="The objects involved and other fields")
    actor: Optional[Union[int, str]] = Field(None, description="Who did it")
    id: Optional[str] = Field(None, min_length=1, max_length=200,
                              description="Unique ID; sending the same ID again has no effect")


class Extract(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant: Optional[str] = Field(None, pattern=NAME)
    pull: bool = Field(False, description="Store row versions first; only for mappings with `history`")


class Approve(BaseModel):
    reviewer: str = Field(min_length=1, max_length=200)


class Reject(Approve):
    reason: str = Field(min_length=1, max_length=2000)


# ---- app ---------------------------------------------------------------------
def find_specs(folder: Path) -> Dict[str, Path]:
    """{mapping name: file}. An invalid spec stops the server, so mistakes show up at start."""
    found: Dict[str, Path] = {}
    for p in sorted([*folder.glob("*.yaml"), *folder.glob("*.yml")]):
        if ".approved." in p.name or p.name.startswith(("compose.", "docker-compose.")):
            continue
        try:
            name = str(engine.load_spec(p)["mapping"])
        except engine.SpecError as e:
            raise engine.SpecError(f"{p.name}: {e}") from e
        if not re.match(NAME, name):
            raise engine.SpecError(f"{p.name}: mapping '{name}' may only contain letters, digits, '_' and '-'")
        if name in found:
            raise engine.SpecError(f"{p.name}: mapping '{name}' is already used by {found[name].name}")
        found[name] = p
    if not found:
        raise engine.SpecError(f"no *.yaml spec found in {folder}")
    return found


def create_app(specs: Path, state: Path, keys: List[Key], dotenv=None, demo: bool = False) -> FastAPI:
    found = find_specs(Path(specs))
    locks = {m: threading.Lock() for m in found}
    header = APIKeyHeader(name="X-API-Key", auto_error=False)
    app = FastAPI(title="Dynocel", version=version("dynocel"),
                  description="Turns application activities and database rows into OCEL 2.0 event logs.")

    @app.middleware("http")
    async def limit_body(request: Request, call_next):
        size = request.headers.get("content-length")
        if size is None and "transfer-encoding" in request.headers:
            return JSONResponse({"detail": "Content-Length is required"}, 411)
        if int(size or 0) > MAX_BODY:
            return JSONResponse({"detail": f"the body is larger than {MAX_BODY} bytes"}, 413)
        return await call_next(request)

    @app.exception_handler(engine.SpecError)
    async def broken_spec(_request: Request, e: engine.SpecError):      # edited while the server runs
        return JSONResponse({"detail": str(e)}, 500)

    def caller(secret: Optional[str] = Depends(header)) -> Key:
        given = (secret or "").encode()
        match = [k for k in keys if hmac.compare_digest(k.secret.encode(), given)]
        if not match:
            raise HTTPException(401, "missing or unknown X-API-Key")
        return match[0]

    def opened(mapping: str, key: Key = Depends(caller)) -> review.State:
        if mapping not in found or not key.allows(mapping):
            raise HTTPException(404, f"unknown mapping: {mapping}")
        return review.State(found[mapping], state, demo)

    @contextmanager
    def exclusive(st: review.State):
        lock = next(locks[m] for m, p in found.items() if p.resolve() == st.spec)
        if not lock.acquire(timeout=30):
            raise HTTPException(409, "another operation on this mapping is still running")
        try:
            yield
        finally:
            lock.release()

    def cli(st: review.State, *args: str) -> str:
        cmd = [sys.executable, "-m", "dynocel", *args, f"--spec={st.spec}", f"--state={Path(state).resolve()}"]
        cmd += ["--demo"] if demo else [f"--dotenv={dotenv}"] if dotenv else []
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=TIMEOUT, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        except subprocess.TimeoutExpired as e:
            raise HTTPException(504, f"not finished within {TIMEOUT} seconds") from e
        if p.returncode in (2, 3):      # wrong input or no connection / rules or data do not fit
            raise HTTPException({2: 502, 3: 422}[p.returncode], p.stderr.strip().removeprefix("[dynocel] ").removeprefix("ERROR: "))
        if p.returncode:
            log.error("dynocel %s failed (exit %s):\n%s", args[0], p.returncode, p.stderr)
            raise HTTPException(500, "the operation failed; see the server log")
        return p.stdout

    def cli_json(st: review.State, *args: str) -> dict:
        res = json.loads(cli(st, *args).strip().splitlines()[-1])
        if "error" in res:
            raise HTTPException(409, res["error"])
        return res

    def result(st: review.State, tenant: Optional[str], name: str) -> Path:
        path = st.dir / "logs" / (f"tenant_{tenant}" if tenant else "all") / name
        if not path.exists():
            raise HTTPException(404, "no log yet for this mapping and tenant; call extract first")
        return path

    @app.get("/health", tags=["service"])
    def health():
        return {"status": "ok", "version": app.version}

    @app.get("/api/v1/mappings", tags=["mappings"])
    def mappings(key: Key = Depends(caller)):
        out = []
        for name, path in found.items():
            if key.allows(name):
                st = review.State(path, state, demo)
                spec = review.load_active_spec(st)
                types = spec.get("source", {}).get("activities")
                out.append({"mapping": name, "version": spec["version"], "activities": types,
                            "source": "demo" if demo else "activities" if types else "database",
                            "object_types": list(spec["objects"]), "event_types": list(spec["events"]),
                            "pending_proposals": st.pending_count()})
        return out

    @app.post("/api/v1/mappings/{mapping}/activities", tags=["activities"])
    def send_activities(body: Union[Activity, List[Activity]], st: review.State = Depends(opened)):
        """Send one activity or a list of them. A list is stored completely or not at all."""
        types = review.load_active_spec(st).get("source", {}).get("activities")
        if not types or demo:
            raise HTTPException(409, "the server runs with --demo" if demo else
                                "this mapping reads a database; it has no source.activities")
        items = body if isinstance(body, list) else [body]
        if len(items) > MAX_BATCH:
            raise HTTPException(413, f"at most {MAX_BATCH} activities per request")
        try:
            return activities.store(types, st.activities, [a.model_dump() for a in items])
        except activities.InvalidActivity as e:
            raise HTTPException(422, str(e)) from e
        except activities.ActivityConflict as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/api/v1/mappings/{mapping}/extract", tags=["log"])
    def extract(body: Extract = Extract(), st: review.State = Depends(opened)):
        """Build the log from the current data and return its summary. The previous log stays when this fails."""
        # shortcut: the caller waits for the result, switch to a job + polling when extractions take minutes
        if body.pull and not review.load_active_spec(st).get("history"):
            raise HTTPException(422, "pull needs a `history` section in the spec")
        target = st.dir / "logs" / (f"tenant_{body.tenant}" if body.tenant else "all")
        target.mkdir(parents=True, exist_ok=True)
        args = ([f"--tenant={body.tenant}"] if body.tenant else []) + (["--pull"] if body.pull else [])
        with exclusive(st), tempfile.TemporaryDirectory(dir=target) as tmp:
            cli(st, "run", f"--sqlite={tmp}/log.sqlite", f"--json={tmp}/log.json", f"--summary={tmp}/summary.json", *args)
            made = Path(tmp, "summary.json")
            summary = json.loads(made.read_text(encoding="utf-8"))
            del summary["sqlite"], summary["json"]      # paths on the server
            made.write_text(json.dumps(summary, indent=1), encoding="utf-8")
            for name in ("log.sqlite", "log.json", "summary.json"):
                os.replace(Path(tmp, name), target / name)
        return summary

    @app.get("/api/v1/mappings/{mapping}/summary", tags=["log"])
    def summary(tenant: Optional[str] = Query(None, pattern=NAME), st: review.State = Depends(opened)):
        return json.loads(result(st, tenant, "summary.json").read_text(encoding="utf-8"))

    @app.get("/api/v1/mappings/{mapping}/log", tags=["log"], response_class=FileResponse)
    def download(mapping: str, format: Literal["sqlite", "json"] = "sqlite",
                 tenant: Optional[str] = Query(None, pattern=NAME), st: review.State = Depends(opened)):
        """Download the OCEL 2.0 log."""
        return FileResponse(result(st, tenant, f"log.{format}"), filename=f"{mapping}.{format}",
                            media_type="application/json" if format == "json" else "application/vnd.sqlite3")

    @app.get("/api/v1/mappings/{mapping}/trace", tags=["log"])
    def trace_one(oid: Optional[str] = None, prefer: str = "", tenant: Optional[str] = Query(None, pattern=NAME),
                  st: review.State = Depends(opened)):
        """Events of one object, for example `ticket_1`. `prefer`: object types to list first, comma separated."""
        res = trace.trace_object(result(st, tenant, "log.sqlite"), oid, tuple(filter(None, prefer.split(","))))
        if "error" in res:
            raise HTTPException(404, res["error"])
        return res

    @app.get("/api/v1/mappings/{mapping}/schema-check", tags=["schema changes"])
    def schema_check(st: review.State = Depends(opened)):
        """Compare the source with the baseline. The first call saves the baseline."""
        with exclusive(st):
            return cli_json(st, "check", "--json")

    @app.post("/api/v1/mappings/{mapping}/schema-baseline", tags=["schema changes"])
    def schema_baseline(st: review.State = Depends(opened)):
        with exclusive(st):
            return cli_json(st, "check", "--save", "--json")

    @app.get("/api/v1/mappings/{mapping}/proposals", tags=["schema changes"])
    def proposals(st: review.State = Depends(opened)):
        return review.cmd_list(st)

    @app.post("/api/v1/mappings/{mapping}/proposals/detect", tags=["schema changes"])
    def detect(st: review.State = Depends(opened)):
        with exclusive(st):
            return cli_json(st, "review", "propose")

    @app.post("/api/v1/mappings/{mapping}/proposals/{pid}/approve", tags=["schema changes"])
    def approve(body: Approve, pid: str = InPath(pattern=PID), st: review.State = Depends(opened)):
        with exclusive(st):
            return cli_json(st, "review", "approve", pid, f"--reviewer={body.reviewer}")

    @app.post("/api/v1/mappings/{mapping}/proposals/{pid}/reject", tags=["schema changes"])
    def reject(body: Reject, pid: str = InPath(pattern=PID), st: review.State = Depends(opened)):
        with exclusive(st):
            return cli_json(st, "review", "reject", pid, f"--reviewer={body.reviewer}",
                            f"--reason={body.reason}")

    return app


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="dynocel serve", description="REST API for applications")
    ap.add_argument("--specs", default=".", help="folder with the YAML specs (default: current folder)")
    ap.add_argument("--state", default="output", help="folder for activities, logs and review state (default ./output)")
    ap.add_argument("--dotenv", help=".env file with the database URLs")
    ap.add_argument("--demo", action="store_true", help="use source.demo of every spec")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args(argv)
    import uvicorn
    app = create_app(Path(a.specs), Path(a.state), parse_keys(os.environ.get(KEYS_ENV, "")), a.dotenv, a.demo)
    uvicorn.run(app, host=a.host, port=a.port)
    return 0
