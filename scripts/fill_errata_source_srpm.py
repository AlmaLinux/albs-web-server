"""Fill the source package name of errata packages matched on release.

Errata packages keep the name of their source package (source_srpm, e.g.
"bind"), the errata UI groups the packages by it and shows the packages
without it as "Not found". The name is filled when the errata packages are
matched on errata creation, but the packages matched to the released
build artifacts on a release plan commit
(AlmaLinuxReleasePlanner.match_released_errata_packages) didn't get it.

For every errata package without source_srpm that is matched to a build
artifact, the script takes the source RPM of that artifact's build and
fills source_srpm the same way the release plan commit does. The released
artifacts of a package are preferred, the other ones (e.g. set back to
proposal by a release revert) are used when nothing is released.

The artifacts an errata package is matched to have its name, version and
release, so they are always built from the same source package. The script
checks it anyway as a data integrity check: a package whose artifacts give
different source package names or no source RPM at all (a mapping to a
foreign artifact, an artifact without BinaryRpm/SourceRpm rows) isn't
guessed, it is reported and left untouched.

Dry run by default, pass --apply to write the changes.

Examples:
    python scripts/fill_errata_source_srpm.py --ids ALSA-2026:107608
    python scripts/fill_errata_source_srpm.py --platform AlmaLinux-8
    python scripts/fill_errata_source_srpm.py --apply  # fix everything
"""

import argparse
import asyncio
import logging
import os
import sys
import typing
from collections import defaultdict
from dataclasses import dataclass, field

from fastapi_sqla import open_async_session
from sqlalchemy import select, update
from sqlalchemy.orm import aliased

sys.path.append(os.path.dirname(os.path.dirname(__file__)))

from alws import models
from alws.constants import ErrataPackageStatus
from alws.dependencies import get_async_db_key
from alws.utils.fastapi_sqla_setup import setup_all
from alws.utils.parsing import get_source_srpm_name

CHUNK_SIZE = 500


@dataclass
class PackageFix:
    package_id: int
    record_id: str
    platform: str
    nevra: str
    source_srpm: typing.Optional[str] = None
    sources: typing.Set[str] = field(default_factory=set)


def parse_args():
    parser = argparse.ArgumentParser(
        'fill_errata_source_srpm',
        description=(
            'Fill source_srpm of errata packages that are matched to '
            'build artifacts but have no source package name'
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        '--ids',
        nargs='+',
        default=None,
        help='Advisory IDs to fix, all advisories are checked if omitted',
    )
    parser.add_argument(
        '--platform',
        default=None,
        help='Fix only the advisories of this platform (e.g. AlmaLinux-8)',
    )
    parser.add_argument(
        '--apply',
        action='store_true',
        default=False,
        help='Write the changes to the database',
    )
    return parser.parse_args()


def build_query(
    ids: typing.Optional[typing.List[str]] = None,
    platform: typing.Optional[str] = None,
):
    """
    Select the errata packages without source_srpm that are matched to
    build artifacts, with the source RPM name of every such artifact
    (None when the artifact has no source RPM).
    """
    source_artifact = aliased(models.BuildTaskArtifact)
    query = (
        select(
            models.NewErrataPackage.id,
            models.NewErrataPackage.errata_record_id,
            models.Platform.name,
            models.NewErrataPackage.epoch,
            models.NewErrataPackage.name,
            models.NewErrataPackage.version,
            models.NewErrataPackage.release,
            models.NewErrataPackage.arch,
            models.NewErrataToALBSPackage.status,
            source_artifact.name,
        )
        .join(
            models.NewErrataToALBSPackage,
            models.NewErrataToALBSPackage.errata_package_id
            == models.NewErrataPackage.id,
        )
        .join(
            models.Platform,
            models.Platform.id == models.NewErrataPackage.platform_id,
        )
        # an artifact without a source RPM must be reported, not lost
        .outerjoin(
            models.BinaryRpm,
            models.BinaryRpm.artifact_id
            == models.NewErrataToALBSPackage.albs_artifact_id,
        )
        .outerjoin(
            models.SourceRpm,
            models.SourceRpm.id == models.BinaryRpm.source_rpm_id,
        )
        .outerjoin(
            source_artifact,
            source_artifact.id == models.SourceRpm.artifact_id,
        )
        .where(
            models.NewErrataPackage.source_srpm.is_(None),
            models.NewErrataToALBSPackage.albs_artifact_id.is_not(None),
        )
        .order_by(
            models.NewErrataPackage.errata_record_id,
            models.Platform.name,
            models.NewErrataPackage.id,
        )
    )
    if ids:
        query = query.where(models.NewErrataPackage.errata_record_id.in_(ids))
    if platform:
        query = query.where(models.Platform.name == platform)
    return query


def plan_fixes(
    rows: typing.Iterable[typing.Sequence],
) -> typing.List[PackageFix]:
    """
    Group the query rows by errata package and pick its source package
    name. A package gets a name only when all its released artifacts come
    from the same source package, the artifacts in the other statuses are
    taken into account only for a package without released ones. Several
    names or no name at all aren't expected for consistent data, such a
    package is returned without source_srpm to be reported.
    """
    fixes: typing.Dict[int, PackageFix] = {}
    released_sources = defaultdict(set)
    other_sources = defaultdict(set)
    for (
        package_id,
        record_id,
        platform,
        epoch,
        name,
        version,
        release,
        arch,
        status,
        source_rpm,
    ) in rows:
        fix = fixes.get(package_id)
        if fix is None:
            fix = fixes[package_id] = PackageFix(
                package_id=package_id,
                record_id=record_id,
                platform=platform,
                nevra=f'{epoch}:{name}-{version}-{release}.{arch}',
            )
        source_name = get_source_srpm_name(source_rpm)
        if not source_name:
            continue
        if status == ErrataPackageStatus.released:
            released_sources[package_id].add(source_name)
        else:
            other_sources[package_id].add(source_name)
    for package_id, fix in fixes.items():
        fix.sources = released_sources[package_id] or other_sources[package_id]
        if len(fix.sources) == 1:
            fix.source_srpm = next(iter(fix.sources))
    return list(fixes.values())


async def apply_fixes(db, fixes: typing.List[PackageFix]) -> int:
    updated = 0
    by_source = defaultdict(list)
    for fix in fixes:
        if fix.source_srpm:
            by_source[fix.source_srpm].append(fix.package_id)
    for source_srpm, package_ids in by_source.items():
        for start in range(0, len(package_ids), CHUNK_SIZE):
            result = await db.execute(
                update(models.NewErrataPackage)
                .where(
                    models.NewErrataPackage.id.in_(
                        package_ids[start : start + CHUNK_SIZE]
                    ),
                    # don't overwrite a value set in the meantime
                    models.NewErrataPackage.source_srpm.is_(None),
                )
                .values(source_srpm=source_srpm)
            )
            updated += result.rowcount
    return updated


async def main():
    """Find the errata packages to fix, report them and fix with --apply."""
    args = parse_args()
    logging.basicConfig(
        format="%(asctime)s %(levelname)-8s %(message)s",
        level=logging.INFO,
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler('fill_errata_source_srpm.log'),
        ],
    )
    await setup_all()
    async with open_async_session(key=get_async_db_key()) as db:
        rows = (await db.execute(build_query(args.ids, args.platform))).all()
        fixes = plan_fixes(rows)
        to_fix = [fix for fix in fixes if fix.source_srpm]
        unresolved = [fix for fix in fixes if not fix.source_srpm]
        for fix in to_fix:
            logging.info(
                '%s %s: %s source_srpm -> %s',
                fix.record_id,
                fix.platform,
                fix.nevra,
                fix.source_srpm,
            )
        for fix in unresolved:
            if fix.sources:
                logging.warning(
                    '%s %s: %s has artifacts of several source packages '
                    '(%s), skipping',
                    fix.record_id,
                    fix.platform,
                    fix.nevra,
                    ', '.join(sorted(fix.sources)),
                )
            else:
                logging.warning(
                    '%s %s: %s is matched to artifacts without a known '
                    'source RPM, skipping',
                    fix.record_id,
                    fix.platform,
                    fix.nevra,
                )
        records = {(fix.record_id, fix.platform) for fix in to_fix}
        logging.info(
            'Found %d errata package(s) of %d record(s) to fix, '
            '%d package(s) need manual check',
            len(to_fix),
            len(records),
            len(unresolved),
        )
        if not args.apply:
            # nothing was changed, but don't let the context manager
            # commit anything just in case
            await db.rollback()
            logging.info('Dry run, nothing was changed. Use --apply to fix')
            return
        updated = await apply_fixes(db, to_fix)
    logging.info(
        'source_srpm is filled for %d of %d errata package(s)',
        updated,
        len(to_fix),
    )


if __name__ == '__main__':
    asyncio.run(main())
