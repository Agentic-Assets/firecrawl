"""Shared exception types for checkpoint owners and isolated artifact workers."""


class RefreshError(RuntimeError):
    """Base runner error."""


class ArtifactValidationError(RefreshError):
    """Collector artifact violated the full-source contract."""


class GlobalStageError(RefreshError):
    """A shared infrastructure or live-write stage failed."""


class SourceGuardRefusal(RefreshError):
    """A typed source guard refusal with verified rollback."""


class DaumPartialProbeHold(SourceGuardRefusal):
    """Settled DAUM source identity output cannot be qualified."""


class DaumAllTargetHeld(DaumPartialProbeHold):
    """Every emitted DAUM observation was held by validated target checks."""
