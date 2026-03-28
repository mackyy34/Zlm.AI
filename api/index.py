import os
import time
import requests
import urllib.parse
from datetime import datetime
from dotenv import load_dotenv
from flask import Flask, request, jsonify, url_for, session, redirect, send_from_directory
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from authlib.integrations.flask_client import OAuth
import cloudinary
import cloudinary.uploader

# 1. Initialize Environment
load_dotenv()

app = Flask(__name__, static_folder='../', static_url_path='/')
app.secret_key = os.getenv("SECRET_KEY", "prod_secret_123")

# 2. Database & Models
app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv("DATABASE_URL")
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db = SQLAlchemy(app)
migrate = Migrate(app, db)

with app.app_context():
    db.create_all()

class User(db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    google_id = db.Column(db.String(100), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    name = db.Column(db.String(100))
    avatar = db.Column(db.String(255))
    daily_generations = db.Column(db.Integer, default=0)
    last_generation_reset = db.Column(db.DateTime, default=datetime.utcnow)
    is_active = db.Column(db.Boolean, default=True)

    def get_id(self): return str(self.id)
    def is_authenticated(self): return True
    def is_anonymous(self): return False

class Generation(db.Model):
    __tablename__ = 'generations'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), index=True)
    type = db.Column(db.String(20)) # image, video
    prompt = db.Column(db.Text)
    file_url = db.Column(db.String(255))
    aspect_ratio = db.Column(db.String(20))
    status = db.Column(db.String(20), default='pending')
    timestamp = db.Column(db.DateTime, default=datetime.utcnow, index=True)

# 3. Cloudinary Config
cloudinary.config(
    cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
    api_key=os.getenv("CLOUDINARY_API_KEY"),
    api_secret=os.getenv("CLOUDINARY_API_SECRET")
)

# 4. Auth & Limiter
login_manager = LoginManager()
login_manager.init_app(app)

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

oauth = OAuth(app)
google = oauth.register(
    name='google',
    client_id=os.getenv("GOOGLE_CLIENT_ID"),
    client_secret=os.getenv("GOOGLE_CLIENT_SECRET"),
    server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
    client_kwargs={'scope': 'openid email profile'}
)

CORS(app)
limiter = Limiter(get_remote_address, app=app, default_limits=["200 per day", "50 per hour"])

# --- 🚀 ROUTES ---

@app.route('/api/auth/login')
def login():
    redirect_uri = url_for('auth_callback', _external=True)
    return google.authorize_redirect(redirect_uri)

@app.route('/api/auth/callback')
def auth_callback():
    token = google.authorize_access_token()
    user_info = token.get('userinfo')
    user_id = user_info.get('sub') or user_info.get('id')
    user = User.query.filter_by(google_id=user_id).first()
    if not user:
        user = User(
            google_id=user_id,
            email=user_info['email'],
            name=user_info.get('name'),
            avatar=user_info.get('picture')
        )
        db.session.add(user)
        db.session.commit()
    login_user(user, remember=True)
    return redirect('/')

@app.route('/api/auth/status')
def auth_status():
    if current_user.is_authenticated:
        return jsonify({"authenticated": True, "user": {"name": current_user.name, "avatar": current_user.avatar}})
    return jsonify({"authenticated": False})

@app.route('/api/auth/logout')
def logout():
    logout_user()
    return redirect('/')

# --- 🎨 SERVERLESS GENERATION (Synchronous) ---

@app.route('/api/generate', methods=['POST'])
@login_required
def generate():
    data = request.json
    prompt = data.get('prompt', '')
    ratio = data.get('aspectRatio', '1:1')
    gen_type = data.get('type', 'image')
    image_url = data.get('image', '')

    if not prompt or len(prompt) > 500:
        return jsonify({"success": False, "error": "Invalid prompt"}), 400

    try:
        # 1. Direct API Request to Pollinations
        encoded_prompt = urllib.parse.quote(prompt)
        headers = {"Authorization": f"Bearer {os.getenv('POLLINATIONS_API_KEY')}"}
        
        if gen_type == 'image':
            w, h = 1024, 1024
            if ratio == '16:9': w, h = 1280, 720
            elif ratio == '9:16': w, h = 720, 1280
            url = f"https://gen.pollinations.ai/image/{encoded_prompt}?model=flux&width={w}&height={h}&nologo=true"
            response = requests.get(url, headers=headers, timeout=9) # Vercel limit is 10s
        else:
            # Video is risky on Vercel sync, but we'll try
            url = f"https://gen.pollinations.ai/video/{encoded_prompt}?model=ltx-2&aspectRatio={ratio}&duration=5"
            if image_url: url += f"&image={urllib.parse.quote(image_url)}"
            response = requests.get(url, headers=headers, timeout=9)

        if response.status_code != 200:
            return jsonify({"success": False, "error": "API Error"}), 502

        # 2. Upload to Cloudinary
        upload_result = cloudinary.uploader.upload(
            response.content,
            resource_type="auto",
            folder="zlm_generations",
            public_id=f"{gen_type}_{int(time.time())}"
        )
        secure_url = upload_result.get("secure_url")

        # 3. Save to DB
        new_gen = Generation(user_id=current_user.id, type=gen_type, prompt=prompt, file_url=secure_url, aspect_ratio=ratio, status='completed')
        current_user.daily_generations += 1
        db.session.add(new_gen)
        db.session.commit()

        return jsonify({"success": True, "url": secure_url})

    except Exception as e:
        return jsonify({"success": False, "error": "Request timeout or server error"}), 504

@app.route('/api/history')
@login_required
def get_user_history():
    history = Generation.query.filter_by(user_id=current_user.id).order_by(Generation.timestamp.desc()).all()
    return jsonify({"success": True, "history": [{"id": g.id, "type": g.type, "prompt": g.prompt, "url": g.file_url} for g in history]})

# --- 🏠 STATIC SERVING ---

@app.route('/')
def index(): return send_from_directory('../', 'index.html')

@app.route('/terms')
def terms(): return send_from_directory('../', 'terms.html')

@app.route('/privacy')
def privacy(): return send_from_directory('../', 'privacy.html')

@app.route('/<path:path>')
def base_static(path): return send_from_directory('../', path)

# --- Chat Helper ---
@app.route('/api/chat', methods=['POST'])
def chat():
    # Simplifed for Vercel
    data = request.json
    headers = {"Authorization": f"Bearer {os.getenv('POLLINATIONS_API_KEY')}", "Content-Type": "application/json"}
    try:
        response = requests.post(os.getenv("POLLINATIONS_URL"), headers=headers, json={"model": "nova-fast", "messages": data.get('messages', [])}, timeout=9)
        return jsonify(response.json())
    except:
        return jsonify({"error": "Chat timeout"}), 500

if __name__ == '__main__':
    app.run(debug=True)
