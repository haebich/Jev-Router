"""Disposable HTTP worker. Credentials arrive on stdin, never argv or environment."""
import json
import sys
from urllib import request
from urllib.error import HTTPError


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main():
    try:
        raw = sys.stdin.buffer.read(131073)
        if len(raw) > 131072:
            raise ValueError('input_too_large')
        job = json.loads(raw)
        req = request.Request(job['endpoint'], data=json.dumps(job['payload']).encode(), method='POST', headers={
            'Authorization': 'Bearer ' + job['key'], 'Content-Type': 'application/json',
            'User-Agent': 'jev-router/2.0'})
        with request.build_opener(NoRedirect).open(req, timeout=job['timeout']) as response:
            body = response.read(65537)
        if len(body) > 65536:
            raise ValueError('response_too_large')
        answer = {'response': json.loads(body)}
    except HTTPError as exc:
        answer = {'http_error': exc.code}
        exc.close()
    except Exception as exc:
        answer = {'error': type(exc).__name__}
    sys.stdout.write(json.dumps(answer, allow_nan=False))
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
