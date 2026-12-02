"""Container-local readiness probe; authentication token is never printed."""
import json
import os
from urllib.request import Request, build_opener, HTTPRedirectHandler


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def main():
    try:
        request = Request('http://127.0.0.1:8000/health/ready', headers={
            'Authorization': 'Bearer ' + os.environ['CONVERSATIONS_HEALTH_TOKEN']})
        with build_opener(NoRedirect()).open(request, timeout=2) as response:
            body = response.read(4097)
            if len(body) > 4096:
                raise ValueError('Oversized response')
            health = json.loads(body)
        if health != {'status': 'ready', 'instance_id': os.environ['CONVERSATIONS_INSTANCE_ID'],
                      'release_digest': os.environ['CONVERSATIONS_RELEASE_DIGEST']}:
            raise ValueError('Wrong service identity')
    except Exception:
        raise SystemExit('Service is not ready.') from None
    print(json.dumps(health), flush=True)


if __name__ == '__main__':
    main()
