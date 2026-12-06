import time

import pytest

from app import config
from app.services import gemini_service as llm
from app.services.llm_providers import FakeProvider
from scripts.check_text_files import problem

SCHEMAS = [
    llm.QuestionOutput,
    llm.EvaluationOutput,
    llm.EvaluationWithNextOutput,
    llm.ResumeProfileOutput,
]


@pytest.fixture
def fake_provider(monkeypatch):
    provider = FakeProvider(latency_ms=0)
    monkeypatch.setattr(llm, "get_provider", lambda: provider)
    return provider


@pytest.mark.parametrize("schema", SCHEMAS, ids=lambda s: s.__name__)
def test_fake_reply_matches_every_schema(schema):
    raw = FakeProvider().generate_json("system", "prompt", schema, 0.2)
    schema.model_validate_json(raw)


def test_fake_questions_are_unique():
    provider = FakeProvider()
    replies = {provider.generate_json("s", "p", llm.QuestionOutput, 0.8) for _ in range(5)}
    assert len(replies) == 5


def test_fake_latency_is_applied():
    started = time.perf_counter()
    FakeProvider(latency_ms=50).generate_json("s", "p", llm.QuestionOutput, 0.8)
    assert time.perf_counter() - started >= 0.05


def test_service_functions_run_on_the_fake_provider(fake_provider):
    question = llm.generate_question("SDE", "Easy")
    assert question.startswith("[fake]")

    result = llm.evaluate_answer("q", "an answer", "SDE", next_context={"asked": ["q"]})
    assert 5 <= result["score"] <= 9
    assert result["next_questions"]["follow_up"].startswith("[fake]")
    assert result["feedback"]


def test_full_interview_runs_on_the_fake_provider(client, auth, fake_provider):
    """The real route → service → LLM layer path, with only the provider replaced."""
    start = client.post("/interview/start", json={"role": "SDE", "difficulty": "Easy"}, headers=auth)
    assert start.status_code == 201
    data = start.json()
    session_id, question = data["session_id"], data["question"]
    seen = {question["text"]}

    while question:
        body = {"session_id": session_id, "question_id": question["id"], "answer": "My answer " * 20}
        reply = client.post("/interview/answer", json=body, headers=auth)
        assert reply.status_code == 200, reply.text
        assert 5 <= reply.json()["feedback"]["score"] <= 9
        question = reply.json()["next_question"]
        if question:
            assert question["text"] not in seen
            seen.add(question["text"])

    assert len(seen) == data["max_questions"]
    end = client.post("/interview/end", json={"session_id": session_id}, headers=auth)
    assert end.status_code == 200


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"LLM_PROVIDER": "openai"}, "LLM_PROVIDER"),
        ({"ASYNC_EVALUATION": "true"}, "REDIS_URL"),
        ({"ASYNC_EVALUATION": "maybe"}, "true or false"),
    ],
)
def test_unsafe_settings_refuse_to_boot(monkeypatch, env, message):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=message):
        config.load_settings()


def test_async_evaluation_with_redis_is_accepted(monkeypatch):
    monkeypatch.setenv("ASYNC_EVALUATION", "1")
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    loaded = config.load_settings()
    assert loaded.async_evaluation and loaded.redis_url == "redis://redis:6379/0"


def test_defaults_keep_todays_behaviour():
    loaded = config.load_settings()
    assert loaded.llm_provider == "gemini"
    assert loaded.redis_url == "" and loaded.async_evaluation is False


@pytest.mark.parametrize(
    ("content", "ok"),
    [
        ("fastapi==1.0\n".encode("utf-8"), True),
        ("fastapi==1.0\n".encode("utf-16"), False),
        (b"\xef\xbb\xbffastapi==1.0\n", False),
        (b"fastapi==1.0\xff\n", False),
    ],
    ids=["utf8", "utf16", "bom", "invalid"],
)
def test_dependency_file_encoding_check(tmp_path, content, ok):
    path = tmp_path / "requirements.txt"
    path.write_bytes(content)
    assert (problem(path) is None) == ok
