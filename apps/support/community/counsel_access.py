"""Student ownership and row locks for authenticated counseling reservations."""


def request_counsel_student(request, *, lock):
    from apps.domains.student_app.permissions import get_request_student

    return get_request_student(request, for_update=lock)


def lock_counsel_student(tenant, student_id):
    from apps.domains.students.selectors import students_for_tenant

    return students_for_tenant(tenant, deleted="active").select_for_update().filter(pk=student_id).first()
