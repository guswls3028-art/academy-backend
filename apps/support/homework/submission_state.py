"""Submission work still owed by a learner, independent of their original grade."""


def homework_submission_state(*, reviewed: bool, submitted_revision, reviewed_revision) -> str:
    if reviewed:
        return "reviewed"
    if submitted_revision and submitted_revision != reviewed_revision:
        return "awaiting_review"
    return "needs_submission"
