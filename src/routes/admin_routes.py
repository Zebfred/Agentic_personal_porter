"""
Admin routes.

Protected endpoints for triggering background operations:
- Calendar sync to Neo4j
- Vector database batch sync
- Hero Foundation injection
- Infrastructure warm-up
"""

import logging
from flask import Blueprint, request, jsonify

from src.routes.auth_middleware import require_api_key, require_role
from src.services.tenant_context import (
    contains_null_bytes,
    resolve_request_tenant,
    resolve_tenant_username,
)

admin_bp = Blueprint("admin", __name__)
logger = logging.getLogger("APP_ROUTER")


@admin_bp.route("/admin/system_sync", methods=["POST"])
@require_api_key
@require_role("admin")
def admin_system_sync():
    """
    Triggers the system state sync pipeline to Neo4j.
    This fetches metrics and updates the System State calendar.
    """
    try:
        from src.orchestrators.sync_calendar_to_graph import run_sync_pipeline

        run_sync_pipeline()
        return jsonify({"message": "Calendar sync completed successfully."})
    except Exception as e:
        logger.error(f"Error syncing calendar: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@admin_bp.route("/wake_infrastructure", methods=["POST", "OPTIONS"])
@require_api_key
@require_role("admin")
def wake_infrastructure():
    """
    Called by the frontend to silently warm up internal cloud infrastructure (like the Spot BGE-M3 instance)
    so inference engines are running by the time the user chats.
    """
    if request.method == "OPTIONS":
        return "", 204
    try:
        from src.integrations.gcp_compute_client import GCPComputeClient

        client = GCPComputeClient()
        success = client.wake_instance(
            instance="ollama-vector-host", zone="us-central1-a", block_until_running=False
        )
        return jsonify({"status": "acknowledged", "woke_instance": success})
    except Exception as e:
        logger.error(f"Error executing wake pulse: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@admin_bp.route("/admin/vector_sync", methods=["POST"])
@require_api_key
@require_role("admin")
def admin_vector_sync():
    """
    Triggers the isolated batch synchronization into ChromaDB and Weaviate.
    """
    try:
        from src.orchestrators.vector_batch_sync_all import execute_sync

        execute_sync(sync_trigger_time="CRON")
        return jsonify({"message": "Vector DB batch synchronization completed."})
    except Exception as e:
        logger.error(f"Error during vector batch sync: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@admin_bp.route("/admin/inject_foundation", methods=["POST"])
@require_api_key
@require_role("admin")
def admin_inject_foundation():
    """
    Triggers the Hero Foundation (Origin/Ambition) injection to Neo4j.
    """
    try:
        from src.database.inject_hero_foundation import inject_hero_data

        inject_hero_data()
        return jsonify({"message": "Hero foundation injected successfully."})
    except Exception as e:
        logger.error(f"Error injecting foundation: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@admin_bp.route("/admin/pulse", methods=["GET"])
@require_api_key
@require_role("admin")
def get_system_pulse():
    """
    Returns the system health metadata (Sync status, Vector DB stats, Graph DB topology).
    """
    try:
        from src.utils.pulse_service import PulseService

        pulse_data = PulseService.get_system_heartbeat()
        return jsonify(pulse_data)
    except Exception as e:
        logger.error(f"Error fetching system pulse: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@admin_bp.route("/admin/impersonate", methods=["POST", "OPTIONS"])
@require_api_key
@require_role("admin")
def impersonate_user():
    """
    Generates a shadow-state JWT token for an admin to impersonate a standard user.
    This allows admins to view the User Portal exactly as the target user sees it.
    """
    if request.method == "OPTIONS":
        return "", 204
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or contains_null_bytes(data):
            return jsonify({"error": "Invalid JSON payload"}), 400
        target_email = data.get("target_email")

        if not isinstance(target_email, str) or not target_email.strip():
            return jsonify({"error": "target_email is required"}), 400
        target_email = target_email.strip()

        from src.database.mongo_storage import SovereignMongoStorage
        import jwt
        import os
        from datetime import datetime, timezone, timedelta

        storage = SovereignMongoStorage()
        user_doc = storage.users_col.find_one({"email": target_email})

        if not user_doc:
            return jsonify({"error": f"User {target_email} not found in database"}), 404

        admin_tenant = resolve_request_tenant(request, mongo_storage=storage)
        actor_label = admin_tenant.username if admin_tenant else "unknown_admin"
        target_username = resolve_tenant_username(target_email, mongo_storage=storage)
        profile_data = user_doc.get("profile", {})
        jwt_secret = os.environ.get("JWT_SECRET")

        if not jwt_secret:
            logger.error("CRITICAL SECURITY ERROR: JWT_SECRET environment variable is missing.")
            return jsonify({"error": "Server configuration error"}), 500

        # Generate an impersonation JWT
        expiration = datetime.now(timezone.utc) + timedelta(
            hours=2
        )  # Shorter duration for impersonation
        internal_token = jwt.encode(
            {
                "role": "user",
                "account_type": "hero",
                "email": target_email,
                "username": target_username,
                "exp": expiration,
                "profile": profile_data,
                "is_impersonation": True,
                "impersonated_by": getattr(request, "user_email", "unknown_admin"),
            },
            jwt_secret,
            algorithm="HS256",
        )

        logger.info(
            "SECURITY AUDIT: Admin %s (%s) initiated impersonation of %s (%s)",
            getattr(request, "user_email", "unknown"),
            actor_label,
            target_email,
            target_username,
        )

        return jsonify(
            {
                "token": internal_token,
                "role": "user",
                "account_type": "hero",
                "username": target_username,
                "message": f"Successfully impersonating {target_email}",
            }
        )
    except Exception as e:
        logger.error(f"Error during impersonation: {e}", exc_info=True)
        return jsonify({"error": "An internal server error occurred"}), 500


@admin_bp.route("/admin/finops_traces", methods=["GET"])
@require_api_key
def get_finops_traces():
    """Return tenant-scoped First-Serving traces, happenings, and FinOps breaker counts."""
    caller_tenant = resolve_request_tenant(request)
    if not caller_tenant:
        return jsonify({"error": "No email associated with token"}), 400
    requested = request.args.get("user_email")
    if requested and contains_null_bytes(requested):
        return jsonify({"error": "Invalid user_email query parameter"}), 400
    if requested and caller_tenant.user_role == "admin":
        target_email = requested.strip()
        target_username = resolve_tenant_username(target_email)
    else:
        target_email = caller_tenant.user_email
        target_username = caller_tenant.username
    try:
        limit = max(1, min(100, int(request.args.get("limit", "25"))))
    except ValueError:
        return jsonify({"error": "limit must be an integer between 1 and 100"}), 422
    try:
        from src.database.mongo_client.agent_health import AgentHeartbeatManager

        snap = AgentHeartbeatManager().get_observability_snapshot(
            target_email, username=target_username, limit=limit
        )
        return jsonify({"status": "success", **snap}), 200
    except Exception as exc:
        logger.error("Error fetching FinOps traces for %s: %s", target_email, exc)
        return jsonify({"error": "Internal server error"}), 500
