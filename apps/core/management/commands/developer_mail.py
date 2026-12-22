"""Machine-readable, count-only protocol for the production cron runner."""
import json

from django.core.management.base import BaseCommand

from apps.core.services.developer_mail import acknowledge_mail, claim_mail


class Command(BaseCommand):
    help = "Reserve developer notifications or record a successful publish."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument("--claim", action="store_true")
        group.add_argument("--ack")

    def handle(self, *args, **opts):
        result = claim_mail() if opts["claim"] else {"ack": acknowledge_mail(opts["ack"])}
        self.stdout.write("ACADEMY_MAIL=" + json.dumps(result, sort_keys=True))
