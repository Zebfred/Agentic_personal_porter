"""
Authentication middleware for Flask routes.

Provides the `require_api_key` decorator used by all protected blueprints.
Supports both raw API key (for backend scripts) and JWT tokens (for the frontend UI).

WHY lazy reads: Environment variables are read inside the decorator function
(at request time) rather than at module import time. This guarantees that
dotenv has already been called by the app factory regardless of import
ordering, and makes testing with monkeypatched env vars work correctly.
"""

import re
import os
import hmac
import jwt
import logging

logger = logging.getLogger("APP_ROUTER")
from functools import wraps
from flask import request, jsonify, make_response

from src.services.tenant_context import sanitize_tenant_username


def require_role(*roles):
    """
    Decorator that enforces strict role-based access.
    Must be used AFTER @require_api_key.
    Example: @require_role('admin', 'guild_member')
    """

    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            user_role = getattr(request, "user_role", "user")
            if user_role not in roles:
                return jsonify({"error": f"Forbidden: Requires one of {roles}"}), 403
            return f(*args, **kwargs)

        return decorated_function

    return decorator


def require_api_key(f):
    """Decorator that enforces API key or JWT authentication on a route."""

    @wraps(f)
    def decorated_function(*args, **kwargs):
        # Let CORS preflight through cleanly (flask_cors will append the correct headers)
        if request.method == "OPTIONS":
            return make_response("", 204)

        # Read secrets at request time, not import time
        admin_key = os.environ.get("PORTER_ADMIN_KEY", "")
        legacy_api_key = os.environ.get("PORTER_API_KEY", "")
        jwt_secret = os.environ.get("JWT_SECRET", "")

        supplied_key = request.headers.get("Authorization")
        if not supplied_key:
            return jsonify({"error": "Unauthorized: Missing Authorization header"}), 401

        token_str = supplied_key.replace("Bearer ", "")

        # Check if it's a valid raw API Key (used by background python scripts)
        if (admin_key and hmac.compare_digest(token_str, admin_key)) or (
            legacy_api_key and hmac.compare_digest(token_str, legacy_api_key)
        ):
            request.user_email = "system_script@localhost"
            request.user_username = "system"
            request.user_role = "admin"
            return f(*args, **kwargs)

        if not jwt_secret:
            logger.error("CRITICAL SECURITY ERROR: JWT_SECRET environment variable is missing.")
            return jsonify({"error": "Server configuration error"}), 500

        # Try checking if it's a valid JWT from the frontend login UI
        try:
            decoded = jwt.decode(token_str, jwt_secret, algorithms=["HS256"])
            email_claim = decoded.get("email")
            if (
                not isinstance(email_claim, str)
                or "\x00" in email_claim
                or not re.match(r"^[\w.+-]+@[\w.-]+\.\w{2,}$", email_claim)
            ):
                logger.warning(
                    f"SECURITY AUDIT: Invalid email format or missing claim in JWT token from {request.remote_addr}: {email_claim}"
                )
                return jsonify({"error": "Invalid email format in token"}), 401

            # Inject identity into request context for downstream routes
            request.user_email = email_claim
            request.user_username = sanitize_tenant_username(decoded.get("username"))
            role_claim = decoded.get("role")
            request.user_role = role_claim if isinstance(role_claim, str) else "user"

            # We no longer hard-reject non-admins here.
            # Endpoint-level @require_role decorators will handle fine-grained authorization.
            return f(*args, **kwargs)
        except jwt.ExpiredSignatureError:
            return jsonify({"error": "Unauthorized: Token expired"}), 401
        except jwt.InvalidTokenError as e:
            logger.warning(
                f"SECURITY AUDIT: Invalid JWT token attempt from {request.remote_addr}: {e}"
            )

        return jsonify({"error": "Unauthorized: Invalid credentials"}), 401

    return decorated_function
