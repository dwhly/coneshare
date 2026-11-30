"""The single dispatcher for delegated signing (EDD §6.1). Run as one process in `send-web`, the only service
that holds the private-listener key. It has no HTTP entry point and is not part of `workflows.sweep`."""
import time

from django.core.management.base import BaseCommand
from django.db import connection

from dealroom_sign import sign_for


class Command(BaseCommand):
    help = 'Run the sign-for dispatcher: one operation at a time, positive read-back recovery only.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true', help='Run one cycle and exit.')
        parser.add_argument('--interval', type=float, default=2.0)

    def handle(self, *args, **options):
        while True:
            try:
                sign_for.run_once()
            except Exception as exc:                 # one bad operation must never stop the dispatcher
                self.stderr.write('sign-for dispatcher cycle failed: ' + type(exc).__name__)
            finally:
                connection.close_if_unusable_or_obsolete()
            if options['once']:
                return
            time.sleep(options['interval'])
