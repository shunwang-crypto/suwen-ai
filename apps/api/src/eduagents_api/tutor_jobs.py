from dataclasses import dataclass


@dataclass(frozen=True, repr=False)
class TutorJobInput:
    body: dict
    identity: dict


class TutorJobResult(dict):
    def __repr__(self) -> str:
        return f"TutorJobResult(status={self.get('status')!r})"
