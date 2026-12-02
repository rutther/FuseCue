from unittest import TestCase
from unittest.mock import Mock
from siteos_whatsapp.types import WhatsAppPolicyError


class MediaDownloadTests(TestCase):
    def test_urls_do_not_allow_credentials_ports_or_other_hosts(self):
        from siteos_whatsapp.media import safe_url
        for provider, url in [('meta', 'https://evilfacebook.com/file'), ('meta', 'https://127.0.0.1/file'),
                ('meta', 'https://user@lookaside.fbsbx.com/file'), ('meta', 'https://lookaside.fbsbx.com:8000/file'),
                ('ycloud', 'https://api.ycloud.com/v2/other'), ('ycloud', 'http://api.ycloud.com/v2/whatsapp/media/download/1')]:
            with self.subTest(url=url), self.assertRaises(WhatsAppPolicyError):
                safe_url(provider, url)
        self.assertTrue(safe_url('meta', 'https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1'))

    def test_bounded_content_is_hashed_before_return(self):
        import hashlib
        from siteos_whatsapp.media import validate_content
        data = b'%PDF-synthetic'
        self.assertEqual(validate_content(data, 'application/pdf', 'document', limit=32,
            expected_sha256=hashlib.sha256(data).hexdigest()), 'application/pdf')
        for content, mime, kind, digest in [(b'x'*33, 'application/pdf', 'document', ''),
                (data, 'text/html', 'document', ''), (data, 'application/pdf', 'image', ''),
                (data, 'application/pdf', 'document', '0'*64)]:
            with self.assertRaises(WhatsAppPolicyError):
                validate_content(content, mime, kind, limit=32, expected_sha256=digest)
