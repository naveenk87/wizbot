"""Contract tests: Schemathesis calls every endpoint in the app's OpenAPI schema with generated
requests and checks each response matches what the schema documents (status code, content type,
body schema, no server errors).

New routes are covered automatically once they're in the schema. If a route can legitimately
return a status it doesn't document yet, document it with `responses=` on the route rather than
loosening the checks here.

How it is used:
    Run with `make test-api`. Uses the openapi_schema fixture from tests/api/conftest.py.

Contents:
    test_endpoints_match_openapi_schema: up to 25 generated cases per operation.
"""

import schemathesis
from hypothesis import settings as hypothesis_settings

api_schema = schemathesis.pytest.from_fixture("openapi_schema")


@api_schema.parametrize()
@hypothesis_settings(max_examples=25, deadline=None)
def test_endpoints_match_openapi_schema(case):
    case.call_and_validate()
