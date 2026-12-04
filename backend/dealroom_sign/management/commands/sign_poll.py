import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from dealroom_sign.counterparty_mail import poll_delivery
from dealroom_sign.workflows import sweep


class Command(BaseCommand):
    help = 'Recover durable signing workflows and reconcile pending envelopes every 15 seconds.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true')

    def handle(self, *args, **options):
        from dealroom_sign import mail_mode
        mode, _, epoch, _ = mail_mode.read()
        self.stdout.write(f'mail mode loaded epoch={epoch} mode={mode}')
        self.stdout.flush()
        loaded = epoch
        while True:
            start = time.monotonic()
            close_old_connections()
            current = mail_mode.read()[2]
            if current != loaded:                     # a widening change needs no restart: say which epoch this process applies
                loaded = current
                self.stdout.write(f'mail mode loaded epoch={loaded} mode={mail_mode.read()[0]}')
                self.stdout.flush()
            sweep()
            poll_delivery()
            if options['once']:
                return
            time.sleep(max(0, 15 - (time.monotonic() - start)))
