"""
app_3.py  —  Bio-Rhythm Analytics Engine  |  Flask Backend
Run:  python app_3.py
Serves index.html at / and API at /api/*

On first startup: creates schema, seeds data, runs batch job.
"""

import os
import sqlite3
import importlib
from flask import Flask, jsonify, request, send_file

DB_PATH     = "biorhythm.db"
SCHEMA_PATH = "schema.sql"
SEED_PATH   = "seed.sql"
COLD_START  = 10   # min sessions for personal baseline

app = Flask(__name__)

# ── DB helpers ────────────────────────────────────────────────────────────
def get_db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    """Create schema, seed data, run initial batch — only when DB is blank."""
    con = get_db()
    with open(SCHEMA_PATH) as f:
        con.executescript(f.read())
    # Check if already seeded
    count = con.execute("SELECT COUNT(*) FROM Branches").fetchone()[0]
    if count == 0:
        print("[init] Seeding master data + raw logs …")
        with open(SEED_PATH) as f:
            con.executescript(f.read())
        con.commit()
        con.close()
        print("[init] Running initial batch job …")
        import batch_job
        batch_job.run()
    else:
        con.close()

# ── Routes ────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return send_file("index.html")

@app.route("/api/filters")
def api_filters():
    """Return branches, teams, agents for dropdown population."""
    con = get_db()
    branches = [dict(r) for r in con.execute("SELECT branch_id, branch_name FROM Branches ORDER BY branch_id")]
    teams    = [dict(r) for r in con.execute("SELECT team_id, team_name, branch_id FROM Teams ORDER BY team_id")]
    agents   = [dict(r) for r in con.execute("""
        SELECT agent_id, agent_name, team_id, branch_id,
               total_modules_completed, calculated_peak_hour, calculated_peak_day
        FROM   AgentProfiles
        ORDER  BY agent_id
    """)]
    con.close()
    return jsonify({"branches": branches, "teams": teams, "agents": agents})

@app.route("/api/heatmap")
def api_heatmap():
    """
    Query params:
      scope = all | branch | team | agent
      id    = <int>  (branch_id / team_id / agent_id depending on scope)

    Returns:
      grid       : list[7][24]  — grid[dow][hour] = {score, count} | null
      cold_start : bool
      meta       : {cold_start, modules_completed, peak_hour, peak_day}
    """
    scope  = request.args.get("scope", "all")
    id_val = request.args.get("id", type=int)

    con   = get_db()
    grid  = [[None] * 24 for _ in range(7)]
    cold_start = False
    meta  = {}

    if scope == "agent" and id_val:
        agent = con.execute(
            "SELECT * FROM AgentProfiles WHERE agent_id = ?", (id_val,)
        ).fetchone()

        if agent:
            cold_start = agent["total_modules_completed"] < COLD_START
            meta = {
                "cold_start":         cold_start,
                "modules_completed":  agent["total_modules_completed"],
                "peak_hour":          agent["calculated_peak_hour"],
                "peak_day":           agent["calculated_peak_day"],
            }

            if cold_start:
                # Use branch average as fallback
                rows = con.execute("""
                    SELECT day_of_week, hour_of_day,
                           composite_bio_score, data_points_count
                    FROM   BranchAverageAggregates
                    WHERE  branch_id = ?
                """, (agent["branch_id"],)).fetchall()
            else:
                rows = con.execute("""
                    SELECT day_of_week, hour_of_day,
                           composite_bio_score, data_points_count
                    FROM   HourlyBioAggregates
                    WHERE  agent_id = ?
                """, (id_val,)).fetchall()

    elif scope == "team" and id_val:
        rows = con.execute("""
            SELECT h.day_of_week, h.hour_of_day,
                   AVG(h.composite_bio_score)  AS composite_bio_score,
                   SUM(h.data_points_count)    AS data_points_count
            FROM   HourlyBioAggregates h
            JOIN   AgentProfiles a ON a.agent_id = h.agent_id
            WHERE  a.team_id = ?
              AND  a.total_modules_completed >= ?
            GROUP  BY h.day_of_week, h.hour_of_day
        """, (id_val, COLD_START)).fetchall()

    elif scope == "branch" and id_val:
        rows = con.execute("""
            SELECT h.day_of_week, h.hour_of_day,
                   AVG(h.composite_bio_score)  AS composite_bio_score,
                   SUM(h.data_points_count)    AS data_points_count
            FROM   HourlyBioAggregates h
            JOIN   AgentProfiles a ON a.agent_id = h.agent_id
            WHERE  a.branch_id = ?
              AND  a.total_modules_completed >= ?
            GROUP  BY h.day_of_week, h.hour_of_day
        """, (id_val, COLD_START)).fetchall()

    else:  # all
        rows = con.execute("""
            SELECT h.day_of_week, h.hour_of_day,
                   AVG(h.composite_bio_score)  AS composite_bio_score,
                   SUM(h.data_points_count)    AS data_points_count
            FROM   HourlyBioAggregates h
            JOIN   AgentProfiles a ON a.agent_id = h.agent_id
            WHERE  a.total_modules_completed >= ?
            GROUP  BY h.day_of_week, h.hour_of_day
        """, (COLD_START,)).fetchall()

    for r in rows:
        d, h = int(r["day_of_week"]), int(r["hour_of_day"])
        if 0 <= d <= 6 and 0 <= h <= 23:
            grid[d][h] = {
                "score": round(float(r["composite_bio_score"]), 1),
                "count": int(r["data_points_count"]),
            }

    con.close()
    return jsonify({"grid": grid, "cold_start": cold_start, "meta": meta})

@app.route("/api/run_batch", methods=["POST"])
def api_run_batch():
    """Trigger the batch job on demand (simulates the nightly cron run)."""
    try:
        import batch_job
        importlib.reload(batch_job)
        batch_job.run()
        return jsonify({"status": "ok", "message": "Batch job completed successfully."})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


if __name__ == "__main__":
    init_db()
    app.run(debug=True, port=5003)
