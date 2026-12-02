-- The review page (review.py): at an approval a person may send the post back to an earlier stage
-- instead of saying yes: the outline planned again with their note, or the draft checked again
-- after their edit (jobs.rewind). The stage sent back to, and every stage after it, are
-- unfinished again but keep their last output: the stage's base, and what the page shows while
-- it runs. So a finished stage has an output, and no longer the reverse.
ALTER TABLE stage_runs DROP CONSTRAINT stage_runs_check;
ALTER TABLE stage_runs ADD CHECK (finished_at IS NULL OR output IS NOT NULL);

-- What a person asked the planner for: the outline stage plans again with the latest note.
CREATE TABLE outline_notes (
    post_id     bigint NOT NULL REFERENCES posts ON DELETE CASCADE,
    n           integer NOT NULL CHECK (n >= 1),
    note        text NOT NULL CHECK (note <> '' AND length(note) <= 1000),
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (post_id, n)
);

-- The post's text as a person edited it before the final approval. Revision 0 is the writer's,
-- as the checkers left it, saved with the first edit: the "before" of the spec's human edit
-- effort (the share of words the person changes before approving). The draft stage checks the
-- latest revision instead of writing.
CREATE TABLE revisions (
    post_id     bigint NOT NULL REFERENCES posts ON DELETE CASCADE,
    n           integer NOT NULL CHECK (n >= 0),
    draft       jsonb NOT NULL,  -- writer.Draft
    changed     text[] NOT NULL DEFAULT '{}',  -- from the revision before: title, meta, slug, parts
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (post_id, n)
);
