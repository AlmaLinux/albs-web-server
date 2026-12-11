import pytest
from pydantic import ValidationError

from alws.schemas.product_schema import ProductCreate


def product(name: str) -> ProductCreate:
    return ProductCreate(name=name, owner_id=1, title='Title')


@pytest.mark.parametrize(
    'name',
    ['AlmaLinux', 'testy-testy', 'my_product.v2', 'gcc+extras', 'x' * 100],
)
def test_valid_product_names(name: str):
    assert product(name).name == name


@pytest.mark.parametrize(
    'name',
    [
        '',
        '..',
        '../products',
        'a/b',
        'with space',
        'name\n[other]',
        'name\n',
        '-leading-dash',
        '.hidden',
        'x' * 101,
    ],
)
def test_invalid_product_names(name: str):
    with pytest.raises(ValidationError):
        product(name)
