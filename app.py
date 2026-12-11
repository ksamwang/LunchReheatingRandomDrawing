from __future__ import annotations

import os
import hashlib
import random
import sqlite3
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates


BASE_DIR = Path(__file__).resolve().parent
TEST_MODE = os.getenv("LUNCH_TEST_MODE", "false").lower() == "true"
PRODUCTION_DB_PATH = (BASE_DIR / "lunch_draw.db").resolve()
CONFIGURED_PRODUCTION_DB = Path(os.getenv("DATABASE_PATH", PRODUCTION_DB_PATH)).resolve()
DB_PATH = Path(os.getenv("TEST_DATABASE_PATH", BASE_DIR / "lunch_draw_test.db")).resolve() if TEST_MODE else CONFIGURED_PRODUCTION_DB
if TEST_MODE and DB_PATH in (PRODUCTION_DB_PATH, CONFIGURED_PRODUCTION_DB):
    raise RuntimeError("测试模式必须使用独立数据库，不能使用正式数据库")
TIMEZONE = ZoneInfo(os.getenv("APP_TIMEZONE", "Asia/Shanghai"))
DRAW_START = os.getenv("DRAW_START", "11:30")
DRAW_END = os.getenv("DRAW_END", "12:00")
TRUST_PROXY_HEADERS = os.getenv("TRUST_PROXY_HEADERS", "false").lower() == "true"

app = FastAPI(title="午餐热力番", version="1.0.0")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def parse_clock(value: str) -> time:
    try:
        return datetime.strptime(value, "%H:%M").time()
    except ValueError as exc:
        raise RuntimeError(f"时间配置 {value!r} 格式错误，应为 HH:MM") from exc


START_TIME = parse_clock(DRAW_START)
END_TIME = parse_clock(DRAW_END)


@contextmanager
def db():
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
    finally:
        connection.close()


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if TEST_MODE and not DB_PATH.exists() and CONFIGURED_PRODUCTION_DB.exists():
        # SQLite backup captures committed WAL data without touching production.
        with sqlite3.connect(f"{CONFIGURED_PRODUCTION_DB.as_uri()}?mode=ro", uri=True) as source:
            with sqlite3.connect(DB_PATH) as target:
                source.backup(target)
    with db() as connection:
        connection.executescript(
            """
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS participants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                created_at TEXT NOT NULL
            );
            """
        )
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS participant_periods (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                participant_id INTEGER NOT NULL REFERENCES participants(id),
                started_at TEXT NOT NULL,
                ended_at TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS participant_one_active_period
                ON participant_periods(participant_id) WHERE ended_at IS NULL;
            CREATE TRIGGER IF NOT EXISTS participant_initial_period
            AFTER INSERT ON participants
            BEGIN
                INSERT INTO participant_periods(participant_id, started_at)
                VALUES (NEW.id, NEW.created_at);
            END;
            INSERT INTO participant_periods(participant_id, started_at)
            SELECT p.id, p.created_at FROM participants p
            WHERE NOT EXISTS (
                SELECT 1 FROM participant_periods pp WHERE pp.participant_id = p.id
            );
            """
        )
        draw_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(draws)").fetchall()
        }
        if draw_columns and "draw_date" not in draw_columns:
            # Upgrade the original one-off draw table without losing existing results.
            connection.executescript(
                """
                ALTER TABLE draws RENAME TO draws_one_off;
                CREATE TABLE draws (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    participant_id INTEGER NOT NULL,
                    drawer_ip TEXT NOT NULL,
                    draw_date TEXT NOT NULL,
                    drawn_at TEXT NOT NULL,
                    FOREIGN KEY(participant_id) REFERENCES participants(id),
                    UNIQUE(participant_id, draw_date)
                );
                INSERT INTO draws(id, participant_id, drawer_ip, draw_date, drawn_at)
                SELECT id, participant_id, drawer_ip, substr(drawn_at, 1, 10), drawn_at
                FROM draws_one_off;
                DROP TABLE draws_one_off;
                """
            )
        elif not draw_columns:
            connection.executescript(
                """
                CREATE TABLE draws (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                participant_id INTEGER NOT NULL,
                drawer_ip TEXT NOT NULL,
                draw_date TEXT NOT NULL,
                drawn_at TEXT NOT NULL,
                FOREIGN KEY(participant_id) REFERENCES participants(id),
                UNIQUE(participant_id, draw_date)
            );
                """
            )
        else:
            draw_sql_row = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'draws'"
            ).fetchone()
            draw_sql = "".join((draw_sql_row["sql"] or "").lower().split())
            if "unique(drawer_ip,draw_date)" in draw_sql:
                # v2: an IP may draw repeatedly; only a participant stays unique per day.
                connection.executescript(
                    """
                    ALTER TABLE draws RENAME TO draws_single_ip;
                    CREATE TABLE draws (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        participant_id INTEGER NOT NULL,
                        drawer_ip TEXT NOT NULL,
                        draw_date TEXT NOT NULL,
                        drawn_at TEXT NOT NULL,
                        FOREIGN KEY(participant_id) REFERENCES participants(id),
                        UNIQUE(participant_id, draw_date)
                    );
                    INSERT INTO draws(id, participant_id, drawer_ip, draw_date, drawn_at)
                    SELECT id, participant_id, drawer_ip, draw_date, drawn_at
                    FROM draws_single_ip;
                    DROP TABLE draws_single_ip;
                    """
                )
        connection.commit()


init_db()


def now_local() -> datetime:
    return datetime.now(TIMEZONE)


def is_draw_open(now: datetime | None = None) -> bool:
    if TEST_MODE:
        return True
    current = (now or now_local()).time().replace(tzinfo=None)
    if START_TIME <= END_TIME:
        return START_TIME <= current <= END_TIME
    return current >= START_TIME or current <= END_TIME


def client_ip(request: Request) -> str:
    if TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",", 1)[0].strip()
    return request.client.host if request.client else "unknown"


def read_state(ip: str, draw_date: str | None = None) -> dict:
    draw_date = draw_date or now_local().date().isoformat()
    with db() as connection:
        participants = connection.execute(
            "SELECT p.id, p.name, p.created_at, d.id AS draw_id "
            "FROM participants p LEFT JOIN draws d "
            "ON d.participant_id = p.id AND d.draw_date = ? "
            "WHERE EXISTS (SELECT 1 FROM participant_periods pp "
            "WHERE pp.participant_id = p.id AND pp.ended_at IS NULL) ORDER BY p.id DESC",
            (draw_date,),
        ).fetchall()
        ranking = connection.execute(
            "SELECT ROW_NUMBER() OVER (ORDER BY d.id) AS rank, p.name, d.drawn_at "
            "FROM draws d JOIN participants p ON p.id = d.participant_id "
            "WHERE d.draw_date = ? ORDER BY d.id",
            (draw_date,),
        ).fetchall()
    remaining = sum(1 for person in participants if person["draw_id"] is None)
    return {
        "participants": [dict(row) for row in participants],
        "ranking": [dict(row) for row in ranking],
        "remaining": remaining,
        "total": len(participants),
        "drawn": len(ranking),
        "draw_date": draw_date,
    }


def public_state(request: Request) -> dict:
    state = read_state(client_ip(request))
    state.update(
        {
            "is_open": is_draw_open(),
            "start": DRAW_START,
            "end": DRAW_END,
            "server_time": now_local().isoformat(),
            "test_mode": TEST_MODE,
        }
    )
    return state


def recent_appearances(connection: sqlite3.Connection, today: datetime) -> dict[int, list[tuple[bool, bool, float]]]:
    """Return first/last flags and relative positions for completed past rounds.

    Only completed days from this week's Monday through the day before today
    count. Sunday has no historical restrictions or weights.
    """
    if today.weekday() == 6:
        return {}
    first_day = (today.date() - timedelta(days=today.weekday())).isoformat()
    today_str = today.date().isoformat()
    rows = connection.execute(
        "SELECT participant_id, draw_date FROM draws "
        "WHERE draw_date >= ? AND draw_date < ? ORDER BY draw_date, id",
        (first_day, today_str),
    ).fetchall()
    periods = connection.execute(
        "SELECT participant_id, started_at, ended_at FROM participant_periods"
    ).fetchall()
    days: dict[str, list[int]] = {}
    for row in rows:
        days.setdefault(row["draw_date"], []).append(row["participant_id"])

    appearances: dict[int, list[tuple[bool, bool, float]]] = {}
    for day, ordered in days.items():
        day_date = datetime.fromisoformat(day).date()
        deadline = datetime.combine(day_date, END_TIME, tzinfo=TIMEZONE)
        if START_TIME > END_TIME:
            deadline += timedelta(days=1)
        if today <= deadline:
            continue
        try:
            eligible = set(ordered)
            for period in periods:
                started = datetime.fromisoformat(period["started_at"])
                ended = datetime.fromisoformat(period["ended_at"]) if period["ended_at"] else None
                if started.tzinfo is None:
                    started = started.replace(tzinfo=TIMEZONE)
                if ended is not None and ended.tzinfo is None:
                    ended = ended.replace(tzinfo=TIMEZONE)
                if started <= deadline and (ended is None or ended > deadline):
                    eligible.add(period["participant_id"])
        except ValueError:
            # Do not treat a possibly incomplete historical day as completed.
            continue
        if not eligible or set(ordered) != eligible:
            continue
        for index, participant_id in enumerate(ordered):
            appearances.setdefault(participant_id, []).append(
                (index == 0, index == len(ordered) - 1,
                 index / (len(ordered) - 1) if len(ordered) > 1 else 0.5)
            )
    return appearances


def recent_restrictions(connection: sqlite3.Connection, today: datetime) -> tuple[set[int], set[int]]:
    appearances = recent_appearances(connection, today)
    first = {pid for pid, ranks in appearances.items() if ranks[-1][0]}
    last = {pid for pid, ranks in appearances.items() if ranks[-1][1]}
    return first, last


def history_weights(candidates: list[sqlite3.Row], appearances: dict[int, list[tuple[bool, bool, float]]]) -> list[float]:
    """Return weights in [1, 2]; a missing history has the neutral weight 1.5."""
    weights = []
    for candidate in candidates:
        ranks = appearances.get(candidate["id"], [])
        average = sum(rank[2] for rank in ranks) / len(ranks) if ranks else 0.5
        weights.append(1.0 + average)
    return weights


def safe_candidates(candidates: list[sqlite3.Row], drawn_count: int,
                    first_blocked: set[int], last_blocked: set[int]) -> list[sqlite3.Row]:
    ids = {row["id"] for row in candidates}
    result = []
    for candidate in candidates:
        pid = candidate["id"]
        if drawn_count == 0 and pid in first_blocked:
            continue
        remaining = ids - {pid}
        if remaining:
            if not (remaining - last_blocked):
                continue
        elif pid in last_blocked:
            continue
        result.append(candidate)
    return result


def conflict_token(draw_date: str, candidates: list[sqlite3.Row], drawn_count: int,
                   first_blocked: set[int], last_blocked: set[int]) -> str:
    # Bind explicit override confirmation to the current pool and restrictions.
    parts = (draw_date, drawn_count, sorted(row["id"] for row in candidates),
             sorted(first_blocked), sorted(last_blocked))
    return hashlib.sha256(repr(parts).encode()).hexdigest()


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"state": public_state(request)},
    )


@app.get("/api/state")
def api_state(request: Request):
    return public_state(request)


@app.post("/api/participants", status_code=201)
def add_participant(request: Request, name: str = Form(...)):
    cleaned = " ".join(name.strip().split())
    if not cleaned:
        raise HTTPException(422, "名字不能为空")
    if len(cleaned) > 24:
        raise HTTPException(422, "名字最多 24 个字符")
    try:
        with db() as connection:
            connection.execute("BEGIN IMMEDIATE")
            person = connection.execute(
                "SELECT id, name FROM participants WHERE name = ?", (cleaned,)
            ).fetchone()
            if person:
                active = connection.execute(
                    "SELECT 1 FROM participant_periods WHERE participant_id = ? AND ended_at IS NULL",
                    (person["id"],),
                ).fetchone()
                if active:
                    raise HTTPException(409, "这个名字已经在候选池里啦")
                connection.execute(
                    "INSERT INTO participant_periods(participant_id, started_at) VALUES (?, ?)",
                    (person["id"], now_local().isoformat()),
                )
                message = f"{person['name']} 已重新加入候选池"
            else:
                connection.execute(
                    "INSERT INTO participants(name, created_at) VALUES (?, ?)",
                    (cleaned, now_local().isoformat()),
                )
                message = f"{cleaned} 已加入候选池"
            connection.commit()
    except sqlite3.IntegrityError:
        raise HTTPException(409, "这个名字已经在候选池里啦") from None
    return {"message": message, "state": public_state(request)}


@app.delete("/api/participants/{participant_id}")
def remove_participant(participant_id: int, request: Request):
    with db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        person = connection.execute(
            "SELECT p.name FROM participants p JOIN participant_periods pp "
            "ON pp.participant_id = p.id AND pp.ended_at IS NULL WHERE p.id = ?",
            (participant_id,),
        ).fetchone()
        if not person:
            raise HTTPException(404, "选手不存在或已移除")
        connection.execute(
            "UPDATE participant_periods SET ended_at = ? "
            "WHERE participant_id = ? AND ended_at IS NULL",
            (now_local().isoformat(), participant_id),
        )
        connection.commit()
    return {"message": f"{person['name']} 已移出参战名单", "state": public_state(request)}


@app.post("/api/draw")
def draw(request: Request, override_token: str = Form(default="")):
    if not is_draw_open():
        raise HTTPException(403, f"抽签仅在 {DRAW_START}—{DRAW_END} 开放")

    ip = client_ip(request)
    drawn_at = now_local()
    draw_date = drawn_at.date().isoformat()
    with db() as connection:
        try:
            connection.execute("BEGIN IMMEDIATE")
            candidates = connection.execute(
                "SELECT p.id, p.name FROM participants p "
                "LEFT JOIN draws d ON d.participant_id = p.id AND d.draw_date = ? "
                "WHERE d.id IS NULL AND EXISTS (SELECT 1 FROM participant_periods pp "
                "WHERE pp.participant_id = p.id AND pp.ended_at IS NULL)",
                (draw_date,),
            ).fetchall()
            if not candidates:
                connection.rollback()
                raise HTTPException(409, "候选池已经抽完啦")

            drawn_count = connection.execute(
                "SELECT COUNT(*) FROM draws WHERE draw_date = ?", (draw_date,)
            ).fetchone()[0]
            if drawn_at.weekday() == 6:
                # Sunday is a uniform draw without weekly ranking restrictions.
                winner = random.SystemRandom().choice(candidates)
            else:
                appearances = recent_appearances(connection, drawn_at)
                first_blocked = {pid for pid, ranks in appearances.items() if ranks[-1][0]}
                last_blocked = {pid for pid, ranks in appearances.items() if ranks[-1][1]}
                eligible = safe_candidates(candidates, drawn_count, first_blocked, last_blocked)
                if not eligible:
                    token = conflict_token(draw_date, candidates, drawn_count, first_blocked, last_blocked)
                    if override_token != token:
                        connection.rollback()
                        raise HTTPException(409, {
                            "code": "ranking_constraint_conflict",
                            "message": "当前剩余名单无法同时满足连续排名限制。可以先添加人员，或确认仅本次放宽限制。",
                            "override_token": token,
                        })
                    eligible = candidates
                winner = random.SystemRandom().choices(
                    eligible, weights=history_weights(eligible, appearances), k=1
                )[0]
            connection.execute(
                "INSERT INTO draws(participant_id, drawer_ip, draw_date, drawn_at) "
                "VALUES (?, ?, ?, ?)",
                (winner["id"], ip, draw_date, drawn_at.isoformat()),
            )
            rank = connection.execute(
                "SELECT COUNT(*) FROM draws WHERE draw_date = ?", (draw_date,)
            ).fetchone()[0]
            connection.commit()
        except sqlite3.IntegrityError:
            connection.rollback()
            raise HTTPException(409, "抽签发生冲突，请刷新后重试") from None

    return {
        "message": "抽签成功",
        "winner": {"name": winner["name"], "rank": rank},
        "state": public_state(request),
    }


@app.post("/api/test/reset-today")
def reset_test_round(request: Request):
    if not TEST_MODE:
        raise HTTPException(404, "接口不存在")
    with db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM draws WHERE draw_date = ?", (now_local().date().isoformat(),))
        connection.commit()
    return {"message": "测试轮次已重开", "state": public_state(request)}
