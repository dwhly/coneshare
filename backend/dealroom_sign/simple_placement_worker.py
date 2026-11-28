"""Disposable simple parser with the same resource envelope as the legacy worker."""
import json
import math
import resource
import sys
import time

resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
CPU_SECONDS = min(8, max(1, math.ceil(float(sys.argv[1])) + 1))
resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))

from .simple_placement import parse  # noqa: E402


def no_network(event, args):
    if event in {'socket.connect', 'socket.getaddrinfo', 'socket.bind'}:
        raise RuntimeError('Parser network access forbidden')


sys.addaudithook(no_network)


def main():
    try:
        signers = json.loads(sys.stdin.buffer.readline(65536))
        pdf = sys.stdin.buffer.read(50 * 1024 * 1024 + 1)
        if len(signers) != 1 or len(pdf) > 50 * 1024 * 1024:
            raise ValueError
        answer = parse(pdf, signers[0], time.monotonic() + float(sys.argv[1]))
    except Exception:
        answer = None
    print(json.dumps(answer, allow_nan=False))


if __name__ == '__main__':
    main()
