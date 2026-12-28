def dispatch_student_pushes():
    from apps.domains.teacher_app.push.reminder_dispatch import run_due_student_reminders

    from .chat_push import dispatch_chat_pushes

    return run_due_student_reminders() + dispatch_chat_pushes()


def queue_chat_pushes(message, sender, room):
    from .chat_push import queue

    queue(message, sender, room)
