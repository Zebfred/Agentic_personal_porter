"""Offline unit tests for PR 1 Security & Multi-Tenant Hardening."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
import jwt
import pytest

from src.app import app
from src.database.mongo_client.connection import MongoConnectionManager
from src.database.mongo_storage import SovereignMongoStorage
from src.utils.path_utils import get_project_root


@pytest.fixture(autouse=True)
def _bind_mongomock(mock_mongo: MagicMock) -> None:
    """Bind MongoConnectionManager to the isolated mongomock client."""
    MongoConnectionManager._client = mock_mongo
    SovereignMongoStorage._indexes_ensured = False


def _jwt_header(
    email: str = "alice@example.com",
    username: str = "alice",
    role: str = "user",
) -> dict[str, str]:
    token = jwt.encode(
        {"email": email, "username": username, "role": role, "account_type": "hero"},
        "dummy_test_jwt_secret_key",
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


def test_admin_rbac_enforced_on_wake_and_jira_jules_routes() -> None:
    """Standard users receive 403 on infrastructure wake and Jira/Jules integration routes."""
    client = app.test_client()
    user_hdrs = _jwt_header(role="user")

    assert client.post("/api/wake_infrastructure", headers=user_hdrs).status_code == 403
    assert client.get("/api/integrations/jira/status", headers=user_hdrs).status_code == 403
    assert client.post("/api/integrations/jira/sync", json={}, headers=user_hdrs).status_code == 403
    assert (
        client.post(
            "/api/integrations/jira/speckit-push",
            json={"feature_dir": "specs/003-first-serving-hub-api"},
            headers=user_hdrs,
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/integrations/jules/dispatch",
            json={"jira_key": "LOCAL-T001", "task_id": "T001"},
            headers=user_hdrs,
        ).status_code
        == 403
    )

    admin_hdrs = _jwt_header(role="admin")
    with patch("src.integrations.gcp_compute_client.GCPComputeClient") as mock_gcp:
        mock_gcp.return_value.wake_instance.return_value = True
        resp = client.post("/api/wake_infrastructure", headers=admin_hdrs)
        assert resp.status_code == 200
        assert resp.get_json()["woke_instance"] is True


def test_jira_jules_path_boundary_rejects_traversal_and_sibling_prefix() -> None:
    """feature_dir traversal and sibling-directory prefix bypasses must return 400."""
    client = app.test_client()
    admin_hdrs = _jwt_header(role="admin")
    sibling_name = f"../{get_project_root().name}_evil/specs/003-first-serving-hub-api"

    for bad_dir in ("../outside", sibling_name):
        r_status = client.get(
            f"/api/integrations/jira/status?feature_dir={bad_dir}", headers=admin_hdrs
        )
        assert r_status.status_code == 400

        r_push = client.post(
            "/api/integrations/jira/speckit-push",
            json={"feature_dir": bad_dir, "dry_run": True},
            headers=admin_hdrs,
        )
        assert r_push.status_code == 400

        r_dispatch = client.post(
            "/api/integrations/jules/dispatch",
            json={
                "jira_key": "LOCAL-T001",
                "task_id": "T001",
                "feature_dir": bad_dir,
                "dry_run": True,
            },
            headers=admin_hdrs,
        )
        assert r_dispatch.status_code == 400


def test_graph_data_scopes_non_admin_to_tenant_and_preserves_admin_view() -> None:
    """GET /api/graph_data scopes non-admin callers to their tenant subgraph."""
    client = app.test_client()
    with patch("src.database.neo4j_client.read_operations.get_full_graph_topology") as mock_topo:
        mock_topo.return_value = {"nodes": [], "edges": []}

        r_user = client.get(
            "/api/graph_data?limit=50",
            headers=_jwt_header(email="alice@example.com", username="alice", role="user"),
        )
        assert r_user.status_code == 200
        mock_topo.assert_called_once_with(
            limit=50, username="alice", user_email="alice@example.com"
        )

        mock_topo.reset_mock()
        r_admin = client.get("/api/graph_data?limit=50", headers=_jwt_header(role="admin"))
        assert r_admin.status_code == 200
        mock_topo.assert_called_once_with(limit=50)


def test_push_to_gcal_requires_tenant_token_and_scopes_mongo_mutations() -> None:
    """push_to_gcal rejects missing tenant token with 403 and scopes Mongo deletes by tenant."""
    client = app.test_client()
    storage = SovereignMongoStorage()
    storage.users_col.insert_one({"email": "alice@example.com", "username": "alice"})
    storage.users_col.insert_one(
        {
            "email": "bob@example.com",
            "username": "bob",
            "google_refresh_token": "bob-refresh",
        }
    )
    storage.raw_col.insert_one(
        {"gcal_id": "shared-evt", "user_email": "alice@example.com", "summary": "Alice"}
    )
    storage.raw_col.insert_one(
        {"gcal_id": "shared-evt", "user_email": "bob@example.com", "summary": "Bob"}
    )

    resp_no_tok = client.post(
        "/api/calendar/push_to_gcal",
        json={"action": "delete", "gcal_id": "shared-evt"},
        headers=_jwt_header(email="alice@example.com", username="alice"),
    )
    assert resp_no_tok.status_code == 403

    mock_service = MagicMock()
    with (
        patch(
            "src.integrations.google_calendar_authentication_helper.get_calendar_credentials_for_user"
        ) as mock_creds,
        patch("googleapiclient.discovery.build", return_value=mock_service),
    ):
        mock_creds.return_value = MagicMock()
        resp_del = client.post(
            "/api/calendar/push_to_gcal",
            json={"action": "delete", "gcal_id": "shared-evt"},
            headers=_jwt_header(email="bob@example.com", username="bob"),
        )
        assert resp_del.status_code == 200

    assert (
        storage.raw_col.find_one({"gcal_id": "shared-evt", "user_email": "bob@example.com"}) is None
    )
    assert (
        storage.raw_col.find_one({"gcal_id": "shared-evt", "user_email": "alice@example.com"})
        is not None
    )


def test_edit_event_reclassify_does_not_overwrite_system_category_mapping() -> None:
    """Non-admin reclassification writes category_mapping.json to tenant.username, never 'system'."""
    client = app.test_client()
    storage = SovereignMongoStorage()
    storage.users_col.insert_one({"email": "alice@example.com", "username": "alice"})
    system_map = {
        "intent_to_actual_mapping": {"Career Goal": "Career related"},
        "actual_categorization_with_keywords": {"Career related": {"General": ["coding"]}},
    }
    storage.save_hero_artifact("category_mapping.json", system_map, "system")

    resp = client.post(
        "/api/journal/edit_event",
        json={
            "action": "reclassify",
            "gcal_id": "evt-1",
            "new_pillar": "Career Goal",
            "summary": "Deep Architecture Review",
        },
        headers=_jwt_header(email="alice@example.com", username="alice"),
    )
    assert resp.status_code == 200

    alice_doc = storage.get_hero_artifact("category_mapping.json", "alice")
    system_doc = storage.get_hero_artifact("category_mapping.json", "system")
    assert (
        "deep architecture review"
        in alice_doc["actual_categorization_with_keywords"]["Career related"]["General"]
    )
    assert (
        "deep architecture review"
        not in system_doc["actual_categorization_with_keywords"]["Career related"]["General"]
    )


def test_input_validation_cwe209_and_legacy_api_key_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate malformed JSON/query handling, sanitized errors, and PORTER_API_KEY auth."""
    client = app.test_client()
    hdrs = _jwt_header(email="alice@example.com", username="alice")

    # user_routes malformed/non-dict JSON -> 400 (not 500)
    assert (
        client.put("/api/user/profile/username", data="not-json", headers=hdrs).status_code == 400
    )
    assert client.post("/api/user/invite", json=["bad"], headers=hdrs).status_code == 400
    assert client.post("/api/user/opt_in_analytics", data="{", headers=hdrs).status_code == 400

    # journal_routes invalid query params -> 400
    assert client.get("/api/journal/history?limit=abc", headers=hdrs).status_code == 400
    assert client.get("/api/logs?month=bad.*", headers=hdrs).status_code == 400
    assert client.get("/api/logs/year?year=bad.*", headers=hdrs).status_code == 400
    assert client.get("/api/journal/review_data?date=bad.*", headers=hdrs).status_code == 400

    # calendar_routes CWE-209 sanitized error
    with patch(
        "src.routes.calendar_routes.fetch_calendar_events_for_date",
        side_effect=RuntimeError("sensitive-internal-dsn"),
    ):
        r_cal = client.get("/get_calendar_events?date=2026-11-30", headers=hdrs)
        assert r_cal.status_code == 500
        assert "sensitive-internal-dsn" not in r_cal.get_json()["error"]

    # context_engine CWE-209 sanitized error
    from src.database.context_engine import SovereignContextEngine

    with patch("src.database.context_engine.get_driver") as mock_drv:
        mock_drv.return_value.session.side_effect = RuntimeError("neo4j-secret-host")
        snap = SovereignContextEngine().get_hero_snapshot("alice")
        assert "neo4j-secret-host" not in snap["error"]

    # PORTER_API_KEY fallback in auth_middleware
    monkeypatch.setenv("PORTER_API_KEY", "test_key")
    with patch(
        "src.database.neo4j_client.read_operations.get_full_graph_topology",
        return_value={"nodes": [], "edges": []},
    ):
        r_legacy = client.get("/api/graph_data", headers={"Authorization": "Bearer test_key"})
        assert r_legacy.status_code == 200


def test_agents_and_database_tenant_scoping() -> None:
    """Verify GTKYLibrarian, PorterToolFactory, TimeKeeperAgent, and CalendarRawSync tenant scoping."""
    from src.agents.gtky_librarian import GTKYLibrarian
    from src.agents.first_serving_porter import PorterToolFactory
    from src.agents.time_keeper_agent import TimeKeeperAgent
    from src.database.calendar_raw_sync_to_mongo import SovereignCalendarSync

    # 1. GTKYLibrarian scoped reset & artifact loading
    mock_driver = MagicMock()
    mock_session = MagicMock()
    mock_driver.session.return_value.__enter__.return_value = mock_session
    with (
        patch("src.agents.gtky_librarian.get_driver", return_value=mock_driver),
        patch.object(GTKYLibrarian, "_load_artifact", return_value={}) as mock_load,
    ):
        librarian = GTKYLibrarian()
        with pytest.raises(ValueError):
            librarian.hard_reset_identity_graph("")
        librarian.hard_reset_identity_graph("alice")
        cypher_called = mock_session.run.call_args[0][0]
        assert "Hero {hero: $username}" in cypher_called
        assert mock_session.run.call_args.kwargs["username"] == "alice"

        librarian.ingest_hero_origin("alice")
        librarian.ingest_hero_intent("alice")
        mock_load.assert_any_call("hero_origin", username="alice")
        mock_load.assert_any_call("hero_ambition", username="alice")

    # 2. PorterToolFactory server-bound scoped tools
    tools = {
        t.name: t
        for t in PorterToolFactory.create_scoped_tools(
            username="alice", user_email="alice@example.com"
        )
    }
    assert "user_email" not in (tools["fetch_unverified_audits"].args or {})
    with patch("src.agents.audit_inspector.AuditInspector") as mock_insp:
        mock_insp.return_value.batch_unverified_records.return_value = []
        tools["fetch_unverified_audits"].invoke({})
        mock_insp.return_value.batch_unverified_records.assert_called_once_with(
            user_email="alice@example.com", username="alice"
        )

    with patch("src.agents.time_keeper_agent.TimeKeeperAgent") as mock_tk:
        mock_tk.return_value.summarize_day.return_value = "ok"
        tools["consult_time_keeper"].invoke({"date_iso": "2026-11-30"})
        mock_tk.return_value.summarize_day.assert_called_once_with(
            "2026-11-30", user_email="alice@example.com"
        )

    with (
        patch("src.agents.first_serving_porter.BGEM3EmbeddingsClient") as mock_emb,
        patch("src.agents.first_serving_porter.WeaviateExperimentalClient") as mock_weav,
        patch("src.agents.first_serving_porter.ChromaExperimentalClient") as mock_chroma,
    ):
        mock_emb.return_value.get_embedding.return_value = [0.1, 0.2]
        mock_weav.return_value.search_by_pillar.return_value = {}
        mock_chroma.return_value.search_vibe.return_value = {}
        tools["weaviate_hybrid_search"].invoke({"query": "focus", "pillar": "Career Goal"})
        mock_weav.return_value.search_by_pillar.assert_called_once_with(
            query_vector=[0.1, 0.2], pillar_name="Career Goal", user_email="alice@example.com"
        )
        tools["chroma_vibe_check"].invoke({"query": "energy"})
        mock_chroma.return_value.search_vibe.assert_called_once_with(
            query_vector=[0.1, 0.2], n_results=5, user_email="alice@example.com"
        )

    # 3. TimeKeeperAgent includes user_email filter in aggregate pipeline
    tk = TimeKeeperAgent()
    tk.ts_col = MagicMock()
    tk.ts_col.aggregate.return_value = []
    tk.get_events_in_range(
        "2026-11-30T00:00:00", "2026-11-30T23:59:59", user_email="alice@example.com"
    )
    pipeline = tk.ts_col.aggregate.call_args[0][0]
    assert "$or" in pipeline[0]["$match"]

    # 4. CalendarRawSync upserts with (gcal_id, user_email)
    mock_gcal = MagicMock()
    mock_gcal.events.return_value.list.return_value.execute.return_value = {
        "items": [
            {
                "id": "evt-99",
                "summary": "Standup",
                "start": {"dateTime": "2026-11-30T09:00:00Z"},
                "end": {"dateTime": "2026-11-30T09:30:00Z"},
            }
        ]
    }
    with patch.object(SovereignCalendarSync, "__init__", lambda self: None):
        syncer = SovereignCalendarSync()
        syncer.raw_collection = MagicMock()
        syncer.ts_client = MagicMock()
        syncer.get_gcal_service = MagicMock(return_value=mock_gcal)
        syncer._execute_pull(
            datetime(2026, 11, 30, tzinfo=timezone.utc),
            datetime(2026, 12, 1, tzinfo=timezone.utc),
            "alice@example.com",
            None,
        )
        op = syncer.raw_collection.bulk_write.call_args[0][0][0]
        assert op._filter == {"gcal_id": "evt-99", "user_email": "alice@example.com"}
