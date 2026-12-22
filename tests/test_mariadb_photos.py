"""Тесты безопасной обработки фотографий MariaDB."""

from __future__ import annotations

import base64
import unittest

from app.mariadb_photos import _decode_blob, _guess_mime


class MariaDBPhotoTests(unittest.TestCase):
    """Проверить декодирование BLOB и определение формата изображения."""

    def test_binary_blob_is_preserved(self) -> None:
        payload = b"\x89PNG\r\n\x1a\nexample"
        self.assertEqual(_decode_blob(payload), payload)
        self.assertEqual(_guess_mime(payload, ""), "image/png")

    def test_base64_blob_is_decoded(self) -> None:
        payload = b"\xff\xd8\xff\xe0jpeg"
        encoded = base64.b64encode(payload).decode("ascii")
        self.assertEqual(_decode_blob(encoded), payload)
        self.assertEqual(_guess_mime(payload, "application/octet-stream"), "image/jpeg")

    def test_declared_image_mime_cannot_replace_signature(self) -> None:
        self.assertEqual(_guess_mime(b"unknown", "image/webp"), "application/octet-stream")


if __name__ == "__main__":
    unittest.main()
