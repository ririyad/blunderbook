"""Re-analysing saved games (ROADMAP 21.4): what changes in the database, the importer's
loop, and `blunderbook reanalyse`. No real Stockfish: scripted engines only."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import chess
import pytest
from test_cli_import import DOT, FIXTURES, StubEngine, program, runner
from test_importer import BACK_RANK, fen_engine
from test_repo import LATER, NOW, TODAY, new_blunder, new_game

from blunderbook import config, importer
from blunderbook.cli import app
from blunderbook.core import engine
from blunderbook.core.engine import EngineTimeout, Line
from blunderbook.core.models import Eval, Reanalysis, ScoredPosition, Thresholds
from blunderbook.db import connection, repo

ELEPHANT = "r1bqkb1r/pppn1ppp/5n2/3p2B1/3P4/2N5/PP2PPPP/R2QKBNR w KQkq - 0 6"
AFTER_NXD5 = "r1bqkb1r/pppn1ppp/5n2/3N2B1/3P4/8/PP2PPPP/R2QKBNR b KQkq - 0 6"


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(connection.open_db(tmp_path / "blunderbook.db", create=True)) as db:
        yield db


def deleted(conn: sqlite3.Connection) -> list[tuple[int, int]]:
    rows = conn.execute("SELECT game_id, ply FROM deleted_entries ORDER BY ply")
    return [tuple(r) for r in rows]


# ---------------------------------------------------------------- the database


def test_deleting_an_entry_remembers_its_move(conn: sqlite3.Connection) -> None:
    saved = repo.add_game(conn, new_game(), [new_blunder()], now=NOW)
    assert saved is not None
    assert repo.delete_blunder(conn, saved.blunder_ids[0], now=LATER)
    assert deleted(conn) == [(saved.game_id, 10)]
    assert not repo.delete_blunder(conn, saved.blunder_ids[0])  # gone: nothing recorded
    assert deleted(conn) == [(saved.game_id, 10)]


def test_out_of_date_games_are_picked(conn: sqlite3.Connection) -> None:
    def add(fp: str, **changes: object) -> int:
        saved = repo.add_game(conn, new_game(fingerprint=fp, **changes), now=NOW)
        assert saved is not None
        return saved.game_id

    current = add("a", engine_name="Stockfish 19", engine_depth=16, rules_version=1)
    old_rules = add("b", engine_name="Stockfish 19", engine_depth=16, rules_version=None)
    shallow = add("c", engine_name="Stockfish 19", engine_depth=12, rules_version=1)
    older_engine = add("d", engine_name="Stockfish 17.1", engine_depth=16, rules_version=1)
    fen = add("e", source="fen", engine_name="Stockfish 19", engine_depth=16)

    def picked(**options: object) -> list[int]:
        found = repo.games_to_reanalyse(
            conn, engine_name="Stockfish 19", depth=16, rules_version=1, **options
        )
        return [g.id for g in found]

    assert picked() == [old_rules, shallow, older_engine, fen]  # FEN entries too
    assert picked(everything=True) == [current, old_rules, shallow, older_engine, fen]
    assert picked(game_id=current) == [current]  # one game, up to date or not
    assert picked(game_id=999) == []


@pytest.fixture
def judged(conn: sqlite3.Connection) -> dict[str, int]:
    """A game with three entries: ply 10 with your notes and an attempt, ply 20, and ply 30,
    which you then deleted."""
    saved = repo.add_game(
        conn,
        new_game(),
        [new_blunder(), new_blunder(ply=20, move_no=11), new_blunder(ply=30, move_no=16)],
        now=NOW,
        positions=[ScoredPosition(0, Eval(cp=20), "d2d4")],
    )
    assert saved is not None
    ten, twenty, thirty = saved.blunder_ids
    repo.update_notes(
        conn, ten, causes=["Hung a piece"], thinking="I saw Nxd5.", lesson="Count.", now=NOW
    )
    repo.record_attempt(conn, ten, move_uci="e2e3", used_hint=False, today=TODAY)
    repo.delete_blunder(conn, thirty, now=NOW)
    return {"game": saved.game_id, "ten": ten, "twenty": twenty}


def reanalysis(conn: sqlite3.Connection, game_id: int, *plies: int) -> Reanalysis:
    """The game judged again by Stockfish 19 at depth 18, flagging ``plies``."""
    flags = [
        new_blunder(ply=p, move_no=p // 2 + 1, swing=0.2, accept_uci=("e2e3", "a2a3"))
        for p in plies
    ]
    return repo.save_reanalysis(
        conn,
        new_game(engine_name="Stockfish 19", engine_depth=18, rules_version=1),
        game_id,
        flags,
        positions=[ScoredPosition(0, Eval(cp=25), "c2c4"), ScoredPosition(1, Eval(cp=30), None)],
        now=LATER,
    )


def test_reanalysis_updates_adds_and_marks(conn: sqlite3.Connection, judged: dict) -> None:
    changes = reanalysis(conn, judged["game"], 10, 30, 40)
    ten = repo.get_entry(conn, judged["ten"])
    twenty = repo.get_entry(conn, judged["twenty"])
    assert ten is not None and twenty is not None

    # still flagged: new engine facts, your part kept
    b = ten.blunder
    assert (b.swing, b.accept_uci, b.unflagged_at) == (0.2, ("e2e3", "a2a3"), None)
    assert (b.causes, b.thinking, b.lesson) == (("Hung a piece",), "I saw Nxd5.", "Count.")
    assert (b.status, b.streak) == ("solved", 1)
    assert len(repo.list_attempts(conn, b.id)) == 1
    # no longer flagged: kept, marked
    assert twenty.blunder.unflagged_at == LATER
    # deleted stays deleted; a new flag is a new entry, due today
    (added,) = changes.added
    new = repo.get_entry(conn, added)
    assert new is not None
    assert (new.blunder.ply, new.blunder.due_on) == (40, LATER.astimezone().date())
    assert changes == Reanalysis(
        added=(added,),
        updated=(judged["ten"],),
        unflagged=(judged["twenty"],),
        skipped=(30,),
        entry_at=((10, judged["ten"]), (40, added)),
    )
    assert (changes.entry(10), changes.entry(30)) == (judged["ten"], None)
    # the game: its new engine and rules, and its new positions
    game = ten.game
    assert (game.engine_name, game.engine_depth, game.rules_version) == ("Stockfish 19", 18, 1)
    assert [p.best_uci for p in repo.game_positions(conn, judged["game"])] == ["c2c4", None]


def test_a_flag_that_comes_back_clears_the_mark(conn: sqlite3.Connection, judged: dict) -> None:
    reanalysis(conn, judged["game"], 10)
    reanalysis(conn, judged["game"], 10, 20)
    twenty = repo.get_entry(conn, judged["twenty"])
    assert twenty is not None and twenty.blunder.unflagged_at is None


def test_the_mark_keeps_its_first_time(conn: sqlite3.Connection, judged: dict) -> None:
    reanalysis(conn, judged["game"], 10)
    repo.save_reanalysis(
        conn,
        new_game(engine_name="Stockfish 19", engine_depth=18, rules_version=1),
        judged["game"],
        [new_blunder()],
        positions=[],
        now=LATER + timedelta(days=1),
    )
    twenty = repo.get_entry(conn, judged["twenty"])
    assert twenty is not None and twenty.blunder.unflagged_at == LATER


# ---------------------------------------------------------------- the importer's loop


def elephant_engine(after_cp: int = -409) -> StubEngine:
    return StubEngine(
        {
            ELEPHANT: Line(Eval(cp=36), tuple(map(chess.Move.from_uci, ["e2e3", "f8e7"]))),
            AFTER_NXD5: Line(Eval(cp=after_cp), (chess.Move.from_uci("f6d5"),)),
        }
    )


def imported(conn: sqlite3.Connection) -> int:
    text = (FIXTURES / "qgd_elephant.pgn").read_text("utf-8")
    queue = importer.prepare(text, ["Rashed"])
    result = importer.run(conn, queue, elephant_engine(), depth=12, thresholds=Thresholds())
    (saved,) = result.saved.values()
    assert len(saved.blunder_ids) == 1
    return saved.game_id


def test_reanalyse_judges_the_saved_game_again(conn: sqlite3.Connection) -> None:
    game_id = imported(conn)
    game = repo.get_game(conn, game_id)
    assert game is not None and game.rules_version == engine.RULES_VERSION
    result = importer.reanalyse(
        conn, [game], elephant_engine(after_cp=20), depth=12, thresholds=Thresholds()
    )
    assert result.finished
    (done,) = result.done
    assert done.changes.unflagged and not done.changes.updated  # Nxd5 is fine now
    assert importer.reanalyse_summary(result) == (
        f"1 game re-analysed {DOT} 0 entries added {DOT} 0 updated {DOT} 1 no longer flagged"
    )


def test_reanalyse_skips_a_game_that_hits_the_limit(conn: sqlite3.Connection) -> None:
    game = repo.get_game(conn, imported(conn))
    assert game is not None

    class Slow(StubEngine):
        def lines(self, *args: object, **kwargs: object) -> list[Line]:
            raise EngineTimeout(120, "after 6. Nxd5")

    result = importer.reanalyse(conn, [game], Slow(), depth=12, thresholds=Thresholds())
    assert result.finished and result.done == ()
    ((left, why),) = result.skipped
    assert left == game
    assert why == "Stockfish took over 120 s in the start position, so it was left as it was."
    assert repo.get_game(conn, game.id) == game


def test_reanalyse_stops_when_the_engine_fails(conn: sqlite3.Connection) -> None:
    game = repo.get_game(conn, imported(conn))
    assert game is not None
    result = importer.reanalyse(
        conn, [game], StubEngine(fail=True), depth=12, thresholds=Thresholds()
    )
    assert result.error == "Stockfish stopped unexpectedly."
    after = repo.get_game(conn, game.id)
    assert after == game  # left as it was


def test_a_fen_entry_is_judged_from_the_inaccuracy_line(conn: sqlite3.Connection) -> None:
    queued = importer.prepare_fen(BACK_RANK, "c1c7")
    outcome = importer.log_fen(
        conn, queued, fen_engine("b3c4", 30, -100), depth=8, thresholds=Thresholds()
    )
    assert outcome.saved is not None
    game = repo.get_game(conn, outcome.saved.game_id)
    assert game is not None
    result = importer.reanalyse(
        conn, [game], fen_engine("b3c4", 30, -100), depth=8, thresholds=Thresholds()
    )
    (done,) = result.done
    assert done.changes.updated == (outcome.entry_id,)  # a mistake, still logged


# ---------------------------------------------------------------- blunderbook reanalyse


@pytest.fixture
def cfg_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home" / "config.toml"
    monkeypatch.setattr(config, "config_path", lambda: path)
    monkeypatch.delenv(config.STOCKFISH_ENV, raising=False)
    monkeypatch.setattr("shutil.which", lambda _: None)
    monkeypatch.delenv("ONEDRIVE", raising=False)
    return path


@pytest.fixture
def cli_engine(monkeypatch: pytest.MonkeyPatch) -> StubEngine:
    sf = elephant_engine()
    monkeypatch.setattr(engine.Engine, "open", staticmethod(lambda command, **_: sf))
    return sf


@pytest.fixture
def setup(tmp_path: Path, cfg_file: Path, cli_engine: StubEngine) -> Path:
    exe = program(tmp_path / "sf")
    config.save(config.Config(my_names=("Rashed",), stockfish_path=str(exe)), cfg_file)
    result = runner.invoke(app, ["import", str(FIXTURES / "qgd_elephant.pgn")])
    assert result.exit_code == 0, result.output
    return exe


def backups(cfg_file: Path) -> list[str]:
    folder = config.backup_folder(config.load(cfg_file))
    return sorted(p.name for p in folder.glob("*-pre-reanalyse.db"))


def test_reanalyse_skips_games_already_up_to_date(setup: Path, cfg_file: Path) -> None:
    result = runner.invoke(app, ["reanalyse"])
    assert result.exit_code == 0, result.output
    assert "Every game is up to date (Stockfish 17.1, depth 16)" in result.output
    assert backups(cfg_file) == []  # nothing to do, nothing backed up


def test_reanalyse_all_backs_up_and_reports(
    setup: Path, cfg_file: Path, cli_engine: StubEngine
) -> None:
    cli_engine.table[AFTER_NXD5] = Line(Eval(cp=20))  # Nxd5 is fine now
    result = runner.invoke(app, ["reanalyse", "--all", "--depth", "12"])
    assert result.exit_code == 0, result.output
    out = result.output
    assert "Re-analysing 1 game with Stockfish 17.1 at depth 12." in out
    assert f"Game #1 {DOT} Rashed vs Karim S. {DOT} 2026-10-12" in out
    assert "entry #1 is no longer flagged; it stays, with your notes" in out
    assert out.rstrip().endswith(
        f"1 game re-analysed {DOT} 0 entries added {DOT} 0 updated {DOT} 1 no longer flagged"
    )
    assert len(backups(cfg_file)) == 1


def test_reanalyse_keeps_a_deleted_entry_deleted(setup: Path, cli_engine: StubEngine) -> None:
    with closing(connection.open_db(config.db_path())) as conn:
        assert repo.delete_blunder(conn, 1)
    result = runner.invoke(app, ["reanalyse", "--game", "1"])
    assert result.exit_code == 0, result.output
    assert "6. Nxd5??  you deleted this entry, so it stays deleted" in result.output
    with closing(connection.open_db(config.db_path())) as conn:
        assert repo.totals(conn).entries == 0


def test_reanalyse_an_unknown_game(setup: Path) -> None:
    result = runner.invoke(app, ["reanalyse", "--game", "7"])
    assert result.exit_code == 1
    assert "There's no game #7." in result.output


def test_reanalyse_engine_failure_says_how_to_finish(setup: Path, cli_engine: StubEngine) -> None:
    cli_engine.fail = True
    result = runner.invoke(app, ["reanalyse", "--all"])
    assert result.exit_code == 1
    assert "Analysis stopped: Stockfish stopped unexpectedly." in result.output
    assert "Run it again to finish" in result.output


# ---------------------------------------------------------------- the Log


def test_the_log_gets_the_mark(db_file: Path) -> None:
    from fastapi.testclient import TestClient

    from blunderbook.api.app import create_app

    with closing(connection.open_db(db_file, create=True)) as conn:
        saved = repo.add_game(conn, new_game(), [new_blunder()], now=NOW)
        assert saved is not None
        repo.save_reanalysis(conn, new_game(), saved.game_id, [], positions=[], now=LATER)
    with TestClient(create_app(db_file), base_url="http://127.0.0.1") as client:
        got = client.get(f"/api/blunders/{saved.blunder_ids[0]}").json()
    assert got["unflagged_at"] == "2026-11-05T09:35:00Z"
