def dispatch_student_pushes():
    from apps.domains.teacher_app.push.reminder_dispatch import run_due_student_reminders

    return run_due_student_reminders()
