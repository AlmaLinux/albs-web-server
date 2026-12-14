from fastapi import status


class BuildError(Exception):
    pass


class EmptyBuildError(Exception):
    pass


class BuildSearchError(ValueError):
    pass


class SignError(Exception):
    pass


class AlreadyBuiltError(Exception):
    pass


class DataNotFoundError(Exception):
    pass


class DistributionError(Exception):
    pass


class EmptyReleasePlan(ValueError):
    pass


class ProductError(Exception):
    pass


class TeamError(Exception):
    pass


class MissingRepository(ValueError):
    pass


class SignKeyAlreadyExistsError(ValueError):
    pass


class ReleaseLogicError(Exception):
    pass


class ReleaseStateError(Exception):
    """The release is not in a state that allows the operation."""


class BuildAlreadySignedError(ValueError):
    pass


class ArtifactConversionError(Exception):
    pass


class ArtifactChecksumError(Exception):
    pass


class SrpmProvisionError(Exception):
    pass


class MultilibProcessingError(Exception):
    pass


class NoarchProcessingError(Exception):
    pass


class ModuleUpdateError(Exception):
    pass


class RepositoryAddError(Exception):
    pass


class TestRepositoryError(Exception):
    pass


class UploadError(Exception):
    def __init__(
        self,
        detail,
        status: int = status.HTTP_500_INTERNAL_SERVER_ERROR,
    ):
        self.detail = detail
        self.status = status


class PermissionDenied(Exception):
    pass


class UserError(Exception):
    pass


class GenKeyError(Exception):
    pass


class PlatformMissingError(ValueError):
    pass


class PlatformNotFoundError(Exception):
    pass


class RepositoriesNotFoundError(Exception):
    pass
