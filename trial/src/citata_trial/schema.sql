-- The trial app's own data, in its own database (never in the citata database). Idempotent.
CREATE SCHEMA IF NOT EXISTS trial;

CREATE TABLE IF NOT EXISTS trial.tester (
    tester_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code       text NOT NULL UNIQUE CHECK (code ~ '^t[0-9]{2,}$'),  -- what exports and citata's log show
    name       text NOT NULL,                                       -- stays here, never exported
    is_admin   boolean NOT NULL DEFAULT false,
    active     boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- One-time invite codes and sign-in sessions, both stored as SHA-256 of the secret.
CREATE TABLE IF NOT EXISTS trial.invite (
    code_hash  text PRIMARY KEY,
    tester_id  bigint NOT NULL REFERENCES trial.tester,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    used_at    timestamptz
);
CREATE TABLE IF NOT EXISTS trial.login (
    token_hash text PRIMARY KEY,
    tester_id  bigint NOT NULL REFERENCES trial.tester,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS trial.question (
    question_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tester_id   bigint NOT NULL REFERENCES trial.tester,
    text        text NOT NULL CHECK (length(text) BETWEEN 1 AND 2000),
    mode        text NOT NULL CHECK (mode IN ('ask', 'search')),
    as_of       date NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    outcome     text CHECK (outcome IN ('found', 'partial', 'none')),
    comment     text,
    finished_at timestamptz
);

-- A search: typed by the tester in 搜条文, or run by the model while answering.
CREATE TABLE IF NOT EXISTS trial.query (
    query_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    question_id bigint NOT NULL REFERENCES trial.question,
    answer_id   bigint,                                  -- set when the model ran it
    text        text NOT NULL,
    source      text NOT NULL CHECK (source IN ('tester', 'model')),
    match_mode  text,
    hits        jsonb NOT NULL DEFAULT '[]',             -- citations, in rank order
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS trial.answer (
    answer_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    question_id bigint NOT NULL REFERENCES trial.question,
    prompt      text NOT NULL,                           -- the question, or a follow-up
    model       text NOT NULL,
    status      text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'failed')),
    steps       jsonb NOT NULL DEFAULT '[]',             -- tool calls, as they happen
    text        text,
    citations   jsonb NOT NULL DEFAULT '[]',             -- [{ref, citation, title, quote, quote_found, text}]
    messages    jsonb,                                   -- the run's messages, for follow-ups
    error       text,
    rating      text CHECK (rating IN ('right', 'partial', 'wrong')),
    correction  text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);

-- A tester's judgement of a search hit (kind 'hit', source = query) or of a citation in an answer (kind 'cite',
-- source = answer). grade: 2 answers the question / citation right, 1 partly relevant, 0 not relevant / wrong.
CREATE TABLE IF NOT EXISTS trial.judgment (
    judgment_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    question_id bigint NOT NULL REFERENCES trial.question,
    kind        text NOT NULL CHECK (kind IN ('hit', 'cite')),
    source_id   bigint NOT NULL,
    citation    text NOT NULL,
    grade       smallint NOT NULL CHECK (grade IN (0, 1, 2)),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (kind, source_id, citation),
    CHECK (kind = 'hit' OR grade <> 1)
);

-- Where the tester says the answer is, when search or the model missed it.
CREATE TABLE IF NOT EXISTS trial.miss (
    miss_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    question_id bigint NOT NULL REFERENCES trial.question,
    text        text NOT NULL CHECK (length(text) BETWEEN 1 AND 200),
    citation    text,                                    -- resolved by citata, else NULL
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- What the answer's model calls used so far ({requests, input_tokens, output_tokens, cost}; cost in USD as text, absent
-- when unknown), kept up to date while the answer runs. Added after the first deployments, hence ALTER.
ALTER TABLE trial.answer ADD COLUMN IF NOT EXISTS usage jsonb;
-- When the answer got its turn (answers beyond TRIAL_MAX_RUNNING wait first); its time is counted from here.
ALTER TABLE trial.answer ADD COLUMN IF NOT EXISTS started_at timestamptz;
-- Whether citata had more hits than the search returned; NULL where not recorded (searches before this column).
ALTER TABLE trial.query ADD COLUMN IF NOT EXISTS truncated boolean;
-- whether the tester chose another day than the day they asked on (as_of alone cannot say: today moves on)
ALTER TABLE trial.question ADD COLUMN IF NOT EXISTS other_day boolean NOT NULL DEFAULT false;
-- whether the version a note names was in force on the question's day; null where that was not recorded
ALTER TABLE trial.miss ADD COLUMN IF NOT EXISTS in_force boolean;
-- when the rating or the right answer was last given; null where that was not recorded
ALTER TABLE trial.answer ADD COLUMN IF NOT EXISTS rated_at timestamptz;

CREATE INDEX IF NOT EXISTS question_tester ON trial.question (tester_id, created_at);
CREATE INDEX IF NOT EXISTS answer_question ON trial.answer (question_id);
CREATE INDEX IF NOT EXISTS query_question ON trial.query (question_id);
