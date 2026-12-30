import os
import uuid
import base64
from flask import Flask, render_template, redirect, url_for, request, session, flash, send_from_directory, jsonify
from flask_socketio import SocketIO, emit, disconnect
from flask_sqlalchemy import SQLAlchemy
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

# ------------------ CONFIG ------------------

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_FOLDER = os.path.join(BASE_DIR, "uploads")
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "pdf", "txt"}

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev_secret_key")

# PostgreSQL Configuration
POSTGRES_USER = os.environ.get("POSTGRES_USER", "postgres")
POSTGRES_PASSWORD = os.environ.get("POSTGRES_PASSWORD", "postgres")
POSTGRES_HOST = os.environ.get("POSTGRES_HOST", "localhost")
POSTGRES_PORT = os.environ.get("POSTGRES_PORT", "5432")
POSTGRES_DB = os.environ.get("POSTGRES_DB", "chatapp")

app.config["SQLALCHEMY_DATABASE_URI"] = (
    f"postgresql+psycopg2://{POSTGRES_USER}:{POSTGRES_PASSWORD}"
    f"@{POSTGRES_HOST}:{POSTGRES_PORT}/{POSTGRES_DB}"
)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 5MB limit

# PostgreSQL pool settings
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_size": 20,
    "max_overflow": 10,
    "pool_timeout": 30,
    "pool_recycle": 3600,
}

# Redis message queue for SocketIO (multi-replica scaling)
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

socketio = SocketIO(app, manage_session=True, async_mode="eventlet",
                    cors_allowed_origins=[], message_queue=REDIS_URL)
db = SQLAlchemy(app)

# ------------------ DATABASE ------------------

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(200), nullable=False)
    avatar = db.Column(db.String(200), nullable=True)
    status = db.Column(db.String(20), default="Online")
    bio = db.Column(db.String(500), nullable=True)
    email = db.Column(db.String(120), unique=True, nullable=True)

class Message(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    sender_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    receiver_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)  # None = group
    content = db.Column(db.Text, nullable=True)
    timestamp = db.Column(db.DateTime, server_default=db.func.now())
    is_file = db.Column(db.Boolean, default=False)
    reactions = db.Column(db.JSON, default=dict)

    sender = db.relationship("User", foreign_keys=[sender_id], backref="sent_messages")
    receiver = db.relationship("User", foreign_keys=[receiver_id], backref="received_messages")

with app.app_context():
    db.create_all()

# ------------------ ACTIVE USERS ------------------

active_users = {}  # username -> set(socket_ids)

# ------------------ HELPERS ------------------

def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS

# ------------------ ROUTES ------------------

@app.route("/")
def home():
    return redirect(url_for("dashboard")) if "username" in session else redirect(url_for("login"))

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user = User.query.filter_by(username=request.form["username"]).first()
        if user and check_password_hash(user.password_hash, request.form["password"]):
            session["username"] = user.username
            flash("Login successful!", "success")
            return redirect(url_for("dashboard"))
        flash("Invalid credentials", "danger")
    return render_template("login.html")

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        if User.query.filter_by(username=request.form["username"]).first():
            flash("Username already exists", "danger")
            return redirect(url_for("register"))

        new_user = User(
            username=request.form["username"],
            password_hash=generate_password_hash(request.form["password"])
        )
        db.session.add(new_user)
        db.session.commit()
        flash("Registration successful!", "success")
        return redirect(url_for("login"))

    return render_template("register.html")

@app.route("/dashboard")
def dashboard():
    if "username" not in session:
        return redirect(url_for("login"))

    users_online = list(active_users.keys())
    if session["username"] not in users_online:
        users_online.append(session["username"])

    return render_template(
        "dashboard.html",
        username=session["username"],
        users_online=users_online
    )

@app.route("/logout")
def logout():
    session.pop("username", None)
    flash("Logged out successfully", "info")
    return redirect(url_for("login"))

@app.route("/profile", methods=["GET", "POST"])
def profile():
    if "username" not in session:
        return redirect(url_for("login"))

    user = User.query.filter_by(username=session["username"]).first()
    if not user:
        session.pop("username", None)
        return redirect(url_for("login"))

    if request.method == "POST":
        user.bio = request.form.get("bio", "").strip()[:500]

        email = request.form.get("email", "").strip()
        if email:
            existing = User.query.filter(User.email == email, User.id != user.id).first()
            if existing:
                flash("Email is already in use", "danger")
                return redirect(url_for("profile"))
            user.email = email
        else:
            user.email = None

        file = request.files.get("avatar")
        if file and file.filename:
            if allowed_file(file.filename):
                filename = f"{uuid.uuid4().hex}_{secure_filename(file.filename)}"
                filepath = os.path.join(app.config["UPLOAD_FOLDER"], filename)
                file.save(filepath)
                if user.avatar:
                    old = os.path.join(app.config["UPLOAD_FOLDER"], user.avatar)
                    if os.path.exists(old):
                        os.remove(old)
                user.avatar = filename
            else:
                flash("File type not allowed", "danger")
                return redirect(url_for("profile"))

        try:
            db.session.commit()
            flash("Profile updated!", "success")
        except Exception:
            db.session.rollback()
            flash("Error updating profile", "danger")
        return redirect(url_for("profile"))

    return render_template("profile.html", user=user)

@app.route("/uploads/<filename>")
def uploaded_file(filename):
    if "username" not in session:
        return redirect(url_for("login"))
    return send_from_directory(app.config["UPLOAD_FOLDER"], filename)

@app.route("/edit_message", methods=["POST"])
def edit_message():
    if "username" not in session:
        return jsonify({"success": False}), 401
    msg_id = request.form.get("msg_id")
    if not msg_id:
        return jsonify({"success": False}), 400
    content = request.form["content"]
    msg = Message.query.get(msg_id)
    if msg and msg.sender.username == session["username"]:
        msg.content = content
        db.session.commit()
        return jsonify({"success": True})
    return jsonify({"success": False}), 403

@app.route("/delete_message", methods=["POST"])
def delete_message():
    if "username" not in session:
        return jsonify({"success": False}), 401
    msg_id = request.form.get("msg_id")
    if not msg_id:
        return jsonify({"success": False}), 400
    msg = Message.query.get(msg_id)
    if msg and msg.sender.username == session["username"]:
        db.session.delete(msg)
        db.session.commit()
        return jsonify({"success": True})
    return jsonify({"success": False}), 403

# ------------------ SOCKET.IO ------------------

@socketio.on("connect", namespace="/chat")
def connect():
    if "username" not in session:
        disconnect()
        return

    username = session["username"]
    active_users.setdefault(username, set()).add(request.sid)
    emit("user_connected", {"username": username, "online_count": len(active_users)}, broadcast=True)

@socketio.on("disconnect", namespace="/chat")
def disconnect_user():
    username = session.get("username")
    if username and username in active_users:
        active_users[username].discard(request.sid)
        if not active_users[username]:
            active_users.pop(username)
            emit("user_disconnected", {"username": username, "online_count": len(active_users)}, broadcast=True)

@socketio.on("message", namespace="/chat")
def handle_message(msg):
    if "username" not in session:
        return

    username = session["username"]
    sender = User.query.filter_by(username=username).first()
    if not sender:
        print(f"Error: No user found for username {username}")
        return

    message = Message(sender_id=sender.id, content=msg)
    db.session.add(message)
    db.session.commit()

    mentions = [word[1:] for word in msg.split() if word.startswith("@")]
    emit("message", {
        "msg_id": message.id,
        "username": username,
        "msg": msg,
        "timestamp": message.timestamp.strftime("%H:%M"),
        "reactions": message.reactions or {}
    }, broadcast=True)

    for mentioned_user in mentions:
        if mentioned_user in active_users:
            for sid in active_users[mentioned_user]:
                emit("mention", {"from": username, "msg": msg}, room=sid)

@socketio.on("direct_message", namespace="/chat")
def direct_message(data):
    if "username" not in session:
        return

    sender = User.query.filter_by(username=session["username"]).first()
    receiver = User.query.filter_by(username=data["to"]).first()
    if sender and receiver:
        msg = Message(sender_id=sender.id, receiver_id=receiver.id, content=data["msg"])
        db.session.add(msg)
        db.session.commit()
        payload = {
            "from": sender.username,
            "to": receiver.username,
            "msg": data["msg"],
            "timestamp": msg.timestamp.strftime("%H:%M")
        }
        # Send to receiver
        for sid in active_users.get(receiver.username, []):
            emit("direct_message", payload, room=sid)
        # Also send to sender (for confirmation/sync)
        for sid in active_users.get(sender.username, []):
            emit("direct_message", payload, room=sid)

@socketio.on("typing", namespace="/chat")
def typing(data):
    emit("typing", {"username": session["username"], "typing": data["typing"]}, broadcast=True)

@socketio.on("react_message", namespace="/chat")
def react_message(data):
    if "username" not in session:
        return

    msg = Message.query.get(data["msg_id"])
    if not msg:
        return

    emoji = data["emoji"]
    user = User.query.filter_by(username=session["username"]).first()
    if not user:
        return

    user_id = user.id
    reactions = msg.reactions or {}
    reactions.setdefault(emoji, [])

    # Toggle reaction
    if user_id in reactions[emoji]:
        reactions[emoji].remove(user_id)
        if not reactions[emoji]:
            del reactions[emoji]
    else:
        reactions[emoji].append(user_id)

    msg.reactions = reactions
    db.session.commit()
    emit("reaction_updated", {"msg_id": msg.id, "reactions": reactions}, broadcast=True)

@socketio.on("update_status", namespace="/chat")
def update_status(data):
    username = session.get("username")
    if username:
        user = User.query.filter_by(username=username).first()
        if user:
            user.status = data["status"]
            db.session.commit()
            emit("status_updated", {"username": username, "status": data["status"]}, broadcast=True)

@socketio.on("file_message", namespace="/chat")
def handle_file_message(data):
    if "username" not in session:
        return

    try:
        header, encoded = data["file_data"].split(",", 1)
        decoded = base64.b64decode(encoded)

        upload_dir = app.config["UPLOAD_FOLDER"]
        os.makedirs(upload_dir, exist_ok=True)

        filename = f"{uuid.uuid4().hex}_{secure_filename(data['filename'])}"
        filepath = os.path.join(upload_dir, filename)

        with open(filepath, "wb") as f:
            f.write(decoded)

        username = session["username"]
        sender = User.query.filter_by(username=username).first()
        if not sender:
            return

        message = Message(sender_id=sender.id, content=filename, is_file=True)
        db.session.add(message)
        db.session.commit()

        emit("file_message", {
            "msg_id": message.id,
            "username": username,
            "filename": filename,
            "timestamp": message.timestamp.strftime("%H:%M")
        }, broadcast=True)
    except Exception as e:
        print(f"Error handling file: {e}")

# ------------------ RUN ------------------

from werkzeug.exceptions import RequestEntityTooLarge

@app.errorhandler(RequestEntityTooLarge)
def too_large(e):
    flash("File too large (max 5MB)", "danger")
    return redirect(url_for("profile"))

if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=5000, debug=False)
