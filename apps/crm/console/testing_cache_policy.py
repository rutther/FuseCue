"""Semantic cache-policy assertions for real admin HTTP responses."""


def assert_private_no_store(testcase, response):
    directives = {part.strip().lower() for part in response['Cache-Control'].split(',')}
    testcase.assertTrue({'private', 'no-store', 'max-age=0'}.issubset(directives))
    testcase.assertNotIn('public', directives)
