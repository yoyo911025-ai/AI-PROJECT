-- ============================================================
--  Bio-Rhythm Analytics Engine  |  schema.sql
--  SQLite compatible.  day_of_week: 0=Mon ... 6=Sun (ISO weekday - 1)
-- ============================================================
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS Branches (
    branch_id   INTEGER PRIMARY KEY,
    branch_name VARCHAR(100) NOT NULL
);

CREATE TABLE IF NOT EXISTS Teams (
    team_id     INTEGER PRIMARY KEY,
    team_name   VARCHAR(100) NOT NULL,
    branch_id   INTEGER      NOT NULL,
    FOREIGN KEY (branch_id) REFERENCES Branches(branch_id)
);

-- ── Agent baseline (updated nightly by batch job) ─────────────────
CREATE TABLE IF NOT EXISTS AgentProfiles (
    agent_id                INTEGER PRIMARY KEY,
    agent_name              VARCHAR(100) NOT NULL,
    team_id                 INTEGER      NOT NULL,
    branch_id               INTEGER      NOT NULL,
    calculated_peak_hour    INTEGER,          -- 0-23, set by batch job
    calculated_peak_day     INTEGER,          -- 0-6 (0=Mon), set by batch job
    total_modules_completed INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (team_id)   REFERENCES Teams(team_id),
    FOREIGN KEY (branch_id) REFERENCES Branches(branch_id)
);
CREATE INDEX IF NOT EXISTS idx_agent_branch_team ON AgentProfiles(branch_id, team_id);

-- ── Module normalization data ─────────────────────────────────────
CREATE TABLE IF NOT EXISTS ModuleDifficultyBaseline (
    module_id               INTEGER PRIMARY KEY,
    module_name             VARCHAR(200) NOT NULL,
    average_completion_time INTEGER      NOT NULL,  -- total session avg (sprint+quiz), seconds
    average_pass_rate       DECIMAL(5,2) NOT NULL
);

-- ── Raw event logs ────────────────────────────────────────────────
-- session_key ties one SprintSession to one QuizAttempt
CREATE TABLE IF NOT EXISTS SprintSessions (
    session_id          INTEGER   PRIMARY KEY AUTOINCREMENT,
    session_key         TEXT      NOT NULL UNIQUE,   -- FK to QuizAttempts.session_key
    agent_id            INTEGER   NOT NULL,
    module_id           INTEGER   NOT NULL,
    completion_time_sec INTEGER   NOT NULL,          -- time spent on the sprint/reading phase
    tab_switches        INTEGER   NOT NULL DEFAULT 0,
    started_at          TIMESTAMP NOT NULL,
    FOREIGN KEY (agent_id)  REFERENCES AgentProfiles(agent_id),
    FOREIGN KEY (module_id) REFERENCES ModuleDifficultyBaseline(module_id)
);
CREATE INDEX IF NOT EXISTS idx_sprint_agent_time ON SprintSessions(agent_id, started_at);

CREATE TABLE IF NOT EXISTS QuizAttempts (
    attempt_id          INTEGER      PRIMARY KEY AUTOINCREMENT,
    session_key         TEXT         NOT NULL UNIQUE,   -- must match SprintSessions.session_key
    agent_id            INTEGER      NOT NULL,
    module_id           INTEGER      NOT NULL,
    score               DECIMAL(5,2) NOT NULL,   -- 0-100
    completion_time_sec INTEGER      NOT NULL,   -- time spent on the quiz phase
    tab_switches        INTEGER      NOT NULL DEFAULT 0,
    attempted_at        TIMESTAMP    NOT NULL,
    FOREIGN KEY (agent_id)  REFERENCES AgentProfiles(agent_id),
    FOREIGN KEY (module_id) REFERENCES ModuleDifficultyBaseline(module_id)
);
CREATE INDEX IF NOT EXISTS idx_quiz_agent_time ON QuizAttempts(agent_id, attempted_at);

-- ── Aggregated heatmap tables (populated by batch job only) ───────
CREATE TABLE IF NOT EXISTS HourlyBioAggregates (
    aggregate_id        INTEGER      PRIMARY KEY AUTOINCREMENT,
    agent_id            INTEGER      NOT NULL,
    day_of_week         INTEGER      NOT NULL,   -- 0=Mon, 6=Sun
    hour_of_day         INTEGER      NOT NULL,   -- 0-23
    composite_bio_score DECIMAL(6,2) NOT NULL,
    data_points_count   INTEGER      NOT NULL DEFAULT 0,
    FOREIGN KEY (agent_id) REFERENCES AgentProfiles(agent_id),
    UNIQUE(agent_id, day_of_week, hour_of_day)         -- required for ON CONFLICT upsert
);
CREATE INDEX IF NOT EXISTS idx_hourly_agent_dh ON HourlyBioAggregates(agent_id, day_of_week, hour_of_day);

CREATE TABLE IF NOT EXISTS BranchAverageAggregates (
    aggregate_id        INTEGER      PRIMARY KEY AUTOINCREMENT,
    branch_id           INTEGER      NOT NULL,
    day_of_week         INTEGER      NOT NULL,
    hour_of_day         INTEGER      NOT NULL,
    composite_bio_score DECIMAL(6,2) NOT NULL,
    data_points_count   INTEGER      NOT NULL DEFAULT 0,
    FOREIGN KEY (branch_id) REFERENCES Branches(branch_id),
    UNIQUE(branch_id, day_of_week, hour_of_day)        -- required for ON CONFLICT upsert
);
CREATE INDEX IF NOT EXISTS idx_branch_avg_dh ON BranchAverageAggregates(branch_id, day_of_week, hour_of_day);
