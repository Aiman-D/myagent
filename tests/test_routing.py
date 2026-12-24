"""Where a message ends up. No Ollama or internet needed: both are replaced here."""
import pytest

import agent


@pytest.fixture
def route(monkeypatch):
    """Send a message to run_agent and return the first thing it did."""
    done = []

    def step(name, result=""):
        def run(*args, **kwargs):
            done.append(name)
            return result
        return run

    class FakeLLM:
        invoke = staticmethod(step("chat", "ok"))

    monkeypatch.setattr(agent, "estimate_calories", lambda text: "100")
    monkeypatch.setattr(agent, "log_entry", lambda text, calories=None: step("food" if calories else "log", text)())
    monkeypatch.setattr(agent, "get_logs", step("show logs"))
    monkeypatch.setattr(agent, "web_search", step("search"))
    monkeypatch.setattr(agent, "llm", FakeLLM)

    def send(message):
        done.clear()
        agent.run_agent(message)
        return done[0]
    return send


@pytest.mark.parametrize("message", [
    "What is the latest news",
    "search latest news",                       # what /search sends
    "update me on the current gold price",
    "search for gyms near me",
])
def test_news_and_searches_go_to_the_web(route, message):
    assert route(message) == "search"


@pytest.mark.parametrize("message", [
    "translate good morning to French",
    "create a study plan for me",
    "how do I set up Hadoop",
    "what's a good brunch place in France",
    "what are the steps to install Docker",
    "what should I have for dinner?",
    "have I had enough water today?",
    "I had a meeting with my professor",
    "I had a long day",
])
def test_ordinary_chat_is_not_logged(route, message):
    assert route(message) == "chat"


@pytest.mark.parametrize("message", [
    "I ate 2 eggs and toast",
    "had a banana",
    "HAD LUNCH",
    "can you log that I had 2 idlis",
    "had eggs before class",
    "ate lunch after the gym",
])
def test_meals_are_logged_as_food(route, message):
    assert route(message) == "food"


@pytest.mark.parametrize("message", [
    "ran 5k this morning",
    "I had a really good run",
    "I did a workout: ran before breakfast",    # what /workout sends
    "note down that I walked 3 km",
    "was feeling low today",
])
def test_workouts_and_moods_are_logged_but_not_as_food(route, message):
    assert route(message) == "log"


def test_asking_about_a_meal_shows_the_log(route):
    assert route("what did I eat for lunch") == "show logs"


def test_log_entries_get_the_right_category():
    agent.log_entry("ran 5 km")
    agent.log_entry("bought oranges and pruned the plants")
    assert "(fitness) ran 5 km" in agent.get_logs("fitness")
    assert "oranges" not in agent.get_logs("fitness")
