from sre_agent.llm import error_category


class SdkError(Exception):
    def __init__(self, status_code: object = None, body: object = None) -> None:
        super().__init__("secret message jwt-leak")
        self.status_code = status_code
        self.body = body


def test_name_only() -> None:
    assert error_category(ValueError("x")) == "ValueError"


def test_status_and_oauth_code() -> None:
    assert error_category(SdkError(401, {"error": "invalid_grant"})) == "SdkError 401 invalid_grant"


def test_code_without_status() -> None:
    assert error_category(SdkError(None, {"error": "invalid_client"})) == "SdkError invalid_client"


def test_code_is_sanitised_and_truncated() -> None:
    long = "a_" * 40
    assert error_category(SdkError(401, {"error": long})) == f"SdkError 401 {long[:40]}"
    assert error_category(SdkError(401, {"error": "Bad Code!7"})) == "SdkError 401 adode"


def test_never_uses_description_or_odd_bodies() -> None:
    assert error_category(SdkError(401, {"error_description": "jwt-leak"})) == "SdkError 401"
    assert error_category(SdkError(401, {"error": 5})) == "SdkError 401"
    assert error_category(SdkError(401, "invalid_grant")) == "SdkError 401"
    assert error_category(SdkError(401, {"error": "!!!"})) == "SdkError 401"
    assert error_category(SdkError(True, None)) == "SdkError"
