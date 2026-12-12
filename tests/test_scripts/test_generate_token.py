import pytest

from scripts.generate_token import parse_args


@pytest.mark.parametrize('days, expected', [('1', 1), ('30', 30)])
def test_lifetime_accepted(days: str, expected: int):
    args = parse_args(['-e', 'node@example.com', '-d', days])
    assert args.lifetime_days == expected


def test_lifetime_default():
    assert parse_args(['-e', 'node@example.com']).lifetime_days == 365


@pytest.mark.parametrize('days', ['0', '-1', '-365', 'x'])
def test_lifetime_rejected(days: str):
    with pytest.raises(SystemExit):
        parse_args(['-e', 'node@example.com', '-d', days])
