from flask import Flask, request, jsonify
from flask_cors import CORS
from agent import run_agent, get_reminders, get_logs, summarise_day, log_entry, estimate_calories, translate_text as agent_translate_text
import sqlite3
import datetime
import os
import re
import urllib.parse
import urllib.request
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
CORS(app)  # Enable CORS for Apple Watch requests

DB = os.path.expanduser("~/myagent/memory.db")
LIST_NAMES = {"want", "todo", "grocery", "watchlist", "reading", "ideas", "goals"}

def get_db():
    return sqlite3.connect(DB)

def normalise_list_name(name):
    name = name.lower().strip()
    name = re.sub(r"^(my|the|a|an)\s+", "", name)
    name = re.sub(r"\s+list$", "", name)
    name = name.replace(" ", "")
    aliases = {
        "wishlist": "want",
        "wantlist": "want",
        "todolist": "todo",
        "todos": "todo",
        "groceries": "grocery",
        "grocerylist": "grocery",
        "watch": "watchlist",
        "movies": "watchlist",
        "books": "reading",
        "readinglist": "reading",
        "idea": "ideas",
        "goal": "goals",
    }
    return aliases.get(name, name)

def clear_list(list_name):
    c = get_db()
    c.execute("CREATE TABLE IF NOT EXISTS lists (id INTEGER PRIMARY KEY, list_name TEXT, item TEXT, done INTEGER DEFAULT 0, ts TEXT)")
    c.execute("DELETE FROM lists WHERE list_name=?", (list_name,))
    c.commit()
    c.close()

def add_to_list(list_name, item):
    c = get_db()
    c.execute("CREATE TABLE IF NOT EXISTS lists (id INTEGER PRIMARY KEY, list_name TEXT, item TEXT, done INTEGER DEFAULT 0, ts TEXT)")
    c.execute("INSERT INTO lists (list_name, item, ts) VALUES (?,?,?)", (list_name, item, datetime.datetime.now().isoformat()))
    c.commit()
    c.close()

def get_list(list_name):
    c = get_db()
    c.execute("CREATE TABLE IF NOT EXISTS lists (id INTEGER PRIMARY KEY, list_name TEXT, item TEXT, done INTEGER DEFAULT 0, ts TEXT)")
    rows = c.execute("SELECT id, item, done FROM lists WHERE list_name=? ORDER BY ts", (list_name,)).fetchall()
    c.close()
    if not rows:
        return f"Your {list_name} list is empty."
    lines = [f"[{rid}] {'done' if done else '-'} {item}" for rid, item, done in rows]
    return f"{list_name.upper()} LIST:\n" + "\n".join(lines)

def handle_plain_list_command(text):
    lower = text.lower().strip()

    match = re.fullmatch(r"(clear|empty|delete)\s+(?:my\s+)?(.+?)(?:\s+list)?", lower)
    if match:
        list_name = normalise_list_name(match.group(2))
        if list_name in LIST_NAMES:
            clear_list(list_name)
            return f"Cleared {list_name} list."

    match = re.fullmatch(r"(show|view|list)\s+(?:my\s+)?(.+?)(?:\s+list)?", lower)
    if match:
        list_name = normalise_list_name(match.group(2))
        if list_name in LIST_NAMES:
            return get_list(list_name)

    match = re.fullmatch(r"add\s+(.+?)\s+to\s+(?:my\s+)?(.+?)(?:\s+list)?", text.strip(), re.IGNORECASE)
    if match:
        item = match.group(1).strip()
        list_name = normalise_list_name(match.group(2))
        if item and list_name in LIST_NAMES:
            add_to_list(list_name, item)
            return f"Added to {list_name}: {item}\n\n" + get_list(list_name)

    return None

def get_weather(city):
    city = city.strip()
    if not city:
        return "City is required."
    url = f"https://wttr.in/{urllib.parse.quote(city)}?format=3"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "personal-agent/1.0"})
        with urllib.request.urlopen(req, timeout=8) as response:
            return response.read().decode("utf-8").strip()
    except Exception as e:
        return f"Weather lookup failed: {e}"

def translate_text(language, text):
    if not language.strip() or not text.strip():
        return "Language and text are required."
    return agent_translate_text(language, text)

# Health check endpoint
@app.route('/health', methods=['GET'])
def health():
    return jsonify({"status": "ok", "service": "Personal Agent API"})

# Chat endpoint - general AI interaction
@app.route('/chat', methods=['POST'])
def chat():
    data = request.json
    user_input = data.get('message', '')
    if not user_input:
        return jsonify({"error": "No message provided"}), 400

    plain_response = handle_plain_list_command(user_input)
    if plain_response:
        return jsonify({"response": plain_response})

    response = run_agent(user_input)
    return jsonify({"response": response})

@app.route('/weather', methods=['GET'])
def weather():
    city = request.args.get('city', '')
    return jsonify({"weather": get_weather(city)})

@app.route('/translate', methods=['POST'])
def translate():
    data = request.json
    language = data.get('language', '')
    text = data.get('text', '')
    if not language or not text:
        return jsonify({"error": "language and text are required"}), 400
    return jsonify({"translation": translate_text(language, text)})

# Log food/calories
@app.route('/log/food', methods=['POST'])
def log_food():
    data = request.json
    food = data.get('food', '')
    if not food:
        return jsonify({"error": "No food provided"}), 400
    
    calories = estimate_calories(food)
    logged = log_entry(f"I had {food}", calories)
    
    return jsonify({
        "logged": logged,
        "estimated_calories": calories,
        "today_calories": get_logs("calories")
    })

# Log workout
@app.route('/log/workout', methods=['POST'])
def log_workout():
    data = request.json
    workout = data.get('workout', '')
    if not workout:
        return jsonify({"error": "No workout provided"}), 400
    
    logged = log_entry(f"I did a workout: {workout}")
    return jsonify({"logged": logged, "today_fitness": get_logs("fitness")})

# Log mood
@app.route('/log/mood', methods=['POST'])
def log_mood():
    data = request.json
    mood = data.get('mood', '')
    if not mood:
        return jsonify({"error": "No mood provided"}), 400
    
    logged = log_entry(f"I'm feeling {mood}")
    return jsonify({"logged": logged, "today_mood": get_logs("mood")})

# Log weight
@app.route('/log/weight', methods=['POST'])
def log_weight():
    data = request.json
    weight = data.get('weight', '')
    if not weight:
        return jsonify({"error": "No weight provided"}), 400
    
    c = get_db()
    c.execute("CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY, ts TEXT, category TEXT, entry TEXT)")
    c.execute("INSERT INTO logs (ts, category, entry) VALUES (?,?,?)", 
              (datetime.datetime.now().isoformat(), "weight", f"Weight: {weight}kg"))
    c.commit()
    c.close()
    
    return jsonify({"logged": f"Weight: {weight}kg"})

# Log water
@app.route('/log/water', methods=['POST'])
def log_water():
    data = request.json
    glasses = data.get('glasses', 1)
    
    c = get_db()
    c.execute("CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY, ts TEXT, category TEXT, entry TEXT)")
    c.execute("INSERT INTO logs (ts, category, entry) VALUES (?,?,?)", 
              (datetime.datetime.now().isoformat(), "water", f"Water: {glasses} glass(es)"))
    c.commit()
    c.close()
    
    return jsonify({"logged": f"{glasses} glass(es) of water", "today_water": get_logs("water")})

# Get reminders
@app.route('/reminders', methods=['GET'])
def reminders():
    return jsonify({"reminders": get_reminders()})

# Set reminder
@app.route('/reminders', methods=['POST'])
def set_reminder():
    data = request.json
    message = data.get('message', '')
    if not message:
        return jsonify({"error": "No message provided"}), 400
    
    from agent import set_reminder
    result = set_reminder(message)
    return jsonify({"result": result})

# Get daily summary
@app.route('/summary', methods=['GET'])
def summary():
    return jsonify({"summary": summarise_day()})

# Get logs
@app.route('/logs', methods=['GET'])
def logs():
    category = request.args.get('category', 'all')
    return jsonify({"logs": get_logs(category)})

# Quick actions for Apple Watch
@app.route('/quick', methods=['POST'])
def quick_action():
    data = request.json
    action = data.get('action', '')
    
    action_map = {
        'morning': "Good morning! How am I doing today?",
        'evening': "Good evening! Summarize my day.",
        'water': "I drank a glass of water",
        'mood_good': "I'm feeling good",
        'mood_bad': "I'm feeling bad",
        'workout': "I did a workout",
    }
    
    if action not in action_map:
        return jsonify({"error": "Unknown action"}), 400
    
    response = run_agent(action_map[action])
    return jsonify({"response": response})

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5001, debug=False, use_reloader=False)
