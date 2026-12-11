from .annotations import AnnotationService
from .diary import DiaryService, PlanService
from .experiences import ExperienceService
from .parser import MockParser
from .reviews import ReviewService
from .role_three_sources import SourceService
from .role_two import RoleTwoService


class RoleThreeService:
    """本轮③装配入口，不启用网络、模型或真实发送。"""
    def __init__(self, db, *, role_two=None, completion_reader=None):
        facts = role_two if role_two is not None else RoleTwoService(db, parser=MockParser(expanded=True))
        self.diary = DiaryService(db)
        self.plans = PlanService(db)
        self.experiences = ExperienceService(db)
        self.sources = SourceService(db)
        self.reviews = ReviewService(db, facts, completion_reader=completion_reader)
        self.annotations = AnnotationService(db)
