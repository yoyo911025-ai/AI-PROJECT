#!/usr/bin/env python3
"""
batch_job.py — Bio-Rhythm Analytics Engine

Purpose
-------
Run a background aggregation job that:
1. JOINs SprintSessions + QuizAttempts on session_key
2. Computes Bio-Score per joined session
3. Aggregates to (agent_id, day_of_week, hour_of_day)
4. Upserts HourlyBioAggregates
5. Updates total_modules_completed in AgentProfiles
6. Updates calculated_peak_hour / calculated_peak_day
7. Rebuilds BranchAverageAggregates from qualified agents

Suggested cron schedule (daily at 02:00)
----------------------------------------
0 2 * * * /usr/bin/python3 /ABSOLUTE/PATH/TO/batch_job.py >> /ABSOLUTE/PATH/TO/batch_job.log 2>&1
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "biorhythm.db"
COLD_START_THRESHOLD = 10  # min joined sessions before personal baseline is used


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# ── Bio-Score Formula (locked — do not modify) ──────────────────────────────
def bio_score(
    quiz_score: float,
    sprint_time: int,
    sprint_tabs: int,
    quiz_time: int,
    quiz_tabs: int,
    module_avg_time: int,
) -> float:
    """
    BioScore = 100 × (0.50 × A + 0.35 × S + 0.15 × F)
      A = quiz_score / 100
      raw_speed = module_avg_time / (sprint_time + quiz_time)
      S = clamp(raw_speed, 0.5, 1.5) normalised to [0, 1]
      F = max(0, 1 - 0.15 × (sprint_tabs + quiz_tabs))
    """
    a = quiz_score / 100.0

    total_time = max(sprint_time + quiz_time, 1)
    total_tabs = sprint_tabs + quiz_tabs

    raw_speed = module_avg_time / total_time
    clamped = clamp(raw_speed, 0.5, 1.5)
    s = (clamped - 0.5) / (1.5 - 0.5)

    f = max(0.0, 1.0 - 0.15 * total_tabs)

    return round(100.0 * (0.50 * a + 0.35 * s + 0.15 * f), 2)


def ensure_database_exists() -> None:
    if not DB_PATH.exists():
        raise FileNotFoundError(
            f"Database not found: {DB_PATH}\n"
            "Please make sure biorhythm.db is in the same folder as batch_job.py."
        )


def run() -> None:
    ensure_database_exists()

    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    print(f"[{now_str()}] Batch job started. DB={DB_PATH}")

    # Module avg completion time baseline
    mod_avg: Dict[int, int] = {
        int(r["module_id"]): int(r["average_completion_time"])
        for r in cur.execute(
            "SELECT module_id, average_completion_time FROM ModuleDifficultyBaseline"
        ).fetchall()
    }

    # ── Step 1: JOIN SprintSessions + QuizAttempts via session_key ──────────
    joined = cur.execute(
        """
        SELECT
            s.session_key,
            s.agent_id,
            s.module_id,
            s.completion_time_sec AS sprint_time,
            s.tab_switches        AS sprint_tabs,
            s.started_at,
            q.score,
            q.completion_time_sec AS quiz_time,
            q.tab_switches        AS quiz_tabs
        FROM SprintSessions s
        JOIN QuizAttempts q
          ON q.session_key = s.session_key
        """
    ).fetchall()

    print(f"[{now_str()}]   Joined sessions: {len(joined)}")

    # ── Step 2: Compute Bio-Score per joined session; group by agent+dow+hour ──
    bucket: Dict[Tuple[int, int, int], List[float]] = {}

    for r in joined:
        dt = datetime.fromisoformat(r["started_at"])
        dow = dt.weekday()  # 0=Mon, 6=Sun
        hour = dt.hour
        avg_time = mod_avg.get(int(r["module_id"]), 300)

        bs = bio_score(
            quiz_score=float(r["score"]),
            sprint_time=int(r["sprint_time"]),
            sprint_tabs=int(r["sprint_tabs"]),
            quiz_time=int(r["quiz_time"]),
            quiz_tabs=int(r["quiz_tabs"]),
            module_avg_time=int(avg_time),
        )

        key = (int(r["agent_id"]), dow, hour)
        bucket.setdefault(key, []).append(bs)

    # ── Step 3: Rebuild HourlyBioAggregates cleanly ──────────────────────────
    cur.execute("DELETE FROM HourlyBioAggregates")

    for (agent_id, dow, hour), scores in bucket.items():
        avg_score = round(sum(scores) / len(scores), 2)
        cur.execute(
            """
            INSERT INTO HourlyBioAggregates
                (agent_id, day_of_week, hour_of_day, composite_bio_score, data_points_count)
            VALUES (?, ?, ?, ?, ?)
            """,
            (agent_id, dow, hour, avg_score, len(scores)),
        )

    print(f"[{now_str()}]   HourlyBioAggregates rebuilt: {len(bucket)} rows")

    # ── Step 4: Update total_modules_completed from joined sessions ──────────
    counts = cur.execute(
        """
        SELECT s.agent_id, COUNT(*) AS cnt
        FROM SprintSessions s
        JOIN QuizAttempts q
          ON q.session_key = s.session_key
        GROUP BY s.agent_id
        """
    ).fetchall()

    cur.execute("UPDATE AgentProfiles SET total_modules_completed = 0")
    for r in counts:
        cur.execute(
            """
            UPDATE AgentProfiles
            SET total_modules_completed = ?
            WHERE agent_id = ?
            """,
            (int(r["cnt"]), int(r["agent_id"])),
        )

    print(f"[{now_str()}]   AgentProfiles total_modules_completed updated")

    # ── Step 5: Update peak day / peak hour ──────────────────────────────────
    agent_ids = cur.execute("SELECT agent_id FROM AgentProfiles").fetchall()
    for row in agent_ids:
        aid = int(row["agent_id"])
        best = cur.execute(
            """
            SELECT day_of_week, hour_of_day
            FROM HourlyBioAggregates
            WHERE agent_id = ?
            ORDER BY composite_bio_score DESC, data_points_count DESC
            LIMIT 1
            """,
            (aid,),
        ).fetchone()

        if best:
            cur.execute(
                """
                UPDATE AgentProfiles
                SET calculated_peak_hour = ?,
                    calculated_peak_day  = ?
                WHERE agent_id = ?
                """,
                (int(best["hour_of_day"]), int(best["day_of_week"]), aid),
            )
        else:
            cur.execute(
                """
                UPDATE AgentProfiles
                SET calculated_peak_hour = NULL,
                    calculated_peak_day  = NULL
                WHERE agent_id = ?
                """,
                (aid,),
            )

    print(f"[{now_str()}]   AgentProfiles peak day/hour updated")

    # ── Step 6: Rebuild BranchAverageAggregates from qualified agents ────────
    cur.execute("DELETE FROM BranchAverageAggregates")

    qualified = cur.execute(
        """
        SELECT agent_id, branch_id
        FROM AgentProfiles
        WHERE total_modules_completed >= ?
        """,
        (COLD_START_THRESHOLD,),
    ).fetchall()

    branch_bucket: Dict[Tuple[int, int, int], List[float]] = {}
    for a in qualified:
        aid = int(a["agent_id"])
        branch_id = int(a["branch_id"])

        rows = cur.execute(
            """
            SELECT day_of_week, hour_of_day, composite_bio_score
            FROM HourlyBioAggregates
            WHERE agent_id = ?
            """,
            (aid,),
        ).fetchall()

        for r in rows:
            key = (branch_id, int(r["day_of_week"]), int(r["hour_of_day"]))
            branch_bucket.setdefault(key, []).append(float(r["composite_bio_score"]))

    for (branch_id, dow, hour), scores in branch_bucket.items():
        avg_score = round(sum(scores) / len(scores), 2)
        cur.execute(
            """
            INSERT INTO BranchAverageAggregates
                (branch_id, day_of_week, hour_of_day, composite_bio_score, data_points_count)
            VALUES (?, ?, ?, ?, ?)
            """,
            (branch_id, dow, hour, avg_score, len(scores)),
        )

    print(
        f"[{now_str()}]   BranchAverageAggregates rebuilt: {len(branch_bucket)} rows "
        f"(qualified agents: {len(qualified)})"
    )

    con.commit()
    con.close()
    print(f"[{now_str()}] Batch job complete.")


if __name__ == "__main__":
    run()
