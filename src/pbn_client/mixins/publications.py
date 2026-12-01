"""Publications API mixin."""

from urllib.parse import quote

from pbn_client.const import PBN_GET_PUBLICATION_BY_ID_URL
from pbn_client.exceptions import HttpException, PublicationNotFound

#: Marker PBN-u sygnalizujący nieistniejącą publikację (oryginalna pisownia
#: błędu z PBN-u: "Publication with ID <id> was not exists!").
PUBLICATION_NOT_EXISTS_MARKER = "was not exists!"


class PublicationsMixin:
    """Mixin providing publication-related API methods."""

    def _get_publication(self, url):
        """GET publikacji; brak pracy w PBN (422 ze znacznikiem) →
        ``PublicationNotFound``. Zwykłe 404 to błąd adresu, nie brak pracy."""
        try:
            return self.transport.get(url)
        except HttpException as e:
            content = e.content
            if isinstance(content, bytes):
                content = content.decode("utf-8", errors="replace")
            if e.status_code == 422 and PUBLICATION_NOT_EXISTS_MARKER in str(content):
                raise PublicationNotFound(e.status_code, e.url, e.content) from e
            raise

    def get_publication_by_doi(self, doi):
        # Bez ukośnika przed "?": PBN odpowiada na ``/doi/?doi=`` kodem 404.
        return self._get_publication(
            f"/api/v1/publications/doi?doi={quote(doi, safe='')}"
        )

    def get_publication_by_doi_page(self, doi):
        return self.transport.get_pages(
            f"/api/v1/publications/doi/page?doi={quote(doi, safe='')}",
            headers={"doi": doi},
        )

    def get_publication_by_id(self, id):
        return self._get_publication(PBN_GET_PUBLICATION_BY_ID_URL.format(id=id))

    def get_publication_metadata(self, id):
        return self.transport.get(f"/api/v1/publications/id/{id}/metadata")

    def get_publications(self, **kw):
        return self.transport.get_pages("/api/v1/publications/page", **kw)

    def get_publication_by_version(self, version):
        return self.transport.get(f"/api/v1/publications/version/{version}")
