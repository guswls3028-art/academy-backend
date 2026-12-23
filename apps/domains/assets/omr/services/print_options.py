"""Only rendered ink changes. Scanner coordinates and grade keys are fixed."""
from dataclasses import replace
import re

from rest_framework import serializers

from ..dto.omr_document import OMRDocument

COLORS = {"blue": "#2253A3", "green": "#126146", "wine": "#912743", "gray": "#343A40"}


class PrintOptions(serializers.Serializer):
    ink = serializers.ChoiceField(choices=("brand", *COLORS), default="brand")
    symbols = serializers.ChoiceField(choices=("digits", "latin", "korean", "ox"), default="digits")
    identifier = serializers.ChoiceField(choices=("auto", "student", "parent", "code"), default="auto")
    note = serializers.CharField(max_length=14, allow_blank=True, default="")
    start = serializers.IntegerField(min_value=1, max_value=999, default=1)

    def validate_note(self, value):
        if re.search(r"[^가-힣ㄱ-ㅎㅏ-ㅣa-zA-Z0-9 .,!?'()\[\]/+~:·-]", value):
            raise serializers.ValidationError("한글, 영문, 숫자와 기본 문장부호로 작성해 주세요.")
        return value


def apply_print_options(doc: OMRDocument, data, *, exam=None, tenant=None) -> OMRDocument:
    if "print_options" not in data:
        return doc
    options = PrintOptions(data=data["print_options"])
    options.is_valid(raise_exception=True)
    opts = options.validated_data
    if exam is not None and opts["start"] != 1:
        raise serializers.ValidationError("시험에 저장한 문항 번호를 사용해 주세요.")
    if opts["start"] + doc.mc_count + doc.essay_count > 1000:
        raise serializers.ValidationError("마지막 번호는 999 이하여야 합니다.")
    if exam is not None and opts["symbols"] == "ox":
        from apps.support.omr.contract_builder import permits_binary_sheet

        if not permits_binary_sheet(
            exam=exam, tenant=tenant, choices=doc.resolved_choice_question_numbers,
            essays=doc.resolved_essay_question_numbers,
        ):
            raise serializers.ValidationError("모든 객관식 정답을 O(1) 또는 X(2)로 저장하고 시험 문항 구성을 확인해 주세요.")
    return replace(
        doc, brand_color=COLORS.get(opts["ink"], doc.brand_color), choice_symbols=opts["symbols"],
        identifier_label=opts["identifier"], print_note=opts["note"], label_offset=opts["start"] - 1,
    )
