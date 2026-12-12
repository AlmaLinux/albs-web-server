import pytest

from alws.config import settings
from tests.mock_classes import BaseAsyncTestCase


@pytest.fixture
def documentation(tmp_path, monkeypatch):
    docs = tmp_path / 'docs'
    (docs / 'Chapter').mkdir(parents=True)
    (docs / 'Chapter' / 'Article.md').write_text('# Article')
    (docs / 'Chapter' / 'notes.txt').write_text('not an article')
    (docs / 'top.md').write_text('# Not in a chapter')
    (tmp_path / 'secret.md').write_text('# Secret')
    monkeypatch.setattr(settings, 'documentation_path', str(docs))
    return docs


class TestDocsEndpoints(BaseAsyncTestCase):
    async def test_render_article(self, documentation):
        response = await self.make_request(
            'get', '/api/v1/docs/document/Chapter/Article.md'
        )
        assert response.status_code == 200, response.text
        assert '<h1>Article</h1>' in response.text

    @pytest.mark.parametrize(
        'chapter, article',
        [
            ('%2E%2E', 'secret.md'),
            ('Chapter', '%2E%2E%2F%2E%2E%2Fsecret.md'),
            ('Chapter', 'notes.txt'),
            ('%2E', 'top.md'),
            ('Chapter', 'Missing.md'),
        ],
    )
    async def test_only_articles_are_rendered(
        self,
        documentation,
        chapter: str,
        article: str,
    ):
        response = await self.make_request(
            'get', f'/api/v1/docs/document/{chapter}/{article}'
        )
        assert response.status_code == 404, response.text
        assert 'Secret' not in response.text
