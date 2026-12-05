# PATH: apps/domains/homework_results/models/__init__.py

from .homework import Homework
from .score import HomeworkScore
from .weekly_omr import WeeklyOmrDay, WeeklyOmrResponse

__all__ = ["Homework", "HomeworkScore", "WeeklyOmrDay", "WeeklyOmrResponse"]
