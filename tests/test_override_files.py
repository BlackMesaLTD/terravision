"""Terraform override files merge into the blocks they name.

Terraform reads override.tf and *_override.tf after a directory's other
files and merges each of their blocks into the block of the same type and
name (https://developer.hashicorp.com/terraform/language/files/override).
TerraVision parsed them as ordinary files, so a module whose source an
override file replaces was resolved from the original source, which can be
a placeholder that only the override makes valid, and was declared twice.
"""

import os
import textwrap
from pathlib import Path

import pytest

from modules import fileparser, gitlibs
from modules.fileparser import (
    _apply_overrides,
    _collect_overrides,
    _merge_override_body,
    is_override_file,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")


def _no_clone(*args, **kwargs):
    raise AssertionError("module source was cloned instead of resolved locally")


@pytest.fixture
def no_clone(monkeypatch, tmp_path):
    """Fail the test if anything tries to clone, and isolate the module cache."""
    monkeypatch.setattr(gitlibs, "_clone_full_repo", _no_clone)
    monkeypatch.setattr(gitlibs, "MODULE_DIR", str(tmp_path / "module_cache"))


def _parse(source: Path) -> dict:
    return fileparser.read_tfsource([str(source)], [], "", {})


# --- Which files are override files --------------------------------------


@pytest.mark.parametrize(
    "name, expected",
    [
        ("override.tf", True),
        ("vnet_override.tf", True),
        ("terravision_override.tf", True),
        ("/abs/dir/override.tf", True),
        ("main.tf", False),
        ("overrides.tf", False),
        ("override.tfvars", False),
        ("Override.tf", False),  # Terraform's rule is case-sensitive
    ],
)
def test_is_override_file(name, expected):
    assert is_override_file(name) is expected


# --- Merge rules ------------------------------------------------------------


def test_override_argument_replaces_original_and_keeps_the_rest():
    merged = _merge_override_body(
        "module",
        {"source": "git::https://X_MODULE", "name": "a"},
        {"source": "./modules/x"},
    )
    assert merged == {"source": "./modules/x", "name": "a"}


def test_override_nested_block_replaces_every_block_of_that_type():
    original = {"ip_configuration": [{"name": "a"}, {"name": "b"}], "name": "n"}
    merged = _merge_override_body(
        "resource", original, {"ip_configuration": [{"name": "c"}]}
    )
    assert merged == {"ip_configuration": [{"name": "c"}], "name": "n"}


def test_resource_lifecycle_merges_argument_by_argument():
    merged = _merge_override_body(
        "resource",
        {"lifecycle": [{"ignore_changes": ["${tags}"], "prevent_destroy": True}]},
        {"lifecycle": [{"prevent_destroy": False}]},
    )
    assert merged == {
        "lifecycle": [{"ignore_changes": ["${tags}"], "prevent_destroy": False}]
    }


def test_static_override_block_replaces_dynamic_blocks_of_that_type():
    original = {
        "dynamic": [
            {"ip": {"for_each": "${var.x}"}},
            {"rule": {"for_each": "${var.y}"}},
        ]
    }
    merged = _merge_override_body("resource", original, {"ip": [{"name": "a"}]})
    assert merged == {
        "dynamic": [{"rule": {"for_each": "${var.y}"}}],
        "ip": [{"name": "a"}],
    }


def test_dynamic_override_block_replaces_static_blocks_of_that_type():
    merged = _merge_override_body(
        "resource",
        {"ip": [{"name": "a"}], "name": "n"},
        {"dynamic": [{"ip": {"for_each": "${var.x}"}}]},
    )
    assert merged == {"name": "n", "dynamic": [{"ip": {"for_each": "${var.x}"}}]}


def test_later_override_files_merge_over_earlier_ones():
    table = _collect_overrides(
        [
            {"module": [{"m": {"source": "./one", "name": "a"}}]},
            {"module": [{"m": {"source": "./two"}}]},
        ]
    )
    assert table["module"][("m",)] == {"source": "./two", "name": "a"}


def test_providers_are_matched_by_name_and_alias():
    parsed = {
        "provider": [
            {"azurerm": {"features": [{}]}},
            {"azurerm": {"alias": "hub", "subscription_id": "old"}},
        ]
    }
    overrides = _collect_overrides(
        [{"provider": [{"azurerm": {"alias": "hub", "subscription_id": "new"}}]}]
    )
    used = set()
    result = _apply_overrides(parsed, overrides, used)
    assert result["provider"] == [
        {"azurerm": {"features": [{}]}},
        {"azurerm": {"alias": "hub", "subscription_id": "new"}},
    ]
    assert used == {("provider", ("azurerm", "hub"))}


def test_locals_are_overridden_one_by_one_whichever_block_declares_them():
    parsed = {"locals": [{"a": 1, "b": 2}, {"c": 3}]}
    overrides = _collect_overrides([{"locals": [{"b": 20, "c": 30}]}])
    used = set()
    result = _apply_overrides(parsed, overrides, used)
    assert result["locals"] == [{"a": 1, "b": 20}, {"c": 30}]
    assert used == {("locals", ("b",)), ("locals", ("c",))}


def test_apply_overrides_does_not_mutate_the_parsed_input():
    parsed = {"module": [{"m": {"source": "x"}}]}
    _apply_overrides(
        parsed, _collect_overrides([{"module": [{"m": {"source": "y"}}]}]), set()
    )
    assert parsed == {"module": [{"m": {"source": "x"}}]}


# --- End to end through read_tfsource -----------------------------------------


def test_override_source_is_used_for_a_placeholder_module_source(tmp_path, no_clone):
    """The case that motivated this: a placeholder source only the override makes valid."""
    _write(
        tmp_path / "main.tf",
        """
        module "net" {
          source = "git::https://NET_MODULE"
          name   = "hub"
        }
        """,
    )
    _write(
        tmp_path / "override.tf",
        """
        module "net" {
          source = "./modules/net"
        }
        """,
    )
    _write(
        tmp_path / "modules" / "net" / "main.tf",
        """
        variable "name" {}
        resource "azurerm_virtual_network" "this" {
          name = var.name
        }
        """,
    )

    tfdata = _parse(tmp_path)

    main_tf = str(tmp_path / "main.tf")
    assert tfdata["all_module"] == {
        main_tf: [{"net": {"source": "./modules/net", "name": "hub"}}]
    }
    assert tfdata["module_source_dict"] == {"net": str(tmp_path / "modules" / "net")}
    assert list(tfdata["all_resource"]) == [
        str(tmp_path / "modules" / "net" / "main.tf")
    ]


def test_override_git_source_is_the_one_cloned(tmp_path, monkeypatch):
    """The override's real git source, not the placeholder, is what gets cloned."""
    monkeypatch.setattr(gitlibs, "MODULE_DIR", str(tmp_path / "module_cache"))
    clones = []

    def fake_clone(github_url, subfolder, tag, codepath):
        clones.append((github_url, subfolder, tag))
        _write(
            Path(codepath) / subfolder / "main.tf",
            'resource "azurerm_virtual_network" "this" {}\n',
        )
        return os.path.join(codepath, subfolder)

    monkeypatch.setattr(gitlibs, "_clone_full_repo", fake_clone)
    _write(
        tmp_path / "src" / "main.tf",
        """
        module "net" {
          source = "git::https://NET_MODULE"
        }
        """,
    )
    _write(
        tmp_path / "src" / "override.tf",
        """
        module "net" {
          source = "git::https://github.com/example/modules.git//modules/net?ref=net/v1.0.0"
        }
        """,
    )

    tfdata = _parse(tmp_path / "src")

    assert clones == [
        ("https://github.com/example/modules.git", "modules/net", "net/v1.0.0")
    ]
    resources = [
        resource
        for resource_list in tfdata["all_resource"].values()
        for resource in resource_list
    ]
    assert resources == [{"azurerm_virtual_network": {"this": {}}}]


def test_override_resource_arguments_reach_the_parsed_resource(tmp_path, no_clone):
    _write(
        tmp_path / "main.tf",
        """
        resource "azurerm_virtual_network" "hub" {
          name          = "hub"
          address_space = ["10.0.0.0/16"]
        }
        """,
    )
    _write(
        tmp_path / "network_override.tf",
        """
        resource "azurerm_virtual_network" "hub" {
          address_space = ["10.1.0.0/16"]
        }
        """,
    )

    tfdata = _parse(tmp_path)

    assert tfdata["all_resource"] == {
        str(tmp_path / "main.tf"): [
            {
                "azurerm_virtual_network": {
                    "hub": {"name": "hub", "address_space": ["10.1.0.0/16"]}
                }
            }
        ]
    }


def test_override_file_declares_no_blocks_of_its_own(tmp_path, no_clone):
    _write(tmp_path / "main.tf", 'resource "azurerm_resource_group" "rg" {}\n')
    _write(
        tmp_path / "override.tf",
        'resource "azurerm_resource_group" "rg" {\n  location = "uksouth"\n}\n',
    )

    tfdata = _parse(tmp_path)

    assert str(tmp_path / "override.tf") not in tfdata["all_resource"]
    assert tfdata["all_resource"] == {
        str(tmp_path / "main.tf"): [
            {"azurerm_resource_group": {"rg": {"location": "uksouth"}}}
        ]
    }


def test_override_that_matches_nothing_warns_and_is_ignored(tmp_path, no_clone, capsys):
    _write(tmp_path / "main.tf", 'resource "azurerm_resource_group" "rg" {}\n')
    _write(
        tmp_path / "override.tf",
        """
        module "gone" {
          source = "./nowhere"
        }
        """,
    )

    tfdata = _parse(tmp_path)

    assert "all_module" not in tfdata
    out = capsys.readouterr().out
    assert 'Override for module "gone"' in out
    assert "matches no block and was ignored" in out


def test_backend_only_override_file_changes_nothing(tmp_path, no_clone, capsys):
    """TerraVision's own terravision_override.tf holds only a terraform block."""
    _write(tmp_path / "main.tf", 'resource "azurerm_resource_group" "rg" {}\n')
    _write(
        tmp_path / "terravision_override.tf",
        'terraform {\n  backend "local" {\n  }\n}\n',
    )

    tfdata = _parse(tmp_path)

    assert tfdata["all_resource"] == {
        str(tmp_path / "main.tf"): [{"azurerm_resource_group": {"rg": {}}}]
    }
    assert "matches no block" not in capsys.readouterr().out


def test_overrides_apply_only_within_their_own_directory(tmp_path, no_clone):
    """A root override.tf does not touch a same-named block inside a module."""
    _write(
        tmp_path / "main.tf",
        """
        module "net" {
          source = "./modules/net"
        }
        resource "azurerm_resource_group" "rg" {
          name = "root"
        }
        """,
    )
    _write(
        tmp_path / "override.tf",
        'resource "azurerm_resource_group" "rg" {\n  name = "root-override"\n}\n',
    )
    _write(
        tmp_path / "modules" / "net" / "main.tf",
        'resource "azurerm_resource_group" "rg" {\n  name = "module"\n}\n',
    )

    tfdata = _parse(tmp_path)

    names = {
        os.path.relpath(path, tmp_path): resources[0]["azurerm_resource_group"]["rg"][
            "name"
        ]
        for path, resources in tfdata["all_resource"].items()
    }
    assert names == {
        "main.tf": "root-override",
        os.path.join("modules", "net", "main.tf"): "module",
    }
