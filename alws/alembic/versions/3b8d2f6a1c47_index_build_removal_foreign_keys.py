"""Index the foreign keys checked when a build is removed

Revision ID: 3b8d2f6a1c47
Revises: 7c3e1a5d9b20
Create Date: 2026-12-04 18:00:00.000000

PostgreSQL doesn't index the referencing side of a foreign key, so each
deleted build artifact, test task, source RPM, build or repository made
it scan the whole referencing table. The indexes are built CONCURRENTLY
to keep the tables writable, and always under the names the models
give them, even where an index made by hand covers the column, so the
schema matches the models. An invalid index left by an interrupted run
is dropped and built again.
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = '3b8d2f6a1c47'
down_revision = '7c3e1a5d9b20'
branch_labels = None
depends_on = None

INDEXES = (
    ('ix_binary_rpms_build_id', 'binary_rpms', 'build_id'),
    ('ix_binary_rpms_artifact_id', 'binary_rpms', 'artifact_id'),
    ('ix_binary_rpms_source_rpm_id', 'binary_rpms', 'source_rpm_id'),
    ('ix_source_rpms_artifact_id', 'source_rpms', 'artifact_id'),
    (
        'ix_errata_to_albs_packages_albs_artifact_id',
        'errata_to_albs_packages',
        'albs_artifact_id',
    ),
    (
        'ix_new_errata_to_albs_packages_albs_artifact_id',
        'new_errata_to_albs_packages',
        'albs_artifact_id',
    ),
    (
        'ix_test_task_artifacts_test_task_id',
        'test_task_artifacts',
        'test_task_id',
    ),
    ('ix_test_tasks_repository_id', 'test_tasks', 'repository_id'),
    ('ix_sign_tasks_build_id', 'sign_tasks', 'build_id'),
    ('ix_build_repo_repository_id', 'build_repo', 'repository_id'),
    (
        'ix_build_dependency_build_dependency',
        'build_dependency',
        'build_dependency',
    ),
    (
        'ix_build_task_dependency_build_task_dependency',
        'build_task_dependency',
        'build_task_dependency',
    ),
    (
        'ix_build_tasks_rpm_modules_mapping_rpm_module_id',
        'build_tasks_rpm_modules_mapping',
        'rpm_module_id',
    ),
    (
        'ix_build_platform_flavour_build_id',
        'build_platform_flavour',
        'build_id',
    ),
    ('ix_product_packages_build_id', 'product_packages', 'build_id'),
    (
        'ix_platform_repository_repository_id',
        'platform_repository',
        'repository_id',
    ),
    (
        'ix_platform_flavour_repository_repository_id',
        'platform_flavour_repository',
        'repository_id',
    ),
    (
        'ix_product_repositories_repository_id',
        'product_repositories',
        'repository_id',
    ),
    ('ix_repo_exporters_repository_id', 'repo_exporters', 'repository_id'),
)

INVALID_INDEX = sa.text("""
    SELECT 1 FROM pg_index i
    JOIN pg_class c ON c.oid = i.indexrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relname = :name AND n.nspname = current_schema()
      AND NOT i.indisvalid
    """)


def upgrade():
    with op.get_context().autocommit_block():
        connection = op.get_bind()
        for name, table, column in INDEXES:
            if connection.execute(INVALID_INDEX, {'name': name}).scalar():
                op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {name}')
            op.execute(
                f'CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} '
                f'ON {table} ({column})'
            )


def downgrade():
    with op.get_context().autocommit_block():
        for name, _, _ in INDEXES:
            op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {name}')
