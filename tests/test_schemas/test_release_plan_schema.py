import pydantic
import pytest

from alws.schemas.release_schema import ReleasePlanUpdate

PACKAGE = {
    "package": {
        "artifact_href": "/pulp/api/v3/content/rpm/packages/1/",
        "name": "chan",
        "epoch": "0",
        "version": "1.0",
        "release": "1.el8",
        "arch": "x86_64",
        "full_name": "chan-1.0-1.el8.x86_64.rpm",
    },
    "repositories": [{"id": 1, "name": "repo", "arch": "x86_64"}],
}


@pytest.mark.parametrize("modules", [{}, [], None])
def test_plan_without_modules_is_accepted(modules):
    # the community planner makes a plan without modules with an empty
    # object in place of the list, a client may send it back as it is
    plan = ReleasePlanUpdate.model_validate({
        "packages": [PACKAGE],
        "repositories": [],
        "modules": modules,
    })
    assert plan.modules == []


def test_numeric_epoch_and_module_version_are_accepted():
    package = {
        **PACKAGE,
        "package": {**PACKAGE["package"], "epoch": 0},
    }
    ReleasePlanUpdate.model_validate({
        "packages": [package],
        "modules": [{
            "module": {
                "name": "perl",
                "stream": "5.30",
                "version": 8060020220503123456,
                "context": "deadbeef",
                "arch": "x86_64",
                "template": "---\n",
            },
            "repositories": [],
        }],
        "errata": [{"id": "ALSA-2024:1", "platform_id": 1, "release": True}],
    })


@pytest.mark.parametrize(
    "field",
    ["name", "epoch", "version", "release", "arch", "full_name"],
)
def test_package_fields_read_on_update_are_required(field):
    package = {
        **PACKAGE,
        "package": {
            key: value
            for key, value in PACKAGE["package"].items()
            if key != field
        },
    }
    with pytest.raises(pydantic.ValidationError):
        ReleasePlanUpdate.model_validate({"packages": [package]})


@pytest.mark.parametrize(
    "errata",
    [{"platform_id": 1}, {"id": "ALSA-2024:1"}, {"id": None, "platform_id": 1}],
)
def test_errata_needs_id_and_platform(errata):
    with pytest.raises(pydantic.ValidationError):
        ReleasePlanUpdate.model_validate({"packages": [], "errata": [errata]})


@pytest.mark.parametrize("errata", ["missing", None, []])
def test_plan_without_errata_has_an_empty_list(errata):
    # the plan is stored as dumped, and its errata are read as a list
    data = {"packages": [PACKAGE], "repositories": [], "modules": []}
    if errata != "missing":
        data["errata"] = errata
    plan = ReleasePlanUpdate.model_validate(data)
    assert plan.model_dump()["errata"] == []
