from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.domains.community.services import review_chat as chat
from apps.domains.community.services.review_chat_policy import chat_settings, require_settings_owner


MAX_PK = 2**63 - 1


class ReviewChatMessageData(serializers.Serializer):
    id = serializers.IntegerField()
    body = serializers.CharField()
    sender_name = serializers.CharField()
    sender_role = serializers.CharField()
    mine = serializers.BooleanField()
    created_at = serializers.DateTimeField()


class ReviewChatRoomData(serializers.Serializer):
    id = serializers.CharField()
    kind = serializers.ChoiceField(choices=["direct", "lecture", "section", "staff"])
    title = serializers.CharField()
    lecture_id = serializers.IntegerField(allow_null=True)
    peer_role = serializers.CharField(allow_null=True)
    can_send = serializers.BooleanField(required=False)
    last_message = ReviewChatMessageData(allow_null=True)
    unread_count = serializers.IntegerField()


class ReviewChatRoomList(serializers.Serializer):
    rooms = ReviewChatRoomData(many=True)


class ReviewChatContact(serializers.Serializer):
    can_send = serializers.BooleanField(required=False)
    member_id = serializers.IntegerField()
    name = serializers.CharField()
    role = serializers.CharField()


class ReviewChatContactList(serializers.Serializer):
    contacts = ReviewChatContact(many=True)
    has_more = serializers.BooleanField()


class ReviewChatContactQuery(serializers.Serializer):
    q = serializers.CharField(max_length=100, required=False, allow_blank=True)
    audience = serializers.ChoiceField(choices=["student", "staff", "parent"], required=False)
    lecture_id = serializers.IntegerField(min_value=1, max_value=MAX_PK, required=False)
    offset = serializers.IntegerField(min_value=0, max_value=2**31 - 1, required=False)


class ReviewChatSettingsInput(serializers.Serializer):
    version = serializers.IntegerField(min_value=0)
    additional_member_ids = serializers.ListField(child=serializers.IntegerField(min_value=1, max_value=MAX_PK))
    allow_group_messages = serializers.BooleanField()

    def to_internal_value(self, data):
        if not isinstance(data, dict) or data.keys() != self.fields.keys():
            raise serializers.ValidationError({"detail": "메시지 설정과 저장 기준을 확인해 주세요."})
        ids = data["additional_member_ids"]
        if type(data["version"]) is not int or type(data["allow_group_messages"]) is not bool:
            raise serializers.ValidationError({"detail": "설정 버전과 단체방 발신 여부를 확인해 주세요."})
        if not isinstance(ids, list) or any(type(pk) is not int for pk in ids) or len(ids) != len(set(ids)):
            raise serializers.ValidationError({"additional_member_ids": "교직원을 중복 없이 선택해 주세요."})
        return super().to_internal_value(data)


class ReviewChatSettingsStaff(serializers.Serializer):
    member_id = serializers.IntegerField()
    role = serializers.ChoiceField(choices=["teacher", "staff", "admin"])
    name = serializers.CharField()


class ReviewChatSettings(ReviewChatSettingsInput):
    staff = ReviewChatSettingsStaff(many=True)


class ReviewChatDirectInput(serializers.Serializer):
    member_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MAX_PK), min_length=1, max_length=50,
    )


class ReviewChatMessageList(serializers.Serializer):
    messages = ReviewChatMessageData(many=True)
    has_more = serializers.BooleanField()


class ReviewChatHistoryQuery(serializers.Serializer):
    before = serializers.IntegerField(min_value=1, max_value=MAX_PK, required=False)


class ReviewChatMessageInput(serializers.Serializer):
    client_id = serializers.UUIDField()
    body = serializers.CharField(max_length=2000)


class ReviewChatReadInput(serializers.Serializer):
    message_id = serializers.IntegerField(min_value=1, max_value=MAX_PK)


class ReviewChatReadResult(serializers.Serializer):
    last_read_id = serializers.IntegerField()


def validated(schema, payload):
    data = schema(data=payload)
    data.is_valid(raise_exception=True)
    return data.validated_data


class ChatView(APIView):
    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.member = chat.actor(request)


class ReviewChatSettingsView(ChatView):
    @extend_schema(responses=ReviewChatSettings)
    def get(self, request):
        return Response(chat_settings(self.member))

    @extend_schema(request=ReviewChatSettingsInput, responses=ReviewChatSettings)
    def put(self, request):
        require_settings_owner(self.member)
        return Response(chat_settings(self.member, validated(ReviewChatSettingsInput, request.data)))


class ReviewChatRoomsView(ChatView):
    @extend_schema(responses=ReviewChatRoomList)
    def get(self, request):
        return Response({"rooms": chat.list_rooms(self.member)})


class ReviewChatContactsView(ChatView):
    @extend_schema(parameters=[ReviewChatContactQuery], responses=ReviewChatContactList)
    def get(self, request):
        return Response(chat.contacts(self.member, validated(ReviewChatContactQuery, request.query_params)))


class ReviewChatDirectView(ChatView):
    @extend_schema(request=ReviewChatDirectInput, responses=ReviewChatRoomList)
    def post(self, request):
        data = validated(ReviewChatDirectInput, request.data)
        return Response({"rooms": chat.open_direct(self.member, data["member_ids"])})


class ReviewChatMessagesView(ChatView):
    @extend_schema(parameters=[ReviewChatHistoryQuery], responses=ReviewChatMessageList)
    def get(self, request, room_id):
        data = validated(ReviewChatHistoryQuery, request.query_params)
        return Response(chat.history(self.member, room_id, data.get("before")))

    @extend_schema(request=ReviewChatMessageInput, responses={200: ReviewChatMessageData, 201: ReviewChatMessageData})
    def post(self, request, room_id):
        data = validated(ReviewChatMessageInput, request.data)
        message, created = chat.send(self.member, room_id, **data)
        return Response(message, status=201 if created else 200)


class ReviewChatReadView(ChatView):
    @extend_schema(request=ReviewChatReadInput, responses=ReviewChatReadResult)
    def post(self, request, room_id):
        data = validated(ReviewChatReadInput, request.data)
        return Response(chat.read(self.member, room_id, data["message_id"]))
