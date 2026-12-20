from django.db import models


class ReviewChatRoom(models.Model):
    tenant = models.ForeignKey("core.Tenant", on_delete=models.CASCADE, related_name="+")
    key = models.CharField(max_length=80)
    first = models.ForeignKey("core.TenantMembership", null=True, on_delete=models.CASCADE, related_name="+")
    second = models.ForeignKey("core.TenantMembership", null=True, on_delete=models.CASCADE, related_name="+")
    lecture = models.ForeignKey("lectures.Lecture", null=True, on_delete=models.RESTRICT, related_name="+")
    section = models.ForeignKey("lectures.Section", null=True, on_delete=models.RESTRICT, related_name="+")

    class Meta:
        constraints = [models.UniqueConstraint(fields=("tenant", "key"), name="review_chat_room_key")]


class ReviewChatMessage(models.Model):
    room = models.ForeignKey(ReviewChatRoom, on_delete=models.CASCADE, related_name="messages")
    sender = models.ForeignKey("core.TenantMembership", on_delete=models.CASCADE, related_name="+")
    client_id = models.UUIDField()
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("room", "sender", "client_id"), name="review_chat_send_once")]
        indexes = [models.Index(fields=("room", "id"), name="review_chat_room_message")]


class ReviewChatRead(models.Model):
    room = models.ForeignKey(ReviewChatRoom, on_delete=models.CASCADE, related_name="+")
    member = models.ForeignKey("core.TenantMembership", on_delete=models.CASCADE, related_name="+")
    last_read_id = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("room", "member"), name="review_chat_reader")]
