import atexit
import fcntl
import os
import re
import sys
import urllib.parse
import urllib.request
from dotenv import load_dotenv
from telegram.ext import ApplicationBuilder, MessageHandler, CommandHandler, filters
from agent import run_agent, get_reminders, get_logs, summarise_day, set_reminder, translate_text as agent_translate_text
import sqlite3, datetime

load_dotenv()
TOKEN = os.getenv("TELEGRAM_TOKEN")
ALLOWED = int(os.getenv("ALLOWED_USER_ID", "0"))
DB = os.path.expanduser("~/myagent/memory.db")
LOCK_PATH = os.path.expanduser("~/myagent/.bot.lock")
_lock_file = None
LIST_NAMES = {"want", "todo", "grocery", "watchlist", "reading", "ideas", "goals"}


def acquire_single_instance_lock():
    global _lock_file
    _lock_file = open(LOCK_PATH, "w")
    try:
        fcntl.flock(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another bot.py instance is already running. Exiting.", file=sys.stderr)
        sys.exit(1)

    _lock_file.write(str(os.getpid()))
    _lock_file.truncate()
    _lock_file.flush()
    atexit.register(_lock_file.close)

def check_auth(update):
    return update.effective_user.id == ALLOWED

def db():
    return sqlite3.connect(DB)

# LIST HELPERS
def add_to_list(list_name, item):
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS lists (id INTEGER PRIMARY KEY, list_name TEXT, item TEXT, done INTEGER DEFAULT 0, ts TEXT)")
    c.execute("INSERT INTO lists (list_name, item, ts) VALUES (?,?,?)", (list_name, item, datetime.datetime.now().isoformat()))
    c.commit(); c.close()

def get_list(list_name):
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS lists (id INTEGER PRIMARY KEY, list_name TEXT, item TEXT, done INTEGER DEFAULT 0, ts TEXT)")
    rows = c.execute("SELECT id, item, done FROM lists WHERE list_name=? ORDER BY ts", (list_name,)).fetchall()
    c.close()
    if not rows: return f"Your {list_name} list is empty."
    lines = []
    for r in rows:
        check = "✓" if r[2] else "•"
        lines.append(f"[{r[0]}] {check} {r[1]}")
    return f"{list_name.upper()} LIST:\n" + "\n".join(lines)

def clear_list(list_name):
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS lists (id INTEGER PRIMARY KEY, list_name TEXT, item TEXT, done INTEGER DEFAULT 0, ts TEXT)")
    c.execute("DELETE FROM lists WHERE list_name=?", (list_name,))
    c.commit(); c.close()

def done_item(item_id):
    c = db()
    c.execute("UPDATE lists SET done=1 WHERE id=?", (item_id,))
    c.commit(); c.close()

def delete_item(item_id):
    c = db()
    c.execute("DELETE FROM lists WHERE id=?", (item_id,))
    c.commit(); c.close()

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

# NOTE HELPERS
def save_note(title, content):
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, title TEXT, content TEXT, ts TEXT)")
    c.execute("INSERT INTO notes (title, content, ts) VALUES (?,?,?)", (title, content, datetime.datetime.now().isoformat()))
    c.commit(); c.close()

def get_notes():
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, title TEXT, content TEXT, ts TEXT)")
    rows = c.execute("SELECT id, title, ts FROM notes ORDER BY ts DESC LIMIT 20").fetchall()
    c.close()
    if not rows: return "No notes saved."
    return "NOTES:\n" + "\n".join(f"[{r[0]}] {r[1]} ({r[2][:10]})" for r in rows)

def get_note(note_id):
    c = db()
    rows = c.execute("SELECT title, content FROM notes WHERE id=?", (note_id,)).fetchall()
    c.close()
    if not rows: return "Note not found."
    return f"{rows[0][0]}:\n{rows[0][1]}"

# EXPENSE HELPERS
def log_expense(amount, category, description):
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS expenses (id INTEGER PRIMARY KEY, amount REAL, category TEXT, description TEXT, ts TEXT)")
    c.execute("INSERT INTO expenses (amount, category, description, ts) VALUES (?,?,?,?)", (amount, category, description, datetime.datetime.now().isoformat()))
    c.commit(); c.close()

def get_expenses():
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS expenses (id INTEGER PRIMARY KEY, amount REAL, category TEXT, description TEXT, ts TEXT)")
    today = datetime.date.today().isoformat()
    rows = c.execute("SELECT amount, category, description FROM expenses WHERE ts LIKE ? ORDER BY ts DESC", (today+"%",)).fetchall()
    total = sum(r[0] for r in rows)
    c.close()
    if not rows: return "No expenses logged today."
    lines = "\n".join(f"₹{r[0]} ({r[1]}) — {r[2]}" for r in rows)
    return f"TODAY'S EXPENSES:\n{lines}\n\nTotal: ₹{total}"

def get_all_expenses():
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS expenses (id INTEGER PRIMARY KEY, amount REAL, category TEXT, description TEXT, ts TEXT)")
    rows = c.execute("SELECT amount, category, description, ts FROM expenses ORDER BY ts DESC LIMIT 30").fetchall()
    total = sum(r[0] for r in rows)
    c.close()
    if not rows: return "No expenses logged."
    lines = "\n".join(f"[{r[3][:10]}] ₹{r[0]} ({r[1]}) — {r[2]}" for r in rows)
    return f"RECENT EXPENSES:\n{lines}\n\nTotal: ₹{total}"

# HABIT HELPERS
def log_habit(habit):
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS habits (id INTEGER PRIMARY KEY, habit TEXT, ts TEXT)")
    c.execute("INSERT INTO habits (habit, ts) VALUES (?,?)", (habit, datetime.datetime.now().isoformat()))
    c.commit(); c.close()

def get_habits():
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS habits (id INTEGER PRIMARY KEY, habit TEXT, ts TEXT)")
    today = datetime.date.today().isoformat()
    rows = c.execute("SELECT habit FROM habits WHERE ts LIKE ? ORDER BY ts", (today+"%",)).fetchall()
    c.close()
    if not rows: return "No habits logged today."
    return "TODAY'S HABITS:\n" + "\n".join(f"✓ {r[0]}" for r in rows)

def get_weather(city):
    city = city.strip()
    if not city:
        return "Usage: /weather [city]"
    url_city = urllib.parse.quote(city)
    url = f"https://wttr.in/{url_city}?format=3"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "personal-agent/1.0"})
        with urllib.request.urlopen(req, timeout=8) as response:
            return response.read().decode("utf-8").strip()
    except Exception as e:
        return f"Weather lookup failed: {e}"

def translate_text(language, text):
    language = language.strip()
    text = text.strip()
    if not language or not text:
        return "Usage: /translate [language] [sentence]"
    return agent_translate_text(language, text)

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

# COMMAND HANDLERS
async def auth_check(update, ctx):
    if not check_auth(update):
        await update.message.reply_text("Not authorised.")
        return False
    return True

async def cmd_start(update, ctx):
    if not await auth_check(update, ctx): return
    await update.message.reply_text("Agent online! Send /commands to see everything I can do.")

async def cmd_commands(update, ctx):
    if not await auth_check(update, ctx): return
    text = """YOUR PERSONAL AGENT — COMMAND LIST

LISTS
/want [item] — add to wishlist
/todo [task] — add to to-do list
/grocery [item] — add to grocery list
/watchlist [movie/show] — add to watchlist
/reading [book] — add to reading list
/ideas [idea] — save an idea
/goals [goal] — add a goal
/showlist [want/todo/grocery/watchlist/reading/ideas/goals] — show a list
/done [id] — mark item as done
/delete [id] — delete item
/clearlist [list name] — clear entire list

HEALTH & FITNESS
/calories [food] — log food & auto-estimate calories
/workout [description] — log a workout
/weight [kg] — log your weight
/water [glasses] — log water intake
/mood [how you feel] — log your mood
/health — show today's health summary

REMINDERS & NOTES
/remind [message] — save a reminder
/reminders — show all reminders
/note [title] | [content] — save a note
/notes — list all notes
/shownote [id] — view a note

EXPENSES
/spend [amount] [category] [description] — log an expense
/expenses — today's expenses
/allexpenses — all recent expenses

PRODUCTIVITY
/summary — today's full summary
/logs — show all today's logs
/ask [question] — ask the AI anything
/search [query] — search the web
/weather [city] — current weather
/translate [language] [sentence] — translate text

Just send a normal message anytime to chat with the AI."""
    await update.message.reply_text(text)

# LIST COMMANDS
async def cmd_want(update, ctx):
    if not await auth_check(update, ctx): return
    item = " ".join(ctx.args)
    if not item: await update.message.reply_text("Usage: /want [item]"); return
    add_to_list("want", item)
    await update.message.reply_text(f"Added to wishlist: {item}\n\n" + get_list("want"))

async def cmd_todo(update, ctx):
    if not await auth_check(update, ctx): return
    item = " ".join(ctx.args)
    if not item: await update.message.reply_text("Usage: /todo [task]"); return
    add_to_list("todo", item)
    await update.message.reply_text(f"Added to to-do: {item}\n\n" + get_list("todo"))

async def cmd_grocery(update, ctx):
    if not await auth_check(update, ctx): return
    item = " ".join(ctx.args)
    if not item: await update.message.reply_text("Usage: /grocery [item]"); return
    add_to_list("grocery", item)
    await update.message.reply_text(f"Added to grocery list: {item}\n\n" + get_list("grocery"))

async def cmd_watchlist(update, ctx):
    if not await auth_check(update, ctx): return
    item = " ".join(ctx.args)
    if not item: await update.message.reply_text("Usage: /watchlist [movie or show]"); return
    add_to_list("watchlist", item)
    await update.message.reply_text(f"Added to watchlist: {item}\n\n" + get_list("watchlist"))

async def cmd_reading(update, ctx):
    if not await auth_check(update, ctx): return
    item = " ".join(ctx.args)
    if not item: await update.message.reply_text("Usage: /reading [book]"); return
    add_to_list("reading", item)
    await update.message.reply_text(f"Added to reading list: {item}\n\n" + get_list("reading"))

async def cmd_ideas(update, ctx):
    if not await auth_check(update, ctx): return
    item = " ".join(ctx.args)
    if not item: await update.message.reply_text("Usage: /ideas [your idea]"); return
    add_to_list("ideas", item)
    await update.message.reply_text(f"Idea saved: {item}\n\n" + get_list("ideas"))

async def cmd_goals(update, ctx):
    if not await auth_check(update, ctx): return
    item = " ".join(ctx.args)
    if not item: await update.message.reply_text("Usage: /goals [your goal]"); return
    add_to_list("goals", item)
    await update.message.reply_text(f"Goal added: {item}\n\n" + get_list("goals"))

async def cmd_showlist(update, ctx):
    if not await auth_check(update, ctx): return
    if not ctx.args: await update.message.reply_text("Usage: /showlist [want/todo/grocery/watchlist/reading/ideas/goals]"); return
    await update.message.reply_text(get_list(ctx.args[0].lower()))

async def cmd_done(update, ctx):
    if not await auth_check(update, ctx): return
    if not ctx.args: await update.message.reply_text("Usage: /done [id]"); return
    try:
        item_id = int(ctx.args[0])
    except ValueError:
        await update.message.reply_text("Usage: /done [id]")
        return
    done_item(item_id)
    await update.message.reply_text(f"Marked item {item_id} as done.")

async def cmd_delete(update, ctx):
    if not await auth_check(update, ctx): return
    if not ctx.args: await update.message.reply_text("Usage: /delete [id]"); return
    try:
        item_id = int(ctx.args[0])
    except ValueError:
        await update.message.reply_text("Usage: /delete [id]")
        return
    delete_item(item_id)
    await update.message.reply_text(f"Deleted item {item_id}.")

async def cmd_clearlist(update, ctx):
    if not await auth_check(update, ctx): return
    if not ctx.args: await update.message.reply_text("Usage: /clearlist [list name]"); return
    list_name = normalise_list_name(" ".join(ctx.args))
    if list_name not in LIST_NAMES:
        await update.message.reply_text("Unknown list. Use: want, todo, grocery, watchlist, reading, ideas, goals")
        return
    clear_list(list_name)
    await update.message.reply_text(f"Cleared {list_name} list.")

# HEALTH COMMANDS
async def cmd_calories(update, ctx):
    if not await auth_check(update, ctx): return
    food = " ".join(ctx.args)
    if not food: await update.message.reply_text("Usage: /calories [what you ate]"); return
    response = run_agent(f"I had {food}")
    await update.message.reply_text(response)

async def cmd_workout(update, ctx):
    if not await auth_check(update, ctx): return
    desc = " ".join(ctx.args)
    if not desc: await update.message.reply_text("Usage: /workout [description]"); return
    response = run_agent(f"I did a workout: {desc}")
    await update.message.reply_text(response)

async def cmd_weight(update, ctx):
    if not await auth_check(update, ctx): return
    if not ctx.args: await update.message.reply_text("Usage: /weight [kg]"); return
    w = ctx.args[0]
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY, ts TEXT, category TEXT, entry TEXT)")
    c.execute("INSERT INTO logs (ts, category, entry) VALUES (?,?,?)", (datetime.datetime.now().isoformat(), "weight", f"Weight: {w}kg"))
    c.commit(); c.close()
    await update.message.reply_text(f"Weight logged: {w}kg")

async def cmd_water(update, ctx):
    if not await auth_check(update, ctx): return
    glasses = ctx.args[0] if ctx.args else "1"
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY, ts TEXT, category TEXT, entry TEXT)")
    c.execute("INSERT INTO logs (ts, category, entry) VALUES (?,?,?)", (datetime.datetime.now().isoformat(), "water", f"Water: {glasses} glass(es)"))
    c.commit(); c.close()
    await update.message.reply_text(f"Logged {glasses} glass(es) of water.")

async def cmd_mood(update, ctx):
    if not await auth_check(update, ctx): return
    mood = " ".join(ctx.args)
    if not mood: await update.message.reply_text("Usage: /mood [how you feel]"); return
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY, ts TEXT, category TEXT, entry TEXT)")
    c.execute("INSERT INTO logs (ts, category, entry) VALUES (?,?,?)", (datetime.datetime.now().isoformat(), "mood", f"Mood: {mood}"))
    c.commit(); c.close()
    await update.message.reply_text(f"Mood logged: {mood}")

async def cmd_health(update, ctx):
    if not await auth_check(update, ctx): return
    await update.message.reply_text(summarise_day())

# REMINDER & NOTE COMMANDS
async def cmd_remind(update, ctx):
    if not await auth_check(update, ctx): return
    msg = " ".join(ctx.args)
    if not msg: await update.message.reply_text("Usage: /remind [message]"); return
    await update.message.reply_text(set_reminder(msg))

async def cmd_reminders(update, ctx):
    if not await auth_check(update, ctx): return
    await update.message.reply_text(get_reminders())

async def cmd_note(update, ctx):
    if not await auth_check(update, ctx): return
    text = " ".join(ctx.args)
    if "|" not in text: await update.message.reply_text("Usage: /note [title] | [content]"); return
    parts = text.split("|", 1)
    save_note(parts[0].strip(), parts[1].strip())
    await update.message.reply_text(f"Note saved: {parts[0].strip()}")

async def cmd_notes(update, ctx):
    if not await auth_check(update, ctx): return
    await update.message.reply_text(get_notes())

async def cmd_shownote(update, ctx):
    if not await auth_check(update, ctx): return
    if not ctx.args: await update.message.reply_text("Usage: /shownote [id]"); return
    try:
        note_id = int(ctx.args[0])
    except ValueError:
        await update.message.reply_text("Usage: /shownote [id]")
        return
    await update.message.reply_text(get_note(note_id))

# EXPENSE COMMANDS
async def cmd_spend(update, ctx):
    if not await auth_check(update, ctx): return
    if len(ctx.args) < 2: await update.message.reply_text("Usage: /spend [amount] [category] [description]"); return
    try:
        amount = float(ctx.args[0])
        category = ctx.args[1] if len(ctx.args) > 1 else "general"
        description = " ".join(ctx.args[2:]) if len(ctx.args) > 2 else ""
        log_expense(amount, category, description)
        await update.message.reply_text(f"Expense logged: ₹{amount} ({category}) {description}\n\n" + get_expenses())
    except:
        await update.message.reply_text("Usage: /spend [amount] [category] [description]")

async def cmd_expenses(update, ctx):
    if not await auth_check(update, ctx): return
    await update.message.reply_text(get_expenses())

async def cmd_allexpenses(update, ctx):
    if not await auth_check(update, ctx): return
    await update.message.reply_text(get_all_expenses())

# PRODUCTIVITY COMMANDS
async def cmd_summary(update, ctx):
    if not await auth_check(update, ctx): return
    await update.message.reply_text(summarise_day())

async def cmd_logs(update, ctx):
    if not await auth_check(update, ctx): return
    await update.message.reply_text(get_logs())

async def cmd_ask(update, ctx):
    if not await auth_check(update, ctx): return
    question = " ".join(ctx.args)
    if not question: await update.message.reply_text("Usage: /ask [your question]"); return
    await update.message.reply_text("Thinking...")
    await update.message.reply_text(run_agent(question))

async def cmd_search(update, ctx):
    if not await auth_check(update, ctx): return
    query = " ".join(ctx.args)
    if not query: await update.message.reply_text("Usage: /search [query]"); return
    await update.message.reply_text("Searching...")
    await update.message.reply_text(run_agent(f"search {query}"))

async def cmd_weather(update, ctx):
    if not await auth_check(update, ctx): return
    city = " ".join(ctx.args)
    await update.message.reply_text(get_weather(city))

async def cmd_translate(update, ctx):
    if not await auth_check(update, ctx): return
    if len(ctx.args) < 2:
        await update.message.reply_text("Usage: /translate [language] [sentence]")
        return
    language = ctx.args[0]
    text = " ".join(ctx.args[1:])
    await update.message.reply_text(translate_text(language, text))

async def handle_message(update, ctx):
    if not await auth_check(update, ctx): return
    plain_response = handle_plain_list_command(update.message.text)
    if plain_response:
        await update.message.reply_text(plain_response)
        return
    await update.message.reply_text("Thinking...")
    await update.message.reply_text(run_agent(update.message.text))

def build_app():
    if not TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN is not set in .env")
    if not ALLOWED:
        raise RuntimeError("ALLOWED_USER_ID is not set in .env")

    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("commands", cmd_commands))
    app.add_handler(CommandHandler("want", cmd_want))
    app.add_handler(CommandHandler("todo", cmd_todo))
    app.add_handler(CommandHandler("grocery", cmd_grocery))
    app.add_handler(CommandHandler("watchlist", cmd_watchlist))
    app.add_handler(CommandHandler("reading", cmd_reading))
    app.add_handler(CommandHandler("ideas", cmd_ideas))
    app.add_handler(CommandHandler("goals", cmd_goals))
    app.add_handler(CommandHandler("showlist", cmd_showlist))
    app.add_handler(CommandHandler("done", cmd_done))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(CommandHandler("clearlist", cmd_clearlist))
    app.add_handler(CommandHandler("calories", cmd_calories))
    app.add_handler(CommandHandler("workout", cmd_workout))
    app.add_handler(CommandHandler("weight", cmd_weight))
    app.add_handler(CommandHandler("water", cmd_water))
    app.add_handler(CommandHandler("mood", cmd_mood))
    app.add_handler(CommandHandler("health", cmd_health))
    app.add_handler(CommandHandler("remind", cmd_remind))
    app.add_handler(CommandHandler("reminders", cmd_reminders))
    app.add_handler(CommandHandler("note", cmd_note))
    app.add_handler(CommandHandler("notes", cmd_notes))
    app.add_handler(CommandHandler("shownote", cmd_shownote))
    app.add_handler(CommandHandler("spend", cmd_spend))
    app.add_handler(CommandHandler("expenses", cmd_expenses))
    app.add_handler(CommandHandler("allexpenses", cmd_allexpenses))
    app.add_handler(CommandHandler("summary", cmd_summary))
    app.add_handler(CommandHandler("logs", cmd_logs))
    app.add_handler(CommandHandler("ask", cmd_ask))
    app.add_handler(CommandHandler("search", cmd_search))
    app.add_handler(CommandHandler("weather", cmd_weather))
    app.add_handler(CommandHandler("translate", cmd_translate))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    return app


def main():
    acquire_single_instance_lock()
    app = build_app()
    print("Bot running...")
    app.run_polling()


if __name__ == "__main__":
    main()
