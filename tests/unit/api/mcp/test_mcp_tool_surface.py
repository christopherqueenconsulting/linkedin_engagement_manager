"""The surface drift guard: per scope and per verb, what the scope GRANTS equals what its tools CALL.

`docs/agent-mcp-plan.md` §3.2 ("the set of `(verb, path)` grants per scope must equal the tool
registry's set for that scope, in both directions"). P2 shipped the grants; P3 ships the registry, so
the two are tied here:

- a grant no tool calls is surface an MCP token can reach for no reason, so it fails the build;
- a call no grant covers is a tool that would be refused at its first inner request, so it fails too.

Templated grants (`_SCOPE_PATH_PATTERN_METHODS`) are compared by the registry's own template
literal (`/posts/{post_id}`), which the pattern must match the way it matches a real request.
"""

import re
from typing import Any

import pytest

from cqc_lem.api.mcp import tools as registry
from cqc_lem.api.mcp.loopback import route_path

pytestmark = pytest.mark.unit

MCP_SCOPES = ("mcp", "mcp_outreach")


@pytest.fixture(scope="module")
def main_mod() -> Any:
    from cqc_lem.api import main

    return main


def _granted(main_mod: Any, scope: str) -> set[tuple[str, str]]:
    """Every literal `(verb, path)` the scope is granted."""
    return {(verb, path) for path, verbs in main_mod._SCOPE_PATH_METHODS[scope].items()
            for verb in verbs}


def _pattern_granted(main_mod: Any, scope: str, verb: str, path: str) -> bool:
    return any(pattern.fullmatch(_concrete(path)) and verb in verbs
               for pattern, verbs in main_mod._SCOPE_PATH_PATTERN_METHODS.get(scope, ()))


@pytest.mark.parametrize("scope", MCP_SCOPES)
def test_every_grant_is_called_by_a_tool(main_mod: Any, scope: str) -> None:
    unused = _granted(main_mod, scope) - registry.registry_grants(scope)
    assert unused == set(), f"{scope} grants paths no tool calls: {sorted(unused)}"


def _concrete(path: str) -> str:
    """A registry template with each `{param}` filled by a sample id, as a real call would be."""
    return re.sub(r"\{[^}]+\}", "12", path)


@pytest.mark.parametrize("scope", MCP_SCOPES)
def test_every_templated_grant_is_called_by_a_tool(main_mod: Any, scope: str) -> None:
    templated = [call for call in registry.registry_grants(scope) if "{" in call[1]]
    for pattern, verbs in main_mod._SCOPE_PATH_PATTERN_METHODS.get(scope, ()):
        assert any(pattern.fullmatch(_concrete(path)) and verb in verbs
                   for verb, path in templated), f"{scope} grants {pattern.pattern} but no tool calls it"


# Paths a templated grant must never open: siblings, deeper paths, and non-numeric ids.
_MUST_NOT_MATCH = ("/posts/bulk_update", "/posts/abc", "/posts/12/x", "/posts/", "/posts/12a",
                   "/posts/-1", "/posts/1.5", "/posts/%31")


@pytest.mark.parametrize("scope", MCP_SCOPES)
def test_no_templated_grant_is_over_broad(main_mod: Any, scope: str) -> None:
    """Each pattern accepts a numeric id and nothing a looser `[^/]+` or `.*` would also let in."""
    for pattern, _verbs in main_mod._SCOPE_PATH_PATTERN_METHODS.get(scope, ()):
        assert "[0-9]+" in pattern.pattern and "[^/]" not in pattern.pattern
        assert ".*" not in pattern.pattern and ".+" not in pattern.pattern
        for path in _MUST_NOT_MATCH:
            assert not pattern.fullmatch(path), f"{pattern.pattern} opens {path}"
        assert pattern.fullmatch("/posts/12")


@pytest.mark.parametrize("scope", MCP_SCOPES)
def test_every_tool_call_is_granted(main_mod: Any, scope: str) -> None:
    literal = _granted(main_mod, scope)
    missing = {(verb, path) for verb, path in registry.registry_grants(scope)
               if (verb, path) not in literal and not _pattern_granted(main_mod, scope, verb, path)}
    assert missing == set(), f"{scope} tools call paths it is not granted: {sorted(missing)}"


@pytest.mark.parametrize("scope", MCP_SCOPES)
def test_the_resolver_agrees_for_every_tool_call(main_mod: Any, scope: str) -> None:
    """The real resolver, not the tables: each call is allowed, and every other verb refused.

    "Other" is every verb no tool sends to that path (W2: exactly one write verb per write call).
    """
    grants = registry.registry_grants(scope)
    for verb, path in grants:
        concrete = path.replace("{post_id}", "12")
        assert main_mod._scope_allows(scope, f"/api{concrete}", verb), (scope, verb, path)
        called = {v for v, p in grants if p == path}
        for other in {"GET", "POST", "PUT", "PATCH", "DELETE"} - called:
            assert not main_mod._scope_allows(scope, f"/api{concrete}", other), (scope, other, path)


def test_mcp_cannot_reach_the_outreach_only_calls(main_mod: Any) -> None:
    extra = registry.registry_grants("mcp_outreach") - registry.registry_grants("mcp")
    assert extra, "mcp_outreach must add something"
    for verb, path in extra:
        assert not main_mod._scope_allows("mcp", f"/api{path}", verb), path


def test_the_post_pattern_crosses_no_segment(main_mod: Any) -> None:
    for scope in MCP_SCOPES:
        assert main_mod._scope_allows(scope, "/api/posts/12", "GET")
        assert not main_mod._scope_allows(scope, "/api/posts/12/extra", "GET")
        assert not main_mod._scope_allows(scope, "/api/posts/12", "DELETE")
        assert not main_mod._scope_allows(scope, "/api/posts/bulk_update", "POST")


def test_every_tool_call_resolves_to_a_real_route_on_its_verb(main_mod: Any) -> None:
    """A call whose path is no route for its verb would 404/405 (or 307) on every use."""
    served = {(verb, main_mod._scope_path(r.path))
              for r in main_mod._walk_routes(main_mod.app.routes)
              for verb in (getattr(r, "methods", None) or ())}
    for spec in registry.TOOLS:
        for verb, path in registry.all_calls(spec):
            assert (verb, path) in served, (spec.name, verb, path)
            if "{" not in path:
                real = route_path(path, verb)
                assert real.startswith("/api/"), path
                assert (verb, main_mod._scope_path(real)) in served, (spec.name, verb, real)


def test_a_write_route_resolves_to_its_own_spelling(main_mod: Any) -> None:
    """`POST /schedule_post/` is declared WITH a slash; asking without it would be a 307."""
    assert route_path("/schedule_post", "POST") == "/api/schedule_post/"
    assert route_path("/update_post", "POST") == "/api/update_post/"
    assert route_path("/schedule_dm", "POST") == "/api/schedule_dm"


def test_a_scope_call_is_granted_only_to_its_own_scope(main_mod: Any) -> None:
    """`scope_calls` (#2690): `mcp_outreach` reads the review items, `mcp` only the counts."""
    spec = registry.TOOLS_BY_NAME["lem_get_review_queue"]
    assert registry.calls_for(spec, "mcp") == (("GET", "/review/summary"),)
    assert set(registry.calls_for(spec, "mcp_outreach")) == {("GET", "/review/summary"),
                                                            ("GET", "/review/queue")}
    assert ("GET", "/review/queue") not in registry.registry_grants("mcp")
    assert not main_mod._scope_allows("mcp", "/api/review/queue", "GET")
    assert main_mod._scope_allows("mcp_outreach", "/api/review/queue", "GET")
    for scope in MCP_SCOPES:
        assert not main_mod._scope_allows(scope, "/api/review/bulk", "POST")
        assert not main_mod._scope_allows(scope, "/api/review/comment-posted", "POST")
