import pytest

from app.discovery.posting_skills import MAX_SKILLS, posting_skills


@pytest.mark.parametrize(
    ("text", "skills"),
    [
        ("Python, Django and Postgres on AWS", ["Python", "Django", "PostgreSQL", "AWS"]),
        ("Kubernetes (k8s) and Node.js", ["Node.js", "Kubernetes"]),
        ("C#/.NET and C++", ["C#", ".NET", "C++"]),
        ("Golang services", ["Go"]),
        ("Experience with React Native is a plus.", ["React Native"]),
        ("Our React web app and React Native app", ["React", "React Native"]),
    ],
)
def test_names_the_technologies_a_posting_says(text, skills):
    assert posting_skills(text) == skills


@pytest.mark.parametrize(
    "text",
    ["You will go to the office.", "A reactive team that loves javascripting", "", None],
)
def test_ordinary_words_are_not_technologies(text):
    assert posting_skills(text) == []


def test_returns_at_most_the_cap():
    text = " ".join(["python django flask fastapi react vue angular svelte rust java"] * 3)
    text += " kotlin scala swift ruby php laravel elixir flutter mysql redis kafka graphql"
    text += " grpc sql snowflake bigquery airflow spark pandas pytorch aws gcp azure docker"

    assert len(posting_skills(text)) == MAX_SKILLS
