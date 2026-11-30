"""Offboarding step one: disable a board binding in Send. Voids every grant to or from it for good."""
from django.core.management.base import BaseCommand, CommandError

from dealroom_sign.bindings import update_binding
from dealroom_sign.models import BoardStaffBinding


class Command(BaseCommand):
    help = 'Disable one board binding (usage: disable_board_binding <board> <login>). Exits nonzero if it is not found.'

    def add_arguments(self, parser):
        parser.add_argument('board')
        parser.add_argument('login')

    def handle(self, *args, **options):
        board, login = options['board'], options['login'].strip().lower()
        try:
            update_binding(board, login, enabled=False)
        except BoardStaffBinding.DoesNotExist:
            raise CommandError(f'No binding {login} on board {board}.') from None
        self.stdout.write(f'Disabled {login} on {board}; their delegation grants are void.')
