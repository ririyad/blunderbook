"""Stockfish wrapper and the two analysis passes (CLAUDE.md §7.6).

- :func:`probe` checks that a program is Stockfish and reads its version.
- :class:`Engine` is one running Stockfish process. Always use it as a context manager,
  so the process is closed even when analysis fails.
- :func:`score_positions` is pass 1: every position of a game, scored once.
- :func:`analyse_game` runs pass 1 and pass 2 (MultiPV 5 on flagged positions only) and
  returns the findings for one side.

Scores leave this module as :class:`Eval` from White's point of view.

Depth decides every judgment. Each search also has a safety limit (:data:`SEARCH_LIMIT_S`),
so one stuck search can't hang an import: a search cut short by it is an
:class:`EngineTimeout`, never a score (ROADMAP 21.10).
"""

import asyncio
import contextlib
import re
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Final, Protocol, Self

import chess
import chess.engine

from blunderbook.core import detect
from blunderbook.core.models import (
    Color,
    Eval,
    Finding,
    GameAnalysis,
    Judgment,
    ParsedGame,
    Ply,
    Thresholds,
)

MIN_STOCKFISH_MAJOR: Final = 17
MULTIPV: Final = 5  # pass 2 asks for the top 5 moves (ROADMAP 21.6)
# The analysis rules a game is judged by (§7.6 flags and answers, §7.7 suggestions). Bump it
# when they change: `blunderbook reanalyse` redoes games judged by an older version.
RULES_VERSION: Final = 1
SEARCH_LIMIT_S: Final = 120.0  # a safety limit per search; depth 16 takes well under 1 s

_VERSION: Final = re.compile(r"Stockfish (\d+)(?:\.(\d+))?\b")

Progress = Callable[[int, int], None]  # (positions done, total)


class EngineError(Exception):
    """The engine couldn't be started or used. The message is safe to show as is."""


class EngineTimeout(EngineError):
    """One search ran into the safety limit before reaching its depth. The engine is
    ready for the next one: restarted when it had stopped answering. ``where`` names the
    position ("after 23. Nf5") once the analysis knows it."""

    def __init__(self, limit_s: float, where: str = "on one position") -> None:
        super().__init__(f"Stockfish took over {limit_s:g} s {where}.")
        self.limit_s = limit_s
        self.where = where


_Started = tuple[chess.engine.SimpleEngine, "EngineInfo", dict[str, int]]


@dataclass(frozen=True, slots=True)
class EngineInfo:
    """What the engine reported in its UCI ``id name`` line."""

    name: str  # e.g. "Stockfish 17.1"
    major: int | None  # None for dev builds such as "Stockfish dev-20260901-..."
    minor: int | None

    @property
    def outdated(self) -> bool:
        return self.major is not None and self.major < MIN_STOCKFISH_MAJOR

    @property
    def dev_build(self) -> bool:
        return self.major is None


def version_note(info: EngineInfo) -> str | None:
    """A warning to show when the engine's version can't be trusted for our rules."""
    if info.outdated:
        return (
            f"Blunderbook expects Stockfish {MIN_STOCKFISH_MAJOR} or newer. "
            "Older versions can judge positions differently."
        )
    if info.dev_build:
        return "This looks like a development build, so its version can't be checked."
    return None


@dataclass(frozen=True, slots=True)
class Line:
    """One engine line: its score (White POV) and principal variation."""

    score: Eval
    pv: tuple[chess.Move, ...] = ()

    @property
    def move(self) -> chess.Move | None:
        """The line's first move; for pass 1, the engine's best move."""
        return self.pv[0] if self.pv else None


class Analyser(Protocol):
    """What :func:`analyse_game` needs from an engine. :class:`Engine` is the real one.

    ``root_moves`` limits the search to those moves (UCI ``searchmoves``): pass 2 uses it
    to score the move you played from the position before it.
    """

    @property
    def name(self) -> str: ...

    def lines(
        self,
        board: chess.Board,
        depth: int,
        multipv: int = 1,
        *,
        game: object = None,
        root_moves: Sequence[chess.Move] | None = None,
    ) -> list[Line]: ...


# ---------------------------------------------------------------- the engine process


class Engine:
    """A running Stockfish. Open with :meth:`open`, inside a ``with`` block."""

    def __init__(
        self,
        simple: chess.engine.SimpleEngine,
        info: EngineInfo,
        *,
        threads: int | None = None,
        hash_mb: int | None = None,
        search_limit_s: float = SEARCH_LIMIT_S,
        grace_s: float = 5.0,
        start: Callable[[], _Started] | None = None,
    ) -> None:
        self._simple = simple
        self.info = info
        self.threads = threads  # as applied; None when not set (stored with each game)
        self.hash_mb = hash_mb
        self.search_limit_s = search_limit_s
        # A search with no answer this long after the limit is stuck. It must be shorter
        # than python-chess's own wait (the limit plus the command timeout), see _Watchdog.
        self.grace_s = grace_s
        self._start = start  # starts the same engine again, after it stopped answering
        self.closed = False

    @classmethod
    def open(
        cls,
        command: str | Sequence[str],
        *,
        threads: int | None = None,
        hash_mb: int | None = None,
        timeout: float = 10.0,
        search_limit_s: float = SEARCH_LIMIT_S,
    ) -> Self:
        """Start the engine, check it's Stockfish, and apply Threads / Hash if given.

        ``timeout`` is how long it may take to answer a command; ``search_limit_s`` the
        safety limit per search (tests pass a short one).
        Raises EngineError (with the process already closed) if any of that fails.
        """

        def start() -> _Started:
            simple = _popen(command, timeout)
            try:
                info = _identify(simple.id.get("name", "").strip())
                applied = _configure(simple, threads=threads, hash_mb=hash_mb)
            except BaseException:
                simple.close()
                raise
            return simple, info, applied

        simple, info, applied = start()
        return cls(
            simple,
            info,
            threads=applied.get("Threads"),
            hash_mb=applied.get("Hash"),
            search_limit_s=search_limit_s,
            grace_s=timeout / 2,
            start=start,
        )

    @property
    def name(self) -> str:
        return self.info.name

    def lines(
        self,
        board: chess.Board,
        depth: int,
        multipv: int = 1,
        *,
        game: object = None,
        root_moves: Sequence[chess.Move] | None = None,
    ) -> list[Line]:
        """Analyse ``board`` (with its move history) to ``depth``; best line first.

        ``game`` is any object identifying the game: the engine starts a new game
        (``ucinewgame``) whenever it changes. ``root_moves`` limits the search to those
        moves.

        Raises :class:`EngineTimeout` when the safety limit ends the search before
        ``depth``. An engine that stopped answering is restarted first, so the next search
        works; if it can't be started again, that's a plain EngineError.
        """
        limit = chess.engine.Limit(depth=depth, time=self.search_limit_s)
        watchdog = _Watchdog(self._simple, self.search_limit_s + self.grace_s)
        started = time.monotonic()
        try:
            infos = self._simple.analyse(
                board,
                limit,
                multipv=multipv,
                game=game,
                root_moves=None if root_moves is None else list(root_moves),
            )
        except (chess.engine.EngineTerminatedError, TimeoutError) as exc:
            if not watchdog.fired and not isinstance(exc, TimeoutError):
                raise EngineError("Stockfish stopped unexpectedly.") from None
            self._restart()
            raise EngineTimeout(self.search_limit_s) from None
        except chess.engine.EngineError as exc:
            raise EngineError(f"Stockfish couldn't analyse a position: {exc}") from None
        finally:
            watchdog.cancel()
        if watchdog.fired:  # it answered just as the watchdog ended it: start a fresh one
            self._restart()
        if time.monotonic() - started >= self.search_limit_s and _shallower(infos, depth):
            raise EngineTimeout(self.search_limit_s)
        return [_line(info) for info in infos if "score" in info]

    def _restart(self) -> None:
        """Close the stuck (now ended) process and start the same engine again."""
        _end(self._simple)
        self._simple.close()
        if self._start is None:
            self.closed = True
            raise EngineError("Stockfish stopped answering.")
        try:
            self._simple, _, _ = self._start()
        except EngineError as exc:
            self.closed = True
            raise EngineError(
                f"Stockfish stopped answering and couldn't start again: {exc}"
            ) from None
        self.closed = False

    def close(self) -> None:
        if not self.closed:
            self._simple.close()
        self.closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


class _Watchdog:
    """Ends the engine process if one search has no answer after ``after_s`` seconds.

    It has to come before python-chess's own wait runs out: python-chess then cancels the
    search, and a process ended after that leaves its background thread waiting for good
    (1.11: the cancelled search raises while the exit is being recorded). Ended while
    python-chess still waits, the search fails as "engine terminated" and everything
    closes.
    """

    def __init__(self, simple: chess.engine.SimpleEngine, after_s: float) -> None:
        self.fired = False
        self._simple = simple
        self._timer = threading.Timer(after_s, self._fire)
        self._timer.daemon = True
        self._timer.start()

    def _fire(self) -> None:
        self.fired = True
        _end(self._simple)

    def cancel(self) -> None:
        self._timer.cancel()


def _shallower(infos: list[chess.engine.InfoDict], depth: int) -> bool:
    """Whether any line of the search stopped before ``depth`` (or didn't say)."""
    return any(info.get("depth", 0) < depth for info in infos)


def _end(simple: chess.engine.SimpleEngine) -> None:
    """Kill the engine process from any thread; python-chess then sees it exit."""
    transport = simple.protocol.transport
    if transport is not None:
        simple.protocol.loop.call_soon_threadsafe(_kill_quietly, transport)


def _kill_quietly(transport: asyncio.SubprocessTransport) -> None:
    with contextlib.suppress(ProcessLookupError):  # it had already gone
        transport.kill()


def probe(command: str | Sequence[str], timeout: float = 10.0) -> EngineInfo:
    """Start the engine, read its name, and close it.

    Raises EngineError if it can't start, doesn't speak UCI, is too slow to answer, or
    isn't Stockfish. Every game is judged by the same engine (CLAUDE.md §1.5).
    """
    with Engine.open(command, timeout=timeout) as engine:
        return engine.info


def _popen(command: str | Sequence[str], timeout: float) -> chess.engine.SimpleEngine:
    cmd = command if isinstance(command, str) else list(command)
    try:
        return chess.engine.SimpleEngine.popen_uci(cmd, timeout=timeout)
    except FileNotFoundError:
        raise EngineError("The program wasn't found.") from None
    except (
        PermissionError,
        TimeoutError,
        chess.engine.EngineError,
        chess.engine.EngineTerminatedError,
        OSError,
    ) as exc:
        program = cmd if isinstance(cmd, str) else cmd[0]
        if quarantined(program):  # the usual reason a fresh download won't start on a Mac
            raise EngineError(macos_blocked(program)) from None
        raise EngineError(_start_failure(exc, timeout)) from None


def _start_failure(exc: BaseException, timeout: float) -> str:
    if isinstance(exc, PermissionError):
        return "You don't have permission to run this program."
    if isinstance(exc, TimeoutError):
        return f"It didn't answer within {timeout:g} s, so it may not be a chess engine."
    return "It didn't respond like a UCI chess engine."


def quarantined(program: str) -> bool:
    """True when macOS marked the file as downloaded from the internet.

    Gatekeeper then stops an unsigned program such as the Stockfish release: it shows a
    dialog and the program never answers. Python can't read extended attributes on macOS,
    so this asks the system's ``xattr`` tool.
    """
    if sys.platform != "darwin":
        return False
    try:
        done = subprocess.run(
            ["/usr/bin/xattr", "-p", "com.apple.quarantine", program],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return False
    return done.returncode == 0


def macos_blocked(program: str) -> str:
    """What to do when macOS won't let a downloaded Stockfish run."""
    return (
        "macOS blocked it: it was downloaded from the internet and Apple couldn't check it.\n"
        "Any one of these fixes it:\n"
        "  - Install Stockfish with Homebrew: brew install stockfish\n"
        "    then use that one: blunderbook engine clear\n"
        f"  - Allow this file: xattr -d com.apple.quarantine {shlex.quote(program)}\n"
        "  - Or open System Settings > Privacy & Security and click Open Anyway."
    )


def _identify(name: str) -> EngineInfo:
    if not name.startswith("Stockfish"):
        shown = name or "an unnamed engine"
        raise EngineError(f"This is {shown}, not Stockfish. Blunderbook only uses Stockfish.")
    match = _VERSION.match(name)
    if match is None:
        return EngineInfo(name=name, major=None, minor=None)
    major, minor = match.groups()
    return EngineInfo(name=name, major=int(major), minor=int(minor) if minor else None)


def _configure(
    simple: chess.engine.SimpleEngine, *, threads: int | None, hash_mb: int | None
) -> dict[str, int]:
    """Apply Threads and Hash where given and the engine has them; returns what was set."""
    wanted = {"Threads": threads, "Hash": hash_mb}
    options = {k: v for k, v in wanted.items() if v is not None and k in simple.options}
    if not options:
        return options
    try:
        simple.configure(options)
    except chess.engine.EngineError as exc:
        raise EngineError(f"Stockfish didn't accept the settings: {exc}") from None
    except chess.engine.EngineTerminatedError:
        raise EngineError("Stockfish stopped unexpectedly.") from None
    return options


def _line(info: chess.engine.InfoDict) -> Line:
    score = info["score"].white()
    mate = score.mate()
    if mate is not None:
        value = Eval(mate=mate)
    else:
        cp = score.score()
        assert cp is not None  # a Cp score always has a value
        value = Eval(cp=cp)
    return Line(value, tuple(info.get("pv", ())))


# ---------------------------------------------------------------- analysis passes


def terminal_line(board: chess.Board) -> Line | None:
    """The score of a finished position, without asking the engine (CLAUDE.md §7.6).

    Checkmate: ``mate 0`` (the side to move is mated). Stalemate and automatic draws
    (insufficient material, 75 moves, fivefold repetition): ``cp 0``. Draws that must be
    claimed (threefold, 50 moves) aren't the end of the game, so the engine scores them.
    """
    outcome = board.outcome(claim_draw=False)
    if outcome is None:
        return None
    if outcome.termination == chess.Termination.CHECKMATE:
        return Line(Eval(mate=0))
    return Line(Eval(cp=0))


def analyse_game(
    game: ParsedGame,
    me: Color,
    analyser: Analyser,
    *,
    depth: int,
    thresholds: Thresholds,
    progress: Progress | None = None,
    flag_at: Judgment = "blunder",
) -> GameAnalysis:
    """Find my blunders and missed wins in ``game``.

    Pass 1 scores every position once (positions 0..N, finished positions without the
    engine). My moves that aren't the engine's best move are flagged when their swing
    reaches the ``flag_at`` line (the blunder line for imports), or when they're a missed
    win (``detect.missed_win``). Pass 2 asks for the top 5 moves in each flagged position,
    to know which re-test answers to accept, and checks the flag (ROADMAP 21.3): the move
    played is scored from the same position at the same depth (its own MultiPV line, or a
    search of that move alone), and the flag stands only if the same rule flags it again
    against the top line (``detect.holds_up``). A flag that doesn't is dropped and listed
    in ``GameAnalysis.checked_out``. The entry keeps pass 1's evals and swing.

    ``progress(done, total)`` is called after each position. ``total`` starts as N + 1 and
    grows by the number of flagged moves once pass 1 is over.
    """
    key = object()  # one ucinewgame per game
    n = len(game.plies)
    total = n + 1
    pass1 = score_positions(game, analyser, depth=depth, progress=progress, key=key)

    flagged: list[tuple[Ply, float, Judgment]] = []
    for ply in game.plies:
        if ply.color != me:
            continue
        before, after = pass1[ply.index], pass1[ply.index + 1]
        swing = detect.swing(before.score, after.score, me)
        best = before.move
        best_uci = best.uci() if best else None
        missed = (
            best_uci is not None
            and ply.uci != best_uci
            and detect.missed_win(before.score, after.score, me, thresholds)
        )
        judgment = flagged_judgment(swing, missed, thresholds)
        if missed or detect.is_flagged(swing, ply.uci, best_uci, thresholds, flag_at):
            assert judgment is not None  # a flagged move is at least an inaccuracy
            flagged.append((ply, swing, judgment))

    total += len(flagged)
    findings: list[Finding] = []
    checked_out: list[int] = []
    for k, (ply, swing, judgment) in enumerate(flagged, start=1):
        board = _board_at(game, ply.index)
        multi = _search(analyser, board, depth, MULTIPV, key, game)
        if _holds_up(analyser, board, ply, multi, me, depth, key, game, thresholds, flag_at):
            before, after = pass1[ply.index], pass1[ply.index + 1]
            findings.append(_finding(ply, swing, judgment, before, after, multi, me, thresholds))
        else:
            checked_out.append(ply.index)
        if progress is not None:
            progress(n + 1 + k, total)

    real = analyser if isinstance(analyser, Engine) else None  # stand-ins have no settings
    return GameAnalysis(
        engine_name=analyser.name,
        depth=depth,
        evals=tuple(line.score for line in pass1),
        findings=tuple(findings),
        best_uci=tuple(None if line.move is None else line.move.uci() for line in pass1),
        threads=None if real is None else real.threads,
        hash_mb=None if real is None else real.hash_mb,
        checked_out=tuple(checked_out),
    )


def _holds_up(
    analyser: Analyser,
    board: chess.Board,
    ply: Ply,
    multi: list[Line],
    me: Color,
    depth: int,
    key: object,
    game: ParsedGame,
    thresholds: Thresholds,
    flag_at: Judgment,
) -> bool:
    """The 21.3 check of one flagged move: its score from the position before it, at the
    same depth as the top line, judged by the same rule. Without a top line there's
    nothing to check against, so the flag stands."""
    if not multi or multi[0].move is None:
        return True
    played = next((line for line in multi if line.move and line.move.uci() == ply.uci), None)
    if played is None:
        move = chess.Move.from_uci(ply.uci)
        alone = _search(analyser, board, depth, 1, key, game, root_moves=[move])
        if not alone:
            return True
        played = alone[0]
    top = multi[0]
    assert top.move is not None
    return detect.holds_up(
        top.score, top.move.uci(), played.score, ply.uci, me, thresholds, flag_at
    )


def score_positions(
    game: ParsedGame,
    analyser: Analyser,
    *,
    depth: int,
    progress: Progress | None = None,
    key: object | None = None,
) -> tuple[Line, ...]:
    """Pass 1 (CLAUDE.md §7.6): score every position of ``game`` once, at ``depth``.

    Position 0 is the start and position i + 1 the one after ply i. Each is sent with the
    moves that led to it, so Stockfish sees repetitions. Finished positions are scored
    without the engine (:func:`terminal_line`). Scores are White POV; each line's first
    move is the engine's best (none for a finished position).

    ``progress(done, total)`` is called after each position, with ``total`` = N + 1.
    ``key`` names the game for ``ucinewgame``: pass the same one to later calls for the
    same game. By default each call is a new game.
    """
    key = object() if key is None else key
    n = len(game.plies)
    board = chess.Board(game.start_fen)
    lines: list[Line] = []
    for i in range(n + 1):
        lines.append(_evaluate(analyser, board, depth, key, game, i))
        if progress is not None:
            progress(i + 1, n + 1)
        if i < n:
            board.push(chess.Move.from_uci(game.plies[i].uci))
    return tuple(lines)


def flagged_judgment(swing: float, missed: bool, thresholds: Thresholds) -> Judgment | None:
    """A flagged move's judgment: a blunder when the swing reaches the blunder line, else a
    missed win when it is one, else the swing's own (None under the inaccuracy line)."""
    if swing >= thresholds.blunder:
        return "blunder"
    if missed:
        return "missed"
    return detect.judgment(swing, thresholds)


def _evaluate(
    analyser: Analyser, board: chess.Board, depth: int, key: object, game: ParsedGame, i: int
) -> Line:
    done = terminal_line(board)
    if done is not None:
        return done
    found = _search(analyser, board, depth, 1, key, game)
    if not found:
        where = game.plies[i - 1].label if i else "the start position"
        raise EngineError(f"Stockfish gave no score after {where}.")
    return found[0]


def _search(
    analyser: Analyser,
    board: chess.Board,
    depth: int,
    multipv: int,
    key: object,
    game: ParsedGame,
    *,
    root_moves: Sequence[chess.Move] | None = None,
) -> list[Line]:
    """``analyser.lines``, naming the position when the safety limit stops the search."""
    try:
        if root_moves is not None:
            return analyser.lines(board, depth, multipv, game=key, root_moves=root_moves)
        return analyser.lines(board, depth, multipv, game=key)
    except EngineTimeout as exc:
        raise EngineTimeout(exc.limit_s, position_name(game, len(board.move_stack))) from None


def position_name(game: ParsedGame, i: int) -> str:
    """Where position ``i`` of ``game`` is, for a message: "after 23. Nf5", or "in the start
    position"."""
    return f"after {game.plies[i - 1].label}" if i else "in the start position"


def _board_at(game: ParsedGame, index: int) -> chess.Board:
    """The position before ply ``index``, with the moves that led to it."""
    board = chess.Board(game.start_fen)
    for ply in game.plies[:index]:
        board.push(chess.Move.from_uci(ply.uci))
    return board


def _finding(
    ply: Ply,
    swing: float,
    judgment: Judgment,
    before: Line,
    after: Line,
    multi: list[Line],
    me: Color,
    thresholds: Thresholds,
) -> Finding:
    best = before.move
    assert best is not None  # a flagged move has an engine move to compare
    candidates = [(move.uci(), line.score) for line in multi if (move := line.move) is not None]
    return Finding(
        ply=ply,
        eval_before=before.score,
        eval_after=after.score,
        swing=swing,
        judgment=judgment,
        best_uci=best.uci(),
        best_san=chess.Board(ply.fen_before).san(best),
        best_line_san=detect.best_line_san(ply.fen_before, before.pv),
        refutation_san=detect.refutation_san(ply.fen_after, after.pv),
        refutation_uci=tuple(move.uci() for move in after.pv),
        accept_uci=detect.accepted_moves(
            candidates, me, best.uci(), thresholds, played_uci=ply.uci
        ),
        best_pv_uci=tuple(move.uci() for move in before.pv),
    )
