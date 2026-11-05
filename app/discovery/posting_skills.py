"""The technologies a job posting names, as canonical names ("PostgreSQL",
not "postgres"). Pure and deterministic: a fixed vocabulary matched on word
boundaries, so a posting yields only what it says. inroad-api compares these
with the person's own skills; that comparison is personal and stays there."""

from __future__ import annotations

import re

MAX_SKILLS = 25

# Canonical name -> spellings a posting uses. Short or ambiguous words
# ("go", "r", "c") are left out: they match ordinary English.
_VOCABULARY: dict[str, tuple[str, ...]] = {
    "Python": ("python",),
    "Django": ("django",),
    "Flask": ("flask",),
    "FastAPI": ("fastapi",),
    "JavaScript": ("javascript",),
    "TypeScript": ("typescript",),
    "Node.js": ("node.js", "nodejs", "node"),
    "React": ("react", "react.js", "reactjs"),
    "React Native": ("react native",),
    "Next.js": ("next.js", "nextjs"),
    "Vue": ("vue", "vue.js", "vuejs"),
    "Angular": ("angular",),
    "Svelte": ("svelte",),
    "Go": ("golang",),
    "Rust": ("rust",),
    "Java": ("java",),
    "Kotlin": ("kotlin",),
    "Scala": ("scala",),
    "Swift": ("swift",),
    "Ruby": ("ruby",),
    "Rails": ("rails", "ruby on rails"),
    "PHP": ("php",),
    "Laravel": ("laravel",),
    "C#": ("c#",),
    ".NET": (".net", "dotnet"),
    "C++": ("c++",),
    "Elixir": ("elixir",),
    "Flutter": ("flutter",),
    "PostgreSQL": ("postgresql", "postgres"),
    "MySQL": ("mysql",),
    "MongoDB": ("mongodb", "mongo"),
    "Redis": ("redis",),
    "Elasticsearch": ("elasticsearch",),
    "Kafka": ("kafka",),
    "RabbitMQ": ("rabbitmq",),
    "GraphQL": ("graphql",),
    "gRPC": ("grpc",),
    "REST APIs": ("rest api", "rest apis", "restful"),
    "SQL": ("sql",),
    "ClickHouse": ("clickhouse",),
    "Snowflake": ("snowflake",),
    "BigQuery": ("bigquery",),
    "dbt": ("dbt",),
    "Airflow": ("airflow",),
    "Spark": ("spark", "pyspark"),
    "Pandas": ("pandas",),
    "PyTorch": ("pytorch",),
    "TensorFlow": ("tensorflow",),
    "LLMs": ("llm", "llms", "large language models"),
    "AWS": ("aws", "amazon web services"),
    "GCP": ("gcp", "google cloud"),
    "Azure": ("azure",),
    "Docker": ("docker",),
    "Kubernetes": ("kubernetes", "k8s"),
    "Terraform": ("terraform",),
    "CI/CD": ("ci/cd",),
    "Linux": ("linux",),
    "Git": ("git", "github"),
    "Celery": ("celery",),
    "Tailwind": ("tailwind", "tailwindcss"),
    "Figma": ("figma",),
}
_PATTERNS = [
    (
        name,
        re.compile(
            r"(?<![\w.+#])(?:" + "|".join(re.escape(s) for s in spellings) + r")(?![\w+#])",
            re.I,
        ),
    )
    for name, spellings in _VOCABULARY.items()
]
# A sentence naming companies, not tools: "Our team brings experience from
# companies like Figma, Databricks, Wiz" tagged every infisical.com posting
# with Figma (2026-11-05). Such sentences are skipped.
_COMPANY_LIST = re.compile(
    r"\b(companies (?:like|such as|including)|experience (?:at|from)|alumni of|"
    r"(?:formerly|previously) (?:at|of)|backed by|investors include|customers include|"
    r"trusted by|used by teams at)\b",
    re.I,
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
# "React Native" also matches "React": the shorter counts only when it is
# said again outside the longer name.
_SUBSUMED = (("React Native", "React"),)


def posting_skills(text: str | None) -> list[str]:
    """In vocabulary order, at most MAX_SKILLS."""
    if not text:
        return []
    text = " ".join(s for s in _SENTENCE.split(text) if not _COMPANY_LIST.search(s))
    by_name = dict(_PATTERNS)
    found = [name for name, pattern in _PATTERNS if pattern.search(text)]
    for longer, shorter in _SUBSUMED:
        if longer in found and shorter in found:
            rest = by_name[longer].sub(" ", text)
            if not by_name[shorter].search(rest):
                found.remove(shorter)
    return found[:MAX_SKILLS]
