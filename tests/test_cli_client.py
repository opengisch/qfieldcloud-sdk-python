import os
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from unittest import mock

import requests
from click.shell_completion import ShellComplete
from click.testing import CliRunner
from requests.structures import CaseInsensitiveDict

from qfieldcloud_sdk.cli import QFIELDCLOUD_DEFAULT_URL, cli
from qfieldcloud_sdk.sdk import (
    Client,
    FileTransferType,
    JobTypes,
    OrganizationMemberRole,
    Pagination,
    ProjectCollaboratorRole,
    QfcException,
    QfcRequestException,
)


class TestSDK(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = Client(QFIELDCLOUD_DEFAULT_URL)

    def test_paginated_list_projects(self):
        results = self.client.list_projects(limit=20)
        self.assertTrue(0 < len(results) and len(results) <= 20)

    def test_paginated_list_projects_include_public(self):
        results = self.client.list_projects(
            include_public=True, pagination=Pagination(limit=200)
        )
        self.assertTrue(0 < len(results) and len(results) <= 50)

    def test_parse_content_disposition_filename(self):
        filename = Client._get_filename_from_content_disposition(
            'attachment; filename="seed.xlsx"'
        )
        self.assertEqual(filename, "seed.xlsx")

        encoded_filename = Client._get_filename_from_content_disposition(
            "attachment; filename*=UTF-8''my%20seed.xlsx"
        )
        self.assertEqual(encoded_filename, "my seed.xlsx")

    def test_timeout_defaults_when_unset(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("QFC_SDK_CONNECT_TIMEOUT_S", None)
            os.environ.pop("QFC_SDK_READ_TIMEOUT_S", None)
            client = Client(QFIELDCLOUD_DEFAULT_URL)

        self.assertEqual(client.connect_timeout, 10.0)
        self.assertEqual(client.read_timeout, 300.0)

    def test_timeout_explicit_args_win_over_env(self):
        with mock.patch.dict(
            os.environ,
            {
                "QFC_SDK_CONNECT_TIMEOUT_S": "1",
                "QFC_SDK_READ_TIMEOUT_S": "2",
            },
        ):
            client = Client(QFIELDCLOUD_DEFAULT_URL, connect_timeout=5, read_timeout=6)

        self.assertEqual(client.connect_timeout, 5.0)
        self.assertEqual(client.read_timeout, 6.0)

    def test_timeout_resolved_from_env(self):
        with mock.patch.dict(
            os.environ,
            {
                "QFC_SDK_CONNECT_TIMEOUT_S": "7",
                "QFC_SDK_READ_TIMEOUT_S": "8.5",
            },
        ):
            client = Client(QFIELDCLOUD_DEFAULT_URL)

        self.assertEqual(client.connect_timeout, 7.0)
        self.assertEqual(client.read_timeout, 8.5)

    def test_timeout_zero_or_less_disables_timeout(self):
        client = Client(QFIELDCLOUD_DEFAULT_URL, connect_timeout=0, read_timeout=-1)

        self.assertIsNone(client.connect_timeout)
        self.assertIsNone(client.read_timeout)

    def test_timeout_only_disable_connect_timeout(self):
        client = Client(QFIELDCLOUD_DEFAULT_URL, connect_timeout=0, read_timeout=9)

        self.assertIsNone(client.connect_timeout)
        self.assertEqual(client.read_timeout, 9.0)

    def test_timeout_invalid_env_value_raises(self):
        with (
            mock.patch.dict(os.environ, {"QFC_SDK_CONNECT_TIMEOUT_S": "not-a-number"}),
            self.assertRaises(QfcException),
        ):
            Client(QFIELDCLOUD_DEFAULT_URL)

    def test_timeout_invalid_arg_value_raises(self):
        with self.assertRaises(QfcException):
            Client(QFIELDCLOUD_DEFAULT_URL, read_timeout="soon")  # type: ignore

    def test_request_raises_on_unresolved_post_redirect(self):
        fake_response = requests.Response()
        fake_response.status_code = 301
        fake_response.reason = "Moved Permanently"
        fake_response.url = f"{self.client.url}files/some-project/some-file.gpkg/"
        fake_response.headers = CaseInsensitiveDict(
            {"Location": "http://another-address/files/some-project/some-file.gpkg/"}
        )
        fake_response._content = b""

        # We need to unset the `ENVIRONMENT` variable, because otherwise the client
        # would use the mock response and we cannot test the redirect behavior.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ENVIRONMENT", None)

            with mock.patch.object(
                self.client.session, "send", return_value=fake_response
            ):
                with self.assertRaises(QfcRequestException):
                    self.client._request("POST", "files/some-project/some-file.gpkg")

    def test_upload_file_accepts_str_remote_filename(self):
        cases = [
            (FileTransferType.PROJECT, "", "files/p1/dir/data.txt"),
            (FileTransferType.PACKAGE, "j1", "packages/p1/j1/files/dir/data.txt"),
        ]

        with tempfile.TemporaryDirectory() as tmp_dir:
            local_filename = Path(tmp_dir, "data.txt")
            local_filename.write_text("data")

            for upload_type, job_id, expected_url in cases:
                with self.subTest(upload_type=upload_type):
                    with mock.patch.object(self.client, "_request") as request:
                        self.client.upload_file(
                            "p1",
                            upload_type,
                            local_filename,
                            "dir/data.txt",
                            show_progress=False,
                            job_id=job_id,
                        )

                    self.assertEqual(request.call_args.args, ("POST", expected_url))

    def test_list_local_files_uses_posix_names(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            Path(tmp_dir, "data.txt").write_text("data")

            # simulate the relative path Windows would return
            with mock.patch.object(
                Path, "relative_to", return_value=PureWindowsPath("dir/data.txt")
            ):
                files = self.client.list_local_files(tmp_dir, "*")

        self.assertEqual(files[0]["name"], "dir/data.txt")


class TestCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runner = CliRunner()

    def test_list_projects(self):
        result = self.runner.invoke(
            cli,
            [
                "list-projects",
                "--include-public",
                "--offset",
                5,
                "--limit",
                100,
            ],
            catch_exceptions=False,
        )
        self.assertEqual(result.exit_code, 0)

    def test_list_jobs(self):
        result = self.runner.invoke(
            cli,
            ["list-jobs", "my_project_id", "--limit", 10, "--offset", 5],
            catch_exceptions=False,
        )
        self.assertEqual(result.exit_code, 0)

    def test_create_user(self):
        client = mock.Mock()
        client.create_user.return_value = {
            "username": "field_mapper_42",
            "email": "field_mapper_42@example.com",
        }

        with mock.patch("qfieldcloud_sdk.cli.sdk.Client", return_value=client):
            result = self.runner.invoke(
                cli,
                [
                    "--json",
                    "create-user",
                    "field_mapper_42",
                    "s3cr3t",
                    "field_mapper_42@example.com",
                    "--exist-ok",
                ],
                catch_exceptions=False,
            )

        self.assertEqual(result.exit_code, 0)
        client.create_user.assert_called_once_with(
            "field_mapper_42",
            "s3cr3t",
            "field_mapper_42@example.com",
            exist_ok=True,
        )
        self.assertIn('"username": "field_mapper_42"', result.output)

    def test_timeout_options_wire_through_to_client(self):
        client = mock.Mock()
        client.logout.return_value = {"detail": "Logged out."}

        with mock.patch(
            "qfieldcloud_sdk.cli.sdk.Client", return_value=client
        ) as client_cls:
            result = self.runner.invoke(
                cli,
                [
                    "--connect-timeout",
                    "3",
                    "--read-timeout",
                    "4",
                    "logout",
                ],
                catch_exceptions=False,
            )

        self.assertEqual(result.exit_code, 0)
        _, kwargs = client_cls.call_args
        self.assertEqual(kwargs["connect_timeout"], 3.0)
        self.assertEqual(kwargs["read_timeout"], 4.0)

    def test_timeout_defaults_when_unset(self):
        client = mock.Mock()
        client.logout.return_value = {"detail": "Logged out."}

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("QFC_SDK_CONNECT_TIMEOUT_S", None)
            os.environ.pop("QFC_SDK_READ_TIMEOUT_S", None)
            with mock.patch(
                "qfieldcloud_sdk.cli.sdk.Client", return_value=client
            ) as client_cls:
                result = self.runner.invoke(cli, ["logout"], catch_exceptions=False)

        self.assertEqual(result.exit_code, 0)
        _, kwargs = client_cls.call_args
        self.assertIsNone(kwargs["connect_timeout"])
        self.assertIsNone(kwargs["read_timeout"])


class TestCLIShellCompletion(unittest.TestCase):
    def complete(self, args: list[str], incomplete: str):
        """Returns the list of completion items for the given arguments and incomplete input."""
        completer = ShellComplete(
            cli, {}, "qfieldcloud-cli", "_QFIELDCLOUD_CLI_COMPLETE"
        )
        return completer.get_completions(args, incomplete)

    def complete_values(self, args: list[str], incomplete: str):
        """Returns a list of completion values for the given arguments and incomplete input."""
        complete_values = []

        for item in self.complete(args, incomplete):
            complete_values.append(item.value)

        return complete_values

    def test_complete_commands(self):
        self.assertEqual(
            self.complete_values([], "members-"),
            ["members-get", "members-add", "members-remove", "members-patch"],
        )

    def test_complete_options(self):
        self.assertEqual(
            self.complete_values(["job-trigger", "my_project_id", "package"], "--"),
            ["--force", "--no-force", "--help"],
        )

    def test_complete_job_type(self):
        self.assertEqual(
            self.complete_values(["job-trigger", "my_project_id"], ""),
            [job_type.value for job_type in JobTypes],
        )
        self.assertEqual(
            self.complete_values(["list-jobs", "my_project_id", "--type"], "d"),
            ["delta_apply"],
        )

    def test_complete_project_collaborator_role(self):
        for command in ("collaborators-add", "collaborators-patch"):
            with self.subTest(command=command):
                self.assertEqual(
                    self.complete_values([command, "my_project_id", "user"], ""),
                    [role.value for role in ProjectCollaboratorRole],
                )
                self.assertEqual(
                    self.complete_values([command, "my_project_id", "user"], "re"),
                    ["reporter", "reader"],
                )

    def test_complete_organization_member_role(self):
        for command in ("members-add", "members-patch"):
            with self.subTest(command=command):
                self.assertEqual(
                    self.complete_values([command, "my_org", "user"], ""),
                    [role.value for role in OrganizationMemberRole],
                )

    def test_complete_directories(self):
        with self.subTest("Test download-files completes LOCAL_DIR as a directory"):
            items = self.complete(["download-files", "my_project_id"], "some/pa")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].type, "dir")
            self.assertEqual(items[0].value, "some/pa")

        with self.subTest("Test package-download completes LOCAL_DIR as a directory"):
            items = self.complete(["package-download", "my_project_id"], "some/pa")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].type, "dir")
            self.assertEqual(items[0].value, "some/pa")

        with self.subTest("Test upload-files completes LOCAL_DIR as a directory"):
            items = self.complete(["upload-files", "my_project_id"], "some/pa")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].type, "dir")
            self.assertEqual(items[0].value, "some/pa")

        with self.subTest(
            "Test get-project-seed-xlsform completes LOCAL_DIR as a directory"
        ):
            items = self.complete(
                ["get-project-seed-xlsform", "my_project_id"], "some/pa"
            )
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].type, "dir")
            self.assertEqual(items[0].value, "some/pa")

        with self.subTest(
            "Test get-project-seed-json2qgis completes LOCAL_DIR as a directory"
        ):
            items = self.complete(
                ["get-project-seed-json2qgis", "my_project_id"], "some/pa"
            )
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].type, "dir")
            self.assertEqual(items[0].value, "some/pa")
