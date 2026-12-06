"""Stored originals on the local disk as the application's DocumentReader.

Every method imports its module when called: the document adapters read
store.DATA_DIR on import, which the desktop executable may set only after
preparing its profile.
"""


class FileDocumentReader:
    def data_root(self):
        from app.adapters.outbound.persistence.store import DATA_DIR

        return DATA_DIR

    def read_document(self, name, data, kind):
        from app.adapters.outbound.documents.documents import read_document

        return read_document(name, data, kind)

    def original_word_bytes(self, document, root):
        from app.adapters.outbound.documents.word_reader import original_word_bytes

        return original_word_bytes(document, root)

    def word_image_bytes(self, document, image, root):
        from app.adapters.outbound.documents.word_reader import image_bytes

        return image_bytes(document, image, root)

    def render_page(self, document, page_number, root):
        from app.adapters.outbound.documents.pdf_assets import render_page

        return render_page(document, page_number, root)

    def stored_extraction_current(self, document, root):
        from app.adapters.outbound.documents.extractor_adapter import stored_extraction_current

        return stored_extraction_current(document, root)

    async def extract_document(self, document, root):
        from app.adapters.outbound.documents.extractor_adapter import extract_document

        return await extract_document(document, root)
