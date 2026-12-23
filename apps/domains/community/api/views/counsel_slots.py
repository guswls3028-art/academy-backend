from datetime import date, timedelta

from django.http import Http404
from django.utils import timezone
from drf_spectacular.utils import extend_schema, extend_schema_serializer
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from apps.domains.community.services import counsel_slots


MAX_PK = 2**63 - 1


class CounselTeacherData(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class CounselBookingData(serializers.Serializer):
    id = serializers.IntegerField()
    student_id = serializers.IntegerField()
    student_name = serializers.CharField()


class CounselSlotData(serializers.Serializer):
    id = serializers.IntegerField()
    teacher_id = serializers.IntegerField(required=False, allow_null=True)
    teacher_name = serializers.CharField()
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()
    location = serializers.CharField()
    version = serializers.UUIDField()
    status = serializers.CharField(help_text="open, booked, closed")
    booking = CounselBookingData(allow_null=True)


@extend_schema_serializer(many=False)
class CounselCalendarData(serializers.Serializer):
    teachers = CounselTeacherData(many=True, required=False)
    items = CounselSlotData(many=True)


class CounselCalendarQuery(serializers.Serializer):
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)

    def validate(self, attrs):
        start = attrs.get("date_from", timezone.localdate())
        end = attrs.get("date_to")
        if not end and start <= date.max - timedelta(days=14):
            end = start + timedelta(days=13)
        if not end or not 0 <= (end - start).days < 62 or start == date.min or end == date.max:
            raise serializers.ValidationError("상담 시간표는 한 번에 최대 62일까지 조회할 수 있습니다.")
        return {"date_from": start, "date_to": end}


class CounselSlotCreate(serializers.Serializer):
    teacher_id = serializers.IntegerField(min_value=1, max_value=MAX_PK)
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()
    location = serializers.CharField(required=False, allow_blank=True, max_length=120)

    def validate(self, attrs):
        duration = attrs["ends_at"] - attrs["starts_at"]
        if not timedelta(minutes=1) <= duration <= timedelta(hours=4):
            raise serializers.ValidationError({"ends_at": "상담 시간은 1분부터 240분까지 지정해 주세요."})
        return attrs


class CounselSlotAction(serializers.Serializer):
    expected_version = serializers.UUIDField()


class CounselSlotMove(CounselSlotAction):
    target_slot_id = serializers.IntegerField(min_value=1, max_value=MAX_PK)
    target_version = serializers.UUIDField()


class CounselSlotViewSet(ViewSet):
    permission_classes = [IsAuthenticated]
    lookup_value_regex = "[1-9][0-9]{0,18}"
    serializer_class = CounselSlotData

    @extend_schema(parameters=[CounselCalendarQuery], responses=CounselCalendarData)
    def list(self, request):
        serializer = CounselCalendarQuery(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        return Response(counsel_slots.calendar(request, **serializer.validated_data))

    @extend_schema(request=CounselSlotCreate, responses={201: CounselSlotData})
    def create(self, request):
        serializer = CounselSlotCreate(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(counsel_slots.create_slot(request, **serializer.validated_data), status=201)

    def _change(self, request, pk):
        if int(pk) > MAX_PK:
            raise Http404
        schema = CounselSlotMove if self.action == "move" else CounselSlotAction
        serializer = schema(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = counsel_slots.change(request, int(pk), self.action, **serializer.validated_data)
        return Response(result, status=201 if self.action == "book" else 200)

    @extend_schema(request=CounselSlotAction, responses={201: CounselSlotData})
    @action(detail=True, methods=["post"])
    def book(self, request, pk=None):
        return self._change(request, pk)

    @extend_schema(request=CounselSlotAction, responses=CounselSlotData)
    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        return self._change(request, pk)

    @extend_schema(request=CounselSlotAction, responses=CounselSlotData)
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        return self._change(request, pk)

    @extend_schema(request=CounselSlotMove, responses=CounselSlotData)
    @action(detail=True, methods=["post"])
    def move(self, request, pk=None):
        return self._change(request, pk)
