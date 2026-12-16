def dispatch_student_pushes():
    from apps.domains.teacher_app.push.homework_dispatch import run_due_homework_pushes

    return run_due_homework_pushes()
