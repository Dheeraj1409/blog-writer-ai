-- Eval runs (evals.py): the test set of topics, queued as ordinary posts and run by the ordinary
-- worker, so an eval measures the pipeline as it really runs (leases, retries, resume). An eval
-- post differs in three ways (jobs.py): its outline is approved without waiting for a person,
-- it is never published, and its model calls skip the gateway's cache, so time and cost are
-- measured, not served.
CREATE TABLE eval_runs (
    run_id           integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name             text NOT NULL UNIQUE CHECK (name ~ '^[a-z0-9][a-z0-9._-]*$'),
    -- Another run whose briefs this one starts from: its posts begin at the outline, so a change
    -- to a later stage is measured on the same research, without the web (which changes, and
    -- rate-limits) and without paying for research again.
    base_run         integer REFERENCES eval_runs,
    brand_id         integer NOT NULL REFERENCES brands,
    testset_sha256   text NOT NULL,  -- of evals/topics.yaml when the run was made
    settings         jsonb NOT NULL,  -- the model asked for per agent, the search provider
    created_at       timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE posts
    ADD COLUMN eval_run integer REFERENCES eval_runs ON DELETE CASCADE,
    ADD COLUMN eval_item text,  -- the topic's id in evals/topics.yaml
    ADD CHECK ((eval_run IS NULL) = (eval_item IS NULL)),
    ADD UNIQUE (eval_run, eval_item);
