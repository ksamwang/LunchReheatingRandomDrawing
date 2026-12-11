import importlib
import os
import sqlite3
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient


def make_client(tmp_path):
    os.environ.pop("LUNCH_TEST_MODE", None)
    os.environ.pop("TEST_DATABASE_PATH", None)
    os.environ["DATABASE_PATH"] = str(tmp_path / "test.db")
    os.environ["DRAW_START"] = "00:00"
    os.environ["DRAW_END"] = "23:59"
    sys.modules.pop("app", None)
    module = importlib.import_module("app")
    return TestClient(module.app), module


def test_repeated_draws_from_same_ip_and_daily_reset(tmp_path):
    client, module = make_client(tmp_path)
    module.now_local = lambda: datetime(2026, 9, 5, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert client.post("/api/participants", data={"name": "小葵"}).status_code == 201
    assert client.post("/api/participants", data={"name": "阿澈"}).status_code == 201
    assert client.post("/api/participants", data={"name": "小葵"}).status_code == 409

    result = client.post("/api/draw")
    assert result.status_code == 200
    first_winner = result.json()["winner"]["name"]
    assert result.json()["winner"]["rank"] == 1
    second_result = client.post("/api/draw")
    assert second_result.status_code == 200
    assert second_result.json()["winner"]["rank"] == 2
    assert second_result.json()["winner"]["name"] != first_winner
    assert client.post("/api/draw").status_code == 409

    state = client.get("/api/state").json()
    assert state["drawn"] == 2
    assert state["remaining"] == 0

    # The pool and IP allowance reset automatically on the next calendar day.
    module.now_local = lambda: datetime(2026, 9, 6, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    next_day = client.get("/api/state").json()
    assert next_day["drawn"] == 0
    assert next_day["remaining"] == 2
    assert client.post("/api/draw").status_code == 200
    assert client.post("/api/draw").status_code == 200


def seed_history(module, names, days):
    with sqlite3.connect(module.DB_PATH) as connection:
        for name in names:
            connection.execute(
                "INSERT INTO participants(name, created_at) VALUES (?, ?)",
                (name, "2026-09-01T10:00:00+08:00"),
            )
        ids = dict(connection.execute("SELECT name, id FROM participants"))
        for day, order in days:
            for name in order:
                connection.execute(
                    "INSERT INTO draws(participant_id, drawer_ip, draw_date, drawn_at) VALUES (?, ?, ?, ?)",
                    (ids[name], "test", day, f"{day}T12:00:00+08:00"),
                )


def test_first_last_restrictions_and_random_completion(tmp_path):
    client, module = make_client(tmp_path)
    module.now_local = lambda: datetime(2026, 9, 5, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    seed_history(module, ["甲", "乙", "丙"], [
        ("2026-09-03", ["甲", "乙", "丙"]),
        ("2026-09-04", ["甲", "乙", "丙"]),
    ])
    winners = [client.post("/api/draw").json()["winner"]["name"] for _ in range(3)]
    assert winners[0] != "甲"
    assert winners[-1] != "丙"
    assert len(set(winners)) == 3


def test_late_join_conflict_requires_explicit_current_override(tmp_path):
    client, module = make_client(tmp_path)
    module.now_local = lambda: datetime(2026, 9, 5, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    seed_history(module, ["甲", "乙"], [
        ("2026-09-03", ["甲", "乙"]),
        ("2026-09-04", ["甲", "乙"]),
    ])
    assert client.post("/api/draw").json()["winner"]["name"] == "乙"
    assert client.post("/api/draw").json()["winner"]["name"] == "甲"
    # Newcomer has no historical restriction, and joins the current round.
    assert client.post("/api/participants", data={"name": "新同事"}).status_code == 201
    assert client.post("/api/draw").json()["winner"]["name"] == "新同事"

    # The same constraints are tested on a weekday rather than Sunday.
    module.now_local = lambda: datetime(2026, 9, 4, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    with sqlite3.connect(module.DB_PATH) as connection:
        connection.execute("DELETE FROM draws WHERE draw_date IN ('2026-09-03', '2026-09-04', '2026-09-05')")
        connection.execute("UPDATE participants SET created_at = '2026-09-03T12:00:00+08:00' WHERE name = '新同事'")
        connection.execute("UPDATE participant_periods SET started_at = '2026-09-03T12:00:00+08:00' WHERE participant_id = 3")
        connection.executemany(
            "INSERT INTO draws(participant_id, drawer_ip, draw_date, drawn_at) VALUES (?, 'test', '2026-09-03', '2026-09-03T12:00:00+08:00')",
            [(2,), (3,), (1,)],
        )
        connection.executemany(
            "INSERT INTO draws(participant_id, drawer_ip, draw_date, drawn_at) VALUES (?, 'test', '2026-09-04', '2026-09-04T12:00:00+08:00')",
            [(2,), (3,)],
        )
    conflict = client.post('/api/draw')
    assert conflict.status_code == 409
    detail = conflict.json()['detail']
    assert detail['code'] == 'ranking_constraint_conflict'
    assert client.get('/api/state').json()['remaining'] == 1
    assert client.post('/api/draw', data={'override_token': 'stale'}).status_code == 409
    result = client.post('/api/draw', data={'override_token': detail['override_token']})
    assert result.status_code == 200
    assert result.json()['winner']['name'] == '甲'


def test_incomplete_days_and_dates_outside_window_are_not_counted(tmp_path):
    client, module = make_client(tmp_path)
    module.now_local = lambda: datetime(2026, 9, 10, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    seed_history(module, ["甲", "乙"], [
        ("2026-09-04", ["乙", "甲"]),  # Older than the six-day window.
        ("2026-09-08", ["甲", "乙"]),
        ("2026-09-09", ["甲"]),  # Not all participants were drawn.
    ])
    with module.db() as connection:
        blocked_first, blocked_last = module.recent_restrictions(connection, module.now_local())
    assert blocked_first == {1}
    assert blocked_last == {2}
    assert client.get('/api/state').json()['remaining'] == 2


def test_weekly_boundaries_exclude_previous_week_and_sunday(tmp_path):
    client, module = make_client(tmp_path)
    zone = ZoneInfo("Asia/Shanghai")
    seed_history(module, ["甲", "乙"], [
        ("2026-09-05", ["甲", "乙"]),  # Previous Saturday.
        ("2026-09-06", ["乙", "甲"]),  # Previous Sunday.
        ("2026-09-07", ["甲", "乙"]),  # This Monday.
    ])
    for day, expected in [(7, (set(), set())), (8, ({1}, {2})),
                          (12, ({1}, {2})), (13, (set(), set())),
                          (14, (set(), set()))]:
        with module.db() as connection:
            result = module.recent_restrictions(connection, datetime(2026, 9, day, 12, 0, tzinfo=zone))
        assert result == expected


def test_sunday_is_uniform_and_ignores_history(tmp_path, monkeypatch):
    client, module = make_client(tmp_path)
    module.now_local = lambda: datetime(2026, 9, 6, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    seed_history(module, ["甲", "乙"], [("2026-09-05", ["甲", "乙"])])
    seen = []

    class FakeRandom:
        def choice(self, candidates):
            seen.append([person['name'] for person in candidates])
            return next((person for person in candidates if person['name'] == '甲'), candidates[0])

    monkeypatch.setattr(module.random, 'SystemRandom', FakeRandom)
    assert client.post('/api/draw').json()['winner']['name'] == '甲'
    assert client.post('/api/draw').json()['winner']['name'] == '乙'
    assert set(seen[0]) == {'甲', '乙'}
    assert seen[1] == ['乙']
    assert client.post('/api/draw').status_code == 409
    state = client.get('/api/state').json()
    assert [entry['name'] for entry in state['ranking']] == ['甲', '乙']
    module.now_local = lambda: datetime(2026, 9, 7, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    with module.db() as connection:
        assert module.recent_appearances(connection, module.now_local()) == {}


def test_weights_use_relative_positions_and_neutral_newcomers(tmp_path):
    client, module = make_client(tmp_path)
    module.now_local = lambda: datetime(2026, 9, 5, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    seed_history(module, ["甲", "乙", "丙"], [
        ("2026-09-03", ["甲", "乙", "丙"]),
        ("2026-09-04", ["丙", "乙", "甲"]),
    ])
    assert client.post('/api/participants', data={'name': '新人'}).status_code == 201
    with module.db() as connection:
        appearances = module.recent_appearances(connection, module.now_local())
        candidates = connection.execute('SELECT id, name FROM participants ORDER BY id').fetchall()
    weights = dict(zip([row['name'] for row in candidates], module.history_weights(candidates, appearances)))
    assert weights == {'甲': 1.5, '乙': 1.5, '丙': 1.5, '新人': 1.5}
    assert module.history_weights([{'id': 1}, {'id': 2}, {'id': 3}, {'id': 4}], {
        1: [(True, False, 0.0)],
        2: [(False, False, 0.5)],
        3: [(False, True, 1.0)],
    }) == [1.0, 1.5, 2.0, 1.5]


def test_draw_uses_weights_only_for_eligible_candidates(tmp_path, monkeypatch):
    client, module = make_client(tmp_path)
    module.now_local = lambda: datetime(2026, 9, 5, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    seed_history(module, ["甲", "乙", "丙", "丁"], [
        ("2026-09-04", ["甲", "乙", "丙", "丁"]),
    ])
    calls = []
    class FakeRandom:
        def choices(self, candidates, weights, k):
            calls.append(([row['name'] for row in candidates], weights, k))
            return [candidates[0]]
    monkeypatch.setattr(module.random, 'SystemRandom', FakeRandom)
    result = client.post('/api/draw')
    assert result.status_code == 200
    names, weights, count = calls[0]
    assert dict(zip(names, weights)) == {'乙': 1 + 1/3, '丙': 1 + 2/3, '丁': 2.0}  # 甲 was first last time.
    assert count == 1


def test_test_mode_copies_and_resets_without_touching_formal_data(tmp_path):
    client, module = make_client(tmp_path)
    module.now_local = lambda: datetime(2026, 9, 5, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert client.post('/api/participants', data={'name': '甲'}).status_code == 201
    assert client.post('/api/draw').status_code == 200
    assert client.post('/api/test/reset-today').status_code == 404
    formal_path = module.DB_PATH

    os.environ['LUNCH_TEST_MODE'] = 'true'
    os.environ['TEST_DATABASE_PATH'] = str(tmp_path / 'isolated.db')
    sys.modules.pop('app', None)
    test_module = importlib.import_module('app')
    test_module.now_local = module.now_local
    test_client = TestClient(test_module.app)
    assert test_client.get('/api/state').json()['drawn'] == 1
    assert test_client.post('/api/test/reset-today').json()['state']['remaining'] == 1
    assert test_client.post('/api/draw').status_code == 200
    assert test_client.post('/api/test/reset-today').status_code == 200
    assert test_client.post('/api/draw').status_code == 200
    with sqlite3.connect(formal_path) as connection:
        assert connection.execute('SELECT COUNT(*) FROM draws').fetchone()[0] == 1


def test_remove_and_restore_preserves_today_and_identity(tmp_path):
    client, module = make_client(tmp_path)
    module.now_local = lambda: datetime(2026, 9, 5, 12, 0, tzinfo=ZoneInfo('Asia/Shanghai'))
    client.post('/api/participants', data={'name': '甲'})
    client.post('/api/participants', data={'name': '乙'})
    winner = client.post('/api/draw').json()['winner']['name']
    state = client.get('/api/state').json()
    drawn = next(p for p in state['participants'] if p['name'] == winner)
    remaining = next(p for p in state['participants'] if p['name'] != winner)
    state = client.delete(f"/api/participants/{drawn['id']}").json()['state']
    assert state['drawn'] == 1 and state['ranking'][0]['name'] == winner
    assert state['total'] == 1 and state['remaining'] == 1
    assert client.delete(f"/api/participants/{drawn['id']}").status_code == 404
    assert client.post('/api/participants', data={'name': winner}).status_code == 201
    state = client.get('/api/state').json()
    assert next(p for p in state['participants'] if p['name'] == winner)['id'] == drawn['id']
    assert state['remaining'] == 1
    assert client.delete(f"/api/participants/{remaining['id']}").status_code == 200
    assert client.get('/api/state').json()['remaining'] == 0
    assert client.post('/api/draw').status_code == 409
    assert client.post('/api/participants', data={'name': winner}).status_code == 409
    module.now_local = lambda: datetime(2026, 9, 6, 12, 0, tzinfo=ZoneInfo('Asia/Shanghai'))
    state = client.get('/api/state').json()
    assert state['total'] == 1 and state['remaining'] == 1
    assert client.post('/api/participants', data={'name': remaining['name']}).status_code == 201
    assert client.get('/api/state').json()['remaining'] == 2


def test_membership_periods_preserve_historical_completeness(tmp_path):
    client, module = make_client(tmp_path)
    zone = ZoneInfo('Asia/Shanghai')
    module.now_local = lambda: datetime(2026, 9, 2, 10, 0, tzinfo=zone)
    for name in ('甲', '乙', '丙'):
        client.post('/api/participants', data={'name': name})
    # 甲 and 乙 draw; 丙 leaves before closing without a draw.
    with module.db() as connection:
        connection.execute("INSERT INTO draws(participant_id, drawer_ip, draw_date, drawn_at) VALUES (1, 'test', '2026-09-02', '2026-09-02T11:00:00+08:00')")
        connection.execute("INSERT INTO draws(participant_id, drawer_ip, draw_date, drawn_at) VALUES (2, 'test', '2026-09-02', '2026-09-02T11:01:00+08:00')")
        connection.commit()
    module.now_local = lambda: datetime(2026, 9, 2, 12, 0, tzinfo=zone)
    assert client.delete('/api/participants/2').status_code == 200  # Drawn person remains in ranking.
    assert client.delete('/api/participants/3').status_code == 200
    module.now_local = lambda: datetime(2026, 9, 3, 10, 0, tzinfo=zone)
    with module.db() as connection:
        assert module.recent_restrictions(connection, module.now_local()) == ({1}, {2})
    assert client.post('/api/participants', data={'name': '乙'}).status_code == 201
    assert client.post('/api/participants', data={'name': '丙'}).status_code == 201
    with module.db() as connection:
        appearances = module.recent_appearances(connection, module.now_local())
        assert module.recent_restrictions(connection, module.now_local()) == ({1}, {2})
        assert module.history_weights([{'id': 1}, {'id': 2}, {'id': 3}], appearances) == [1.0, 2.0, 1.5]
    # A second day where an active person was not drawn remains incomplete.
    with module.db() as connection:
        connection.execute("INSERT INTO draws(participant_id, drawer_ip, draw_date, drawn_at) VALUES (1, 'test', '2026-09-03', '2026-09-03T11:00:00+08:00')")
        connection.commit()
    module.now_local = lambda: datetime(2026, 9, 4, 10, 0, tzinfo=zone)
    with module.db() as connection:
        assert module.recent_restrictions(connection, module.now_local()) == ({1}, {2})


def test_old_database_migration_is_idempotent(tmp_path):
    path = tmp_path / 'test.db'
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE participants (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL COLLATE NOCASE UNIQUE, created_at TEXT NOT NULL);
            CREATE TABLE draws (id INTEGER PRIMARY KEY AUTOINCREMENT, participant_id INTEGER NOT NULL, drawer_ip TEXT NOT NULL, draw_date TEXT NOT NULL, drawn_at TEXT NOT NULL, FOREIGN KEY(participant_id) REFERENCES participants(id), UNIQUE(participant_id, draw_date));
            INSERT INTO participants VALUES (7, '甲', '2026-09-01T10:00:00+08:00');
            INSERT INTO draws VALUES (9, 7, 'test', '2026-09-04', '2026-09-04T12:00:00+08:00');
        """)
    client, module = make_client(tmp_path)
    module.init_db()
    with module.db() as connection:
        assert tuple(connection.execute('SELECT participant_id, started_at, ended_at FROM participant_periods').fetchone()) == (7, '2026-09-01T10:00:00+08:00', None)
        assert connection.execute('SELECT COUNT(*) FROM participant_periods').fetchone()[0] == 1
        assert connection.execute('SELECT id FROM draws').fetchone()[0] == 9
    assert client.get('/api/state').json()['total'] == 1
