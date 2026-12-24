import collections
import os, sqlite3, datetime, logging, math, re
from datetime import timedelta
from dotenv import load_dotenv
from langchain_ollama import OllamaLLM
from ddgs import DDGS

load_dotenv()
MODEL = os.getenv("OLLAMA_MODEL", "llama3.1")
llm = OllamaLLM(model=MODEL, temperature=0.3)

logger = logging.getLogger(__name__)

DB = os.path.expanduser("~/myagent/memory.db")
os.makedirs(os.path.dirname(DB), exist_ok=True)  # the project may be cloned somewhere else


def format_llm_error(exc: Exception) -> str:
    if "connection refused" in str(exc).lower() or "errno 61" in str(exc).lower():
        return "I can't reach Ollama right now. Open the Ollama app, then try again."
    return f"Error: {exc}"

# ---------------------------------------------------------------------------
# Conversation history
# ---------------------------------------------------------------------------

# Stores up to 10 (user, assistant) message pairs; oldest are auto-evicted.
_conversation_history: collections.deque = collections.deque(maxlen=10)


def get_conversation_history() -> list:
    """Return the current conversation history as a list of (user, assistant) tuples.

    Returns:
        A list of ``(user_msg, assistant_msg)`` tuples in chronological order,
        containing at most 10 pairs.
    """
    return list(_conversation_history)


def add_to_history(user_msg: str, assistant_msg: str) -> None:
    """Append a user–assistant exchange to the conversation history.

    When the history already contains 10 pairs, the oldest pair is
    automatically evicted by the underlying :class:`collections.deque`.

    Args:
        user_msg: The user's message text.
        assistant_msg: The assistant's reply text.
    """
    _conversation_history.append((user_msg, assistant_msg))


# ---------------------------------------------------------------------------
# Working out what a message is about
# ---------------------------------------------------------------------------

FOOD_WORDS = ["ate", "had", "eaten", "drank", "breakfast", "lunch", "dinner", "snack", "snacks", "meal", "meals", "food"]
FITNESS_WORDS = ["workout", "workouts", "gym", "ran", "run", "running", "walked", "walk", "walking", "steps",
                 "exercise", "exercised", "hiit", "yoga"]
MOOD_WORDS = ["i feel", "i'm feeling", "feeling", "my mood"]
SEARCH_WORDS = ["search", "look up", "google", "find", "what is", "who is", "news", "latest", "current"]

# "had a long run" and "had a meeting" aren't meals, but "had eggs before class" is
_HAD_SOMETHING_ELSE = re.compile(
    r"\bhad\s+(?:(?!(?:before|after|at|in|on|for|from|during|with|and|then|post|pre)\b)[\w-]+\s+){0,3}"
    r"(?:workout|run|walk|yoga|exercise|meeting|call|class|exam|test|interview|question|doubt|idea|problem|issue|"
    r"chat|dream|fight|headache|fever|(?:good|great|nice|bad|long|rough|tough|busy)\s+(?:day|night|time))\b"
)
_ASKING = re.compile(
    r"(?:what|what's|whats|when|where|who|who's|why|how|how's|which|show|list|tell|give|find|search|look|google|"
    r"explain|translate|summari[sz]e|suggest|recommend|create|make|write)\b"
    r"|(?:do|does|did|is|are|am|was|have|has|can|could|should|will|would)\s+(?:i|we|you|it|my|there|this|that)\b"
)
_ASKED_TO_LOG = re.compile(r"\b(?:log|record|track|note down)\b")


def first_match(text, words):
    """Return where the first of *words* appears in *text*, or ``None``.

    Only whole words count: "ate" is found in "I ate rice" but not in "latest".
    *text* must already be lower case.
    """
    found = re.search(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b", text)
    return found.start() if found else None


def is_asking(text):
    """Return True for questions and requests ("what should I have for dinner?"),
    which must not be saved as food or workouts. "Can you log that I had rice" is a log."""
    if _ASKED_TO_LOG.search(text) and not text.startswith(("what", "show", "how", "when")):
        return False
    return text.rstrip().endswith("?") or bool(_ASKING.match(text.lstrip()))


# ---------------------------------------------------------------------------
# Memory context helpers
# ---------------------------------------------------------------------------

CATEGORY_KEYWORDS = {
    "calories": FOOD_WORDS + ["eat", "calorie", "calories", "kcal"],
    "fitness":  FITNESS_WORDS,
    "mood":     ["mood", "feel", "feeling", "how was i", "how am i"],
    "sleep":    ["sleep", "sleeping", "slept", "woke", "bedtime"],
    "water":    ["water", "hydration", "glasses"],
    "weight":   ["weight", "weigh", "weighed"],
    "reminders": ["reminder", "reminders", "remind", "what do i need", "pending"],
}


def format_memory_block(rows, label):
    """Wrap *rows* (list of strings) in a delimited memory block with a sub-header.

    Returns a string of the form::

        === MEMORY CONTEXT ===
        --- [label] ---
        row1
        row2
        === END MEMORY CONTEXT ===

    Returns an empty string when *rows* is empty.
    """
    if not rows:
        return ""
    lines = ["=== MEMORY CONTEXT ===", f"--- {label} ---"]
    lines.extend(rows)
    lines.append("=== END MEMORY CONTEXT ===")
    return "\n".join(lines)


def build_memory_context(query, today):
    """Classify *query*, fetch matching DB rows for *today*, and return a
    formatted memory-context string (or empty string on DB error / no match).

    Args:
        query: The user's input text.
        today: An ISO date string (``YYYY-MM-DD``) used to filter ``logs`` rows.

    Returns:
        A formatted string starting with ``=== MEMORY CONTEXT ===`` and ending
        with ``=== END MEMORY CONTEXT ===``, or an empty string when there is
        nothing relevant or a DB error occurs.
    """
    lower = query.lower()

    # Determine which categories are relevant to this query
    matched_categories = [
        cat for cat, keywords in CATEGORY_KEYWORDS.items()
        if first_match(lower, keywords) is not None
    ]

    if not matched_categories:
        return ""

    all_rows = []
    label_parts = []

    try:
        conn = sqlite3.connect(DB)
        try:
            for cat in matched_categories:
                if cat == "reminders":
                    # Fetch all pending reminders (not filtered by date)
                    db_rows = conn.execute(
                        "SELECT ts, message FROM reminders WHERE done=0 ORDER BY ts DESC"
                    ).fetchall()
                    formatted = [f"[{r[0][:16]}] {r[1]}" for r in db_rows]
                    if formatted:
                        all_rows.extend(formatted)
                        label_parts.append("reminders (pending)")
                else:
                    # Fetch today's log entries for this category
                    db_rows = conn.execute(
                        "SELECT ts, category, entry FROM logs "
                        "WHERE category=? AND ts LIKE ? ORDER BY ts",
                        (cat, today + "%"),
                    ).fetchall()
                    formatted = [f"[{r[0][:16]}] {r[2]}" for r in db_rows]
                    if formatted:
                        all_rows.extend(formatted)
                        label_parts.append(f"{cat} (today)")
        finally:
            conn.close()
    except sqlite3.Error as e:
        logger.error("build_memory_context DB error: %s", e)
        return ""

    if not all_rows:
        return ""

    # Cap combined list to 50 records
    all_rows = all_rows[:50]

    label = ", ".join(label_parts) if label_parts else ", ".join(matched_categories)
    return format_memory_block(all_rows, label)


def init_db():
    c = sqlite3.connect(DB)
    c.execute("CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY, ts TEXT, category TEXT, entry TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS reminders (id INTEGER PRIMARY KEY, ts TEXT, remind_at TEXT, message TEXT, done INTEGER DEFAULT 0)")
    try:
        c.execute("ALTER TABLE reminders ADD COLUMN recurrence TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
    c.execute("CREATE TABLE IF NOT EXISTS snippets (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, text TEXT NOT NULL, ts TEXT NOT NULL)")
    c.commit(); c.close()
init_db()

# Recurrence pattern → weekday number (Monday=0 … Sunday=6)
_DAY_NAME_TO_WEEKDAY = {
    "mon": 0, "tue": 1, "wed": 2, "thu": 3,
    "fri": 4, "sat": 5, "sun": 6,
}

_VALID_PATTERNS = frozenset(
    ["daily", "weekday", "weekend"] + list(_DAY_NAME_TO_WEEKDAY.keys())
)


def next_recurrence(pattern: str, after_dt: datetime.datetime) -> datetime.datetime:
    """Return the next datetime strictly after *after_dt* that matches *pattern*.

    Supported patterns (case-insensitive):
        daily   – every calendar day
        weekday – Monday through Friday
        weekend – Saturday or Sunday
        Mon, Tue, Wed, Thu, Fri, Sat, Sun – a specific day of the week

    Raises ValueError for any unrecognised pattern.
    """
    key = pattern.strip().lower()
    if key not in _VALID_PATTERNS:
        raise ValueError(
            f"Unrecognised recurrence pattern: {pattern!r}. "
            f"Supported patterns: daily, weekday, weekend, Mon, Tue, Wed, Thu, Fri, Sat, Sun"
        )

    candidate = after_dt + timedelta(days=1)

    if key == "daily":
        return candidate

    if key == "weekday":
        # Monday=0 … Friday=4
        while candidate.weekday() >= 5:
            candidate += timedelta(days=1)
        return candidate

    if key == "weekend":
        # Saturday=5, Sunday=6
        while candidate.weekday() < 5:
            candidate += timedelta(days=1)
        return candidate

    # Specific day name
    target_weekday = _DAY_NAME_TO_WEEKDAY[key]
    while candidate.weekday() != target_weekday:
        candidate += timedelta(days=1)
    return candidate

# ---------------------------------------------------------------------------
# Safe math evaluation
# ---------------------------------------------------------------------------

# Restricted namespace: only math module symbols, no builtins
SAFE_NS = {k: getattr(math, k) for k in dir(math) if not k.startswith('_')}
SAFE_NS['__builtins__'] = {}

# Regex to match "X% of Y" percentage phrases (e.g. "15% of 3500")
_PERCENT_OF_RE = re.compile(
    r'(\d+(?:\.\d+)?)\s*%\s*of\s*(\d+(?:\.\d+)?)',
    re.IGNORECASE,
)


def safe_eval_math(expr: str):
    """Evaluate *expr* in a restricted namespace containing only ``math`` module
    symbols and no builtins.

    The evaluation uses::

        eval(expr, {"__builtins__": {}}, SAFE_NS)

    so that only ``math`` functions and constants (``sqrt``, ``sin``, ``pi``,
    etc.) are accessible.  Any attempt to access Python builtins, perform
    imports, or execute arbitrary code will raise a ``ValueError``.

    Args:
        expr: A string arithmetic expression, e.g. ``"sqrt(144) + 20"``.

    Returns:
        The numeric result of the expression.

    Raises:
        ValueError: On any evaluation failure including syntax errors, division
            by zero, name errors (access to builtins), and type errors.
    """
    try:
        result = eval(expr, {"__builtins__": {}}, SAFE_NS)  # noqa: S307
        return result
    except ZeroDivisionError as exc:
        raise ValueError(f"Division by zero in expression: {expr!r}") from exc
    except Exception as exc:
        raise ValueError(f"Cannot evaluate expression {expr!r}: {exc}") from exc


def normalise_percentage(expr: str) -> str:
    """Rewrite ``"X% of Y"`` patterns in *expr* to ``"(X/100)*Y"`` so that the
    result can be passed directly to :func:`safe_eval_math`.

    For example::

        normalise_percentage("15% of 3500")  # → "(15/100)*3500"
        normalise_percentage("10% of 200 + 5")  # → "(10/100)*200 + 5"

    If no percentage-of pattern is present the expression is returned unchanged.

    Args:
        expr: An arithmetic expression string that may contain ``"X% of Y"``
            sub-expressions.

    Returns:
        The expression with all ``"X% of Y"`` patterns replaced by their
        numeric equivalents.
    """
    return _PERCENT_OF_RE.sub(r'(\1/100)*\2', expr)


# Matches strings that contain genuine time-related content (digits with am/pm,
# relative expressions like "in 30 minutes", or temporal words like "tomorrow").
_TIME_CONTENT_RE = re.compile(
    r"\b(\d{1,2}(:\d{2})?\s*(am|pm)|"
    r"(in\s+\d+\s+(minute|hour|second|day|week|month)s?)|"
    r"(tomorrow|today|yesterday|next\s+\w+|this\s+\w+)|"
    r"\d{1,2}:\d{2})\b",
    re.IGNORECASE,
)


def parse_remind_time(text: str):
    """Extract a datetime from a natural-language time expression and return it
    as an ISO 8601 string (e.g. ``"2025-07-14T18:00:00"``).

    Uses ``dateparser.search.search_dates`` to locate time expressions within
    longer strings such as "remind me to call mum at 6pm" or "in 30 minutes".
    Matched substrings are filtered to those containing genuine time content
    (digits, am/pm, or temporal keywords) to avoid false positives from common
    English words that dateparser may misinterpret as dates.

    Args:
        text: Any natural-language string that may contain a time expression.

    Returns:
        An ISO 8601 datetime string when a time expression is found, or
        ``None`` when ``dateparser`` cannot parse a time from the text.
    """
    try:
        import dateparser          # lazy import — only needed for reminders
        import dateparser.search

        _settings = {
            "PREFER_DATES_FROM": "future",
            "RETURN_AS_TIMEZONE_AWARE": False,
        }

        results = dateparser.search.search_dates(text, settings=_settings)
        if results:
            # Filter out false positives: keep only matches whose matched
            # substring contains actual time-related content.
            filtered = [
                matched_str
                for matched_str, _ in results
                if _TIME_CONTENT_RE.search(matched_str)
            ]
            if filtered:
                # Re-parse the best matched substring with dateparser.parse,
                # which handles the full expression more accurately than the
                # datetime returned by search_dates.
                dt = dateparser.parse(filtered[0], settings=_settings)
                if dt is not None:
                    return dt.isoformat()
    except Exception as e:
        logger.error("parse_remind_time error: %s", e)

    return None


def web_search(query):
    try:
        with DDGS() as d:
            results = list(d.text(query, max_results=4))
        return "\n\n".join(f"{r['title']}: {r['body']}" for r in results)
    except Exception as e:
        return f"Search failed: {e}"

def log_entry(entry, estimated_calories=None):
    c = sqlite3.connect(DB)
    ts = datetime.datetime.now().isoformat()
    category = "general"
    if "calorie" in entry.lower() or "kcal" in entry.lower() or estimated_calories: category = "calories"
    elif first_match(entry.lower(), FITNESS_WORDS) is not None: category = "fitness"
    elif first_match(entry.lower(), ["mood", "feel", "feeling"]) is not None: category = "mood"
    full_entry = f"{entry} (~{estimated_calories} kcal)" if estimated_calories else entry
    c.execute("INSERT INTO logs (ts, category, entry) VALUES (?,?,?)", (ts, category, full_entry))
    c.commit(); c.close()
    return full_entry

def get_logs(category="all"):
    c = sqlite3.connect(DB)
    if category == "all":
        rows = c.execute("SELECT ts, category, entry FROM logs ORDER BY ts DESC LIMIT 20").fetchall()
    else:
        rows = c.execute("SELECT ts, category, entry FROM logs WHERE category=? ORDER BY ts DESC LIMIT 20", (category,)).fetchall()
    c.close()
    if not rows: return "No logs found."
    return "\n".join(f"[{r[0][:16]}] ({r[1]}) {r[2]}" for r in rows)

def set_reminder(msg):
    """Save a reminder, extracting a time from the message if present.

    Calls :func:`parse_remind_time` to detect a natural-language time
    expression in *msg*.  The parsed ISO 8601 datetime (or empty string if
    none found) is stored in the ``remind_at`` column.

    Args:
        msg: The full reminder message text, e.g. "call mum at 6pm".

    Returns:
        A confirmation string that includes the parsed time when found, or
        notes "no time detected" otherwise.
    """
    remind_at = parse_remind_time(msg) or ""
    c = sqlite3.connect(DB)
    ts = datetime.datetime.now().isoformat()
    c.execute("INSERT INTO reminders (ts, remind_at, message) VALUES (?,?,?)", (ts, remind_at, msg))
    c.commit(); c.close()
    if remind_at:
        return f"Reminder saved: '{msg}' — set for {remind_at}"
    else:
        return f"Reminder saved: '{msg}' (no time detected)"

def get_reminders():
    """Return a formatted list of all pending (done=0) reminders.

    Each reminder is formatted as:
    - Recurring: ``🔁 [message] — next: [remind_at] ([recurrence])``
    - One-time with time: ``[message] — [remind_at]``
    - One-time without time: ``[message] — no time set``

    Returns:
        A newline-joined string of formatted reminders, or
        ``"No pending reminders."`` when none exist.
    """
    c = sqlite3.connect(DB)
    rows = c.execute(
        "SELECT id, remind_at, message, recurrence FROM reminders WHERE done=0 ORDER BY ts DESC"
    ).fetchall()
    c.close()
    if not rows:
        return "No pending reminders."
    lines = []
    for rid, remind_at, message, recurrence in rows:
        if recurrence:
            time_part = remind_at if remind_at else "no time set"
            lines.append(f"🔁 {message} — next: {time_part} ({recurrence})")
        else:
            time_part = remind_at if remind_at else "no time set"
            lines.append(f"{message} — {time_part}")
    return "\n".join(lines)

def summarise_day():
    """Generate a natural-language summary of today using the LLM.

    Fetches all ``logs`` rows for today (all categories) and all pending
    (``done=0``) reminders, formats them as a Memory_Context block, and
    passes the block to the LLM with a structured prompt.

    Returns:
        The LLM's narrative summary string, or ``"Nothing logged today yet."``
        when no log rows exist for today.
    """
    today = datetime.date.today().isoformat()
    conn = sqlite3.connect(DB)
    log_rows = conn.execute(
        "SELECT ts, category, entry FROM logs WHERE ts LIKE ? ORDER BY ts",
        (today + "%",),
    ).fetchall()
    reminder_rows = conn.execute(
        "SELECT ts, message FROM reminders WHERE done=0 ORDER BY ts DESC"
    ).fetchall()
    conn.close()

    if not log_rows:
        return "Nothing logged today yet."

    # Build Memory_Context lines
    context_lines = ["=== MEMORY CONTEXT ==="]

    # Group log rows by category for readability
    from collections import defaultdict
    by_cat = defaultdict(list)
    for ts, cat, entry in log_rows:
        by_cat[cat].append(f"[{ts[:16]}] {entry}")

    for cat, entries in by_cat.items():
        context_lines.append(f"--- {cat} (today) ---")
        context_lines.extend(entries)

    if reminder_rows:
        context_lines.append("--- reminders (pending) ---")
        for ts, message in reminder_rows:
            context_lines.append(f"[{ts[:16]}] {message}")

    context_lines.append("=== END MEMORY CONTEXT ===")
    memory_context = "\n".join(context_lines)

    prompt = (
        f"{memory_context}\n\n"
        "You are a personal assistant. Based ONLY on the data above, write a concise "
        "natural-language summary of today covering food, fitness, mood, water, weight, "
        "sleep, and habits. Do not invent or assume any data not shown above."
    )
    try:
        return llm.invoke(prompt)
    except Exception as e:
        logger.error("summarise_day LLM error: %s", e)
        return format_llm_error(e)

def compute_streak(habit_name, today):
    """
    Compute the current streak for a habit ending on `today`.

    Fetches all habits rows for `habit_name`, converts `ts` to date,
    deduplicates, sorts descending, and counts consecutive days ending on `today`.

    Args:
        habit_name: The name of the habit to compute the streak for.
        today: A datetime.date object representing the reference date.

    Returns:
        Integer streak count (0 if no entries exist or streak is broken before today).
    """
    try:
        c = sqlite3.connect(DB)
        rows = c.execute(
            "SELECT ts FROM habits WHERE habit=? ORDER BY ts DESC",
            (habit_name,)
        ).fetchall()
        c.close()
    except sqlite3.Error as e:
        import logging
        logging.error(f"compute_streak DB error: {e}")
        return 0

    if not rows:
        return 0

    # Convert ts strings to date objects, deduplicate, sort descending
    dates = set()
    for (ts,) in rows:
        try:
            # ts is an ISO 8601 string like "2025-07-14T08:30:00"
            d = datetime.datetime.fromisoformat(ts).date()
            dates.add(d)
        except (ValueError, TypeError):
            continue

    if not dates:
        return 0

    sorted_dates = sorted(dates, reverse=True)

    # Count consecutive days ending on today
    streak = 0
    expected = today
    for d in sorted_dates:
        if d == expected:
            streak += 1
            expected = expected - datetime.timedelta(days=1)
        elif d < expected:
            # Gap found — streak is broken
            break
        # d > expected means a future date, skip (shouldn't happen but be safe)

    return streak


def get_weekly_data(today):
    """Fetch 7-day records from logs, expenses, and habits tables.

    Args:
        today: A datetime.date object representing the reference date (inclusive end).

    Returns:
        A dict with keys "logs", "expenses", and "habits", each containing a list
        of raw row tuples from the DB for the past 7 calendar days
        (from today - 6 days through today, inclusive).
    """
    start_date = (today - datetime.timedelta(days=6)).isoformat()
    try:
        conn = sqlite3.connect(DB)
        try:
            logs = conn.execute(
                "SELECT ts, category, entry FROM logs "
                "WHERE category IN ('calories','fitness','mood','sleep','water','weight') "
                "AND ts >= ? ORDER BY ts",
                (start_date,),
            ).fetchall()
            expenses = conn.execute(
                "SELECT amount, category, description, ts FROM expenses "
                "WHERE ts >= ? ORDER BY ts",
                (start_date,),
            ).fetchall()
            habits = conn.execute(
                "SELECT habit, ts FROM habits "
                "WHERE ts >= ? ORDER BY ts",
                (start_date,),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as e:
        logger.error("get_weekly_data DB error: %s", e)
        return {"logs": [], "expenses": [], "habits": []}

    return {"logs": logs, "expenses": expenses, "habits": habits}


def get_expense_report(period, today):
    """Fetch expense records for the given period.

    Args:
        period: Either "week" (last 7 days) or "month" (current calendar month).
        today: A datetime.date object representing the reference date.

    Returns:
        A list of (amount, category, description, ts) tuples from the expenses table.
    """
    try:
        conn = sqlite3.connect(DB)
        try:
            if period == "week":
                start_date = (today - datetime.timedelta(days=6)).isoformat()
                rows = conn.execute(
                    "SELECT amount, category, description, ts FROM expenses "
                    "WHERE ts >= ? ORDER BY ts",
                    (start_date,),
                ).fetchall()
            elif period == "month":
                year = today.year
                month_padded = str(today.month).zfill(2)
                pattern = f"{year}-{month_padded}%"
                rows = conn.execute(
                    "SELECT amount, category, description, ts FROM expenses "
                    "WHERE ts LIKE ? ORDER BY ts",
                    (pattern,),
                ).fetchall()
            else:
                rows = []
        finally:
            conn.close()
    except sqlite3.Error as e:
        logger.error("get_expense_report DB error: %s", e)
        return []

    return rows


def estimate_calories(food_description):
    prompt = f"""Estimate the calories for this meal: "{food_description}"
Give a single number estimate (just the number, no units, no explanation).
Base it on a typical serving size. If multiple items, add them up."""
    try:
        result = llm.invoke(prompt).strip()
    except Exception as e:
        logger.error("estimate_calories LLM error: %s", e)
        return None
    digits = ''.join(filter(str.isdigit, result.split('\n')[0]))
    return digits if digits else None

def translate_text(language, text):
    prompt = (
        f"Translate the following text to {language}. "
        f"Return only the translation, no explanation.\n\n{text}"
    )
    try:
        return llm.invoke(prompt).strip()
    except Exception as e:
        logger.error("translate_text LLM error: %s", e)
        return format_llm_error(e)

def run_agent(user_input):
    try:
        lower = user_input.lower()
        today = datetime.date.today().isoformat()

        # Build memory context for this query (used in general chat branch)
        memory_context = build_memory_context(user_input, today)

        # Only statements are logged. If food and fitness both come up, the first word
        # decides: "ran before lunch" is a workout, "ate lunch after the gym" is a meal.
        food = fitness = mood = None
        if not is_asking(lower):
            food = first_match(_HAD_SOMETHING_ELSE.sub(lambda m: m[0].replace("had", "---", 1), lower), FOOD_WORDS)
            fitness = first_match(lower, FITNESS_WORDS)
            mood = first_match(lower, MOOD_WORDS)

        # SHOW reminders — must come BEFORE set reminder check
        if any(p in lower for p in ["show my reminders","list reminders","my reminders","what are my reminders","pending reminders","show reminders"]):
            return get_reminders()

        # SET a reminder — only if user says "remind me to..."
        elif any(p in lower for p in ["remind me to","remind me about","set a reminder","add a reminder"]):
            return set_reminder(user_input)

        # Food logging
        elif food is not None and (fitness is None or food < fitness):
            calories = estimate_calories(user_input)
            logged = log_entry(user_input, calories)
            if calories:
                return f"Logged! {logged}\n\nEstimated ~{calories} kcal. Today's food:\n" + get_logs("calories")
            else:
                return f"Logged: {logged}"

        # Fitness logging
        elif fitness is not None:
            logged = log_entry(user_input)
            return f"Fitness logged: {logged}"

        # Mood logging
        elif mood is not None:
            logged = log_entry(user_input)
            return f"Mood logged: {logged}"

        # View logs
        elif any(p in lower for p in ["what did i eat","my calories","calorie log","show calories"]):
            return get_logs("calories")

        elif any(p in lower for p in ["what did i log","my logs","show logs","show history","my history"]):
            return get_logs("all")

        # Daily summary
        elif any(p in lower for p in ["summarise my day","summary of today","how did i do today","daily summary","today's summary"]):
            return summarise_day()

        # Web search
        elif first_match(lower, SEARCH_WORDS) is not None:
            result = web_search(user_input)
            prompt = f"The user asked: {user_input}\n\nSearch results:\n{result}\n\nGive a concise helpful summary."
            return llm.invoke(prompt)

        # General chat — inject memory context and conversation history
        else:
            now = datetime.datetime.now().strftime("%A %B %d %Y %H:%M")

            # Build prompt parts
            prompt_parts = []

            # 1. Memory context (if non-empty)
            if memory_context:
                prompt_parts.append(memory_context)
                prompt_parts.append("")  # blank line after memory context

            # 2. Conversation history pairs
            history = get_conversation_history()
            if history:
                for u, a in history:
                    prompt_parts.append(f"User: {u}\nAssistant: {a}")
                prompt_parts.append("")  # blank line after history

            # 3. Current turn
            prompt_parts.append(f"Today is {now}.")
            prompt_parts.append("")
            prompt_parts.append(f"User: {user_input}")
            prompt_parts.append("Assistant:")

            prompt = "\n".join(prompt_parts)
            response = llm.invoke(prompt)

            # Store this exchange in conversation history
            add_to_history(user_input, response)

            return response

    except Exception as e:
        return format_llm_error(e)
