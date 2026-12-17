"""Strategy Lab draft API. Drafts live in their own file and never enter ``state.strategies``.

Only ``promote`` touches the live set, and it always writes disarmed. Nothing here places an order.
The job routes run a registered sim kind on a daemon thread and share the Monte Carlo's slot.
``/uploads`` takes multipart CSVs into a short-lived temp store (``web/uploads.py``) that a job
consumes; ``/data`` reports what the Data chip needs (history coverage, calibration summary, IB
state). ``/reports/{name}`` serves only an HTML file directly inside ``REPORT_OUTPUT_DIR`` (the
validation report, built from private fills and kept out of the repo); ``DELETE /calibration``
removes the stored fill calibration (idempotent).
"""
import asyncio
import re
from pathlib import Path
from typing import List

from fastapi import APIRouter, Body, File, Form, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from spx_trade_desk import resources
from spx_trade_desk.sim import fillcal, history, lab_jobs
from spx_trade_desk.strategy import lab_store
from spx_trade_desk.strategy.engine import mode_switch_error
from spx_trade_desk.strategy.models import Strategy
from spx_trade_desk.strategy.store import save_strategy
from spx_trade_desk.web import uploads
from spx_trade_desk.web.ws import _budget_error, _strategy_list_payload


_REPORT_NAME = re.compile(r"[A-Za-z0-9_.-]+\.html")


def _err(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": message})


def _row(name: str, draft: lab_store.Draft, drafts: dict) -> dict:
    s = draft.strategy
    children = lab_store._tree({n: d.strategy for n, d in drafts.items()}, name)[1:]
    return {"name": name, "parent_name": s.parent_name, "source": draft.source,
            "created": draft.created, "promoted": draft.promoted,
            "hash": lab_store.rules_hash(s, children), "strategy": s.to_dict()}


def _stored_runs(limit: int = 50) -> list:
    """The full stored runs, newest first: the summaries carry no ``strategy_hash`` or
    ``evaluate_on``, so the promote check loads each one."""
    runs = []
    for summary in lab_jobs.recent_runs(limit=limit):
        try:
            runs.append(lab_jobs.load_run(summary["run_id"]))
        except KeyError:
            continue
    return runs


def _promote_check(drafts: dict, name: str) -> dict:
    """The promote check for draft ``name``: its rules hash is computed over its whole tree
    (parent and child drafts, the same way the promote tree is built)."""
    tree = lab_store._tree({n: d.strategy for n, d in drafts.items()}, name)
    return lab_store.promote_check(lab_store.rules_hash(tree[0], tree[1:]), _stored_runs())


def make_router(get_state, get_ib, get_broadcast) -> APIRouter:
    router = APIRouter(prefix="/api/lab")

    @router.get("/drafts")
    def list_drafts():
        drafts = lab_store.load_drafts()
        return {"drafts": [_row(n, d, drafts) for n, d in drafts.items()]}

    @router.put("/drafts/{name}")
    def put_draft(name: str, body: dict = Body(...)):
        try:
            strat = Strategy.from_dict(body)
        except Exception as e:
            return _err(400, str(e))
        if strat.name != name:
            return _err(400, f"Strategy name '{strat.name}' does not match draft '{name}'.")
        drafts = lab_store.load_drafts()
        old = drafts.get(name)
        if old is not None:
            old.strategy = strat
        else:
            drafts[name] = lab_store.Draft(strategy=strat, created=lab_store._now())
        lab_store.save_drafts(None, drafts)
        return {"ok": True}

    @router.post("/drafts/new")
    def new_draft(body: dict = Body(default={})):
        drafts = lab_store.load_drafts()
        name = (body or {}).get("name")
        if name is not None and not isinstance(name, str):
            return _err(400, "name must be a string.")
        if name and name in drafts:
            return _err(409, f"A draft named '{name}' already exists.")
        d = lab_store.new_draft(drafts, name)
        lab_store.save_drafts(None, drafts)
        return {"name": d.strategy.name}

    @router.post("/drafts/copy")
    def copy_draft(body: dict = Body(...)):
        drafts = lab_store.load_drafts()
        live_name = (body or {}).get("live_name", "")
        if not isinstance(live_name, str):
            return _err(400, "live_name must be a string.")
        try:
            made = lab_store.copy_from_live(get_state().strategies, live_name, drafts)
        except KeyError:
            return _err(404, f"No live strategy named '{live_name}'.")
        lab_store.save_drafts(None, drafts)
        return {"names": [d.strategy.name for d in made]}

    @router.delete("/drafts/{name}")
    def delete_draft(name: str):
        drafts = lab_store.load_drafts()
        removed = lab_store.delete_draft(drafts, name)
        if removed:
            lab_store.save_drafts(None, drafts)
        return {"removed": removed}

    @router.get("/drafts/{name}/promote-check")
    def promote_check_route(name: str):
        drafts = lab_store.load_drafts()
        if name not in drafts:
            return _err(404, f"No draft named '{name}'.")
        return _promote_check(drafts, name)

    @router.post("/drafts/{name}/promote")
    async def promote_draft(name: str, body: dict = Body(default={})):
        state = get_state()
        body = body or {}
        on_clash = body.get("on_clash", "refuse")
        new_name = body.get("new_name")
        if not isinstance(on_clash, str):
            return _err(400, "on_clash must be a string.")
        if new_name is not None and not isinstance(new_name, str):
            return _err(400, "new_name must be a string.")
        drafts = lab_store.load_drafts()
        try:
            strategies = lab_store.promote(
                drafts, name, state.strategies, on_clash=on_clash, new_name=new_name)
        except lab_store.PromoteError as e:
            return _err(409, str(e))
        for s in strategies:
            err = (_budget_error(state, s.budget)
                   or mode_switch_error(state, state.strategies.get(s.name), s))
            if err:
                return _err(409, f"'{s.name}': {err}")
        check = _promote_check(drafts, name)
        if check["status"] == "warn" and body.get("acknowledged") is not True:
            return _err(409, check["message"])
        for s in strategies:
            save_strategy(None, s)
            state.strategies[s.name] = s
        drafts[name].promoted = strategies[0].name
        lab_store.save_drafts(None, drafts)
        fn = get_broadcast()
        if fn is not None:
            await fn(_strategy_list_payload(state))
        return {"promoted": [s.name for s in strategies]}

    # -- Uploads and data status -----------------------------------------------------------

    @router.post("/uploads")
    def upload_files(files: List[UploadFile] = File(...), purpose: str = Form(...)):
        try:
            upload_id, saved = uploads.store(files, purpose)
        except uploads.UploadTooLarge as e:
            return _err(413, str(e))
        except uploads.UploadError as e:
            return _err(400, str(e))
        return {"upload_id": upload_id, "files": saved}

    @router.get("/data")
    def lab_data():
        uploads.purge_expired()
        coverage = history.coverage()          # the store root is resolved on every call
        first, last = coverage["first"], coverage["last"]
        cal = fillcal.load_calibration()       # the calibration path is resolved on every call
        calibration = ({"present": True, **lab_jobs.calibration_summary(cal)}
                       if cal is not None else {"present": False})
        return {
            "history": {
                "days": coverage["days"], "usable": coverage["usable"],
                "missing": coverage["missing"],
                "first": first.isoformat() if first else None,
                "last": last.isoformat() if last else None,
                "excluded": [{"date": day.isoformat(), "reason": reason}
                             for day, reason in sorted(coverage["excluded"].items())],
                "series": {name: {"first": c["first"].isoformat() if c["first"] else None,
                                  "last": c["last"].isoformat() if c["last"] else None,
                                  "days": c["days"]}
                           for name, c in coverage["series"].items()},
            },
            "calibration": calibration,
            "ib_connected": lab_jobs.ib_connected(get_ib()),
        }

    @router.delete("/calibration")
    def delete_calibration():
        path = Path(fillcal.FILL_CALIBRATION_PATH)   # resolved at call time
        try:
            path.unlink()
            return {"removed": True}
        except FileNotFoundError:
            return {"removed": False}

    @router.get("/reports/{name}")
    def lab_report(name: str):
        if not _REPORT_NAME.fullmatch(name):
            return _err(404, "unknown report")
        out_dir = Path(resources.REPORT_OUTPUT_DIR).resolve()   # resolved at call time
        try:
            path = (out_dir / name).resolve()
        except OSError:
            return _err(404, "unknown report")
        # Only a regular file directly inside the output directory (no symlink escape).
        if path.parent != out_dir or not path.is_file():
            return _err(404, "unknown report")
        return FileResponse(path, media_type="text/html")

    # -- Jobs (heavy work runs on a daemon thread; one at a time, shared with the MC) -----

    @router.post("/jobs")
    async def start_lab_job(body: dict = Body(...)):
        uploads.purge_expired()
        try:
            return lab_jobs.start_job(
                body.get("kind"), body.get("params"), state=get_state(), ib=get_ib(),
                loop=asyncio.get_running_loop(), broadcast=get_broadcast())
        except ValueError as e:
            return _err(400, str(e))
        except RuntimeError as e:
            return _err(409, str(e))

    @router.get("/jobs/active")
    def active_job():
        return lab_jobs.active_job()          # JSON null when nothing is running

    @router.get("/jobs/{job_id}")
    def job_status(job_id: str):
        try:
            return lab_jobs.get_status(job_id)
        except KeyError:
            return _err(404, "unknown job")

    @router.get("/jobs/{job_id}/result")
    def job_result(job_id: str):
        try:
            status = lab_jobs.get_status(job_id)
            # A terminal state never changes, so reading the result after it is race-free.
            if status["state"] == "error":
                return _err(409, f"job failed: {status['message']}")
            if status["state"] == "cancelled":
                return _err(409, "job cancelled")
            if status["state"] != "done":
                return _err(409, "job not finished")
            return lab_jobs.get_result(job_id)
        except KeyError:
            return _err(404, "unknown job")

    @router.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: str):
        return {"cancelled": lab_jobs.cancel(job_id)}

    @router.get("/runs")
    def recent_runs():
        return {"runs": lab_jobs.recent_runs()}

    @router.get("/runs/{run_id}")
    def get_run(run_id: str):
        try:
            return lab_jobs.load_run(run_id)
        except KeyError:
            return _err(404, "unknown run")

    return router
