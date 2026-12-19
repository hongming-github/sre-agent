import pytest

from sre_agent.callback import CallbackData, decode_callback, encode_callback

SHA = "0123456789abcdef0123456789abcdef01234567"


def test_round_trip() -> None:
    data = encode_callback("a", 2, 42, SHA)
    assert data == f"a:2:42:{SHA}"
    assert decode_callback(data) == CallbackData(action="a", repo_index=2, pr_number=42, sha=SHA)
    assert decode_callback(encode_callback("r", 0, 1, SHA)) == CallbackData(
        action="r", repo_index=0, pr_number=1, sha=SHA
    )


def test_max_realistic_length_fits_telegram_limit() -> None:
    data = encode_callback("a", 99, 9_999_999, SHA)
    assert len(data.encode("utf-8")) < 64


def test_encode_asserts_when_too_long() -> None:
    with pytest.raises(AssertionError):
        encode_callback("a", 10**30, 1, SHA)


@pytest.mark.parametrize(
    "data",
    [
        "",
        "a:1:2",
        f"a:1:2:{SHA}:x",
        f"x:1:2:{SHA}",
        f"A:1:2:{SHA}",
        f"a:-1:2:{SHA}",
        f"a:1:-2:{SHA}",
        f"a:01:2:{SHA}",
        f"a:1:02:{SHA}",
        f"a:1:0:{SHA}",
        f"a::2:{SHA}",
        f"a:1:2x:{SHA}",
        f"a:\uff11:2:{SHA}",  # full-width digit: str.isdigit() would accept it
        f"a:1:2:{SHA[:-1]}",
        f"a:1:2:{SHA}0",
        f"a:1:2:{SHA.upper()}",
        f"a:1:2:{'g' * 40}",
        f"a:{'9' * 30}:2:{SHA}",
    ],
)
def test_malformed_is_none(data: str) -> None:
    assert decode_callback(data) is None
