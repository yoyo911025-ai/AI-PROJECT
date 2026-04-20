#!/usr/bin/env python3
"""
batch_job.py  —  Bio-Rhythm Analytics Engine
Schedule via cron:  0 2 * * * python3 /path/to/batch_job.py

Logic:
1. JOIN SprintSessions + QuizAttempts on session_key
2. Compute Bio-Score per joined session (uses both sprint+quiz data)
3. Aggregate to (agent_id, day_of_week, hour_of_day)
4. Upsert HourlyBioAggregates
5. Update total_modules_completed in AgentProfiles
6. Update calculated_peak_hour / calculated_peak_day
7. Rebuild BranchAverageAggregates from agents with >= 10 sessions
"""

import sqlite3
from datetime import datetime

DB_PATH             = "biorhythm.db"
COLD_START_THRESHOLD = 10   # min sessions before personal baseline is used


# ── Bio-Score Formula (locked — do not modify) ────────────────────────────
def bio_score(quiz_score: float,
              sprint_time: int, sprint_tabs: int,
              quiz_time:   int, quiz_tabs:   int,
              module_avg_time: int) -> float:
    """
    BioScore = 100 × (0.50 × A + 0.35 × S + 0.15 × F)
      A = quiz_score / 100
      raw_speed = module_avg_time / (sprint_time + quiz_time)
      S = clamp(raw_speed, 0.5, 1.5) normalised to [0, 1]
      F = max(0, 1 - 0.15 × (sprint_tabs + quiz_tabs))
    """
    A = quiz_score / 100.0

    total_time = sprint_time + quiz_time
    total_tabs = sprint_tabs + quiz_tabs

    raw_speed = module_avg_time / max(total_time, 1)
    clamped   = max(0.5, min(1.5, raw_speed))
    S = (clamped - 0.5) / (1.5 - 0.5)          # normalise to [0, 1]

    F = max(0.0, 1.0 - 0.15 * total_tabs)

    return 100.0 * (0.50 * A + 0.35 * S + 0.15 * F)


def run():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    ts = lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts()}] Batch job started.")

    # Module avg completion times (sprint + quiz baseline)
    mod_avg = {r["module_id"]: r["average_completion_time"]
               for r in cur.execute(
                   "SELECT module_id, average_completion_time FROM ModuleDifficultyBaseline")}

    # ── Step 1: Join SprintSessions + QuizAttempts via session_key ──────────
    joined = cur.execute("""
        SELECT
            s.session_key,
            s.agent_id,
            s.module_id,
            s.completion_time_sec   AS sprint_time,
            s.tab_switches          AS sprint_tabs,
            s.started_at,
            q.score,
            q.completion_time_sec   AS quiz_time,
            q.tab_switches          AS quiz_tabs
        FROM  SprintSessions s
        JOIN  QuizAttempts   q ON q.session_key = s.session_key
    """).fetchall()

    print(f"[{ts()}]   Joined {len(joined)} sessions.")

    # ── Step 2: Compute Bio-Score per session; group by (agent, dow, hour) ──
    bucket = {}   # (agent_id, dow, hour) → [score, ...]

    for r in joined:
        dt  = datetime.fromisoformat(r["started_at"])
        dow = dt.weekday()   # 0=Mon, 6=Sun  (matches day_of_week convention)
        h   = dt.hour
        avg = mod_avg.get(r["module_id"], 300)
        bs  = bio_score(
                  r["score"],
                  r["sprint_time"], r["sprint_tabs"],
                  r["quiz_time"],   r["quiz_tabs"],
                  avg)
        bucket.setdefault((r["agent_id"], dow, h), []).append(bs)

    # ── Step 3: Upsert HourlyBioAggregates ──────────────────────────────────
    for (agent_id, dow, hour), scores in bucket.items():
        cur.execute("""
            INSERT INTO HourlyBioAggregates
                (agent_id, day_of_week, hour_of_day, composite_bio_score, data_points_count)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(agent_id, day_of_week, hour_of_day)
            DO UPDATE SET
                composite_bio_score = excluded.composite_bio_score,
                data_points_count   = excluded.data_points_count
        """, (agent_id, dow, hour,
              round(sum(scores) / len(scores), 2),
              len(scores)))

    # ── Step 4: Update total_modules_completed ───────────────────────────────
    counts = cur.execute("""
        SELECT s.agent_id, COUNT(*) AS cnt
        FROM   SprintSessions s
        JOIN   QuizAttempts   q ON q.session_key = s.session_key
        GROUP  BY s.agent_id
    """).fetchall()

    for r in counts:
        cur.execute("""
            UPDATE AgentProfiles
            SET    total_modules_completed = ?
            WHERE  agent_id = ?
        """, (r["cnt"], r["agent_id"]))

    # ── Step 5: Update calculated_peak_hour / calculated_peak_day ───────────
    for row in cur.execute("SELECT agent_id FROM AgentProfiles").fetchall():
        aid = row["agent_id"]
        best = cur.execute("""
            SELECT day_of_week, hour_of_day
            FROM   HourlyBioAggregates
            WHERE  agent_id = ?
            ORDER  BY composite_bio_score DESC
            LIMIT  1
        """, (aid,)).fetchone()
        if best:
            cur.execute("""
                UPDATE AgentProfiles
                SET    calculated_peak_hour = ?,
                       calculated_peak_day  = ?
                WHERE  agent_id = ?
            """, (best["hour_of_day"], best["day_of_week"], aid))

    # ── Step 6: Rebuild BranchAverageAggregates ─────────────────────────────
    #   Only qualified agents (>= COLD_START_THRESHOLD sessions) contribute
    qualified = cur.execute("""
        SELECT agent_id, branch_id FROM AgentProfiles
        WHERE  total_modules_completed >= ?
    """, (COLD_START_THRESHOLD,)).fetchall()

    branch_bucket = {}   # (branch_id, dow, hour) → [score, ...]
    for a in qualified:
        for r in cur.execute("""
            SELECT day_of_week, hour_of_day, composite_bio_score
            FROM   HourlyBioAggregates
            WHERE  agent_id = ?
        """, (a["agent_id"],)).fetchall():
            k = (a["branch_id"], r["day_of_week"], r["hour_of_day"])
            branch_bucket.setdefault(k, []).append(r["composite_bio_score"])

    for (branch_id, dow, hour), scores in branch_bucket.items():
        cur.execute("""
            INSERT INTO BranchAverageAggregates
                (branch_id, day_of_week, hour_of_day, composite_bio_score, data_points_count)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(branch_id, day_of_week, hour_of_day)
            DO UPDATE SET
                composite_bio_score = excluded.composite_bio_score,
                data_points_count   = excluded.data_points_count
        """, (branch_id, dow, hour,
              round(sum(scores) / len(scores), 2),
              len(scores)))

    con.commit()
    con.close()
    print(f"[{ts()}] Batch job complete.")


if __name__ == "__main__":
    run()
