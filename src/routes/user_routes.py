"""
User routes.

Handles user profile and Nexus Guild invitation.
"""

import logging
from flask import Blueprint, request, jsonify

from src.database.mongo_storage import SovereignMongoStorage
from src.routes.auth_middleware import require_api_key
from src.services.tenant_context import contains_null_bytes

user_bp = Blueprint("user", __name__)
logger = logging.getLogger("APP_ROUTER")


@user_bp.route("/profile", methods=["GET"])
@require_api_key
def get_profile():
    """
    Returns the currently authenticated user's profile and invite status.
    """
    user_email = request.user_email
    if not user_email:
        return jsonify({"error": "No email associated with token"}), 400

    try:
        storage = SovereignMongoStorage()
        user_doc = storage.get_user_by_email(user_email)
        if not user_doc:
            return jsonify({"error": "User not found"}), 404

        # Don't return sensitive stuff if any
        return jsonify(
            {
                "email": user_doc.get("email"),
                "username": user_doc.get("username"),
                "profile": user_doc.get("profile"),
                "guild_invite_status": user_doc.get("guild_invite_status", "pending"),
                "role": user_doc.get("role", "user"),
                "privacy_opt_in_analytics": user_doc.get("privacy_opt_in_analytics", False),
            }
        )
    except Exception as e:
        logger.error(f"Error fetching profile for {user_email}: {e}")
        return jsonify({"error": "Internal server error"}), 500


@user_bp.route("/profile/username", methods=["PUT"])
@require_api_key
def update_username():
    """
    Updates the user's custom username.
    """
    user_email = request.user_email
    if not user_email:
        return jsonify({"error": "No email associated with token"}), 400

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or contains_null_bytes(data):
        return jsonify({"error": "Invalid JSON payload"}), 400
    new_username = data.get("username")

    if not isinstance(new_username, str) or len(new_username.strip()) < 3:
        return jsonify({"error": "Username must be at least 3 characters"}), 400

    try:
        storage = SovereignMongoStorage()

        # Uniqueness check to prevent cross-tenant graph contamination
        existing_user = storage.users_col.find_one({"username": new_username.strip()})
        if existing_user and existing_user.get("email") != user_email:
            return jsonify({"error": "Username already taken"}), 409

        success = storage.update_username(user_email, new_username.strip())

        if success:
            return jsonify(
                {"message": "Username updated successfully.", "username": new_username.strip()}
            )
        else:
            return jsonify({"error": "Failed to update username"}), 500

    except Exception as e:
        logger.error(f"Error updating username for {user_email}: {e}")
        return jsonify({"error": "Internal server error"}), 500


@user_bp.route("/invite", methods=["POST"])
@require_api_key
def update_invite_status():
    """
    Accepts or declines the Nexus Guild invitation.
    """
    user_email = request.user_email
    if not user_email:
        return jsonify({"error": "No email associated with token"}), 400

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or contains_null_bytes(data):
        return jsonify({"error": "Invalid JSON payload"}), 400
    action = data.get("action")

    if action not in ["accept", "decline"]:
        return jsonify({"error": "Invalid action. Must be 'accept' or 'decline'"}), 400

    try:
        storage = SovereignMongoStorage()
        status = "accepted" if action == "accept" else "declined"
        success = storage.update_guild_invite_status(user_email, status)

        if success:
            logger.info(f"User {user_email} {status} the Nexus Guild invitation.")
            return jsonify({"message": f"Invitation {status}.", "guild_invite_status": status})
        else:
            return jsonify({"error": "Failed to update invitation status"}), 500

    except Exception as e:
        logger.error(f"Error updating invite for {user_email}: {e}")
        return jsonify({"error": "Internal server error"}), 500


@user_bp.route("/opt_in_analytics", methods=["POST"])
@require_api_key
def update_analytics_opt_in():
    """
    Updates the user's data privacy opt-in for admin analytics.
    """
    user_email = request.user_email
    if not user_email:
        return jsonify({"error": "No email associated with token"}), 400

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or contains_null_bytes(data):
        return jsonify({"error": "Invalid JSON payload"}), 400
    opt_in = data.get("opt_in")

    if opt_in is None:
        return jsonify({"error": "opt_in boolean required"}), 400

    try:
        storage = SovereignMongoStorage()
        success = storage.toggle_privacy_opt_in(user_email, bool(opt_in))

        if success:
            return jsonify(
                {
                    "message": "Privacy preferences updated.",
                    "privacy_opt_in_analytics": bool(opt_in),
                }
            )
        else:
            return jsonify({"error": "Failed to update privacy preferences"}), 500

    except Exception as e:
        logger.error(f"Error updating privacy opt-in for {user_email}: {e}")
        return jsonify({"error": "Internal server error"}), 500


@user_bp.route("/hub_metrics", methods=["GET"])
@require_api_key
def get_hub_metrics():
    """
    Returns aggregated Porter Hub progress metrics and week-over-week detour delta
    for the authenticated tenant (`GET /api/user/hub_metrics`).
    """
    user_email = getattr(request, "user_email", None)
    if not user_email:
        return jsonify({"error": "No email associated with token"}), 400

    try:
        storage = SovereignMongoStorage()
        metrics = storage.calculate_hub_metrics(user_email)
        return jsonify({"status": "success", "data": metrics.model_dump(mode="json")}), 200
    except Exception as e:
        logger.error(f"Error computing hub metrics for {user_email}: {e}", exc_info=True)
        return jsonify({"error": "Internal server error"}), 500
