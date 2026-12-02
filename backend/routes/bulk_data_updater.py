# """
# ACROPOLIS — ADMIN BULK DATA UPDATER
# ==================================
# Blueprint prefix: /api/admin/bulk-data

# Register in app.py:
#     from routes.bulk_data_updater import bulk_data_updater_bp
#     app.register_blueprint(bulk_data_updater_bp)

# POST endpoint:
#     /api/admin/bulk-data/update

# JSON examples:

# 1) Attendance percentage:
# {
#   "action": "attendance",
#   "enrollments": "0827IT241105, 0827IT241106",
#   "percentage": 85.5
# }

# 2) Class update:
# {
#   "action": "class",
#   "enrollments": ["0827IT241105", "0827IT241106"],
#   "class": "2nd Year IT1"
# }

# 3) Pending fees:
# {
#   "action": "pending_fees",
#   "enrollments": "0827IT241105,0827IT241106",
#   "pending_fees": 12000
# }

# 4) Assign the same fine to all selected students:
# {
#   "action": "fine",
#   "enrollments": "0827IT241105,0827IT241106",
#   "fine": 500,
#   "reason": "Library late return"
# }

# Notes:
# - Attendance is saved to attendance_override, the same collection/schema
#   used by /api/attendance/edit_percentage.
# - Class changes reset the manual attendance override to zero, matching the
#   existing single-student class-change reset behavior. Raw attendance history
#   is not deleted.
# - Fine action ADDS a new unpaid fine record per student, matching the
#   existing /api/fines/bulk-add behavior. It does not overwrite old fines.
# - This endpoint does not implement authentication. Protect it with your
#   existing admin authorization before production use.
# """

import os
import re
from datetime import datetime

from flask import Blueprint, request, jsonify
from flask_cors import CORS
from pymongo import MongoClient

# Optional notification helper. Bulk data changes must still succeed if
# notifications are unavailable or one notification fails.
try:
    from routes.notifications import send_to_enrollment
except Exception:
    send_to_enrollment = None

bulk_data_updater_bp = Blueprint(
    "bulk_data_updater",
    __name__,
    url_prefix="/api/admin/bulk-data"
)
CORS(bulk_data_updater_bp, resources={r"/*": {"origins": "*"}})

mongo_uri = os.getenv("MONGO_COLLEGE_DB_URI")
if not mongo_uri:
    raise RuntimeError("MONGO_COLLEGE_DB_URI environment variable is missing")

mongo_client = MongoClient(mongo_uri)
db = mongo_client["college_db"]

students_collection = db["student"]
attendance_override_collection = db["attendance_override"]
fees_collection = db["fees"]
fine_collection = db["fine"]


def _parse_enrollments(raw):
    """Accept comma/newline/semicolon/space separated IDs or a list."""
    if isinstance(raw, list):
        values = raw
    elif isinstance(raw, str):
        values = re.split(r"[,;\s]+", raw)
    else:
        values = []

    cleaned = []
    seen = set()

    for value in values:
        enrollment = str(value).strip().upper()
        if not enrollment:
            continue
        if enrollment not in seen:
            seen.add(enrollment)
            cleaned.append(enrollment)

    return cleaned


def _notify(enrollment, title, message, url):
    if not send_to_enrollment:
        return
    try:
        send_to_enrollment(enrollment, title, message, url=url)
    except Exception as exc:
        print(f"⚠️ Bulk updater notification failed for {enrollment}: {exc}")


@bulk_data_updater_bp.route("/update", methods=["POST", "OPTIONS"])
def bulk_update_students():
    if request.method == "OPTIONS":
        return jsonify({"success": True}), 200

    try:
        data = request.get_json(silent=True) or {}

        action = str(data.get("action", "")).strip().lower()
        enrollments = _parse_enrollments(
            data.get("enrollments", data.get("enrollment", ""))
        )

        if not enrollments:
            return jsonify({
                "success": False,
                "message": "At least one valid enrollment is required."
            }), 400

        allowed_actions = {"attendance", "class", "pending_fees", "fine"}
        if action not in allowed_actions:
            return jsonify({
                "success": False,
                "message": "Invalid action. Use attendance, class, pending_fees, or fine."
            }), 400

        # Validate all students first. Prevent a partially applied bulk update
        # caused by a typo or an enrollment that does not exist.
        existing_docs = list(students_collection.find(
            {"enrollment": {"$in": enrollments}},
            {"_id": 0, "enrollment": 1, "class": 1, "name": 1}
        ))
        existing = {
            str(doc.get("enrollment", "")).strip().upper(): doc
            for doc in existing_docs
        }

        missing = [enr for enr in enrollments if enr not in existing]
        if missing:
            return jsonify({
                "success": False,
                "message": "Some enrollments were not found. No records were changed.",
                "missing_enrollments": missing,
                "found_count": len(existing),
                "requested_count": len(enrollments)
            }), 404

        now = datetime.utcnow()
        updated = []

        # ---------------------------------------------------------
        # 1. BULK ATTENDANCE PERCENTAGE
        # ---------------------------------------------------------
        if action == "attendance":
            try:
                percentage = float(data.get("percentage"))
            except (TypeError, ValueError):
                return jsonify({
                    "success": False,
                    "message": "A numeric percentage is required."
                }), 400

            if not 0 <= percentage <= 100:
                return jsonify({
                    "success": False,
                    "message": "Attendance percentage must be between 0 and 100."
                }), 400

            # Store hundredths as the numerator over 10,000 so values such
            # as 85.50% remain representable in the existing total/present model.
            total = 10000
            present = int(round(percentage * 100))
            stored_percentage = round((present / total) * 100, 2)

            for enrollment in enrollments:
                attendance_override_collection.update_one(
                    {"enrollment": enrollment},
                    {"$set": {
                        "total": total,
                        "present": present,
                        "percentage": stored_percentage,
                        "updatedAt": now,
                        "updatedBy": "admin",
                        "source": "manual"
                    }},
                    upsert=True
                )
                updated.append(enrollment)
                _notify(
                    enrollment,
                    "📢 Attendance Percentage Updated",
                    f"Your attendance has been manually updated to {stored_percentage}%.",
                    "/student-dashboard.html"
                )

            result_value = {"percentage": stored_percentage}

        # ---------------------------------------------------------
        # 2. BULK CLASS UPDATE
        # ---------------------------------------------------------
        elif action == "class":
            new_class = str(data.get("class", "")).strip()
            if not new_class:
                return jsonify({
                    "success": False,
                    "message": "The new class is required."
                }), 400

            for enrollment in enrollments:
                students_collection.update_one(
                    {"enrollment": enrollment},
                    {"$set": {
                        "class": new_class,
                        "updatedAt": now
                    }}
                )

                # Existing attendance reset behavior on class/semester change.
                attendance_override_collection.update_one(
                    {"enrollment": enrollment},
                    {"$set": {
                        "total": 0,
                        "present": 0,
                        "percentage": 0,
                        "updatedAt": now,
                        "updatedBy": "system",
                        "resetReason": "Bulk Class Changed"
                    }},
                    upsert=True
                )

                updated.append(enrollment)
                _notify(
                    enrollment,
                    "🏫 Class Updated",
                    f"Your class has been updated to {new_class}. Your manual attendance summary has been reset.",
                    "/student-dashboard.html"
                )

            result_value = {"class": new_class, "attendance_reset": True}

        # ---------------------------------------------------------
        # 3. BULK PENDING FEES UPDATE
        # ---------------------------------------------------------
        elif action == "pending_fees":
            try:
                pending = float(data.get("pending_fees"))
            except (TypeError, ValueError):
                return jsonify({
                    "success": False,
                    "message": "A numeric pending_fees value is required."
                }), 400

            if pending < 0:
                return jsonify({
                    "success": False,
                    "message": "Pending fees cannot be negative."
                }), 400

            # Preserve integer amounts as integers in MongoDB.
            pending_value = int(pending) if pending.is_integer() else pending

            for enrollment in enrollments:
                fees_collection.update_one(
                    {"enrollment": enrollment},
                    {"$set": {
                        "pending_fees": pending_value,
                        "updatedAt": now,
                        "updatedBy": "admin"
                    }},
                    upsert=True
                )
                updated.append(enrollment)
                _notify(
                    enrollment,
                    "💳 Pending Fees Updated",
                    f"Your pending fees have been updated to ₹{pending_value}.",
                    "/student-dashboard.html"
                )

            result_value = {"pending_fees": pending_value}

        # ---------------------------------------------------------
        # 4. BULK FINE ASSIGNMENT (same schema as /bulk-add)
        # ---------------------------------------------------------
        elif action == "fine":
            try:
                fine_amount = float(data.get("fine"))
            except (TypeError, ValueError):
                return jsonify({
                    "success": False,
                    "message": "A numeric fine amount is required."
                }), 400

            if fine_amount <= 0:
                return jsonify({
                    "success": False,
                    "message": "Fine amount must be greater than zero."
                }), 400

            fine_value = int(fine_amount) if fine_amount.is_integer() else fine_amount
            reason = str(data.get("reason", "")).strip() or "Bulk fine assigned"

            for enrollment in enrollments:
                student_doc = existing[enrollment]
                fine_collection.insert_one({
                    "enrollment": enrollment,
                    "class": student_doc.get("class"),
                    "fine": fine_value,
                    "reason": reason,
                    "status": "Unpaid",
                    "createdAt": now,
                    "updatedAt": now
                })
                updated.append(enrollment)
                _notify(
                    enrollment,
                    "⚠ Fine Assigned",
                    f"A fine of ₹{fine_value} has been assigned to your account. Reason: {reason}",
                    "/fines.html"
                )

            result_value = {"fine": fine_value, "reason": reason}

        return jsonify({
            "success": True,
            "message": f"{action.replace('_', ' ').title()} updated for {len(updated)} students.",
            "action": action,
            "requested_count": len(enrollments),
            "updated_count": len(updated),
            "updated_enrollments": updated,
            "details": result_value
        }), 200

    except Exception as exc:
        print("❌ BULK DATA UPDATER ERROR:", exc)
        return jsonify({
            "success": False,
            "message": "Internal server error while updating student records."
        }), 500
