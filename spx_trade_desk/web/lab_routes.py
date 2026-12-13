"""Strategy Lab draft API. Drafts live in their own file and never enter ``state.strategies``.

Only ``promote`` touches the live set, and it always writes disarmed. Nothing here places an order.
"""
from typing import Optional

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse

from spx_trade_desk.strategy import lab_store
from spx_trade_desk.strategy.models import Strategy
from spx_trade_desk.strategy.store import save_strategy
from spx_trade_desk.web.ws import _budget_error, _strategy_list_payload


def _err(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": message})


def _row(name: str, draft: lab_store.Draft, drafts: dict) -> dict:
    s = draft.strategy
    children = lab_store._tree({n: d.strategy for n, d in drafts.items()}, name)[1:]
    return {"name": name, "parent_name": s.parent_name, "source": draft.source,
            "created": draft.created, "promoted": draft.promoted,
            "hash": lab_store.rules_hash(s, children), "strategy": s.to_dict()}


def make_router(get_state, get_ib) -> APIRouter:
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
        d = lab_store.new_draft(drafts, (body or {}).get("name"))
        lab_store.save_drafts(None, drafts)
        return {"name": d.strategy.name}

    @router.post("/drafts/copy")
    def copy_draft(body: dict = Body(...)):
        drafts = lab_store.load_drafts()
        live_name = body.get("live_name", "")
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

    @router.post("/drafts/{name}/promote")
    async def promote_draft(name: str, body: dict = Body(default={})):
        state = get_state()
        body = body or {}
        drafts = lab_store.load_drafts()
        try:
            strategies = lab_store.promote(
                drafts, name, state.strategies,
                on_clash=body.get("on_clash", "refuse"), new_name=body.get("new_name"))
        except lab_store.PromoteError as e:
            return _err(409, str(e))
        for s in strategies:
            err = _budget_error(state, s.budget)
            if err:
                return _err(409, f"'{s.name}': {err}")
        for s in strategies:
            save_strategy(None, s)
            state.strategies[s.name] = s
        drafts[name].promoted = strategies[0].name
        lab_store.save_drafts(None, drafts)
        from spx_trade_desk import server   # late: server imports this module
        fn: Optional[object] = server.broadcast_fn
        if fn is not None:
            await fn(_strategy_list_payload(state))
        return {"promoted": [s.name for s in strategies]}

    return router
