-- The images a post's pictures were made from (images.py), and the option a person picked for
-- each picture. The bytes live here, beside the steps they belong to, so any worker can resume a
-- stage or publish a post: there is no disk shared between workers. A post's images are a few
-- hundred kB each, sized for the blog, about 3 MB a post at 3 options for 5 pictures.

CREATE TABLE images (
    image_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    post_id     bigint NOT NULL REFERENCES posts ON DELETE CASCADE,
    picture     text NOT NULL,  -- cover, or the section it follows: section-3
    -- A hash of what was asked (provider, model, size, quality, options, prompt): a stage that
    -- runs again finds the images it already paid for, and a changed prompt asks again.
    request     text NOT NULL,
    option      smallint NOT NULL CHECK (option >= 1),
    provider    text NOT NULL,
    model       text NOT NULL,
    prompt      text NOT NULL,
    request_id  text,  -- the provider's, to trace a call there
    bytes       bytea NOT NULL,  -- JPEG, sized for the blog
    sha256      text NOT NULL,
    width       integer NOT NULL,
    height      integer NOT NULL,
    cost_usd    numeric(10, 4),  -- null: free (placeholder)
    ms          integer NOT NULL,  -- the call's, shared by the options it made
    made_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (post_id, picture, request, option)
);

-- The person's pick, one per picture. Without one, a picture shows its first option.
CREATE TABLE image_picks (
    post_id     bigint NOT NULL REFERENCES posts ON DELETE CASCADE,
    picture     text NOT NULL,
    image_id    bigint NOT NULL REFERENCES images ON DELETE CASCADE,
    picked_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (post_id, picture)
);
