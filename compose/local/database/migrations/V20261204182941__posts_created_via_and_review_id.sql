-- MCP posts phase 2 (issue #2927, epic #2923): provenance for a post an MCP agent wrote.
--
-- created_via   'mcp' when an MCP seat created or last rewrote the post's text. Drives the held-lane
--               "Agent-created" badge, the bulk-approve refusal, the auto-approve exclusion and the
--               voice-exemplar exclusion. NULL = unknown / a person's own post; nothing is backfilled,
--               because a guess is not provenance.
-- confirmed_via who confirmed a reviewed draft (reserved for the later confirm tools).
-- mcp_review_id the review a post was committed from; UNIQUE so a retried confirm can never make a
--               second post (MySQL allows many NULLs under a unique index).
--
-- Additive only: three NULLable columns and one unique index. VARCHAR, not ENUM, so a later writer
-- needs no migration.
ALTER TABLE posts
    ADD COLUMN created_via VARCHAR(16) NULL,
    ADD COLUMN confirmed_via VARCHAR(24) NULL,
    ADD COLUMN mcp_review_id CHAR(34) NULL,
    ADD UNIQUE INDEX uq_posts_mcp_review_id (mcp_review_id);
