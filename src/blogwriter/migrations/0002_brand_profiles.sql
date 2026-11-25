-- Brand profiles, versioned. `blogwriter brand setup` saves a new version when the brand's
-- files change; a post keeps the version it was queued with, so a post (and an eval run) can be
-- reproduced after the brand's voice or claims change.
CREATE TABLE brand_profiles (
    brand_id    integer NOT NULL REFERENCES brands ON DELETE CASCADE,
    version     integer NOT NULL CHECK (version > 0),
    profile     jsonb NOT NULL,  -- brand.Profile: voice, claims, defaults, image style, samples
    sha256      text NOT NULL,  -- of the profile: a setup that changes nothing adds no version
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (brand_id, version)
);

-- Null only for posts queued before profiles existed (Topic 1 dev rows); new posts need one.
ALTER TABLE posts ADD COLUMN profile_version integer;
ALTER TABLE posts ADD FOREIGN KEY (brand_id, profile_version)
    REFERENCES brand_profiles (brand_id, version);

-- The WordPress login. The application password is encrypted by the app (crypto.py: AES-GCM,
-- keys from SECRET_KEYS, which never reach the database) and bound to its brand. It is kept out
-- of the profile, so it can't end up in a prompt or a log.
ALTER TABLE brands
    ADD COLUMN wp_url text,
    ADD COLUMN wp_user text,
    ADD COLUMN wp_password text,  -- "<key id>:<base64 nonce + ciphertext>"
    ADD CHECK ((wp_url IS NULL) = (wp_user IS NULL) AND (wp_user IS NULL) = (wp_password IS NULL));
