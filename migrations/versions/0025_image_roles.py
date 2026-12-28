"""image file roles and per-architecture kernel arguments (specs/generic-worker-ops-plan.md, R3)

Each arch entry of worker_images.arches moves its file names under "files" and gains "kernel_args":
  before {"kernel": "vmlinuz", "initrd": "initrd", "root": "root.squashfs", "size": {...}, "sha256": {...}}
  after  {"files": {"kernel": "vmlinuz", ...}, "size": {...}, "sha256": {...}, "kernel_args": ""}
The {root_url} placeholder becomes {url:root}.

node_pools.image_id stays nullable here. The installer registers built-in Alpine after the migrations run (role
worker_boot) and then gives it to every pool without an image, and the API never sets NULL.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-27
"""
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        UPDATE worker_images i SET arches = coalesce((
            SELECT jsonb_object_agg(a.key, jsonb_build_object(
                'files', a.value - 'size' - 'sha256', 'size', a.value -> 'size', 'sha256', a.value -> 'sha256',
                'kernel_args', ''))
            FROM jsonb_each(i.arches) a), '{}'::jsonb)
        WHERE NOT EXISTS (SELECT 1 FROM jsonb_each(i.arches) a WHERE a.value ? 'files')
    """)
    op.execute("UPDATE worker_images SET kernel_args = replace(kernel_args, '{root_url}', '{url:root}')")


def downgrade():
    # Only the 3 roles of 0023 fit the old format, and the old format has no kernel_args per arch.
    op.execute("""
        UPDATE worker_images i SET arches = coalesce((
            SELECT jsonb_object_agg(a.key, (a.value -> 'files')
                || jsonb_build_object('size', a.value -> 'size', 'sha256', a.value -> 'sha256'))
            FROM jsonb_each(i.arches) a), '{}'::jsonb)
        WHERE EXISTS (SELECT 1 FROM jsonb_each(i.arches) a WHERE a.value ? 'files')
    """)
    op.execute("UPDATE worker_images SET kernel_args = replace(kernel_args, '{url:root}', '{root_url}')")
