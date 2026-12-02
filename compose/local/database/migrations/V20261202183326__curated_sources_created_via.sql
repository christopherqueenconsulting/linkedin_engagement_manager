-- MCP P7 (issue #2691, owner ruling O9, docs/agent-mcp-plan.md §8): record WHO created each curated
-- source, the same provenance outreach_funnel_targets.created_via has carried since W2
-- (V20261124083939). The plan's "created_via on outreach_targets" is that existing column; only
-- curated_sources lacked one.
--
-- Values (cqc_lem.platform.db.enums.CreatedVia): 'ui' a person's own signed-in session, 'mcp' the
-- user's coding agent over the MCP gate, 'agent' an agent/operator machine seat on the REST API,
-- 'pipeline' a LEM collector (RSS allowlist, gov data, the feed/roster hook).
--
-- `platform` is NOT this: it names where the CONTENT lives (linkedin, rss, gov_data, manual), and a
-- LinkedIn URL pasted in the SPA is platform 'linkedin' yet was created by a person.
--
-- Additive only: one NULLable VARCHAR, no default, no index. NULL = unknown, which is every row that
-- exists today; nothing is backfilled, because a guess is not provenance. VARCHAR, not ENUM, so a
-- later writer needs no migration (same reasoning as V20261124083939).
ALTER TABLE curated_sources
    ADD COLUMN created_via VARCHAR(32) NULL;
