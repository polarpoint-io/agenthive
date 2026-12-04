import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import PostgresBackend, Store


def _approved(store, team_id, title, body, tags):
    node = store.create_memory(team_id, title, body, tags=tags)
    store.backend.execute(
        "UPDATE memory_nodes SET status = 'approved' WHERE id = ?", (node["id"],))
    return node


def test_env_facts_returns_only_approved_env_fact_notes(tmp_path):
    store = Store(db_path=str(tmp_path / "test.db"))
    team, _ = store.create_team("Test team")
    fact = _approved(store, team["id"], "Run make test", "Use make test.", ["env-fact"])
    _approved(store, team["id"], "Unrelated", "Not a fact.", ["postgres"])
    store.create_memory(team["id"], "Pending fact", "Not approved.", tags=["env-fact"])

    facts = store.list_env_facts(team["id"])

    assert [f["id"] for f in facts] == [fact["id"]]


class _RecordingBackend:
    """Captures SQL the Postgres backend would send to psycopg2."""

    def __init__(self):
        self.calls = []

    def query_all(self, sql, params=()):
        self.calls.append((PostgresBackend._to_pg(None, sql), params))
        return []


def test_env_facts_sql_survives_psycopg2_formatting():
    # psycopg2 interpolates with %-formatting, so a literal "%" in the SQL
    # (for example a LIKE pattern) raises instead of reaching Postgres.
    backend = _RecordingBackend()
    Store(backend=backend).list_env_facts("team")

    (sql, params), = backend.calls
    sql % tuple("x" for _ in params)
    assert "%env-fact%" in params
