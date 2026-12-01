"""Updating from the page (M22): the footer's "Check for updates" and "Update and restart".

The work is ``update.py``'s, as ``blunderbook update`` does it: a ``git fetch`` (the network
call, only when you press a button), a fast-forward, and a reinstall. The reinstall replaces
the running server's files, so it happens after the server stops: the update route asks
``serve`` to restart (``app.state.restart``), and ``serve`` reinstalls and starts again.
Nothing from the request reaches git or uv.
"""

from fastapi import APIRouter, HTTPException, Request

from blunderbook import __version__, ext, update

from .common import same_origin
from .jobs import Busy, ImportJobs
from .schemas import UpdateCheckOut, UpdateStartedOut, UpdateStateOut

NO_RESTART = "Restart blunderbook serve to update: run blunderbook update in a terminal."

router = APIRouter(prefix="/api", tags=["update"])


@router.get("/update")
def update_state(request: Request) -> UpdateStateOut:
    reason = update.availability()
    if reason is None and request.app.state.restart is None:
        reason = NO_RESTART
    return UpdateStateOut(
        version=__version__, boot=request.app.state.boot, reason=reason, windows=update.WINDOWS
    )


@router.post("/update/check")
def check_for_updates(request: Request) -> UpdateCheckOut:
    """Fetch, and list what's new. Changes nothing but git's copy of the upstream."""
    same_origin(request)
    try:
        pending = update.check(update.source())
        gone = update.gone()
    except update.UpdateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    titles = {name: e.title for name, e in request.app.state.extensions.items()}
    kept = [titles.get(i.name, i.name) for i in ext.installed() if i.name not in gone]
    return UpdateCheckOut(
        head=pending.head,
        upstream=pending.upstream,
        new=list(pending.new[: update.SHOWN]),
        more=max(0, len(pending.new) - update.SHOWN),
        extensions=kept,
        gone=gone,
    )


@router.post("/update", status_code=202)
def start_update(request: Request) -> UpdateStartedOut:
    """Fast-forward to the upstream, then restart ``serve``, which reinstalls."""
    same_origin(request)
    restart = request.app.state.restart
    if restart is None:
        raise HTTPException(status_code=503, detail=NO_RESTART)
    jobs: ImportJobs = request.app.state.jobs
    try:
        jobs.close()  # no import starts while the server goes down
    except Busy:
        raise HTTPException(
            status_code=409, detail="An import is running. Update when it's done."
        ) from None
    try:
        folder = update.source()
        update.program("uv")
        pending = update.check(folder)
        if pending.new:
            update.apply(folder)
    except update.UpdateError as exc:
        jobs.reopen()
        raise HTTPException(status_code=409, detail=str(exc)) from None
    restart(pending.upstream)
    return UpdateStartedOut(upstream=pending.upstream, windows=update.WINDOWS)
