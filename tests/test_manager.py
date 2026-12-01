"""Tests for GPM manager."""

import logging
import re
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from aiohttp import ClientError
from custom_components.gpm import ResourceRepositoryManager
from custom_components.gpm._manager import (
    LOVELACE_DOMAIN,
    AlreadyClonedError,
    AlreadyInstalledError,
    CheckoutError,
    CloneError,
    IntegrationRepositoryManager,
    InvalidStructure,
    NotClonedError,
    NotInstalledError,
    RepositoryManager,
    ResourceInstallError,
    ResourcesUpdateError,
    UpdateStrategy,
    VersionAlreadyInstalledError,
    ZipResourceRepositoryManager,
    async_download,
    async_open,
)
from custom_components.gpm.const import DOMAIN
from git import Git, GitCommandError, Repo
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from homeassistant.components.lovelace import LovelaceData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.loader import DATA_CUSTOM_COMPONENTS, IntegrationNotLoaded
from homeassistant.setup import async_setup_component

from . import make_zip


async def test_is_cloned(manager: RepositoryManager) -> None:
    """Test is_cloned method."""
    with patch.object(Path, "exists", return_value=True):
        assert await manager.is_cloned() is True

    with patch.object(Path, "exists", return_value=False):
        assert await manager.is_cloned() is False

    with patch.object(Path, "exists", side_effect=OSError):
        assert await manager.is_cloned() is False


async def test_is_installed(manager: RepositoryManager) -> None:
    """Test is_installed method."""
    assert await manager.is_cloned() is False
    assert await manager.is_installed() is False
    await manager.clone()
    assert await manager.is_cloned() is True
    assert await manager.is_installed() is False
    await manager.install()
    assert await manager.is_cloned() is True
    assert await manager.is_installed() is True


async def test_is_installed_exception(manager: RepositoryManager) -> None:
    """Test is_installed method."""
    await manager.clone()
    # # `is_cloned` uses patched `Path.exists` as well, therefore we need to mock it
    manager.is_cloned.return_value = True
    with patch.object(Path, "exists", side_effect=OSError):
        assert await manager.is_installed() is False


# async def test_is_installed_without_download_url(
#     resource_manager: ResourceRepositoryManager,
# ) -> None:
#     """Test is_installed method."""
#     resource_manager.get_download_url.return_value = None
#     assert await resource_manager.is_installed() is False


async def test_not_ensure_cloned(manager: RepositoryManager) -> None:
    """Test ensure_cloned decorator raises error when repository is not cloned."""
    manager.is_cloned.return_value = False
    with pytest.raises(NotClonedError):
        await manager.get_current_version()


async def test_not_ensure_installed(manager: RepositoryManager) -> None:
    """Test ensure_installed decorator raises error when repository is not installed."""
    manager.is_installed.return_value = False
    with pytest.raises(NotInstalledError):
        await manager.update("v1.0.0")


async def test_clone_already_cloned(manager: RepositoryManager) -> None:
    """Test clone raises AlreadyClonedError."""
    await manager.clone()
    with pytest.raises(AlreadyClonedError):
        await manager.clone()


async def test_clone_git_command_error(manager: RepositoryManager) -> None:
    """Test clone raises CloneError."""
    with (
        patch.object(Repo, "clone_from", side_effect=GitCommandError("git clone")),
        pytest.raises(CloneError),
    ):
        await manager.clone()


async def test_checkout_error(manager: RepositoryManager) -> None:
    """Test checkout raises CheckoutError."""
    await manager.clone()
    with (
        patch.object(
            Git, "checkout", create=True, side_effect=GitCommandError("git checkout")
        ),
        pytest.raises(CheckoutError),
    ):
        await manager.checkout("v2.0.0beta2")


@pytest.mark.parametrize("ref", [None, ""])
async def test_checkout_empty_ref(manager: RepositoryManager, ref: str | None) -> None:
    """Test checkout of an empty reference raises instead of doing nothing.

    GitPython prunes empty arguments, so `git checkout` would silently succeed
    without changing the checked out version.
    """
    await manager.clone()
    with pytest.raises(CheckoutError):
        await manager.checkout(ref)


@pytest.mark.parametrize(
    ("repo_url", "unique_id"),
    [
        ("https://github.com/user/foo.git", "github_com.user.foo"),
        ("https://github.com/another-user/bar", "github_com.another_user.bar"),
        (
            "https://gitlab.com/YETanotherUser123/baz/",
            "gitlab_com.yetanotheruser123.baz",
        ),
        ("http://user:pass@example.com:1234/abc/", "example_com.abc"),
    ],
)
def test_unique_id(manager: RepositoryManager, repo_url: str, unique_id: str) -> None:
    """Test generating of unique_id for given repo_url."""
    manager.repo_url = repo_url
    assert manager.unique_id == unique_id


async def test_get_repo(manager: RepositoryManager) -> None:
    """Test Repo instance is created and cached."""
    with (
        patch.object(manager, "is_cloned", return_value=True),
        patch.object(Repo, "__init__", return_value=None) as mock_repo,
    ):
        assert mock_repo.call_count == 0
        await manager._get_repo()
        assert mock_repo.call_count == 1
        assert mock_repo.call_args == ((manager.working_dir,),)
        await manager._get_repo()
        assert mock_repo.call_count == 1, "manager._repo attribute is not cached"


async def test_install(integration_manager: IntegrationRepositoryManager) -> None:
    """Test successful installation."""
    await integration_manager.clone()
    await integration_manager.install()
    assert await integration_manager.is_installed() is True
    with pytest.raises(AlreadyInstalledError):
        await integration_manager.install()


async def test_get_component_dir_missing(
    integration_manager: IntegrationRepositoryManager,
) -> None:
    """Test get_component_dir raises error when repository doesn't contain custom_components dir."""
    await integration_manager.clone()
    integration_manager._component_dir = None  # empty cache first
    custom_components = integration_manager.working_dir / "custom_components"
    custom_components_backup = custom_components.with_suffix(".bak")
    custom_components.rename(custom_components_backup)
    with pytest.raises(InvalidStructure):
        await integration_manager.get_component_dir()
    # restore original structure to enable clean test teardown
    custom_components_backup.rename(custom_components)


async def test_get_component_dir_multiple(
    integration_manager: IntegrationRepositoryManager,
) -> None:
    """Test get_component_dir raises error when custom_components dir contains more subdirectories."""
    await integration_manager.clone()
    integration_manager._component_dir = None  # empty cache first
    custom_components = integration_manager.working_dir / "custom_components"
    new_component = custom_components / "yet_another_component"
    new_component.mkdir()
    with pytest.raises(InvalidStructure):
        await integration_manager.get_component_dir()
    new_component.rmdir()


async def test_download_resource_error(
    resource_manager: ResourceRepositoryManager,
) -> None:
    """Test successful download."""
    await resource_manager.clone()
    await resource_manager.install()
    with (
        patch("custom_components.gpm._manager.async_download", side_effect=OSError),
        pytest.raises(ResourceInstallError),
    ):
        await resource_manager._download_resource()


async def test_get_resource_storage(hass: HomeAssistant) -> None:
    """Test _get_resource_storage method."""
    await async_setup_component(hass, "lovelace", {})
    lovelace_resources = await ResourceRepositoryManager._get_resource_storage(hass)
    assert lovelace_resources is not None

    # Test missing LOVELACE_DOMAIN key entirely
    del hass.data[LOVELACE_DOMAIN]
    with pytest.raises(
        ResourcesUpdateError, match="ResourceStorageCollection not found"
    ):
        await ResourceRepositoryManager._get_resource_storage(hass)

    # Restore for next test
    await async_setup_component(hass, "lovelace", {})

    # Test YAML mode (resources with store=None)
    hass.data[LOVELACE_DOMAIN] = LovelaceData(
        resource_mode="yaml",
        dashboards={},
        resources=Mock(store=None),
        yaml_dashboards={},
    )
    with pytest.raises(ResourcesUpdateError, match="YAML mode detected"):
        await ResourceRepositoryManager._get_resource_storage(hass)

    # Test unexpected structure (wrong store key/version)
    hass.data[LOVELACE_DOMAIN] = LovelaceData(
        resource_mode="storage",
        dashboards={},
        resources=Mock(store=Mock(key="wrong_key", version=1)),
        yaml_dashboards={},
    )
    with pytest.raises(ResourcesUpdateError, match="Unexpected structure"):
        await ResourceRepositoryManager._get_resource_storage(hass)


async def test_update_resource_removed_in_meantime(
    resource_manager: ResourceRepositoryManager,
    caplog: pytest.LogCaptureFixture,
    hass: HomeAssistant,
) -> None:
    """Test update method when resource is removed in the meantime."""
    await resource_manager.clone()
    await resource_manager.install()
    await _remove_all_resources(hass)
    with caplog.at_level(logging.WARNING):
        await resource_manager.update("v0.8.8")
        assert re.search(r"Resource .* not found", caplog.text), "Warning is expected"


async def test_remove_resource_removed_in_meantime(
    resource_manager: ResourceRepositoryManager,
    caplog: pytest.LogCaptureFixture,
    hass: HomeAssistant,
) -> None:
    """Test update method when resource is removed in the meantime."""
    await resource_manager.clone()
    await resource_manager.install()
    await _remove_all_resources(hass)
    with caplog.at_level(logging.WARNING):
        await resource_manager.uninstall()
        assert re.search(r"Resource .* not found", caplog.text), "Warning is expected"


async def test_remove_resource_file_missing(
    resource_manager: ResourceRepositoryManager,
    hass: HomeAssistant,
) -> None:
    """Test remove deletes the resource even if the installed file is missing."""
    await resource_manager.clone()
    await resource_manager.install()
    (await resource_manager.get_install_path()).unlink()
    await resource_manager.remove()
    lovelace_resources = await ResourceRepositoryManager._get_resource_storage(hass)
    assert lovelace_resources.async_items() == []


async def _remove_all_resources(hass: HomeAssistant) -> None:
    """Simulate that user manually removes all Lovelace resources."""
    lovelace_resources = await ResourceRepositoryManager._get_resource_storage(hass)
    for entry in lovelace_resources.async_items():
        await lovelace_resources.async_delete_item(entry["id"])


async def test_update_strategy_tag(manager: RepositoryManager) -> None:
    """Test failed update installation."""
    manager.update_strategy = UpdateStrategy.LATEST_TAG
    await manager.install()
    assert await manager.get_current_version() == "v1.0.0"


async def test_update_strategy_unstable_tag(manager: RepositoryManager) -> None:
    """Test failed update installation."""
    manager.update_strategy = UpdateStrategy.LATEST_UNSTABLE_TAG
    await manager.install()
    assert await manager.get_current_version() == "v2.0.0beta2"


async def test_get_latest_tag_ignores_non_semver_tags(
    manager: RepositoryManager,
) -> None:
    """Test legacy tags (e.g. "14", "14.1") don't outrank SemVer versions."""
    await manager.clone()
    repo = await manager._get_repo()
    for tag in ("14", "14.1"):
        await manager.hass.async_add_executor_job(repo.create_tag, tag)
    assert await manager._get_latest_tag() == "v1.0.0"


async def test_get_latest_tag_calver_with_semver_prerelease(
    manager: RepositoryManager,
) -> None:
    """Test a lone SemVer pre-release doesn't hide CalVer tags."""
    await manager.clone()
    repo = await manager._get_repo()

    def retag() -> None:
        repo.delete_tag(*repo.tags)
        for tag in ("2022.7.0-beta", "2024.12.0", "2026.10.0", "keep-http-api"):
            repo.create_tag(tag)

    await manager.hass.async_add_executor_job(retag)
    assert await manager._get_latest_tag() == "2026.10.0"
    assert await manager._get_latest_tag(only_stable=False) == "2026.10.0"


async def test_update_strategy_commit(manager: RepositoryManager) -> None:
    """Test failed update installation."""
    manager.update_strategy = UpdateStrategy.LATEST_COMMIT
    await manager.install()
    assert len(await manager.get_current_version()) == 40


async def test_get_latest_commit_uses_remote_head(
    manager: RepositoryManager,
) -> None:
    """Test the latest commit follows the fetched remote, not the local branch."""
    await manager.clone()
    repo = await manager._get_repo()
    remote = await manager._get_remote()
    remote.refs.HEAD.commit = await manager.hass.async_add_executor_job(
        repo.index.commit, "Upstream commit"
    )
    assert await manager._get_latest_commit() == remote.refs.HEAD.commit.hexsha


def test_not_cloned_error_str() -> None:
    """Test NotClonedError."""
    err_str = str(NotClonedError("working_dir"))
    assert "working_dir" in err_str
    assert "does not contain a GIT repository" in err_str


def test_not_installed_error_str() -> None:
    """Test NotInstalledError."""
    err_str = str(NotInstalledError("slug"))
    assert "slug" in err_str
    assert "is not installed" in err_str


def test_already_installed_error_str() -> None:
    """Test AlreadyInstalledError."""
    err_str = str(AlreadyInstalledError("install_path"))
    assert "install_path" in err_str
    assert "already exists" in err_str


def test_checkout_error_str() -> None:
    """Test CheckoutError."""
    err_str = str(CheckoutError("ref", "reason"))
    assert "ref" in err_str
    assert "reason" in err_str
    assert "Cannot checkout" in err_str


def test_version_already_installed_error() -> None:
    """Test VersionAlreadyInstalledError."""
    err_str = str(VersionAlreadyInstalledError("version"))
    assert "version" in err_str
    assert "already installed" in err_str


async def test_async_open(hass: HomeAssistant, tmp_path: Path) -> None:
    """Test async_open method."""
    test_file = tmp_path / "test.txt"
    async with async_open(hass, test_file, "w") as f:
        f.write("test")
    assert test_file.read_text() == "test"


async def test_async_download(
    hass: HomeAssistant, tmp_path: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    """Test async_download method."""
    url = "https://example.com/test.txt"
    test_file = tmp_path / "test.txt"
    aioclient_mock.get(url, text="test")
    await async_download(hass, url, test_file)
    assert test_file.read_text() == "test"


async def test_get_current_version_with_multiple_tags(
    manager: RepositoryManager,
) -> None:
    """Test get_current_version returns semantic version when multiple tags exist on same commit."""
    manager.update_strategy = UpdateStrategy.LATEST_TAG
    await manager.install()

    # Simulate adding a non-semantic tag on the same commit as v1.0.0
    repo = await manager._get_repo()

    def add_non_semantic_tag():
        # Add a non-semantic tag on the current commit (which should be v1.0.0)
        repo.create_tag("untagged-b5abcaae183f221f05c9")
        return repo

    await manager.hass.async_add_executor_job(add_non_semantic_tag)

    # Clear the cache to force a fresh check
    manager._current_version_cache = None

    # The current version should still be v1.0.0, not the non-semantic tag
    current_version = await manager.get_current_version()
    assert current_version == "v1.0.0"


async def test_get_current_version_multiple_semantic_tags(
    manager: RepositoryManager,
) -> None:
    """Test get_current_version returns highest semantic version when multiple semantic tags exist."""
    manager.update_strategy = UpdateStrategy.LATEST_TAG
    await manager.install()

    # Simulate adding multiple semantic tags on the same commit
    repo = await manager._get_repo()

    def add_multiple_semantic_tags():
        # Add lower version tags on the current commit (which should be v1.0.0)
        repo.create_tag("v0.9.0")
        repo.create_tag("v1.1.0")  # This should be returned as highest
        return repo

    await manager.hass.async_add_executor_job(add_multiple_semantic_tags)

    # Clear the cache to force a fresh check
    manager._current_version_cache = None

    # Should return the highest semantic version
    current_version = await manager.get_current_version()
    assert current_version == "v1.1.0"


async def test_get_current_version_same_major_version_tags(
    manager: RepositoryManager,
) -> None:
    """Test get_current_version returns highest semantic version when multiple tags with same major version exist."""
    manager.update_strategy = UpdateStrategy.LATEST_TAG
    await manager.install()

    # Simulate adding multiple semantic tags with same major version on the same commit
    repo = await manager._get_repo()

    def add_same_major_version_tags():
        # Current commit has v1.0.0, add more v1.x.x tags
        repo.create_tag("v1.25.0")  # Higher minor version
        repo.create_tag("v1.25.1")  # Higher patch version
        repo.create_tag("v1.24.9")  # Lower minor.patch
        repo.create_tag("v1.25.0-beta")  # Pre-release of same version
        repo.create_tag("untagged-abc123")  # Non-semantic tag (should be ignored)
        return repo

    await manager.hass.async_add_executor_job(add_same_major_version_tags)

    # Clear the cache to force a fresh check
    manager._current_version_cache = None

    # Should return v1.25.1 as it's the highest semantic version
    # Order: v1.25.1 > v1.25.0 > v1.25.0-beta > v1.24.9 > v1.0.0
    current_version = await manager.get_current_version()
    assert current_version == "v1.25.1"


# ---------------------------------------------------------------------------
# ZipResourceRepositoryManager tests
# ---------------------------------------------------------------------------


async def test_zip_resource_install(
    zip_resource_manager: ZipResourceRepositoryManager,
) -> None:
    """Test successful zip installation creates directory with extracted files."""
    await zip_resource_manager.clone()
    await zip_resource_manager.install()
    assert await zip_resource_manager.is_installed() is True
    install_path = await zip_resource_manager.get_install_path()
    assert install_path.is_dir()
    assert (install_path / "awesome-card.js").exists()
    assert (install_path / "chunk1.js").exists()


async def test_zip_resource_get_resource_url(
    zip_resource_manager: ZipResourceRepositoryManager,
) -> None:
    """Test get_resource_url returns versioned directory URL with filename."""
    await zip_resource_manager.clone()
    resource_url = await zip_resource_manager.get_resource_url()
    assert resource_url.startswith("/gpm/awesome-card_")
    assert resource_url.endswith("/awesome-card.js")


async def test_zip_resource_uninstall(
    zip_resource_manager: ZipResourceRepositoryManager,
    hass: HomeAssistant,
) -> None:
    """Test zip resource uninstall removes directory and Lovelace resource."""
    await zip_resource_manager.clone()
    await zip_resource_manager.install()
    install_path = await zip_resource_manager.get_install_path()
    assert install_path.is_dir()
    await zip_resource_manager.uninstall()
    assert not install_path.exists()


async def test_zip_resource_update(
    zip_resource_manager: ZipResourceRepositoryManager,
) -> None:
    """Test zip resource update removes old directory and creates a new one."""
    await zip_resource_manager.clone()
    await zip_resource_manager.install()
    old_install_path = await zip_resource_manager.get_install_path()
    assert old_install_path.is_dir()
    await zip_resource_manager.update("v0.8.8")
    new_install_path = await zip_resource_manager.get_install_path()
    assert not old_install_path.exists()
    assert new_install_path.is_dir()


async def test_zip_resource_download_error(
    zip_resource_manager: ZipResourceRepositoryManager,
) -> None:
    """Test that a download error raises ResourceInstallError and cleans up the temp file."""
    await zip_resource_manager.clone()
    install_path = await zip_resource_manager.get_install_path()
    tmp_zip = install_path.parent / f"_tmp_{zip_resource_manager.slug}.zip"

    async def _create_and_fail(hass, url, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"partial")
        raise OSError("simulated failure")

    with (
        patch(
            "custom_components.gpm._manager.async_download",
            side_effect=_create_and_fail,
        ),
        pytest.raises(ResourceInstallError),
    ):
        await zip_resource_manager._download_resource()

    assert not tmp_zip.exists()


async def test_extract_zip_dist_prefix(
    zip_resource_manager: ZipResourceRepositoryManager,
    tmp_path: Path,
) -> None:
    """Test extraction of files under a dist/ prefix."""
    zip_path = tmp_path / "test.zip"
    zip_path.write_bytes(
        make_zip(
            {
                "dist/card.js": "// main",
                "dist/chunk.js": "// chunk",
                "README.md": "# readme",
            }
        )
    )
    install_dir = tmp_path / "install"
    zip_resource_manager._extract_zip(zip_path, install_dir, "dist/card.js")
    assert (install_dir / "card.js").read_text() == "// main"
    assert (install_dir / "chunk.js").read_text() == "// chunk"
    assert not (install_dir / "README.md").exists()


async def test_extract_zip_toplevel(
    zip_resource_manager: ZipResourceRepositoryManager,
    tmp_path: Path,
) -> None:
    """Test extraction of top-level files when resource_path has no parent dir."""
    zip_path = tmp_path / "test.zip"
    zip_path.write_bytes(
        make_zip(
            {
                "card.js": "// main",
                "chunk.js": "// chunk",
                "nested/other.js": "// nested - should be excluded",
            }
        )
    )
    install_dir = tmp_path / "install"
    zip_resource_manager._extract_zip(zip_path, install_dir, "card.js")
    assert (install_dir / "card.js").read_text() == "// main"
    assert (install_dir / "chunk.js").read_text() == "// chunk"
    assert not (install_dir / "nested").exists()


async def test_extract_zip_custom_prefix(
    zip_resource_manager: ZipResourceRepositoryManager,
    tmp_path: Path,
) -> None:
    """Test extraction using a custom subdirectory prefix."""
    zip_path = tmp_path / "test.zip"
    zip_path.write_bytes(
        make_zip(
            {
                "release/lovelace-card.js": "// main",
                "release/helper.js": "// helper",
                "dist/other.js": "// wrong dir - excluded",
            }
        )
    )
    install_dir = tmp_path / "install"
    zip_resource_manager._extract_zip(zip_path, install_dir, "release/lovelace-card.js")
    assert (install_dir / "lovelace-card.js").read_text() == "// main"
    assert (install_dir / "helper.js").read_text() == "// helper"
    assert not (install_dir / "other.js").exists()


async def test_extract_zip_path_traversal(
    zip_resource_manager: ZipResourceRepositoryManager,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that zip entries with path traversal sequences are skipped."""
    zip_path = tmp_path / "test.zip"
    zip_path.write_bytes(
        make_zip(
            {
                "dist/card.js": "// main",
                "dist/../../../etc/passwd": "evil",
            }
        )
    )
    install_dir = tmp_path / "install"
    with caplog.at_level(logging.WARNING):
        zip_resource_manager._extract_zip(zip_path, install_dir, "dist/card.js")
    assert (install_dir / "card.js").exists()
    assert "unsafe" in caplog.text


@pytest.mark.parametrize(
    ("repo_url", "expected"),
    [
        ("https://github.com/user/awesome-component", "user/awesome-component"),
        ("https://github.com/user/awesome-component.git", "user/awesome-component"),
        ("https://github.com/user/awesome-component/", "user/awesome-component"),
        ("https://gitlab.com/user/awesome-component", None),
        ("https://github.com/user", None),
    ],
)
async def test_github_repo(
    manager: RepositoryManager, repo_url: str, expected: str | None
) -> None:
    """Test github_repo parses the `owner/repo` slug from GitHub URLs only."""
    manager.repo_url = repo_url
    assert manager.github_repo == expected


async def test_get_release_notes(
    manager: RepositoryManager, aioclient_mock: AiohttpClientMocker
) -> None:
    """Test get_release_notes fetches the changelog body from the GitHub release."""
    aioclient_mock.get(
        f"https://api.github.com/repos/{manager.github_repo}/releases/tags/v1.0.0",
        json={"body": "## Changelog\n- fixed a bug"},
    )
    assert await manager.get_release_notes("v1.0.0") == "## Changelog\n- fixed a bug"


async def test_get_release_notes_no_matching_release(
    manager: RepositoryManager, aioclient_mock: AiohttpClientMocker
) -> None:
    """Test get_release_notes returns None when no GitHub release exists for the tag."""
    aioclient_mock.get(
        f"https://api.github.com/repos/{manager.github_repo}/releases/tags/v9.9.9",
        status=404,
        json={"message": "Not Found"},
    )
    assert await manager.get_release_notes("v9.9.9") is None


async def test_get_release_notes_non_github(manager: RepositoryManager) -> None:
    """Test get_release_notes returns None for repos not hosted on GitHub."""
    manager.repo_url = "https://gitlab.com/user/awesome-component"
    assert await manager.get_release_notes("v1.0.0") is None


async def test_get_release_notes_client_error(
    manager: RepositoryManager,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test get_release_notes returns None when the GitHub API request fails."""
    aioclient_mock.get(
        f"https://api.github.com/repos/{manager.github_repo}/releases/tags/v1.0.0",
        exc=ClientError,
    )
    with caplog.at_level(logging.WARNING):
        assert await manager.get_release_notes("v1.0.0") is None
    assert "Failed to fetch release notes" in caplog.text


@pytest.mark.parametrize(
    ("config_flow", "loaded", "restart"),
    [(True, False, False), (False, False, True), (True, True, True)],
)
async def test_install_restart_required(
    hass: HomeAssistant,
    integration_manager: IntegrationRepositoryManager,
    config_flow: bool,
    loaded: bool,
    restart: bool,
) -> None:
    """Test restart is required only when HA can't pick up the integration live."""
    issue_id = "restart_required.awesome_component"
    hass.data[DATA_CUSTOM_COMPONENTS] = {}  # stale cache must be dropped
    with (
        patch(
            "custom_components.gpm._manager.async_get_custom_components",
            return_value={"awesome_component": Mock(config_flow=config_flow)},
        ),
        patch(
            "custom_components.gpm._manager.async_get_loaded_integration",
            side_effect=None if loaded else IntegrationNotLoaded("awesome_component"),
        ),
    ):
        await integration_manager.clone()
        await integration_manager.install()
        assert DATA_CUSTOM_COMPONENTS not in hass.data
        assert bool(ir.async_get(hass).async_get_issue(DOMAIN, issue_id)) is restart

        ir.async_delete_issue(hass, DOMAIN, issue_id)
        await integration_manager.uninstall()
        assert bool(ir.async_get(hass).async_get_issue(DOMAIN, issue_id)) is loaded
