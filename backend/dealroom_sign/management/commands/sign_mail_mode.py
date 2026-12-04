"""Outside-mail switch. Run ONLY through `deploy/do1/sign-mail-mode` (stop send-poll -> this CAS -> start)."""
import getpass
import os

from django.core.management.base import BaseCommand, CommandError

from dealroom_sign import mail_mode


class Command(BaseCommand):
    help = 'Show or change the outside-mail mode (off | pilot | open) by compare-and-set on the epoch.'

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest='action', required=True)
        sub.add_parser('status')
        s = sub.add_parser('set')
        s.add_argument('mode', choices=mail_mode.MODES)
        s.add_argument('--allow', action='append', default=[])
        s.add_argument('--expect-epoch', type=int, required=True)
        s.add_argument('--confirm-owner-go', default='')
        s.add_argument('--note', default='')
        s.add_argument('--via-tool', action='store_true', help='passed only by deploy/do1/sign-mail-mode')

    def handle(self, *args, **o):
        mode, pilot, epoch, last_off = mail_mode.read()
        if o['action'] == 'status':
            self.stdout.write(f"mode={mode} epoch={epoch} last_off_epoch={last_off} pilot={','.join(sorted(pilot))}")
            return
        if not o['via_tool']:
            raise CommandError('refused: run deploy/do1/sign-mail-mode (a direct write skips the dispatcher stop)')
        if mail_mode.restricting(o['mode'], mail_mode.normalise(o['allow']), mode, pilot) and os.environ.get('SIGN_MODE_DISPATCHER_STOPPED') != '1':
            raise CommandError('refused: a restricting change requires the dispatcher to be stopped first')
        who = os.environ.get('SIGN_MODE_INVOKER') or getpass.getuser()
        try:
            row = mail_mode.set_mode(o['mode'], allow=o['allow'], expect_epoch=o['expect_epoch'], by=who,
                                     note=o['note'], confirm_owner_go=o['confirm_owner_go'])
        except mail_mode.ModeRefused as exc:
            raise CommandError('refused: ' + exc.code)
        self.stdout.write(f'ok mode={row.mode} epoch={row.epoch}')
