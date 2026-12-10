"""Explicit assessments of delegated deliverables."""

from dataclasses import dataclass


QUALITY_LABELS = {
    "no_changes": "修正不要",
    "minor_changes": "軽微な修正",
    "major_changes": "大幅な修正",
    "rejected": "採用不可",
    "unrated": "未評価",
}
REVIEWER_LABELS = {"main_ai": "メインAI", "user": "利用者"}


@dataclass(frozen=True)
class Assessment:
    rating: str
    reviewer: str
    reason: str | None = None
    rework_count: int | None = None

    def __post_init__(self):
        if self.rating not in QUALITY_LABELS:
            raise ValueError("評価区分が不明です")
        if self.reviewer not in REVIEWER_LABELS:
            raise ValueError("評価者は main_ai または user を指定してください")
        if self.reason is not None and not isinstance(self.reason, str):
            raise ValueError("評価理由には文字列を指定してください")
        if self.rework_count is not None and (
            type(self.rework_count) is not int or not 0 <= self.rework_count < 2**63
        ):
            raise ValueError("手直し回数にはSQLiteで扱える非負整数を指定してください")
