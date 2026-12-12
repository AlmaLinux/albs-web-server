import typing

from pydantic import BaseModel

from alws.utils.debuginfo import is_debuginfo_rpm
from alws.utils.mock_options import filter_mock_options

__all__ = ['Task']


class TaskRepo(BaseModel):
    name: str
    url: str
    priority: int
    mock_enabled: bool = True

    class Config:
        from_attributes = True


class TaskRef(BaseModel):
    url: str
    git_ref: typing.Optional[str] = None
    ref_type: int
    git_commit_hash: typing.Optional[str] = None

    class Config:
        from_attributes = True


class TaskCreatedBy(BaseModel):
    name: str
    email: str


class TaskPlatform(BaseModel):
    name: str
    type: typing.Literal['rpm', 'deb']
    data: typing.Dict[str, typing.Any]

    def add_mock_options(self, options):
        # the build node writes these values into the mock configuration,
        # so whatever wasn't checked on build creation is checked here
        for k, v in filter_mock_options(options).items():
            if k == 'target_arch':
                if v:
                    self.data['mock'][k] = v
            elif k == 'module_enable':
                if not self.data['mock'].get(k):
                    self.data['mock'][k] = []
                self.data['mock'][k].extend(v)
                self.data['mock'][k] = list(set(self.data['mock'][k]))
            elif k == 'yum_exclude':
                old_exclude = self.data['yum'].get('exclude') or ''
                full_exclude = f'{old_exclude} {" ".join(v)}'.strip()
                self.data['yum']['exclude'] = (
                    full_exclude if full_exclude else None
                )
            elif k in ('with', 'without'):
                for i in v:
                    self.data['definitions'][f'_{k}_{i}'] = f'--{k}-{i}'
            elif k == 'definitions':
                self.data['definitions'].update(v)

    class Config:
        from_attributes = True


class Task(BaseModel):
    id: int
    arch: str
    ref: TaskRef
    build_id: int
    platform: TaskPlatform
    created_by: TaskCreatedBy
    alma_commit_cas_hash: typing.Optional[str] = None
    srpm_hash: typing.Optional[str] = None
    is_cas_authenticated: bool = False
    is_secure_boot: typing.Optional[bool] = False
    repositories: typing.List[TaskRepo]
    linked_builds: typing.Optional[typing.List[int]] = []
    built_srpm_url: typing.Optional[str] = None

    class Config:
        from_attributes = True


class Ping(BaseModel):
    active_tasks: typing.List[int]


class BuildDoneArtifact(BaseModel):
    name: str
    type: typing.Literal['rpm', 'build_log']
    href: str
    sha256: str
    cas_hash: typing.Optional[str] = None

    class Config:
        from_attributes = True

    @property
    def arch(self):
        # TODO: this is awful way to check pkg arch
        return self.name.split('.')[-2]

    @property
    def is_debuginfo(self):
        return is_debuginfo_rpm(self.name)


class BuildDone(BaseModel):
    task_id: int
    status: typing.Literal['done', 'failed', 'excluded']
    artifacts: typing.List[BuildDoneArtifact]
    stats: typing.Dict[str, typing.Dict[str, str]]
    is_cas_authenticated: bool = False
    alma_commit_cas_hash: typing.Optional[str] = None
    git_commit_hash: typing.Optional[str] = None


class RequestTask(BaseModel):
    supported_arches: typing.List[str]
    excluded_packages: typing.Optional[typing.List[str]] = []
