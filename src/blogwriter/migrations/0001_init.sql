-- A post is a job that moves through fixed stages (jobs.STAGES). A worker runs one stage at a
-- time under a lease; two of the stages are approvals, where the job waits for a person.
-- Inside a stage, each finished step is saved, so a stage that runs again after a crash skips
-- them: a crash costs at most the step it was in.

-- A site we write for. Its profile (voice, approved claims, image style, WordPress login)
-- comes with brand setup (Topic 2).
CREATE TABLE brands (
    brand_id    integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    slug        text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9][a-z0-9-]*$'),
    name        text NOT NULL CHECK (name <> ''),
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- A post and its job.
CREATE TABLE posts (
    post_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    brand_id      integer NOT NULL REFERENCES brands,
    topic         text NOT NULL CHECK (topic <> ''),
    language      text NOT NULL CHECK (language IN ('en', 'hinglish')),
    target_words  integer NOT NULL CHECK (target_words BETWEEN 300 AND 4000),
    audience      text,  -- null: the brand's default audience
    -- The stage it's at. Keep in step with jobs.STAGES.
    stage         text NOT NULL DEFAULT 'research' CHECK (stage IN (
                      'research', 'outline', 'approve_outline', 'draft', 'score',
                      'approve_final', 'publish')),
    -- queued: a worker may run the stage, from run_after on. running: a worker holds the
    -- lease. waiting: the stage is an approval. failed: gave up (`blogwriter retry` queues it
    -- again). done: drafted in WordPress.
    state         text NOT NULL DEFAULT 'queued' CHECK (state IN (
                      'queued', 'running', 'waiting', 'failed', 'done', 'cancelled')),
    detail        text,  -- what the stage is doing now, e.g. "checking draft 2"
    attempts      integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),  -- at this stage
    run_after     timestamptz NOT NULL DEFAULT now(),  -- back-off after a failed attempt
    -- The running worker's token. Every write it makes checks it, so a worker that lost the
    -- lease (presumed dead, or the post was cancelled) can't write over the one that took over.
    lease_token   uuid,
    lease_until   timestamptz,  -- past it, the stage may be taken over
    error         text,  -- the last failed attempt's
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    CHECK ((state = 'running') = (lease_token IS NOT NULL)),
    CHECK ((lease_token IS NULL) = (lease_until IS NULL)),
    CHECK (state <> 'waiting' OR stage IN ('approve_outline', 'approve_final'))
);
CREATE INDEX posts_runnable ON posts (post_id) WHERE state IN ('queued', 'running');

-- Each stage a post has entered: when it started and finished, and what it produced (the
-- brief, the outline, the scorecard, ...). An approval's output is what the person approved.
CREATE TABLE stage_runs (
    post_id      bigint NOT NULL REFERENCES posts ON DELETE CASCADE,
    stage        text NOT NULL,
    started_at   timestamptz NOT NULL DEFAULT now(),  -- the first attempt's start
    finished_at  timestamptz,
    output       jsonb,
    PRIMARY KEY (post_id, stage),
    CHECK ((finished_at IS NULL) = (output IS NULL))
);

-- A finished step inside a stage: a page read, a draft, a check.
CREATE TABLE steps (
    post_id      bigint NOT NULL,
    stage        text NOT NULL,
    key          text NOT NULL CHECK (key <> ''),  -- unique in its stage, e.g. "draft:2"
    output       jsonb NOT NULL,
    finished_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (post_id, stage, key),
    FOREIGN KEY (post_id, stage) REFERENCES stage_runs ON DELETE CASCADE
);

-- Every model call, failed ones too: the trace the spec asks for (prompt version, model,
-- tokens, cost, time), and the input to cost per post and per agent.
CREATE TABLE model_calls (
    call_id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    post_id         bigint REFERENCES posts ON DELETE CASCADE,  -- null: `blogwriter check`
    stage           text,
    step            text,  -- null: called outside a step
    role            text NOT NULL,  -- the agent; also the gateway feature
    prompt          text NOT NULL,  -- e.g. outline
    prompt_version  text NOT NULL,
    requested       text NOT NULL,  -- the tier or model id asked for
    model           text,  -- the model that answered (null: the call failed)
    request_id      text,  -- the gateway's, to find its trace
    cache           text,  -- the gateway's x-gateway-cache: hit, miss, ...
    input_tokens    integer,
    output_tokens   integer,
    cost_usd        numeric(12, 6),  -- null: not reported (the gateway doesn't send it yet)
    ms              integer NOT NULL,
    error           text,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX model_calls_post ON model_calls (post_id, call_id);
