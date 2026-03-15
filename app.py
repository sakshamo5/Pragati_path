from flask import Flask, request, jsonify, session, send_from_directory, redirect, url_for
from flask_cors import CORS
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
import sqlite3
import os
from datetime import datetime
import uuid
from groq import Groq

# Load .env for local development (no-op if file doesn't exist or dotenv not installed)
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _load_groq_config():
    """Load Groq API key + model from environment variables (no config.yaml needed)."""
    api_key = os.environ.get("GROQ_API_KEY", "")
    model   = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
    return api_key, model


GROQ_API_KEY, GROQ_MODEL = _load_groq_config()

from issue_validator import CivicValidator
from department_analytics import DepartmentAnalytics
from exif_extractor import extract_exif_data

validator = CivicValidator()
analytics = DepartmentAnalytics()

app = Flask(__name__, static_folder='static')
app.secret_key = os.environ.get("SECRET_KEY", "supersecretkey-change-in-production")

# Allow the deployed frontend origin (set FRONTEND_URL env var) or fall back to localhost
_allowed_origins = os.environ.get("FRONTEND_URL", "http://127.0.0.1:5500")
CORS(app, supports_credentials=True, origins=_allowed_origins)

_is_production = os.environ.get("RENDER", "") != ""
app.config.update(
    SESSION_COOKIE_SAMESITE="None" if _is_production else "Lax",
    SESSION_COOKIE_SECURE=_is_production,
    SESSION_COOKIE_HTTPONLY=True,
)

DATABASE = 'civic_issues.db'
UPLOAD_FOLDER = "static/uploads"
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER


def ensure_uploads_dir():
    """Ensure the uploads directory exists."""
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)


def normalize_constituency(name):
    """Normalize constituency to Title Case so 'nangloi', 'NANGLOI', 'Nangloi' all match."""
    if not name:
        return name
    return ' '.join(word.capitalize() for word in name.strip().split())


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def init_db():
    """Initialize the database with required tables (migration-safe)."""
    conn = sqlite3.connect(DATABASE)
    cursor = conn.cursor()

    # Users table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            user_type TEXT NOT NULL CHECK (user_type IN ('civilian', 'department_officer')),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Issues table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS issues (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            category TEXT NOT NULL,
            constituency TEXT NOT NULL,
            location TEXT,
            exif_location TEXT,
            image_timestamp TEXT,
            image_url TEXT,
            reported_by TEXT,
            upvotes INTEGER DEFAULT 1,
            acknowledged INTEGER DEFAULT 0,
            assigned_to TEXT,
            max_deadline DATE,
            proof_photo_url TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Add new columns to existing issues table if they don't exist (migration)
    for col, col_type in [("exif_location", "TEXT"), ("image_timestamp", "TEXT")]:
        try:
            cursor.execute(f"ALTER TABLE issues ADD COLUMN {col} {col_type}")
        except sqlite3.OperationalError:
            pass  # Column already exists

    # Issue validations table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS issue_validations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_id TEXT NOT NULL,
            image_valid INTEGER DEFAULT 0,
            image_msg TEXT,
            florence_caption TEXT,
            civic_score TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (issue_id) REFERENCES issues(id)
        )
    ''')

    # Issue upvotes tracking table (one upvote per user per issue)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS issue_upvotes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_id TEXT NOT NULL,
            username TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(issue_id, username)
        )
    ''')

    conn.commit()
    conn.close()


def get_db_connection():
    """Get database connection with row factory."""
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    return conn


# ─── Auth Routes ────────────────────────────────────────────────────────────

@app.route('/me', methods=['GET'])
def me():
    """Return current session user, or 401 if not logged in."""
    if 'user_id' not in session:
        return jsonify({'message': 'Not logged in'}), 401
    return jsonify({
        'user': {
            'id': session['user_id'],
            'username': session['username'],
            'user_type': session['user_type']
        }
    }), 200



@app.route('/chat', methods=['POST'])
def chat():
    """
    AI chatbot – answers questions about the logged-in user's own issues.
    Expects JSON: { "message": "...", "history": [{"role":"user"|"assistant","content":"..."}] }
    """
    print("\n" + "="*60)
    print("🤖 [CHAT] Request received")

    if 'username' not in session:
        print("❌ [CHAT] No session username — not authenticated")
        return jsonify({'message': 'Not authenticated. Please log in.'}), 401

    data = request.get_json(silent=True) or {}
    user_msg = (data.get('message') or '').strip()
    history  = data.get('history', [])  # previous turns for multi-turn context

    print(f"📨 [CHAT] User message: {repr(user_msg)}")
    print(f"📜 [CHAT] History turns received: {len(history)}")

    if not user_msg:
        print("❌ [CHAT] Empty message — returning 400")
        return jsonify({'message': 'No message provided.'}), 400

    username = session['username']
    print(f"👤 [CHAT] Session user: {username}")

    # ── Load config (env vars) ────────────────────────────────────────────────
    groq_key, groq_model = _load_groq_config()
    print(f"⚙️  [CHAT] Model: {groq_model}")
    print(f"🔑 [CHAT] API key configured: {'yes' if groq_key else 'MISSING'}")

    # ── Fetch this user's issues ──────────────────────────────────────────────
    conn = get_db_connection()
    issues = conn.execute(
        "SELECT title, description, category, constituency, location, "
        "acknowledged, assigned_to, max_deadline, upvotes, created_at "
        "FROM issues WHERE reported_by = ? ORDER BY created_at DESC",
        (username,)
    ).fetchall()
    conn.close()
    print(f"📋 [CHAT] Issues found in DB: {len(issues)}")

    # ── Build context block ───────────────────────────────────────────────────
    if issues:
        issues_text = ""
        for idx, i in enumerate(issues, 1):
            status = "Acknowledged" if i["acknowledged"] else "Pending"
            assigned = i["assigned_to"] or "Not yet assigned"
            deadline = i["max_deadline"] or "Not set"
            location = i["location"] or "Not provided"
            issues_text += (
                f"\n{idx}. Title: {i['title']}\n"
                f"   Category: {i['category']} | Constituency: {i['constituency']}\n"
                f"   Location: {location}\n"
                f"   Description: {i['description']}\n"
                f"   Status: {status} | Assigned To: {assigned}\n"
                f"   Deadline: {deadline} | Upvotes: {i['upvotes']}\n"
                f"   Reported On: {i['created_at']}\n"
            )
    else:
        issues_text = "\n(No complaints filed yet.)\n"

    system_prompt = f"""You are a helpful civic assistant for the प्रगति-Path civic issue reporting platform.
You are speaking with the user '{username}'. You have full access to their complaint history below.
Answer their questions directly, naturally, and concisely. If they ask about complaints, deadlines,
assigned officers, or upvotes, refer to the data below. Do not make up information.
Also don't try to make a table or anything fancy — just answer in plain text because formatting may be lost in the interface. Whenever user asks about anything unrelated to their complaints, answer in a simple tone that this is not under my purview and I can only help with their filed complaints.
User's Complaints:
{issues_text}
"""

    # ── Build message list (with history for multi-turn) ─────────────────────
    messages = [{"role": "system", "content": system_prompt}]
    # Include recent history (last 10 turns max to stay within context)
    for turn in history[-10:]:
        role = turn.get("role")
        content = turn.get("content", "")
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": user_msg})
    print(f"💬 [CHAT] Total messages sent to Groq (incl. system): {len(messages)}")

    # ── Call Groq ─────────────────────────────────────────────────────────────
    print(f"🚀 [CHAT] Calling Groq API — model={groq_model}, stream=True")
    # Use freshly loaded key + model (hot-reload support)
    client = Groq(api_key=groq_key)

    try:
        completion = client.chat.completions.create(
            model=groq_model,
            messages=messages,
            temperature=1,
            max_completion_tokens=8192,
            top_p=1,
            stream=True
        )

        reply = ""
        chunk_count = 0

        # Collect streamed response
        for chunk in completion:
            delta_content = chunk.choices[0].delta.content
            if delta_content:
                reply += delta_content
                chunk_count += 1

        print(f"✅ [CHAT] Stream done — chunks: {chunk_count}, reply length: {len(reply)} chars")
        if reply:
            print(f"🗨️  [CHAT] Reply preview: {reply[:120]}{'...' if len(reply) > 120 else ''}")
        else:
            print("⚠️  [CHAT] Reply is EMPTY after stream — check model/API key")

        if not reply:
            reply = "I'm sorry, I didn't receive a response. Please try again."

        print("="*60 + "\n")
        return jsonify({"reply": reply}), 200

    except Exception as e:
        print(f"💥 [CHAT] Groq exception: {type(e).__name__}: {e}")
        print("="*60 + "\n")
        return jsonify({"reply": f"Sorry, something went wrong: {str(e)}"}), 200


@app.route('/register', methods=['POST'])
def register():
    try:
        data = request.get_json()
        username = data.get('username')
        password = data.get('password')
        user_type = data.get('user_type')

        if not username or not password or not user_type:
            return jsonify({'message': 'All fields are required'}), 400
        if user_type not in ['civilian', 'department_officer']:
            return jsonify({'message': 'Invalid user type'}), 400

        password_hash = generate_password_hash(password)
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute(
                'INSERT INTO users (username, password_hash, user_type) VALUES (?, ?, ?)',
                (username, password_hash, user_type)
            )
            conn.commit()
            return jsonify({'message': 'User registered successfully', 'user_id': cursor.lastrowid}), 201
        except sqlite3.IntegrityError:
            return jsonify({'message': 'Username already exists'}), 409
        finally:
            conn.close()
    except Exception as e:
        print(f"Registration error: {e}")
        return jsonify({'message': 'Internal server error'}), 500


@app.route('/login', methods=['POST'])
def login():
    try:
        data = request.get_json()
        username = data.get('username')
        password = data.get('password')

        if not username or not password:
            return jsonify({'message': 'Username and password are required'}), 400

        conn = get_db_connection()
        user = conn.execute(
            'SELECT id, username, password_hash, user_type FROM users WHERE username = ?',
            (username,)
        ).fetchone()
        conn.close()

        if user and check_password_hash(user['password_hash'], password):
            session['user_id'] = user['id']
            session['username'] = user['username']
            session['user_type'] = user['user_type']
            return jsonify({
                'message': 'Login successful',
                'user': {'id': user['id'], 'username': user['username'], 'user_type': user['user_type']}
            }), 200
        else:
            return jsonify({'message': 'Invalid username or password'}), 401
    except Exception as e:
        print(f"Login error: {e}")
        return jsonify({'message': 'Internal server error'}), 500


@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    return jsonify({'message': 'Logged out successfully'}), 200


# ─── Civilian Routes ─────────────────────────────────────────────────────────

@app.route("/check_image", methods=["POST"])
def check_image():
    """
    Auto-check an uploaded image immediately after selection.
    Returns EXIF data + AI validation without saving to DB.
    """
    try:
        image_file = request.files.get("image_file")
        if not image_file or not allowed_file(image_file.filename):
            return jsonify({"message": "Invalid or missing image file"}), 400

        # Save temporarily
        tmp_filename = "tmp_" + str(uuid.uuid4()) + "_" + secure_filename(image_file.filename)
        if not os.path.exists(app.config["UPLOAD_FOLDER"]):
            os.makedirs(app.config["UPLOAD_FOLDER"])
        tmp_path = os.path.join(app.config["UPLOAD_FOLDER"], tmp_filename)
        image_file.save(tmp_path)

        try:
            # EXIF extraction
            exif_info = extract_exif_data(tmp_path, reverse_geocode=True)
            print(f"📍 [check_image] EXIF: {exif_info}")

            # AI caption + civic score
            img_valid, img_msg = validator.validate_image_file_path(tmp_path)
            florence_caption = None
            civic_score = None
            if img_valid:
                florence_caption = validator.get_florence_caption(tmp_path)
                print(f"📝 [check_image] Caption: {florence_caption}")
                civic_score = validator.get_civic_score_strict3(florence_caption, "")
                print(f"🎯 [check_image] Score: {civic_score}")
        finally:
            # Clean up temp file
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

        return jsonify({
            "image_valid": img_valid,
            "image_msg": img_msg,
            "florence_caption": florence_caption,
            "civic_score": civic_score,
            "exif": {
                "exif_location": exif_info.get("exif_location"),
                "image_timestamp": exif_info.get("timestamp"),
                "camera_make": exif_info.get("camera_make"),
                "camera_model": exif_info.get("camera_model"),
                "latitude": exif_info.get("latitude"),
                "longitude": exif_info.get("longitude"),
            }
        }), 200

    except Exception as e:
        print(f"Check image error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/report_issue", methods=["POST"])
def report_issue():
    try:
        # Use session username instead of form uid
        username = session.get('username')
        if not username:
            return jsonify({"message": "Not authenticated. Please log in."}), 401

        title = request.form.get("title")
        description = request.form.get("description")
        category = (request.form.get("category") or "").strip()
        constituency = normalize_constituency(request.form.get("constituency") or "")
        location = (request.form.get("location") or "").strip()
        image_file = request.files.get("image_file")

        if not title or not description or not constituency:
            return jsonify({"message": "Title, Description, and Constituency are required"}), 400

        image_url = None
        img_valid = False
        img_msg = ""
        florence_caption = None
        civic_score = None
        exif_info = {}

        if image_file and allowed_file(image_file.filename):
            # Always save the image first (don't gate on PIL validation)
            ensure_uploads_dir()
            filename = secure_filename(str(uuid.uuid4()) + "_" + image_file.filename)
            filepath = os.path.join(app.config["UPLOAD_FOLDER"], filename)
            image_file.seek(0)
            image_file.save(filepath)
            image_url = f"/static/uploads/{filename}"

            # Basic image validity check (non-blocking)
            img_valid, img_msg = validator.validate_image_file_path(filepath)
            if not img_valid:
                img_msg = img_msg or "Image may not be fully valid, but was saved."
                img_valid = True  # treat as valid for submission purposes

            # --- EXIF Extraction ---
            exif_info = extract_exif_data(filepath, reverse_geocode=True)
            print(f"📍 EXIF data: {exif_info}")

            # Auto-fill location from EXIF GPS if user didn't provide one
            if not location and exif_info.get("exif_location"):
                location = exif_info["exif_location"]

            # --- Florence caption + Civic Score ---
            florence_caption = validator.get_florence_caption(filepath)
            print(f"📝 Caption: {florence_caption}")
            civic_score = validator.get_civic_score_strict3(florence_caption, description)
            print(f"🎯 Civic Score: {civic_score}")
            img_msg = img_msg or "Image saved successfully."
        elif image_file:
            img_valid = False
            img_msg = "Invalid file type."
        else:
            img_valid = True
            img_msg = "No image provided."

        # --- DB Insert ---
        issue_id = str(uuid.uuid4())
        exif_location = exif_info.get("exif_location")
        image_timestamp = exif_info.get("timestamp")

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO issues (id, title, description, category, constituency, location,
                                exif_location, image_timestamp, image_url, reported_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (issue_id, title, description, category, constituency, location,
              exif_location, image_timestamp, image_url, username))
        conn.commit()

        cursor.execute("""
            INSERT INTO issue_validations (issue_id, image_valid, image_msg, florence_caption, civic_score)
            VALUES (?, ?, ?, ?, ?)
        """, (issue_id, int(img_valid), img_msg, florence_caption, civic_score))
        conn.commit()
        conn.close()

        return jsonify({
            "message": "Issue reported successfully",
            "issue_id": issue_id,
            "validation": {
                "image_valid": img_valid,
                "image_msg": img_msg,
                "florence_caption": florence_caption,
                "civic_score": civic_score,
            },
            "exif": {
                "exif_location": exif_location,
                "image_timestamp": image_timestamp,
                "camera_make": exif_info.get("camera_make"),
                "camera_model": exif_info.get("camera_model"),
                "latitude": exif_info.get("latitude"),
                "longitude": exif_info.get("longitude"),
            }
        }), 201

    except Exception as e:
        print(f"Report issue error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/issues/<constituency>", methods=["GET"])
def get_issues_by_constituency(constituency):
    try:
        # Normalize so 'nangloi' matches 'Nangloi' stored in DB
        constituency = normalize_constituency(constituency)
        current_user = session.get('username', '')
        conn = get_db_connection()
        issues = conn.execute(
            "SELECT * FROM issues WHERE LOWER(constituency) = LOWER(?) ORDER BY created_at DESC",
            (constituency,)
        ).fetchall()

        # Get upvotes by current user
        upvoted_ids = set()
        if current_user:
            rows = conn.execute(
                "SELECT issue_id FROM issue_upvotes WHERE username = ?", (current_user,)
            ).fetchall()
            upvoted_ids = {r["issue_id"] for r in rows}
        conn.close()

        issues_list = [{
            "id": i["id"],
            "title": i["title"],
            "description": i["description"],
            "category": i["category"],
            "constituency": i["constituency"],
            "location": i["location"],
            "exif_location": i["exif_location"],
            "image_timestamp": i["image_timestamp"],
            "image_url": i["image_url"],
            "upvotes": i["upvotes"],
            "created_at": i["created_at"],
            "user_upvoted": i["id"] in upvoted_ids
        } for i in issues]

        return jsonify({"issues": issues_list}), 200
    except Exception as e:
        print(f"Get issues error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/upvote/<issue_id>", methods=["POST"])
def upvote_issue(issue_id):
    try:
        username = session.get('username')
        if not username:
            return jsonify({"message": "Not authenticated. Please log in."}), 401

        conn = get_db_connection()
        cursor = conn.cursor()

        # Check if already upvoted
        existing = cursor.execute(
            "SELECT id FROM issue_upvotes WHERE issue_id = ? AND username = ?",
            (issue_id, username)
        ).fetchone()

        if existing:
            upvotes = cursor.execute("SELECT upvotes FROM issues WHERE id = ?", (issue_id,)).fetchone()
            conn.close()
            return jsonify({
                "upvotes": upvotes["upvotes"] if upvotes else 0,
                "already_upvoted": True,
                "message": "You have already upvoted this issue."
            }), 200

        # Record upvote
        cursor.execute(
            "INSERT INTO issue_upvotes (issue_id, username) VALUES (?, ?)",
            (issue_id, username)
        )
        cursor.execute("UPDATE issues SET upvotes = upvotes + 1 WHERE id = ?", (issue_id,))
        conn.commit()
        updated = cursor.execute("SELECT upvotes FROM issues WHERE id = ?", (issue_id,)).fetchone()
        conn.close()
        return jsonify({
            "upvotes": updated["upvotes"],
            "already_upvoted": False
        }), 200
    except Exception as e:
        print(f"Upvote error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route('/issues/constituency_chart', methods=['GET'])
def constituency_chart():
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT constituency, SUM(upvotes) as total_upvotes, COUNT(*) as issue_count
        FROM issues GROUP BY constituency
    ''').fetchall()
    conn.close()
    return jsonify([{"constituency": r[0], "total_upvotes": r[1], "issue_count": r[2]} for r in rows])


@app.route("/issues/tracker/<uid>", methods=["GET"])
def get_issues_by_uid(uid):
    try:
        conn = get_db_connection()
        issues = conn.execute(
            "SELECT * FROM issues WHERE reported_by = ? ORDER BY created_at DESC", (uid,)
        ).fetchall()
        conn.close()

        return jsonify([{
            "id": i["id"],
            "title": i["title"],
            "acknowledged": bool(i["acknowledged"]),
            "assigned_to": i["assigned_to"] or "To be done",
            "max_deadline": i["max_deadline"] or "To be done",
            "proof_photo_url": i["proof_photo_url"] or "To be done",
            "description": i["description"],
            "category": i["category"],
            "constituency": i["constituency"],
            "location": i["location"] or "Not provided",
            "exif_location": i["exif_location"] or "Not available",
            "image_timestamp": i["image_timestamp"] or "Not available",
            "upvotes": i["upvotes"]
        } for i in issues]), 200
    except Exception as e:
        print("Tracker fetch error:", e)
        return jsonify({"message": "Internal server error"}), 500


@app.route("/issues/my", methods=["GET"])
def get_my_issues():
    """Return issues reported by the currently logged-in user."""
    try:
        username = session.get('username')
        if not username:
            return jsonify({"message": "Not authenticated"}), 401

        conn = get_db_connection()
        issues = conn.execute(
            "SELECT * FROM issues WHERE reported_by = ? ORDER BY created_at DESC", (username,)
        ).fetchall()
        conn.close()

        return jsonify([{
            "id": i["id"],
            "title": i["title"],
            "acknowledged": bool(i["acknowledged"]),
            "assigned_to": i["assigned_to"] or "To be done",
            "max_deadline": i["max_deadline"] or "To be done",
            "proof_photo_url": i["proof_photo_url"] or "To be done",
            "description": i["description"],
            "category": i["category"],
            "constituency": i["constituency"],
            "location": i["location"] or "Not provided",
            "exif_location": i["exif_location"] or "Not available",
            "image_timestamp": i["image_timestamp"] or "Not available",
            "upvotes": i["upvotes"]
        } for i in issues]), 200
    except Exception as e:
        print("My issues fetch error:", e)
        return jsonify({"message": "Internal server error"}), 500


@app.route("/issues/tracker", methods=["GET"])
def get_issues_tracker():
    try:
        conn = get_db_connection()
        issues = conn.execute("SELECT * FROM issues ORDER BY created_at DESC").fetchall()
        conn.close()

        return jsonify([{
            "id": i["id"],
            "title": i["title"],
            "acknowledged": bool(i["acknowledged"]),
            "assigned_to": i["assigned_to"] or "To be done",
            "max_deadline": i["max_deadline"] or "To be done",
            "proof_photo_url": i["proof_photo_url"] or "To be done",
            "description": i["description"],
            "category": i["category"],
            "constituency": i["constituency"],
            "location": i["location"] or "Not provided",
            "exif_location": i["exif_location"] or "Not available",
            "image_timestamp": i["image_timestamp"] or "Not available",
            "upvotes": i["upvotes"]
        } for i in issues]), 200
    except Exception as e:
        print("Tracker fetch error:", e)
        return jsonify({"message": "Internal server error"}), 500


# ─── Officer Routes ───────────────────────────────────────────────────────────

@app.route('/officer/issues', methods=['GET'])
def get_officer_issues():
    try:
        constituency = normalize_constituency(request.args.get('constituency') or '')
        category     = (request.args.get('category') or '').strip()

        filters = []
        params  = []
        if constituency:
            filters.append("LOWER(i.constituency) = LOWER(?)")
            params.append(constituency)
        if category:
            filters.append("i.category = ?")
            params.append(category)

        where_clause = ("WHERE " + " AND ".join(filters)) if filters else ""
        query = (
            "SELECT i.*, iv.image_valid, iv.image_msg, iv.florence_caption, iv.civic_score "
            "FROM issues i LEFT JOIN issue_validations iv ON i.id = iv.issue_id "
            f"{where_clause} ORDER BY i.upvotes DESC"
        )
        conn = get_db_connection()
        issues = conn.execute(query, params).fetchall()
        conn.close()
        return jsonify([dict(i) for i in issues])
    except Exception as e:
        print(f"Officer issues error: {e}")
        return jsonify({"message": "Internal server error"}), 500


@app.route("/officer/update_issue/<issue_id>", methods=["POST"])
def update_issue(issue_id):
    try:
        data = request.form if request.form else request.json
        acknowledged = data.get("acknowledged")
        assigned_to = data.get("assigned_to")
        max_deadline = data.get("max_deadline")

        proof_photo_url = None
        if "proof_photo" in request.files:
            file = request.files["proof_photo"]
            ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else "jpg"
            filename = f"proof_{issue_id}.{ext}"
            ensure_uploads_dir()
            filepath = os.path.join("static/uploads", filename)
            file.save(filepath)
            proof_photo_url = f"/static/uploads/{filename}"

        update_fields = []
        update_values = []

        if acknowledged is not None:
            update_fields.append("acknowledged = ?")
            update_values.append(acknowledged)
        if assigned_to:
            update_fields.append("assigned_to = ?")
            update_values.append(assigned_to)
        if max_deadline:
            update_fields.append("max_deadline = ?")
            update_values.append(max_deadline)
        if proof_photo_url:
            update_fields.append("proof_photo_url = ?")
            update_values.append(proof_photo_url)

        update_fields.append("updated_at = CURRENT_TIMESTAMP")
        query = f"UPDATE issues SET {', '.join(update_fields)} WHERE id = ?"
        update_values.append(issue_id)

        conn = get_db_connection()
        conn.execute(query, update_values)
        conn.commit()
        conn.close()
        return jsonify({"message": "Issue updated successfully"})
    except Exception as e:
        print(f"Update issue error: {e}")
        return jsonify({"message": "Internal server error"}), 500


# ─── Analytics ───────────────────────────────────────────────────────────────

@app.route("/api/departmentanalytics", methods=["GET"])
def department_analytics():
    try:
        data = analytics.get_comprehensive_dashboard_data()
        return jsonify(data), 200
    except Exception as e:
        print(f"Department analytics error: {e}")
        return jsonify({"message": "Failed to load departmental analytics"}), 500


# ─── Static File Serving ──────────────────────────────────────────────────────

@app.route('/uploads/<filename>')
def uploaded_file(filename):
    return send_from_directory('static/uploads', filename)


# ─── HTML Page Serving ────────────────────────────────────────────────────────

@app.route('/')
@app.route('/login')
def serve_login():
    return send_from_directory('static', 'login.html')

@app.route('/civilian-dashboard')
def serve_civilian_dashboard():
    return send_from_directory('static', 'civilian-dashboard.html')

@app.route('/officer-dashboard')
def serve_officer_dashboard():
    return send_from_directory('static', 'officer-dashboard.html')

@app.route('/department')
def serve_department():
    if session.get('user_type') != 'department_officer':
        return redirect(url_for('serve_login'))
    return send_from_directory('static', 'department.html')


# Initialise DB on startup (works for both gunicorn and direct python)
init_db()
ensure_uploads_dir()

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    app.run(debug=not _is_production, host="0.0.0.0", port=port)