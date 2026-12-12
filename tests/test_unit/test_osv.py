import datetime
import json

import createrepo_c as cr

from alws.utils.osv import export_errata_to_osv


def make_record(updateinfo_id: str) -> dict:
    return {
        "updateinfo_id": updateinfo_id,
        "title": "Moderate: foo security update",
        "type": "security",
        "severity": "Moderate",
        "status": "final",
        "release": "0",
        "pushcount": "1",
        "version": "1",
        "fromstr": "packager@almalinux.org",
        "rights": "Copyright 2024 AlmaLinux OS",
        "summary": "foo security update",
        "description": "Fixes CVE-2024-0001",
        "solution": "Update the packages",
        "issued_date": datetime.datetime(2024, 1, 2),
        "updated_date": datetime.datetime(2024, 1, 3),
        "references": [
            {
                "href": "https://access.redhat.com/security/cve/CVE-2024-0001",
                "type": "cve",
                "id": "CVE-2024-0001",
                "title": "CVE-2024-0001",
            }
        ],
        "pkglist": {
            "name": "almalinux-8-for-x86_64-appstream-rpms__8_0_default",
            "shortname": "almalinux-8-for-x86_64-appstream-rpms__8_0_default",
            "packages": [
                {
                    "name": "foo",
                    "src": "foo-1.0-1.el8.src.rpm",
                    "version": "1.0",
                    "release": "1.el8",
                    "arch": "x86_64",
                    "filename": "foo-1.0-1.el8.x86_64.rpm",
                    "sum": "a" * 64,
                    "epoch": "0",
                    "reboot_suggested": False,
                    "sum_type": cr.SHA256,
                }
            ],
        },
    }


def test_erratum_with_invalid_id_is_skipped(tmp_path):
    target_dir = tmp_path / "osv" / "almalinux8"
    target_dir.mkdir(parents=True)
    export_errata_to_osv(
        errata_records=[
            make_record("../../ALSA-2024:0001"),
            make_record("ALSA-2024:0002"),
        ],
        target_dir=str(target_dir),
        ecosystem="AlmaLinux:8",
    )
    # Nothing is written outside the target directory
    assert list(tmp_path.rglob("*.json")) == [
        target_dir / "ALSA-2024:0002.json"
    ]
    data = json.loads((target_dir / "ALSA-2024:0002.json").read_text())
    assert data["id"] == "ALSA-2024:0002"


def test_erratum_with_overlong_id_is_skipped(tmp_path):
    target_dir = tmp_path / "osv" / "almalinux8"
    target_dir.mkdir(parents=True)
    # Too long for a file name: opening its OSV file would fail
    export_errata_to_osv(
        errata_records=[
            make_record("ALSA-2024:" + "1" * 300),
            make_record("ALSA-2024:0002"),
        ],
        target_dir=str(target_dir),
        ecosystem="AlmaLinux:8",
    )
    assert list(tmp_path.rglob("*.json")) == [
        target_dir / "ALSA-2024:0002.json"
    ]
