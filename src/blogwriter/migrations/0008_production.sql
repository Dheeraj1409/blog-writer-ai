-- Production (Topic 14): what each attempt at a stage took, what each call cost, and a post's
-- own cost cap.

-- Each time a worker ran a stage: which worker, when, and how it ended. A post's machine time
-- is the sum of its attempts (the spec's speed target counts machine time, not the hours a post
-- waits for a person or in a retry's back-off). A worker that dies can't close its attempt: the
-- worker that takes the post over closes it as lost, at its last sign of life (its last lease
-- renewal, step saved or call recorded).
CREATE TABLE attempts (
    lease_token  uuid PRIMARY KEY,  -- the lease it ran under
    post_id      bigint NOT NULL REFERENCES posts ON DELETE CASCADE,
    stage        text NOT NULL,
    n            integer NOT NULL CHECK (n >= 1),  -- posts.attempts when it was claimed
    worker       text NOT NULL,  -- host:pid
    started_at   timestamptz NOT NULL DEFAULT now(),
    alive_at     timestamptz NOT NULL DEFAULT now(),  -- its last lease renewal
    ended_at     timestamptz,
    -- done: the stage finished. failed: it raised (error). lost: its lease went (a crash, a
    -- stall, a cancel). released: the worker was stopping and handed the post back.
    outcome      text CHECK (outcome IN ('done', 'failed', 'lost', 'released')),
    error        text,
    CHECK ((ended_at IS NULL) = (outcome IS NULL))
);
CREATE INDEX attempts_post ON attempts (post_id, started_at);

-- The attempt a call was made in (posts.attempts then), for the trace.
ALTER TABLE model_calls ADD COLUMN attempt integer;
-- A month's spend is summed by time (costs.py).
CREATE INDEX model_calls_created ON model_calls (created_at);
CREATE INDEX images_made ON images (made_at);

-- A post's own cost cap, set by a person (`blogwriter post budget`); null: POST_BUDGET_USD.
ALTER TABLE posts ADD COLUMN budget_usd numeric(8, 2) CHECK (budget_usd > 0);

-- Calls recorded before costs were: every one that answered was llama3.2, priced as the
-- gateway's catalog prices it ($0.06 per million tokens in and out). A reply from the gateway's
-- cache cost nothing.
UPDATE model_calls
SET cost_usd = CASE
    WHEN cache IN ('exact_hit', 'semantic_hit') THEN 0
    ELSE round((coalesce(input_tokens, 0) + coalesce(output_tokens, 0)) * 0.06 / 1e6, 6)
END
WHERE cost_usd IS NULL AND error IS NULL AND model = 'llama3.2';
