-- The research agent's searches and the pages it opened, per post (tools.py). The pages' text
-- is the evidence: each fact in the brief quotes one (Topic 4), and the fact-checker reads them.
-- A search, and a page, happens at most once per post, so a stage that runs again after a crash
-- fetches nothing new; the budgets (MAX_SEARCHES, MAX_PAGES) count these rows.

CREATE TABLE searches (
    post_id      bigint NOT NULL REFERENCES posts ON DELETE CASCADE,
    query        text NOT NULL CHECK (query <> ''),
    provider     text NOT NULL,
    hits         jsonb NOT NULL,  -- [{url, title, snippet, source, tier, rank}], the provider's order
    ms           integer NOT NULL,
    searched_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (post_id, query)
);

CREATE TABLE pages (
    page_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    post_id      bigint NOT NULL REFERENCES posts ON DELETE CASCADE,
    url          text NOT NULL,  -- normalized, as a search returned it
    -- read: its text is kept. skipped: not opened (not a source, robots.txt, not a page or a
    -- PDF, a private address). failed: opened, nothing usable (an HTTP error, too large, too
    -- little text, too slow). Skipped pages don't count against the budget.
    status       text NOT NULL CHECK (status IN ('read', 'skipped', 'failed')),
    reason       text,
    source       text NOT NULL,  -- sources.Kind: government, research, institute, ..., blocked
    tier         smallint CHECK (tier BETWEEN 1 AND 3),  -- null: not a source
    final_url    text,  -- after redirects
    format       text CHECK (format IN ('html', 'pdf', 'text')),
    title        text,
    site         text,
    published    date,
    text         text,
    sha256       text,  -- of text
    page_starts  integer[] NOT NULL DEFAULT '{}',  -- a PDF's: where each page starts in text
    flags        text[] NOT NULL DEFAULT '{}',  -- text aimed at a model, truncation, ...
    bytes        integer,
    ms           integer,
    fetched_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (post_id, url),
    CHECK ((status = 'read') = (text IS NOT NULL)),
    CHECK ((text IS NULL) = (sha256 IS NULL)),
    CHECK ((status = 'read') = (reason IS NULL))
);
