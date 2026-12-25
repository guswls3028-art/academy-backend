"""Only counters, receipt IDs and sealed mail content may enter Run Command output."""
import json
import os

from django.core.management.base import BaseCommand

from apps.core.services.developer_mail import acknowledge_mail, claim_mail


class Command(BaseCommand):
    help = "Reserve developer notifications or record a successful publish."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument("--claim", action="store_true")
        group.add_argument("--probe", action="store_true", help="Seal a synthetic fixture without accessing the queue.")
        group.add_argument("--ack")

    def handle(self, *args, **opts):
        if opts["probe"]:
            from apps.core.models import LandingConsultRequest
            from apps.core.services.developer_mail_content import consult_body, seal_details

            lead = LandingConsultRequest(
                name="QA", phone="010-0000-0000",
                message="강의 개설 방법 qa@example.test 인증번호 123456",
            )
            body = consult_body(lead)
            if "010-0000-0000" not in body or "qa@example.test" not in body or "123456" in body:
                raise ValueError("Invalid operator mail contact rendering")
            fixture = [["contact", "2000-01-01 00:00", "기능 문의", body]]
            result = {"sealed": seal_details(os.environ["ACADEMY_MAIL_PUBLIC_KEY"], "probe", fixture)}
        elif opts["claim"]:
            result = claim_mail(public_key=os.environ.get("ACADEMY_MAIL_PUBLIC_KEY"))
        else:
            result = {"ack": acknowledge_mail(opts["ack"])}
        self.stdout.write("ACADEMY_MAIL=" + json.dumps(result, sort_keys=True))
