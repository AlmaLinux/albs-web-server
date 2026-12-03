import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from alws import models
from alws.constants import ErrataPackageStatus
from scripts.fill_errata_source_srpm import (
    apply_fixes,
    build_query,
    plan_fixes,
)

# the tables are created by an async module fixture, see create_tables
pytestmark = pytest.mark.anyio

RECORD_ID = 'ALSA-2026:107608'


def row(
    package_id,
    source_rpm,
    arch='x86_64',
    name='kernel',
    status=ErrataPackageStatus.released,
):
    return (
        package_id,
        RECORD_ID,
        'AlmaLinux-8',
        0,
        name,
        '4.18.0',
        '553.193.1.el8_10',
        arch,
        status,
        source_rpm,
    )


async def test_plan_fixes_takes_source_package_name():
    fixes = plan_fixes([
        row(1, 'kernel-4.18.0-553.193.1.el8_10.src.rpm'),
        # several released mappings of the same package
        row(2, 'kernel-4.18.0-553.193.1.el8_10.src.rpm', arch='noarch'),
        row(2, 'kernel-4.18.0-553.193.1.el8_10.src.rpm', arch='noarch'),
    ])
    assert [(fix.package_id, fix.source_srpm) for fix in fixes] == [
        (1, 'kernel'),
        (2, 'kernel'),
    ]
    assert fixes[0].nevra == '0:kernel-4.18.0-553.193.1.el8_10.x86_64'


async def test_plan_fixes_skips_ambiguous_sources():
    fixes = plan_fixes([
        row(1, 'kernel-4.18.0-553.193.1.el8_10.src.rpm'),
        row(1, 'kernel-rt-4.18.0-553.193.1.el8_10.src.rpm'),
    ])
    assert len(fixes) == 1
    assert fixes[0].source_srpm is None
    assert fixes[0].sources == {'kernel', 'kernel-rt'}


async def test_plan_fixes_prefers_released_artifacts():
    proposal = ErrataPackageStatus.proposal
    fixes = plan_fixes([
        # an artifact of another build is still proposed for the package
        row(1, 'kernel-4.18.0-553.193.1.el8_10.src.rpm'),
        row(1, 'kernel-rt-4.18.0-553.193.1.el8_10.src.rpm', status=proposal),
        # nothing is released, e.g. the release was reverted
        row(2, 'kernel-4.18.0-553.193.1.el8_10.src.rpm', status=proposal),
        row(3, 'kernel-4.18.0-553.193.1.el8_10.src.rpm', status=proposal),
        row(3, 'kernel-rt-4.18.0-553.193.1.el8_10.src.rpm', status=proposal),
    ])
    assert [(fix.package_id, fix.source_srpm) for fix in fixes] == [
        (1, 'kernel'),
        (2, 'kernel'),
        (3, None),
    ]
    assert fixes[2].sources == {'kernel', 'kernel-rt'}


async def test_plan_fixes_reports_unknown_sources():
    fixes = plan_fixes([
        # an artifact without a source RPM and a broken source RPM name
        row(1, None),
        row(2, 'kernel'),
    ])
    assert [(fix.package_id, fix.source_srpm) for fix in fixes] == [
        (1, None),
        (2, None),
    ]
    assert not fixes[0].sources and not fixes[1].sources


async def test_fill_errata_source_srpm(
    async_session: AsyncSession,
    build_done,
    create_release_errata: models.NewErrataRecord,
):
    # the state left by a release commit before the fix: errata packages
    # matched to released build artifacts but without source_srpm, one of
    # them is set back to proposal as a release revert does
    artifacts = (
        (
            await async_session.execute(
                select(models.BuildTaskArtifact)
                .join(
                    models.BinaryRpm,
                    models.BinaryRpm.artifact_id == models.BuildTaskArtifact.id,
                )
                .where(models.BuildTaskArtifact.name.startswith('chan-'))
            )
        )
        .scalars()
        .all()
    )
    record = (
        (
            await async_session.execute(
                select(models.NewErrataRecord)
                .where(
                    models.NewErrataRecord.id == create_release_errata.id,
                    models.NewErrataRecord.platform_id
                    == create_release_errata.platform_id,
                )
                .options(
                    selectinload(models.NewErrataRecord.packages).selectinload(
                        models.NewErrataPackage.albs_packages
                    ),
                    selectinload(models.NewErrataRecord.platform),
                )
            )
        )
        .scalars()
        .first()
    )
    record_id = record.id
    platform_id = record.platform_id
    platform_name = record.platform.name
    package_ids = sorted(errata_pkg.id for errata_pkg in record.packages)
    statuses = [ErrataPackageStatus.released, ErrataPackageStatus.proposal]
    try:
        for index, errata_pkg in enumerate(record.packages):
            errata_pkg.source_srpm = None
            artifact = next(
                artifact
                for artifact in artifacts
                if artifact.name.endswith(f'.{errata_pkg.arch}.rpm')
            )
            errata_pkg.albs_packages.append(
                models.NewErrataToALBSPackage(
                    albs_artifact_id=artifact.id,
                    status=statuses[index % len(statuses)],
                    name=errata_pkg.name,
                    version=errata_pkg.version,
                    release=errata_pkg.release,
                    epoch=errata_pkg.epoch,
                    arch=errata_pkg.arch,
                )
            )
        await async_session.flush()

        rows = (
            await async_session.execute(build_query([record_id], platform_name))
        ).all()
        fixes = plan_fixes(rows)
        assert sorted(fix.package_id for fix in fixes) == package_ids
        assert {fix.source_srpm for fix in fixes} == {'chan'}

        assert await apply_fixes(async_session, fixes) == len(package_ids)
        # a filled package isn't touched again
        assert await apply_fixes(async_session, fixes) == 0
        async_session.expire_all()
        source_srpms = (
            (
                await async_session.execute(
                    select(models.NewErrataPackage.source_srpm).where(
                        models.NewErrataPackage.errata_record_id == record_id,
                        models.NewErrataPackage.platform_id == platform_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert source_srpms and set(source_srpms) == {'chan'}
        # nothing is left to fix
        rows = (
            await async_session.execute(build_query([record_id], platform_name))
        ).all()
        assert rows == []
    finally:
        await async_session.rollback()


async def test_fill_errata_source_srpm_reports_unknown_source(
    async_session: AsyncSession,
    build_done,
    create_release_errata: models.NewErrataRecord,
):
    # an artifact without a source RPM in the database (here the source RPM
    # itself) must be reported instead of being silently skipped
    artifact = (
        (
            await async_session.execute(
                select(models.BuildTaskArtifact).where(
                    models.BuildTaskArtifact.name.startswith('chan-'),
                    models.BuildTaskArtifact.name.endswith('.src.rpm'),
                )
            )
        )
        .scalars()
        .first()
    )
    errata_pkg = (
        (
            await async_session.execute(
                select(models.NewErrataPackage).where(
                    models.NewErrataPackage.errata_record_id
                    == create_release_errata.id,
                    models.NewErrataPackage.platform_id
                    == create_release_errata.platform_id,
                )
            )
        )
        .scalars()
        .first()
    )
    package_id = errata_pkg.id
    try:
        errata_pkg.source_srpm = None
        async_session.add(
            models.NewErrataToALBSPackage(
                errata_package_id=package_id,
                albs_artifact_id=artifact.id,
                status=ErrataPackageStatus.released,
                name=errata_pkg.name,
                version=errata_pkg.version,
                release=errata_pkg.release,
                epoch=errata_pkg.epoch,
                arch=errata_pkg.arch,
            )
        )
        await async_session.flush()
        rows = (
            await async_session.execute(build_query([create_release_errata.id]))
        ).all()
        fixes = [
            fix for fix in plan_fixes(rows) if fix.package_id == package_id
        ]
        assert len(fixes) == 1
        assert fixes[0].source_srpm is None and not fixes[0].sources
        assert await apply_fixes(async_session, fixes) == 0
    finally:
        await async_session.rollback()
