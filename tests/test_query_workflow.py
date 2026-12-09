"""The approval workflow end to end: HTTP API (signed-in session, CSRF) ->
QueryWorkflow -> SqlValidator -> ApprovalService -> QueryExecutor (throwaway
read-only role, querymind_test).

Gemini is a FakeProvider returning hand-written proposals: no SDK, no network.
"""

import json
import threading
import uuid
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, select, text

from app.ai.gemini_provider import (
    GeminiAuthenticationError,
    GeminiConfigurationError,
    GeminiRateLimitError,
    GeminiRequestError,
    GeminiResponseError,
    GeminiTimeoutError,
    GeminiUnavailableError,
)
from app.ai.prompt_builder import build_sql_prompt
from app.api.routes.queries import get_query_workflow
from app.core import config
from app.database.seed import seed_database
from app.main import app
from app.models import Base
from app.models.internal import INTERNAL_SCHEMA, InternalBase, QueryApproval
from app.schemas.query_workflow import json_value
from app.services import approval_service as aps
from app.services.approval_service import ApprovalAlreadyUsedError, ApprovalService, load_signing_key, sign_approval
from app.services.business_context import BusinessContext
from app.services.query_executor import QueryExecutor, create_query_engine
from app.services.query_workflow import QueryWorkflow
from app.services.question_service import QuestionService
from app.services.schema_service import SchemaService
from app.services.sql_validator import SqlValidationError, SqlValidator, ValidatedQuery
from tests.conftest import TEST_ORIGIN, assert_test_database, browser_client, insert_user
from tests.gemini_fakes import FakeProvider, clarification_proposal, ready_proposal

APP_TABLES = {"customers", "order_items", "orders", "payments", "products", "reviews"}
CUSTOMERS_SQL = "SELECT id, name, email FROM customers ORDER BY id"


@pytest.fixture(scope="module")
def query_engine(readonly_role):
    assert readonly_role.url.database.endswith("_test")
    engine = create_query_engine(readonly_role.url)
    yield engine
    engine.dispose()


@pytest.fixture
def seeded(readonly_grants):
    seed_database(readonly_grants)
    return readonly_grants


@pytest.fixture
def executor_calls(monkeypatch):
    """Every QueryExecutor.execute call (the real method still runs)."""
    calls = []
    original = QueryExecutor.execute

    def spy(self, query):
        calls.append({"query": query, "user": self._expected_user})
        return original(self, query)

    monkeypatch.setattr(QueryExecutor, "execute", spy)
    return calls


@pytest.fixture
def build(seeded, approval_secret, query_engine):
    """Builds a workflow over the test database for a canned Gemini answer."""

    def make(proposal, *, executor_provider=None, validator_factory=None):
        provider = FakeProvider(proposal)
        kwargs = {}
        if validator_factory is not None:
            kwargs["validator_factory"] = validator_factory
        workflow = QueryWorkflow(
            question_service=QuestionService(provider=provider),
            approvals=ApprovalService(seeded),
            executor_provider=executor_provider or (lambda: QueryExecutor(query_engine)),
            **kwargs,
        )
        return workflow, provider

    return make


class _Api:
    """A signed-in browser-like client whose workflow is set per test with
    api.use(workflow)."""

    def __init__(self, client, user_id):
        self.client = client
        self.user_id = user_id

    def __getattr__(self, name):
        return getattr(self.client, name)

    def use(self, workflow):
        app.dependency_overrides[get_query_workflow] = lambda: workflow
        return self

    def propose(self, question="Show me customers", **extra):
        return self.client.post("/queries/proposals", json={"question": question, **extra})

    def run(self, token, **extra):
        return self.client.post("/queries/executions", json={"approval_token": token, **extra})


def signed_in(session_factory, email):
    user_id = insert_user(session_factory, email)
    client = browser_client(app)
    client.__enter__()
    assert client.login(email).status_code == 200
    return _Api(client, user_id)


@pytest.fixture
def api(seeded, auth_on_test_database):
    """Alice, signed in."""
    api = signed_in(seeded, "alice@example.com")
    yield api
    api.client.__exit__(None, None, None)
    app.dependency_overrides.pop(get_query_workflow, None)


@pytest.fixture
def other_user(seeded, auth_on_test_database):
    """Bob, signed in with his own browser."""
    api = signed_in(seeded, "bob@example.com")
    yield api
    api.client.__exit__(None, None, None)


def approval_rows(session_factory):
    with session_factory() as session:
        return session.scalars(select(QueryApproval)).all()


def stored(session_factory, approval_id):
    with session_factory() as session:
        return session.get(QueryApproval, approval_id)


def admin(test_engine, statement, **params):
    """Tamper as the administrator, bypassing the approvals guard trigger."""
    with test_engine.begin() as conn:
        assert_test_database(conn)
        conn.exec_driver_sql("SET LOCAL session_replication_role = replica")
        conn.execute(text(statement), params)


def error_of(response):
    return response.json()["error"]["code"]


# ------------------------------------------------------------ proposals


def test_ready_proposal_returns_preview_and_token_and_executes_nothing(build, api, seeded, executor_calls):
    workflow, provider = build(ready_proposal(CUSTOMERS_SQL, "Lists customers."))

    response = api.use(workflow).propose()

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    validated = SqlValidator(max_rows=10).validate(CUSTOMERS_SQL)
    assert body["status"] == "ready"
    assert body["sql"] == validated.sql
    assert body["explanation"] == "Lists customers."
    assert (body["tables"], body["row_limit"], body["limit_adjusted"]) == (["customers"], 10, True)
    assert body["approval_token"].startswith(f"v2.{body['approval_id']}.")
    assert body["expires_at"]
    assert executor_calls == []  # nothing runs before approval
    assert len(provider.calls) == 1

    (record,) = approval_rows(seeded)
    assert (str(record.id), record.sql, record.status) == (body["approval_id"], validated.sql, "pending")


@pytest.mark.parametrize(("requested", "sql", "row_limit", "adjusted"), [
    (3, CUSTOMERS_SQL, 3, True),
    (100, CUSTOMERS_SQL + " LIMIT 1000", 100, True),
    (50, CUSTOMERS_SQL + " LIMIT 5", 5, False),
])
def test_requested_limit_only_lowers_the_row_limit(build, api, requested, sql, row_limit, adjusted):
    workflow, _ = build(ready_proposal(sql))
    body = api.use(workflow).propose(limit=requested).json()
    assert (body["row_limit"], body["limit_adjusted"]) == (row_limit, adjusted)


def test_global_cap_wins_over_the_requested_limit(build, api, monkeypatch):
    monkeypatch.setattr(config, "MAX_RESULT_ROWS", 5)
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    assert api.use(workflow).propose(limit=100).json()["row_limit"] == 5


def test_clarification_gets_no_token_and_no_record(build, api, seeded):
    workflow, _ = build(clarification_proposal("Which year?"))

    response = api.use(workflow).propose()

    assert response.status_code == 200
    assert response.json() == {
        "status": "clarification_required",
        "explanation": "The question is ambiguous.",
        "clarification_question": "Which year?",
    }
    assert approval_rows(seeded) == []


@pytest.mark.parametrize(("sql", "code"), [
    ("DELETE FROM customers WHERE id = 1", "forbidden_operation"),
    ("SELECT secret_column FROM customers", "unresolved_column"),
    ("SELECT * FROM querymind_internal.query_approvals", "schema_not_allowed"),
])
def test_rejected_sql_is_never_returned_and_gets_no_token(build, api, seeded, executor_calls, sql, code):
    workflow, _ = build(ready_proposal(sql))

    response = api.use(workflow).propose()

    assert response.status_code == 422
    assert error_of(response) == code
    # The message may name a keyword or identifier (e.g. "found DELETE"), never the SQL.
    assert sql not in response.text and "approval_token" not in response.text
    assert approval_rows(seeded) == []
    assert executor_calls == []


@pytest.mark.parametrize(("error", "status", "code"), [
    (GeminiConfigurationError("detail-xyz"), 503, "model_not_configured"),
    (GeminiAuthenticationError("detail-xyz"), 503, "model_not_configured"),
    (GeminiRateLimitError("detail-xyz"), 503, "model_rate_limited"),
    (GeminiTimeoutError("detail-xyz"), 504, "model_timeout"),
    (GeminiUnavailableError("detail-xyz"), 503, "model_unavailable"),
    (GeminiRequestError("detail-xyz"), 502, "model_error"),
    (GeminiResponseError("detail-xyz"), 502, "model_error"),
    ("this is not json", 502, "malformed_proposal"),
])
def test_gemini_failures_map_to_safe_responses(build, api, seeded, error, status, code):
    workflow, _ = build(error)

    response = api.use(workflow).propose()

    assert (response.status_code, error_of(response)) == (status, code)
    assert "detail-xyz" not in response.text and "not json" not in response.text
    assert approval_rows(seeded) == []


@pytest.mark.parametrize("bad_secret", [None, "short", "change-me-0123456789abcdefghijklmnopqrstuvwxyz"])
def test_missing_or_weak_secret_fails_closed_before_gemini(build, api, seeded, monkeypatch, bad_secret):
    workflow, provider = build(ready_proposal(CUSTOMERS_SQL))
    monkeypatch.setattr(config, "QUERY_APPROVAL_SECRET", bad_secret)

    response = api.use(workflow).propose()

    assert (response.status_code, error_of(response)) == (503, "approval_not_configured")
    assert provider.calls == []
    assert approval_rows(seeded) == []
    response = api.run(f"v1.{'0' * 8}-0000-4000-8000-{'0' * 12}.{'A' * 43}")
    assert (response.status_code, error_of(response)) == (503, "approval_not_configured")


def test_unconfigured_executor_fails_closed_before_gemini(build, api, seeded, monkeypatch):
    from app.services import query_executor as qe

    monkeypatch.setattr(config, "QUERY_DATABASE_URL", None)
    qe._default_engine.cache_clear()
    try:
        workflow, provider = build(ready_proposal(CUSTOMERS_SQL), executor_provider=qe.get_query_executor)
        response = api.use(workflow).propose()
    finally:
        qe._default_engine.cache_clear()

    assert (response.status_code, error_of(response)) == (503, "execution_not_configured")
    assert provider.calls == []


INVALID_PROPOSAL_FIELDS = [
    ("question", None), ("question", ""), ("question", "ab"), ("question", "    "),
    ("question", "x" * 501), ("question", 123), ("question", True), ("question", []),
    ("limit", None), ("limit", 0), ("limit", 101), ("limit", -1), ("limit", "10"),
    ("limit", True), ("limit", 2.5), ("limit", []),
]


@pytest.mark.parametrize(("field", "value"), INVALID_PROPOSAL_FIELDS)
def test_proposal_request_is_strict(api, build, field, value):
    workflow, provider = build(ready_proposal(CUSTOMERS_SQL))
    payload = {"question": "Show me customers", "limit": 10, field: value}

    response = api.use(workflow).post("/queries/proposals", json=payload)

    assert (response.status_code, error_of(response)) == (422, "invalid_request")
    assert provider.calls == []


def test_proposal_request_rejects_unknown_fields(api, build):
    workflow, provider = build(ready_proposal(CUSTOMERS_SQL))
    response = api.use(workflow).propose(sql="SELECT 1")
    assert response.status_code == 422 and provider.calls == []


# ------------------------------------------------------------ executions


def propose_token(api, workflow, **extra):
    response = api.use(workflow).propose(**extra)
    assert response.status_code == 200, response.text
    return response.json()


def test_approved_query_runs_once_through_the_read_only_executor(
    build, api, seeded, executor_calls, readonly_role,
):
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    proposal = propose_token(api, workflow, limit=3)

    response = api.run(proposal["approval_token"])

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["approval_id"] == proposal["approval_id"]
    assert body["columns"] == ["id", "name", "email"]
    assert [row[0] for row in body["rows"]] == [1, 2, 3]
    assert (body["row_count"], body["row_limit"]) == (3, 3)

    (call,) = executor_calls
    assert type(call["query"]) is ValidatedQuery
    assert call["query"].sql == proposal["sql"] and call["query"].row_limit == 3
    assert call["user"] == readonly_role.name  # the read-only role, never the app's
    record = stored(seeded, proposal["approval_id"])
    assert (record.status, record.row_count, record.error_code) == ("succeeded", 3, None)
    assert record.consumed_at is not None and record.finished_at is not None


def test_replayed_approval_is_refused(build, api, executor_calls):
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    token = propose_token(api, workflow)["approval_token"]

    assert api.run(token).status_code == 200
    for _ in range(2):
        response = api.run(token)
        assert (response.status_code, error_of(response)) == (409, "approval_already_used")
    assert len(executor_calls) == 1


def test_concurrent_executions_run_the_query_exactly_once(build, api, executor_calls):
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    token = propose_token(api, workflow)["approval_token"]
    workers = 6
    barrier = threading.Barrier(workers)
    outcomes, lock = [], threading.Lock()

    def attempt():
        barrier.wait()
        try:
            workflow.execute(token, user_id=api.user_id)
            result = "ran"
        except ApprovalAlreadyUsedError:
            result = "already_used"
        except Exception as exc:  # noqa: BLE001
            result = type(exc).__name__
        with lock:
            outcomes.append(result)

    threads = [threading.Thread(target=attempt) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(outcomes) == ["already_used"] * (workers - 1) + ["ran"]
    assert len(executor_calls) == 1


@pytest.mark.parametrize("extra", [
    {"sql": "SELECT * FROM customers"},
    {"row_limit": 500},
    {"tables": ["customers", "payments"]},
    {"statement_timeout_ms": 0},
    {"approval_id": "00000000-0000-4000-8000-000000000000"},
])
def test_execution_accepts_the_token_and_nothing_else(build, api, seeded, executor_calls, extra):
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    proposal = propose_token(api, workflow)

    response = api.run(proposal["approval_token"], **extra)

    assert (response.status_code, error_of(response)) == (422, "invalid_request")
    assert "SELECT" not in response.text and "payments" not in response.text  # input is not echoed
    assert executor_calls == []
    assert stored(seeded, proposal["approval_id"]).status == "pending"  # not consumed
    assert api.run(proposal["approval_token"]).status_code == 200


@pytest.mark.parametrize("body", [{}, {"approval_token": 123}, {"approval_token": None}, {"approval_token": ""},
                                  {"approval_token": "x" * 257}, []])
def test_execution_request_shape_is_strict(api, build, body):
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    response = api.use(workflow).post("/queries/executions", json=body)
    assert (response.status_code, error_of(response)) == (422, "invalid_request")


@pytest.mark.parametrize("token", [
    "garbage", "v2.abc.def", f"v1.{'0' * 8}-0000-4000-8000-{'0' * 12}.{'A' * 43}",
    f"v2.{'0' * 8}-0000-4000-8000-{'0' * 12}.{'A' * 43}",
])
def test_invalid_tokens_are_forbidden(build, api, executor_calls, token):
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    response = api.use(workflow).run(token)
    assert (response.status_code, error_of(response)) == (403, "invalid_approval")
    assert executor_calls == []


def test_tampered_stored_sql_is_detected_before_anything_runs(build, api, seeded, test_engine, executor_calls):
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    proposal = propose_token(api, workflow)
    admin(test_engine, "UPDATE querymind_internal.query_approvals SET sql = :sql, row_limit = 100 WHERE id = :id",
          sql=SqlValidator(max_rows=100).validate("SELECT * FROM payments").sql, id=proposal["approval_id"])

    response = api.run(proposal["approval_token"])

    assert (response.status_code, error_of(response)) == (403, "invalid_approval")
    assert executor_calls == []
    assert stored(seeded, proposal["approval_id"]).status == "pending"


def test_expired_approval_is_gone(build, api, seeded, test_engine, executor_calls):
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    proposal = propose_token(api, workflow)
    admin(test_engine,
          "UPDATE querymind_internal.query_approvals SET created_at = now() - interval '20 minutes', "
          "expires_at = now() - interval '1 second' WHERE id = :id", id=proposal["approval_id"])
    record = stored(seeded, proposal["approval_id"])
    signature = sign_approval(load_signing_key(config.QUERY_APPROVAL_SECRET), approval_id=record.id,
                              user_id=record.user_id, nonce=record.nonce, sql=record.sql, row_limit=record.row_limit,
                              expires_at=record.expires_at, tables=record.tables)

    response = api.run(f"v2.{record.id}.{aps._b64(signature)}")

    assert (response.status_code, error_of(response)) == (410, "approval_expired")
    assert executor_calls == []


def _without_reviews_validator(max_rows):
    reduced = MetaData()
    for table in Base.metadata.sorted_tables:
        if table.name != "reviews":
            table.to_metadata(reduced)
    return SqlValidator(SchemaService(metadata=reduced, business=BusinessContext()), max_rows=max_rows)


def test_schema_change_after_approval_fails_closed_and_burns_it(build, api, seeded, executor_calls):
    sql = "SELECT product_id, count(*) AS reviews FROM reviews GROUP BY product_id ORDER BY product_id"
    workflow, _ = build(ready_proposal(sql))
    proposal = propose_token(api, workflow)

    changed, _ = build(ready_proposal(sql), validator_factory=_without_reviews_validator)
    response = api.use(changed).run(proposal["approval_token"])

    assert (response.status_code, error_of(response)) == (409, "approval_no_longer_valid")
    assert executor_calls == []
    record = stored(seeded, proposal["approval_id"])
    assert (record.status, record.error_code) == ("failed", "approval_no_longer_valid")
    assert error_of(api.run(proposal["approval_token"])) == "approval_already_used"


def test_validation_rule_change_after_approval_fails_closed(build, api, monkeypatch, executor_calls):
    workflow, _ = build(ready_proposal("SELECT count(*) AS n FROM customers"))
    token = propose_token(api, workflow)["approval_token"]
    monkeypatch.setattr("app.services.sql_validator.ALLOWED_FUNCTIONS", frozenset())

    response = api.run(token)

    assert (response.status_code, error_of(response)) == (409, "approval_no_longer_valid")
    assert executor_calls == []


def test_lowered_global_limit_after_approval_fails_closed(build, api, monkeypatch, executor_calls):
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    token = propose_token(api, workflow, limit=50)["approval_token"]
    monkeypatch.setattr(config, "MAX_RESULT_ROWS", 20)

    response = api.run(token)

    assert (response.status_code, error_of(response)) == (409, "approval_no_longer_valid")
    assert executor_calls == []


def test_failed_execution_burns_the_approval(build, api, seeded, query_engine, executor_calls):
    # The executor refuses the session (temp_file_limit differs from what it expects).
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL),
                        executor_provider=lambda: QueryExecutor(query_engine, temp_file_limit_kb=1))
    proposal = propose_token(api, workflow)

    response = api.run(proposal["approval_token"])

    assert (response.status_code, error_of(response)) == (503, "unsafe_session")
    record = stored(seeded, proposal["approval_id"])
    assert (record.status, record.error_code) == ("failed", "unsafe_session")
    assert error_of(api.run(proposal["approval_token"])) == "approval_already_used"
    assert len(executor_calls) == 1


def test_only_query_executor_may_run_approved_queries(build, api, seeded, query_engine):
    class LookAlike:
        def execute(self, query):
            raise AssertionError("must never be called")

    real, _ = build(ready_proposal(CUSTOMERS_SQL))
    proposal = propose_token(api, real)
    fake, _ = build(ready_proposal(CUSTOMERS_SQL), executor_provider=LookAlike)

    response = api.use(fake).run(proposal["approval_token"])

    assert (response.status_code, error_of(response)) == (503, "execution_not_configured")
    assert stored(seeded, proposal["approval_id"]).status == "pending"  # checked before consuming


# ------------------------------------------------------------ results


def test_decimals_are_exact_strings(build, api, seeded, test_engine):
    workflow, _ = build(ready_proposal(
        "SELECT sum(price) AS total, min(price) AS cheapest, avg(price) AS mean FROM products"
    ))
    token = propose_token(api, workflow)["approval_token"]
    with test_engine.connect() as conn:
        expected = conn.execute(text("SELECT sum(price), min(price), avg(price) FROM products")).one()

    response = api.run(token)

    (row,) = response.json()["rows"]
    assert row == [format(value, "f") for value in expected]
    assert all(isinstance(v, str) for v in row)
    assert Decimal(row[2]) == expected[2]  # avg has many digits; none lost
    raw = json.loads(response.text, parse_float=lambda s: pytest.fail(f"float in JSON: {s}"))
    assert raw["rows"] == [row]


@pytest.mark.parametrize(("value", "expected"), [
    (Decimal("12345678901234567890.123456789"), "12345678901234567890.123456789"),
    (Decimal("1E+2"), "100"),
    (Decimal("0.000000001"), "0.000000001"),
    (Decimal("-0.10"), "-0.10"),
    (7, 7), ("text", "text"), (None, None), (True, True),
])
def test_json_value(value, expected):
    assert json_value(value) == expected


# ------------------------------------------------------------ isolation


def test_internal_tables_are_invisible_to_schema_context_and_validator():
    assert not set(InternalBase.metadata.tables) & set(Base.metadata.tables)
    assert {t.schema for t in InternalBase.metadata.tables.values()} == {INTERNAL_SCHEMA}
    context = SchemaService().get_schema_context()
    assert {t.name for t in context.tables} == APP_TABLES
    prompt = build_sql_prompt("anything", context)
    text_sent = prompt.system_instruction + prompt.prompt
    for name in ("query_approvals", "querymind_internal", "user_sessions", "login_throttle", "password_hash",
                 "token_hash"):
        assert name not in text_sent, name
    assert SqlValidator().allowed_tables == APP_TABLES
    internal = ("query_approvals", "users", "user_sessions", "login_throttle")
    for sql in ("SELECT token FROM public.query_approvals",
                *(f"SELECT * FROM {t}" for t in internal),
                *(f"SELECT * FROM querymind_internal.{t}" for t in internal),
                "SELECT email, password_hash FROM querymind_internal.users",
                "SELECT c.id FROM customers c JOIN querymind_internal.users u ON u.email = c.email"):
        with pytest.raises(SqlValidationError):
            SqlValidator().validate(sql)


def test_read_only_role_cannot_reach_the_internal_schema(build, readonly_role, test_engine, query_engine):
    build(ready_proposal(CUSTOMERS_SQL))  # tables exist and grants applied
    with test_engine.connect() as conn:
        assert conn.scalar(text("SELECT has_schema_privilege(:r, :s, 'USAGE')"),
                           {"r": readonly_role.name, "s": INTERNAL_SCHEMA}) is False
        for table in ("query_approvals", "users", "user_sessions", "login_throttle"):
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert conn.scalar(text("SELECT has_table_privilege(:r, :t, :p)"),
                                   {"r": readonly_role.name, "t": f"{INTERNAL_SCHEMA}.{table}", "p": privilege}) is False
    from app.services.query_executor import QueryExecutionError

    for table in ("query_approvals", "users", "user_sessions", "login_throttle"):
        forged = ValidatedQuery(sql=f"SELECT * FROM {INTERNAL_SCHEMA}.{table}", tables=(),
                                row_limit=10, limit_adjusted=False)
        with pytest.raises(QueryExecutionError) as info:
            QueryExecutor(query_engine).execute(forged)
        assert info.value.code.value == "permission_denied", table


def test_placeholder_questions_endpoint_is_gone(api):
    paths = app.openapi()["paths"]
    assert "/questions" not in paths
    assert {"/queries/proposals", "/queries/executions"} <= set(paths)
    assert api.post("/questions", json={"question": "hello", "limit": 1}).status_code == 404


# ------------------------------------------------------------ logging


def test_logs_hold_no_tokens_secrets_or_sql(build, api, approval_secret, caplog):
    caplog.set_level("DEBUG", logger="app")
    gemini_sql = "SELECT id, name, email FROM customers WHERE email LIKE '%@%' ORDER BY id"
    workflow, _ = build(ready_proposal(gemini_sql))
    proposal = propose_token(api, workflow)
    api.run(proposal["approval_token"][:-1] + ("A" if proposal["approval_token"][-1] != "A" else "B"))
    api.run(proposal["approval_token"])
    api.run(proposal["approval_token"])
    rejected, _ = build(ready_proposal("DELETE FROM customers"))
    api.use(rejected).propose()

    assert caplog.records
    for secret_text in (proposal["approval_token"], proposal["approval_token"].rsplit(".", 1)[1],
                        approval_secret, proposal["sql"], gemini_sql, "DELETE FROM customers"):
        assert secret_text not in caplog.text


# ------------------------------------------------------------ authentication and ownership


def test_proposals_and_executions_require_a_session(build, seeded, auth_on_test_database, executor_calls):
    workflow, provider = build(ready_proposal(CUSTOMERS_SQL))
    app.dependency_overrides[get_query_workflow] = lambda: workflow
    try:
        with browser_client(app) as anonymous:
            proposal = anonymous.post("/queries/proposals", json={"question": "Show me customers"})
            execution = anonymous.post("/queries/executions",
                                       json={"approval_token": f"v2.{'0' * 8}-0000-4000-8000-{'0' * 12}.{'A' * 43}"})
    finally:
        app.dependency_overrides.pop(get_query_workflow, None)
    for response in (proposal, execution):
        assert (response.status_code, error_of(response)) == (401, "not_authenticated")
        assert response.headers["cache-control"] == "no-store"
    assert provider.calls == []  # no Gemini call for anonymous requests
    assert executor_calls == []
    assert approval_rows(seeded) == []


@pytest.mark.parametrize("csrf", [None, "", "wrong-token", "A" * 43])
def test_missing_or_wrong_csrf_token_is_refused_before_anything_runs(build, api, seeded, executor_calls, csrf):
    workflow, provider = build(ready_proposal(CUSTOMERS_SQL))
    proposal = propose_token(api, workflow)
    calls_before = len(provider.calls)
    headers = {} if csrf is None else {"X-CSRF-Token": csrf}
    real, api.client.csrf_token = api.client.csrf_token, None
    try:
        execution = api.client.post("/queries/executions", json={"approval_token": proposal["approval_token"]},
                                    headers=headers)
        again = api.client.post("/queries/proposals", json={"question": "Show me customers"}, headers=headers)
    finally:
        api.client.csrf_token = real
    for response in (execution, again):
        assert (response.status_code, error_of(response)) == (403, "csrf_failed")
    assert len(provider.calls) == calls_before
    assert executor_calls == []
    assert stored(seeded, proposal["approval_id"]).status == "pending"  # not consumed
    assert api.run(proposal["approval_token"]).status_code == 200  # still usable with the right token


def test_another_users_csrf_token_is_refused(build, api, other_user, seeded, executor_calls):
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    proposal = propose_token(api, workflow)
    response = api.client.post("/queries/executions", json={"approval_token": proposal["approval_token"]},
                               headers={"X-CSRF-Token": other_user.client.csrf_token})
    assert (response.status_code, error_of(response)) == (403, "csrf_failed")
    assert stored(seeded, proposal["approval_id"]).status == "pending"


@pytest.mark.parametrize("origin", [None, "https://evil.example", "http://testserver", "null", TEST_ORIGIN + ":8443"])
def test_wrong_or_missing_origin_is_refused_before_anything_runs(build, api, seeded, executor_calls, origin):
    workflow, provider = build(ready_proposal(CUSTOMERS_SQL))
    proposal = propose_token(api, workflow)
    calls_before = len(provider.calls)
    # Build the request by hand so the client's default Origin is not added.
    headers = {"X-CSRF-Token": api.client.csrf_token, "Content-Type": "application/json"}
    if origin is not None:
        headers["Origin"] = origin
    response = super(type(api.client), api.client).request(
        "POST", "/queries/executions", content=json.dumps({"approval_token": proposal["approval_token"]}),
        headers=headers)
    assert (response.status_code, error_of(response)) == (403, "origin_not_allowed")
    assert len(provider.calls) == calls_before and executor_calls == []
    assert stored(seeded, proposal["approval_id"]).status == "pending"


def test_cross_site_fetch_metadata_is_refused(build, api, seeded, executor_calls):
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    proposal = propose_token(api, workflow)
    response = api.client.post("/queries/executions", json={"approval_token": proposal["approval_token"]},
                               headers={"Sec-Fetch-Site": "cross-site"})
    assert (response.status_code, error_of(response)) == (403, "origin_not_allowed")
    assert stored(seeded, proposal["approval_id"]).status == "pending"


def test_users_approval_cannot_be_run_by_another_user(build, api, other_user, seeded, executor_calls):
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    other_user.use(workflow)
    proposal = propose_token(api, workflow)
    assert stored(seeded, proposal["approval_id"]).user_id == api.user_id

    stolen = other_user.run(proposal["approval_token"])
    assert (stolen.status_code, error_of(stolen)) == (403, "invalid_approval")
    assert executor_calls == []
    assert stored(seeded, proposal["approval_id"]).status == "pending"  # neither consumed nor burnt

    mine = api.run(proposal["approval_token"])
    assert mine.status_code == 200 and len(executor_calls) == 1


def test_concurrent_cross_user_replay_never_runs_for_the_other_user(build, api, other_user, executor_calls):
    workflow, _ = build(ready_proposal(CUSTOMERS_SQL))
    token = propose_token(api, workflow)["approval_token"]
    attempts = [api.user_id] * 3 + [other_user.user_id] * 3
    barrier, outcomes, lock = threading.Barrier(len(attempts)), [], threading.Lock()

    def attempt(user_id):
        barrier.wait()
        try:
            workflow.execute(token, user_id=user_id)
            result = "ran"
        except ApprovalAlreadyUsedError:
            result = "already_used"
        except aps.InvalidApprovalError:
            result = "invalid"
        except Exception as exc:  # noqa: BLE001
            result = type(exc).__name__
        with lock:
            outcomes.append((user_id == api.user_id, result))

    threads = [threading.Thread(target=attempt, args=(u,)) for u in attempts]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert sorted(r for mine, r in outcomes if mine) == ["already_used", "already_used", "ran"]
    assert [r for mine, r in outcomes if not mine] == ["invalid"] * 3
    assert len(executor_calls) == 1


def test_a_client_cannot_choose_the_owner(build, api, seeded):
    workflow, provider = build(ready_proposal(CUSTOMERS_SQL))
    for field in ("user_id", "owner"):
        response = api.use(workflow).propose(**{field: "00000000-0000-4000-8000-000000000000"})
        assert (response.status_code, error_of(response)) == (422, "invalid_request")
    assert provider.calls == [] and approval_rows(seeded) == []
    proposal = propose_token(api, workflow)
    assert stored(seeded, proposal["approval_id"]).user_id == api.user_id
