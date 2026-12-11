import datetime
import fnmatch
import logging
import os
import sys
import requests
import urllib3

from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TypedDict, Union, cast
from urllib import parse as urlparse
from email.message import Message

from requests.adapters import HTTPAdapter, Retry
from requests_toolbelt.multipart.encoder import MultipartEncoderMonitor

from .interfaces import QfcException, QfcRequest, QfcRequestException
from .utils import calc_etag, log, add_trailing_slash_to_url
from pathvalidate import is_valid_filepath


logger = logging.getLogger(__file__)

if sys.version_info >= (3, 8):
    from importlib import metadata
else:
    import importlib_metadata as metadata


try:
    __version__ = metadata.version("qfieldcloud_sdk")
except metadata.PackageNotFoundError:
    __version__ = "dev"


DEFAULT_PAGINATION_LIMIT = 20
"""int: Defines the default limit for pagination, set to `20`."""

DEFAULT_CONNECT_TIMEOUT_S = 10.0
"""float: Default seconds to wait while establishing a connection to the API."""

DEFAULT_READ_TIMEOUT_S = 300.0
"""float: Default seconds to wait between bytes received from the API."""


def _resolve_timeout(
    value: Optional[float], envvar: str, default: float
) -> Optional[float]:
    """Resolve a timeout in seconds from an explicit value, an environment variable or a default.

    The `value` is used when it is not `None`, otherwise the `envvar` environment variable
    is read, otherwise `default` is used.

    Args:
        value: The value passed by the caller, or `None` to fall back to the environment variable.
        envvar: The name of the environment variable to read when `value` is `None`.
        default: The value to use when neither `value` nor the environment variable is set.

    Raises:
        QfcException: If the resolved value cannot be parsed as a number.

    Returns:
        Optional[float]: The timeout in seconds as a positive float, or `None` when
            the resolved value is `0` or less, it disables the timeout.
    """
    configured_value: Union[float, str, None]

    if value is not None:
        configured_value = value
    else:
        configured_value = os.environ.get(envvar)

    if configured_value is None or configured_value == "":
        return default

    try:
        timeout_seconds = float(configured_value)
    except ValueError:
        raise QfcException(
            f'Invalid timeout "{configured_value}" for {envvar}. Expected a number of seconds.'
        )

    if timeout_seconds <= 0:
        return None

    return timeout_seconds


class FileTransferStatus(str, Enum):
    """Represents the status of a file transfer.

    Attributes:
        PENDING: The transfer is pending.
        SUCCESS: The transfer was successful.
        FAILED: The transfer failed.
    """

    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


class FileTransferType(str, Enum):
    """Represents the type of file transfer.

    The PACKAGE transfer type is used only internally in QFieldCloud workers, so it should never be used by other API clients.

    Attributes:
        PROJECT: Refers to a project file.
        PACKAGE: Refers to a package Type.
    """

    PROJECT = "project"
    PACKAGE = "package"


class JobTypes(str, Enum):
    """Represents the types of jobs that can be processed on QFieldCloud.

    Attributes:
        PACKAGE: Refers to a packaging job.
        APPLY_DELTAS: Refers to applying deltas (differences).
        PROCESS_PROJECTFILE: Refers to processing a project file.
    """

    PACKAGE = "package"
    APPLY_DELTAS = "delta_apply"
    PROCESS_PROJECTFILE = "process_projectfile"
    CREATE_PROJECT = "create_project"


class ProjectType(str, Enum):
    """Represents the type of a project.

    Only `REGULAR` and `TEMPLATE` can be set by clients when creating or updating a project.
    `SHARED_DATASETS` is managed by the server and is exposed here only so it can be recognized on read.
    """

    REGULAR = "regular"
    SHARED_DATASETS = "shared_datasets"
    TEMPLATE = "template"


class ProjectCollaboratorRole(str, Enum):
    """Defines roles for project collaborators.

    See project collaborator roles documentation: https://docs.qfield.org/reference/qfieldcloud/permissions/#roles_1

    Attributes:
        ADMIN: Administrator role.
        MANAGER: Manager role.
        EDITOR: Editor role.
        REPORTER: Reporter role.
        READER: Reader role.
    """

    ADMIN = "admin"
    MANAGER = "manager"
    EDITOR = "editor"
    REPORTER = "reporter"
    READER = "reader"


class OrganizationMemberRole(str, Enum):
    """Defines roles for organization members.

    See organization member roles documentation: https://docs.qfield.org/reference/qfieldcloud/permissions/#roles_2

    Attributes:
        ADMIN: Administrator role.
        MEMBER: Member role.
    """

    ADMIN = "admin"
    CREATOR = "creator"
    MEMBER = "member"


class CollaboratorModel(TypedDict):
    """Represents the structure of a project collaborator in the QFieldCloud system.

    Attributes:
        collaborator: The collaborator's identifier.
        role: The role of the collaborator.
        project_id: The associated project identifier.
        created_by: The user who created the collaborator entry.
        updated_by: The user who last updated the collaborator entry.
        created_at: The timestamp when the collaborator entry was created.
        updated_at: The timestamp when the collaborator entry was last updated.
    """

    collaborator: str
    role: ProjectCollaboratorRole
    project_id: str
    created_by: str
    updated_by: str
    created_at: datetime.datetime
    updated_at: datetime.datetime


class OrganizationMemberModel(TypedDict):
    """Represents the structure of an organization member in the QFieldCloud system.

    Attributes:
        member: The member's identifier.
        role: The role of the member.
        organization: The associated organization identifier.
        is_public: A boolean indicating if the membership is public.
    """

    member: str
    role: OrganizationMemberRole
    organization: str
    is_public: bool
    # TODO future work that can be surely expected, check QF-4535
    # created_by: str
    # updated_by: str
    # created_at: datetime.datetime
    # updated_at: datetime.datetime


class TeamModel(TypedDict):
    """Represents the structure of a team within an organization in the QFieldCloud system.

    Attributes:
        team: The team's identifier.
        organization: The associated organization identifier.
        members: A list of member identifiers belonging to the team.
    """

    team: str
    organization: str
    members: List[str]


class TeamMemberModel(TypedDict):
    """Represents the structure of a team member in the QFieldCloud system.

    Attributes:
        member: The member's identifier.
    """

    member: str


class SubscriptionModel(TypedDict):
    uuid: str
    plan_display_name: str
    plan_code: str
    plan_is_premium: bool
    status: str
    active_since: Optional[str]
    active_until: Optional[str]
    storage_used_bytes: int
    active_storage_total_bytes: int
    plan_storage_threshold_warning_bytes: int
    plan_storage_threshold_critical_bytes: int


class Pagination:
    """The Pagination class allows for controlling and managing pagination of results within the QFieldCloud SDK.

    Args:
        limit: The maximum number of items to return. Defaults to None.
        offset: The starting point from which to return items. Defaults to None.

    Attributes:
        limit: The maximum number of items to return.
        offset: The starting point from which to return items.
    """

    limit: Optional[int] = None
    offset: Optional[int] = None

    def __init__(
        self, limit: Optional[int] = None, offset: Optional[int] = None
    ) -> None:
        self.limit = limit
        self.offset = offset

    @property
    def is_empty(self) -> bool:
        """Whether both limit and offset are None, indicating no pagination settings.

        Returns:
            True if both limit and offset are None, False otherwise.
        """
        return self.limit is None and self.offset is None


class DeltaPushResponse(TypedDict):
    """Represents the structure of the response for pushing a delta file.

    Attributes:
        status: The status of the response.
        message: A message providing additional information about the response.
        details: Additional details about the delta push operation.
    """

    status: str
    message: Optional[str]
    details: Optional[Dict[str, Any]]


class Client:
    """The core component of the QFieldCloud SDK, providing methods for interacting with the QFieldCloud platform.

    The client provides methods for authentication, project management, file management, and more.

    It is configured with retries for GET requests on specific 5xx HTTP status codes.

    Args:
        url: The base URL for the QFieldCloud API. Defaults to `QFIELDCLOUD_URL` environment variable if empty.
        verify_ssl: Whether to verify SSL certificates. Defaults to True.
        token: The authentication token for API access. Defaults to `QFIELDCLOUD_TOKEN` environment variable if empty.
        connect_timeout: Seconds to wait while establishing a connection before giving up. Defaults to the `QFC_SDK_CONNECT_TIMEOUT_S` environment variable, then to `10`. A value of `0` or less disables the connect timeout.
        read_timeout: Seconds to wait between bytes received from the server before giving up. Defaults to the `QFC_SDK_READ_TIMEOUT_S` environment variable, then to `300`. A value of `0` or less disables the read timeout. Applied per attempt, a hanging `GET` request is retried up to 5 times.

    Raises:
        QfcException: If `url` is not provided either directly or through the environment variable, or if a configured timeout cannot be parsed as a number.

    Attributes:
        session: The session object to maintain connections.
        url: The base URL for the QFieldCloud API.
        token: The authentication token for API access.
        verify_ssl: Whether to verify SSL certificates.
        connect_timeout: The resolved connect timeout in seconds, or `None` when disabled.
        read_timeout: The resolved read timeout in seconds, or `None` when disabled.
    """

    session: requests.Session

    url: str

    token: str

    verify_ssl: bool

    connect_timeout: Optional[float]

    read_timeout: Optional[float]

    def __init__(
        self,
        url: str = "",
        verify_ssl: bool = True,
        token: str = "",
        connect_timeout: Optional[float] = None,
        read_timeout: Optional[float] = None,
    ) -> None:
        self.session = requests.Session()
        # retries should be only on GET and only if error 5xx.
        # NOTE: the per-request timeout applies per attempt, so a hanging `GET` request
        # can take up to (total + 1) * read_timeout before it gives up.
        retries = Retry(
            total=5,
            backoff_factor=0.1,
            allowed_methods=["GET"],
            # skip 501, as it is "Not Implemented", no point to retry
            status_forcelist=[500, 502, 503, 504],
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retries))

        self.url = url or os.environ.get("QFIELDCLOUD_URL", "")
        self.token = token or os.environ.get("QFIELDCLOUD_TOKEN", "")
        self.verify_ssl = verify_ssl

        self.connect_timeout = _resolve_timeout(
            connect_timeout, "QFC_SDK_CONNECT_TIMEOUT_S", DEFAULT_CONNECT_TIMEOUT_S
        )
        self.read_timeout = _resolve_timeout(
            read_timeout, "QFC_SDK_READ_TIMEOUT_S", DEFAULT_READ_TIMEOUT_S
        )

        if not self.verify_ssl:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        if not self.url:
            raise QfcException(
                "Cannot create a new QFieldCloud client without a url passed in the constructor or as environment variable QFIELDCLOUD_URL"
            )

    def login(self, username: str, password: str) -> Dict[str, Any]:
        """Logs in with the provided username and password.

        Args:
            username: The username or email used to register.
            password: The password associated with the username.

        Returns:
            Authentication token and additional metadata.

        Example:
            ```python
            client = sdk.Client(url="https://app.qfield.cloud/api/v1/")
            client.login("ninjamaster", "secret_password123")
            ```
        """
        resp = self._request(
            "POST",
            "auth/login",
            data={
                "username": username,
                "password": password,
            },
            skip_token=True,
        )

        payload = resp.json()

        self.token = payload["token"]

        return payload

    def logout(self) -> None:
        """Logs out from the current session, invalidating the authentication token.

        Example:
            ```python
            client.logout()
            ```
        """
        resp = self._request("POST", "auth/logout")

        return resp.json()

    def create_user(
        self,
        username: str,
        password: str,
        email: str,
        exist_ok: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Create a new QFieldCloud user account (staff only).

        Requires the authenticated token to belong to a staff user.

        Args:
            username: The username for the new account. Must be 3-150 characters
                and contain only letters, numbers, `-` and `_`.
            password: The password for the new account.
            email: Email address.
            exist_ok: When *True*, return `None` silently if the username is
                already taken (HTTP 409) instead of raising. Defaults to False.

        Returns:
            A dictionary with the public user info of the newly created account,
            or `None` when `exist_ok` is `True` and the user already exists.

        Raises:
            QfcRequestException: On any HTTP error other than 409, or on 409
                when `exist_ok` is `False`.

        Example:
            ```python
            client.create_user("field_mapper_42", "s3cr3t", exist_ok=True)
            ```
        """
        try:
            resp = self._request(
                "POST",
                "users",
                data={"username": username, "password": password, "email": email},
            )
            return resp.json()
        except QfcRequestException as exc:
            if exist_ok and exc.response.status_code == 409:
                return None
            raise

    def check_server_status(self) -> Dict[str, Any]:
        """Checks the status of the QFieldCloud server.

        This endpoint usually provides information of the server health.

        Returns:
            A dictionary containing the server status information (e.g., {"storage": "ok", ...}).

        Example:
            ```python
            client = sdk.Client(url="[https://app.qfield.cloud/api/v1/](https://app.qfield.cloud/api/v1/)")
            status = client.check_server_status()
            print(f"Server status: {status}")
            ```
        """
        resp = self._request(
            "GET",
            "status/",
            skip_token=True,
        )
        return resp.json()

    def list_projects(
        self,
        include_public: bool = False,
        pagination: Pagination = Pagination(),
        **kwargs,
    ) -> List[Dict[str, Any]]:
        """List projects accessible by the current user. Optionally include all public projects.

        Args:
            include_public: Whether to include public projects in the list. Defaults to False.
            pagination: Pagination settings for the request. Defaults to an empty Pagination instance.

        Returns:
            A list of dictionaries containing project details.

        Example:
            ```python
            client.list_projects()
            ```
        """
        params = {
            "include-public": str(int(include_public)),  # type: ignore
        }

        payload = self._request_json(
            "GET", "projects", params=params, pagination=pagination
        )
        return cast(List, payload)

    def get_project(
        self,
        project_id: str,
    ) -> Dict[str, Any]:
        """Get project data.

        Args:
            project_id: the project data to get data for.

        Returns:
            A dictionary containing project details.

        Example:
            ```python
            client.get_project(project_id)
            ```
        """
        payload = self._request_json("GET", f"projects/{project_id}")

        return cast(Dict, payload)

    def get_project_seed(
        self,
        project_id: str,
    ) -> Dict[str, Any]:
        """Get project seed data.

        Args:
            project_id: the project data to get seed data for.

        Returns:
            A dictionary containing project seed.

        Example:
            ```python
            client.get_project_seed(project_id)
            ```
        """
        payload = self._request_json("GET", f"projects/{project_id}/seed")

        return cast(Dict, payload)

    def get_project_seed_xlsform(
        self,
        project_id: str,
        destination_dir: str,
    ) -> Optional[str]:
        """Get project seed XLSForm file content.

        Args:
            project_id: the project data to get seed XLSForm for.

        Returns:
            The name of the downloaded XLSForm file.

        Example:
            ```python
            client.get_project_seed_xlsform(project_id)
            ```
        """

        resp = self._request("GET", f"projects/{project_id}/seed/xlsform")

        if resp.status_code != 200:
            return None

        content_disposition = resp.headers.get("Content-Disposition", "")

        if not content_disposition:
            logger.warning(
                "Response has no `Content-Disposition` header. Skip download of XLSForm file!"
            )

            return None

        filename = self._get_filename_from_content_disposition(content_disposition)

        if not filename:
            logger.warning(
                "Response has no filename in `Content-Disposition` header. Skip download of XLSForm file!"
            )

            return None

        path = Path(destination_dir).joinpath(filename)
        path.write_bytes(resp.content)

        return str(path)

    def get_project_seed_json2qgis(
        self,
        project_id: str,
        destination_dir: str,
    ) -> Optional[str]:
        """Get project seed JSON2QGIS file content.

        Args:
            project_id: the project data to get seed JSON2QGIS for.

        Returns:
            The name of the downloaded JSON2QGIS file.

        Example:
            ```python
            client.get_project_seed_json2qgis(project_id)
            ```
        """

        resp = self._request("GET", f"projects/{project_id}/seed/json2qgis")

        if resp.status_code != 200:
            return None

        content_disposition = resp.headers.get("Content-Disposition", "")

        if not content_disposition:
            logger.warning(
                "Response has no `Content-Disposition` header. Skip download of JSON2QGIS file!"
            )

            return None

        filename = self._get_filename_from_content_disposition(content_disposition)

        if not filename:
            logger.warning(
                "Response has no filename in `Content-Disposition` header. Skip download of JSON2QGIS file!"
            )

            return None

        path = Path(destination_dir).joinpath(filename)
        path.write_bytes(resp.content)

        return str(path)

    @staticmethod
    def _get_filename_from_content_disposition(
        content_disposition: str,
    ) -> Optional[str]:
        message = Message()
        message["Content-Disposition"] = content_disposition
        return cast(Optional[str], message.get_filename())

    def list_remote_files(
        self,
        project_id: str,
    ) -> List[Dict[str, Any]]:
        """List project files.

        Args:
            project_id: Project ID.

        Returns:
            A list of file details.

        Example:
            ```python
            client.list_remote_files("123e4567-e89b-12d3-a456-426614174000")
            ```
        """
        params: Dict[str, str] = {}

        resp = self._request("GET", f"files/{project_id}", params=params)
        remote_files = resp.json()
        # TODO remove this temporary decoration with `etag` key
        remote_files = list(map(lambda f: {"etag": f["md5sum"], **f}, remote_files))

        return remote_files

    def create_project(
        self,
        name: str,
        owner: Optional[str] = None,
        description: str = "",
        is_public: bool = False,
        public_collaborator_role: Optional[ProjectCollaboratorRole] = None,
        project_type: Optional[ProjectType] = None,
        clone_from_project: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a new project.

        Args:
            name: The name of the new project.
            owner: The owner of the project. When None, the project will be owned by the currently logged-in user. Defaults to None.
            description: A description of the project. Defaults to an empty string.
            is_public: Whether the project should be public. Defaults to False.
            public_collaborator_role: The role granted to every user while the project is public. Only `ProjectCollaboratorRole.READER`, `ProjectCollaboratorRole.REPORTER` and `ProjectCollaboratorRole.EDITOR` are accepted by the server. When omitted the server defaults to `ProjectCollaboratorRole.READER`.
            project_type: The type of the project. Only `ProjectType.REGULAR` and `ProjectType.TEMPLATE` are accepted by the server. When omitted the server defaults to `ProjectType.REGULAR`.
            clone_from_project: The ID of an existing project to clone into this new project. When None, the project is created empty. Defaults to None.

        Returns:
            A dictionary containing the details of the created project.

        Example:
            ```python
            client.create_project(
                "Tree_Survey", "My_Organization_Clan", "Description"
            )
            ```
        """
        data = {
            "name": name,
            "owner": owner,
            "description": description,
            "is_public": int(is_public),
        }

        if project_type is not None:
            data["project_type"] = project_type.value

        if clone_from_project is not None:
            data["clone_from_project"] = clone_from_project

        if public_collaborator_role is not None:
            data["public_collaborator_role"] = public_collaborator_role.value

        resp = self._request(
            "POST",
            "projects",
            data=data,
        )

        return resp.json()

    def delete_project(self, project_id: str) -> requests.Response:
        """Delete a project.

        Args:
            project_id: Project ID.

        Returns:
            The response object from the file delete request.

        Example:
            ```python
            client.delete_project("123e4567-e89b-12d3-a456-426614174000")
            ```
        """
        resp = self._request("DELETE", f"projects/{project_id}")

        return resp

    def patch_project(
        self,
        project_id: str,
        name: Optional[str] = None,
        owner: Optional[str] = None,
        description: Optional[str] = None,
        is_public: Optional[bool] = None,
        public_collaborator_role: Optional[ProjectCollaboratorRole] = None,
        project_type: Optional[ProjectType] = None,
    ) -> Dict[str, Any]:
        """Update a project.

        Args:
            project_id (str): Project ID.
            name (str | None): if passed, the new name. Defaults to None.
            owner (str | None, optional): if passed, the new owner. Defaults to None.
            description (str, optional): if passed, the new description. Defaults to None.
            is_public (bool, optional): if passed, the new public setting. Defaults to None.
            public_collaborator_role (ProjectCollaboratorRole | None, optional): if passed, the new role granted to every user while the project is public. Only `READER`, `REPORTER` and `EDITOR` are accepted by the server.
            project_type (ProjectType | None, optional): if passed, the new project type.

        Returns:
            Dict[str, Any]: the updated project

        Example:
            ```python
            client.patch_project(description="New Description")
            ```
        """
        project_data: dict[str, Any] = {}

        if name:
            project_data["name"] = name

        if description:
            project_data["description"] = description

        if owner:
            project_data["owner"] = owner

        if project_type is not None:
            project_data["project_type"] = project_type.value

        if is_public is not None:
            project_data["is_public"] = is_public

        if public_collaborator_role is not None:
            project_data["public_collaborator_role"] = public_collaborator_role.value

        resp = self._request(
            "PATCH",
            f"projects/{project_id}",
            project_data,
        )

        return resp.json()

    def upload_project_thumbnail(
        self,
        project_id: str,
        local_filename: str,
    ) -> requests.Response:
        """Upload a project thumbnail.

        Args:
            project_id: Project ID.
            local_filename: Path to the thumbnail image file.

        Raises:
            pathvalidate.ValidationError: Raised when the uploaded file does not have a valid filename.

        Returns:
            The response object from the upload request.

        Example:
            ```python
            client.upload_project_thumbnail(
                project_id="123e4567-e89b-12d3-a456-426614174000",
                local_filename="thumbnail.png"
            )
            ```
        """
        # if the filepath is invalid, it will throw a new error `pathvalidate.ValidationError`
        is_valid_filepath(local_filename)

        with open(local_filename, "rb") as thumbnail:
            return self._request(
                "POST",
                f"projects/{project_id}/thumbnail",
                files={"thumbnail": thumbnail},
            )

    def upload_files(
        self,
        project_id: str,
        upload_type: FileTransferType,
        project_path: str,
        filter_glob: str,
        throw_on_error: bool = False,
        show_progress: bool = False,
        force: bool = False,
        job_id: str = "",
    ) -> List[Dict]:
        """Upload files to a QFieldCloud project.

        Args:
            project_id: Project ID.
            upload_type: The type of file transfer (PROJECT or PACKAGE).
            project_path: The local directory containing the files to upload.
            filter_glob: A glob pattern to filter which files to upload.
            throw_on_error: Whether to raise an error if a file fails to upload. Defaults to False.
            show_progress: Whether to display a progress bar during upload. Defaults to False.
            force: Whether to force upload all files, even if they exist remotely. Defaults to False.
            job_id: The job ID, required if `upload_type` is PACKAGE. Defaults to an empty string.

        Returns:
            A list of dictionaries with information about the uploaded files.

        Example:
            ```python
            client.upload_files(
                project_id="123e4567-e89b-12d3-a456-426614174000",
                upload_type=sdk.FileTransferType.PROJECT,
                project_path="/home/ninjamaster/QField/cloud/Tree_Survey",
                filter_glob="*",
                throw_on_error=True,
                show_progress=True,
                force=True
            )
            ```
        """
        if not filter_glob:
            filter_glob = "*"

        local_files = self.list_local_files(project_path, filter_glob)

        # we should always upload all package files
        if upload_type == FileTransferType.PACKAGE:
            force = True

        files_to_upload = []
        if force:
            files_to_upload = local_files
        else:
            remote_files = self.list_remote_files(project_id)

            if len(remote_files) == 0:
                files_to_upload = local_files
            else:
                for local_file in local_files:
                    remote_file = None
                    for f in remote_files:
                        if f["name"] == local_file["name"]:
                            remote_file = f
                            break

                    etag = calc_etag(local_file["absolute_filename"])
                    if remote_file and remote_file.get("etag", None) == etag:
                        continue

                    files_to_upload.append(local_file)

        if not files_to_upload:
            return files_to_upload

        for file in files_to_upload:
            try:
                local_filename = Path(file["absolute_filename"])
                self.upload_file(
                    project_id,
                    upload_type,
                    local_filename,
                    Path(file["name"]),
                    show_progress,
                    job_id,
                )
                file["status"] = FileTransferStatus.SUCCESS
            except Exception as err:
                file["status"] = FileTransferStatus.FAILED
                file["error"] = err

                if throw_on_error:
                    raise err
                else:
                    continue

        return local_files

    def upload_file(
        self,
        project_id: str,
        upload_type: FileTransferType,
        local_filename: Path,
        remote_filename: Path,
        show_progress: bool,
        job_id: str = "",
    ) -> requests.Response:
        """Upload a single file to a project.

        Args:
            project_id: Project ID.
            upload_type: The type of file transfer.
            local_filename: The path to the local file to upload.
            remote_filename: The path where the file should be stored remotely.
            show_progress: Whether to display a progress bar during upload.
            job_id: The job ID, required if `upload_type` is PACKAGE. Defaults to an empty string.

        Raises:
            pathvalidate.ValidationError: Raised when the uploaded file does not have a valid filename.

        Returns:
            The response object from the upload request.

        Example:
            ```python
            client.upload_file(
                project_id="123e4567-e89b-12d3-a456-426614174000",
                upload_type=FileTransferType.PROJECT,
                local_filename=Path("/home/ninjamaster/QField/cloud/Tree_Survey/trees.gpkg"),
                remote_filename=Path("trees.gpkg"),
                show_progress=True
            )
            ```
        """
        # if the filepath is invalid, it will throw a new error `pathvalidate.ValidationError`
        is_valid_filepath(str(local_filename))

        local_file_size = local_filename.stat().st_size
        with open(local_filename, "rb") as local_file:
            encoder_params = {}

            if show_progress:
                from tqdm import tqdm

                progress_bar = tqdm(
                    total=local_file_size,
                    unit_scale=True,
                    unit="B",
                    desc=f'Uploading "{remote_filename}"...',
                )

                def cb(monitor: MultipartEncoderMonitor) -> None:
                    progress_bar.n = monitor.bytes_read
                    progress_bar.refresh()

                encoder_params["callback"] = cb
            else:
                logger.info(f'Uploading file "{remote_filename}"…')

            multipart_data = MultipartEncoderMonitor.from_fields(
                fields={
                    "file": (
                        str(remote_filename),
                        local_file,
                        None,
                    ),
                },
                **encoder_params,
            )

            if upload_type == FileTransferType.PROJECT:
                url = f"files/{project_id}/{remote_filename.as_posix()}"
            elif upload_type == FileTransferType.PACKAGE:
                if not job_id:
                    raise QfcException(
                        'When the upload type is "package", you must pass the "job_id" parameter.'
                    )

                url = (
                    f"packages/{project_id}/{job_id}/files/{remote_filename.as_posix()}"
                )
            else:
                raise NotImplementedError()

            return self._request(
                "POST",
                url,
                data=multipart_data,
                headers={
                    "Content-Type": multipart_data.content_type,
                    "Accept": "application/json",
                },
            )

    def download_project(
        self,
        project_id: str,
        local_dir: str,
        filter_glob: str = "*",
        throw_on_error: bool = False,
        show_progress: bool = False,
        force_download: bool = False,
    ) -> List[Dict]:
        """Download the specified project files into the destination dir.

        Args:
            project_id: Project ID.
            local_dir: destination directory where the files will be downloaded
            filter_glob: if specified, download only project files which match the glob, otherwise download all
            throw_on_error: Throw if download error occurres. Defaults to False.
            show_progress: Show progress bar in the console. Defaults to False.
            force_download: Download file even if it already exists locally. Defaults to False.

        Returns:
            A list of dictionaries with information about the downloaded files.

        Example:
            ```python
            client.download_project(
                project_id="123e4567-e89b-12d3-a456-426614174000",
                local_dir="/home/ninjamaster/QField/cloud/Tree_Survey",
                filter_glob="*",
                show_progress=True,
                force_download=True
            )
            ```
        """
        files = self.list_remote_files(project_id)

        return self.download_files(
            files,
            project_id,
            FileTransferType.PROJECT,
            local_dir,
            filter_glob,
            throw_on_error,
            show_progress,
            force_download,
        )

    def list_jobs(
        self,
        project_id: str,
        job_type: Optional[JobTypes] = None,
        pagination: Pagination = Pagination(),
    ) -> List[Dict[str, Any]]:
        """List project jobs.

        Args:
            project_id: Project ID.
            job_type: The type of job to filter by. If set to None, list all jobs. Defaults to None.
            pagination: Pagination settings. Defaults to a new Pagination object.

        Returns:
            A list of dictionaries representing the jobs.

        Example:
            ```python
                client.list_jobs(
                    project_id="123e4567-e89b-12d3-a456-426614174000",
                    job_type=JobTypes.PACKAGE
                )
            ```
        """
        params = {
            "project_id": project_id,
        }

        if job_type:
            params["type"] = job_type.value

        payload = self._request_json(
            "GET",
            "jobs/",
            params=params,
            pagination=pagination,
        )
        return cast(List, payload)

    def job_trigger(
        self, project_id: str, job_type: JobTypes, force: bool = False
    ) -> Dict[str, Any]:
        """Trigger a new job for given project.

        Args:
            project_id: Project ID.
            job_type (JobTypes): The type of job to trigger.
            force: Whether to force the job execution. Defaults to False.

        Returns:
            A dictionary containing the job information.

        Example:
            ```python
            client.job_trigger(
                project_id="123e4567-e89b-12d3-a456-426614174000",
                job_type=JobTypes.PACKAGE,
                force=True
            )
            ```
        """
        resp = self._request(
            "POST",
            "jobs/",
            {
                "project_id": project_id,
                "type": job_type.value,
                "force": int(force),
            },
        )

        return resp.json()

    def job_status(self, job_id: str) -> Dict[str, Any]:
        """Get the status of a job.

        Args:
            job_id: The ID of the job.

        Returns:
            A dictionary containing the job status.

        Example:
            ```python
            client.job_status("123e4567-e89b-12d3-a456-426614174000")
            ```
        """
        resp = self._request("GET", f"jobs/{job_id}")

        return resp.json()

    def push_delta(self, project_id: str, delta_filename: str) -> DeltaPushResponse:
        """Push a delta file to a project.

        Args:
            project_id: Project ID.
            delta_filename: Path to the delta JSON file.

        Returns:
            A DeltaPushResponse containing the response from the server.

        Example:
            ```python
            client.push_delta(
                project_id="123e4567-e89b-12d3-a456-426614174000",
                delta_filename="/home/ninjamaster/QField/cloud/Tree_Survey/deltas.json"
            )
            ```
        """
        with open(delta_filename, "r") as delta_file:
            files = {"file": delta_file}
            response = self._request(
                "POST",
                f"deltas/{project_id}/",
                files=files,
            )

        return cast(DeltaPushResponse, response)

    def delete_files(
        self,
        project_id: str,
        glob_patterns: List[str],
        throw_on_error: bool = False,
        finished_cb: Optional[Callable] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Delete project files.

        Args:
            project_id: Project ID.
            glob_patterns (list[str]): Delete only files matching one the glob patterns.
            throw_on_error: Throw if delete error occurres. Defaults to False.
            finished_cb (Callable, optional): Deprecated. Defaults to None.

        Raises:
            QFieldCloudException: if throw_on_error is True, throw an error if a download request fails.

        Returns:
            Deleted files by glob pattern.

        Example:
            ```python
            client.delete_files(
                project_id="123e4567-e89b-12d3-a456-426614174000",
                glob_patterns=["*.csv", "*.jpg"],
                throw_on_error=True
            )
            ```
        """
        project_files = self.list_remote_files(project_id)
        glob_results: Dict[str, List[Dict[str, Any]]] = {}

        log(f"Project '{project_id}' has {len(project_files)} file(s).")

        for glob_pattern in glob_patterns:
            glob_results[glob_pattern] = []

            for file in project_files:
                if not fnmatch.fnmatch(file["name"], glob_pattern):
                    continue

                if "status" in file:
                    # file has already been matched by a previous glob pattern
                    continue

                file["status"] = FileTransferStatus.PENDING
                glob_results[glob_pattern].append(file)

        for glob_pattern, files in glob_results.items():
            if not files:
                log(f"Glob pattern '{glob_pattern}' did not match any files.")
                continue

            for file in files:
                try:
                    self._request(
                        "DELETE",
                        f"files/{project_id}/{file['name']}",
                        stream=True,
                    )
                    file["status"] = FileTransferStatus.SUCCESS
                except (
                    QfcRequestException,
                    requests.exceptions.RequestException,
                ) as err:
                    file["status"] = FileTransferStatus.FAILED
                    file["error"] = err

                    log(f'File "{file["name"]}" failed to delete:\n{file["error"]}')

                    if throw_on_error:
                        continue
                    else:
                        raise err
                finally:
                    if callable(finished_cb):
                        finished_cb(file)

        files_deleted = 0
        files_failed = 0
        for files in glob_results.values():
            for file in files:
                log(f"{file['status']}\t{file['name']}")

                if file["status"] == FileTransferStatus.SUCCESS:
                    files_deleted += 1
                elif file["status"] == FileTransferStatus.FAILED:
                    files_failed += 1

        log(f"{files_deleted} file(s) deleted, {files_failed} file(s) failed to delete")

        return glob_results

    def delete_file(
        self,
        project_id: str,
        filename: str,
        version_id: Optional[str],
    ) -> requests.Response:
        headers = {}

        if version_id:
            headers["x-file-version"] = version_id

        resp = self._request(
            "DELETE",
            f"files/{project_id}/{filename}",
            headers=headers,
        )

        return resp

    def package_latest(self, project_id: str) -> Dict[str, Any]:
        """Check the latest packaging status of a project.

        Args:
            project_id: Project ID.

        Returns:
            A dictionary containing the latest packaging status.

        Example:
            ```python
            client.package_latest("123e4567-e89b-12d3-a456-426614174000")
            ```
        """
        resp = self._request("GET", f"packages/{project_id}/latest/")

        return resp.json()

    def package_download(
        self,
        project_id: str,
        local_dir: str,
        filter_glob: str = "*",
        throw_on_error: bool = False,
        show_progress: bool = False,
        force_download: bool = False,
    ) -> List[Dict]:
        """Download the specified project packaged files into the destination dir.

        Args:
            project_id: Project ID.
            local_dir: destination directory where the files will be downloaded
            filter_glob: if specified, download only packaged files which match the glob, otherwise download all
            throw_on_error: Throw if download error occurres. Defaults to False.
            show_progress: Show progress bar in the console. Defaults to False.
            force_download: Download file even if it already exists locally. Defaults to False.

        Returns:
            A list of dictionaries with information about the downloaded files.

        Example:
            ```python
            client.package_download(
                project_id="123e4567-e89b-12d3-a456-426614174000",
                local_dir="/home/ninjamaster/QField/cloud/Tree_Survey",
                filter_glob="*",
                show_progress=True
            )
            ```
        """
        project_status = self.package_latest(project_id)

        if project_status["status"] != "finished":
            raise QfcException(
                "The project has not been successfully packaged yet. Please use `qfieldcloud-cli package-trigger {project_id}` first."
            )

        resp = self._request("GET", f"packages/{project_id}/latest/")

        return self.download_files(
            resp.json()["files"],
            project_id,
            FileTransferType.PACKAGE,
            local_dir,
            filter_glob,
            throw_on_error,
            show_progress,
            force_download,
        )

    def download_files(
        self,
        files: List[Dict],
        project_id: str,
        download_type: FileTransferType,
        local_dir: str,
        filter_glob: str = "*",
        throw_on_error: bool = False,
        show_progress: bool = False,
        force_download: bool = False,
    ) -> List[Dict]:
        """Download project files.

        Args:
            files : A list of file dicts, specifying which files to download.
            project_id: Project ID.
            download_type: File transfer type which specifies what should be the download url.
            local_dir: Local destination directory
            filter_glob: Download only files matching the glob pattern. If None download all. Defaults to None.
            throw_on_error: Throw if download error occurres. Defaults to False.
            show_progress: Show progress bar in the console. Defaults to False.
            force_download: Download file even if it already exists locally. Defaults to False.

        Raises:
            QFieldCloudException: if throw_on_error is True, throw an error if a download request fails.

        Returns:
            A list of file dicts.

        Example:
            ```python
            client.download_files(
                files=[{"name": "trees.gpkg"}, {"name": "roads.gpkg"],
                project_id="123e4567-e89b-12d3-a456-426614174000",
                download_type=FileTransferType.PROJECT,
                local_dir="/home/ninjamaster/QField/cloud/Tree_Survey",
                filter_glob="*",
                show_progress=True
            )
            ```
        """
        if not filter_glob:
            filter_glob = "*"

        files_to_download: List[Dict[str, Any]] = []

        for file in files:
            if fnmatch.fnmatch(file["name"], filter_glob):
                file["status"] = FileTransferStatus.PENDING
                files_to_download.append(file)

        for file in files_to_download:
            local_filename = Path(f"{local_dir}/{file['name']}")
            etag = None
            if not force_download:
                etag = file.get("etag", None)

            try:
                self.download_file(
                    project_id,
                    download_type,
                    local_filename,
                    file["name"],
                    show_progress,
                    etag,
                )
                file["status"] = FileTransferStatus.SUCCESS
            except (QfcRequestException, requests.exceptions.RequestException) as err:
                file["status"] = FileTransferStatus.FAILED
                file["error"] = err

                logger.info(
                    f'File "{file["name"]}" failed to download:\n{file["error"]}'
                )

                if throw_on_error:
                    raise err
                else:
                    continue

        return files_to_download

    def download_file(
        self,
        project_id: str,
        download_type: FileTransferType,
        local_filename: Path,
        remote_filename: Path,
        show_progress: bool,
        remote_etag: Optional[str] = None,
    ) -> Optional[requests.Response]:
        """Download a single project file.

        Args:
            project_id: Project ID.
            download_type: File transfer type which specifies what should be the download URL
            local_filename: Local filename
            remote_filename: Remote filename
            show_progress: Show progressbar in the console
            remote_etag: The ETag of the remote file. If is None, the download of the file happens even if it already exists locally. Defaults to `None`.

        Raises:
            NotImplementedError: Raised if unknown `download_type` is passed

        Returns:
            The response object.

        Example:
            ```python
            client.download_file(
                project_id="123e4567-e89b-12d3-a456-426614174000",
                download_type=FileTransferType.PROJECT,
                local_filename="/home/ninjamaster/QField/cloud/Tree_Survey/trees.gpkg",
                remote_filename="trees.gpkg",
                show_progress=True
            )
            ```
        """

        headers: dict[str, str] = {}
        if remote_etag and local_filename.exists():
            local_etag = calc_etag(str(local_filename))

            if local_etag == remote_etag:
                if show_progress:
                    print(
                        f"{remote_filename}: Already present locally. Download skipped."
                    )
                else:
                    logger.info(
                        f'Skipping download of "{remote_filename}" because it is already present locally'
                    )
                return None

            headers["If-None-Match"] = local_etag

        if download_type == FileTransferType.PROJECT:
            url = f"files/{project_id}/{remote_filename}"
        elif download_type == FileTransferType.PACKAGE:
            url = f"packages/{project_id}/latest/files/{remote_filename}"
        else:
            raise NotImplementedError()

        resp = self._request("GET", url, stream=True, headers=headers)

        # Since we are sending the `If-None-Match` header to check the `ETag` of the remote file,
        # we shall expect HTTP 304 in case the local and remote `ETag` match.
        # The early return will prevent overwriting the file with empty contents of the 304 response.
        if resp.status_code == 304:
            return None

        if not local_filename.parent.exists():
            local_filename.parent.mkdir(parents=True)

        with open(local_filename, "wb") as f:
            download_file = f
            if show_progress:
                from tqdm import tqdm
                from tqdm.utils import CallbackIOWrapper

                content_length = int(resp.headers.get("content-length", 0))
                progress_bar = tqdm(
                    total=content_length,
                    unit_scale=True,
                    desc=str(remote_filename),
                )
                download_file = CallbackIOWrapper(progress_bar.update, f, "write")
            else:
                logger.info(f'Downloading file "{remote_filename}"…')

            for chunk in resp.iter_content(chunk_size=8192):
                # filter out keep-alive new chunks
                if chunk:
                    download_file.write(chunk)

        return resp

    def list_local_files(
        self, root_path: str, filter_glob: str
    ) -> List[Dict[str, Any]]:
        """
        Returns a list of dicts with information about local files. Usually used before uploading files.
        NOTE: files and dirs starting with leading dot (.) or ending in tilde (~) will be ignored.

        Example:
            ```python
            client.list_local_files("/home/ninjamaster/QField/cloud/Tree_Survey", "*.gpkg")
            ```
        """
        if not filter_glob:
            filter_glob = "*"

        files: List[Dict[str, Any]] = []
        for path in Path(root_path).rglob(filter_glob):
            if not path.is_file():
                continue

            relative_name = path.relative_to(root_path)

            skip_file = False
            for part in relative_name.parts:
                if part.startswith(".") or part.endswith("~"):
                    skip_file = True
                    break

            if skip_file:
                continue

            files.append(
                {
                    "name": relative_name.as_posix(),
                    "absolute_filename": str(path),
                    "status": FileTransferStatus.PENDING,
                    "error": None,
                }
            )

        # upload the QGIS project file at the end
        files.sort(key=lambda f: Path(f["name"]).suffix.lower() in (".qgs", ".qgz"))

        return files

    def get_project_collaborators(self, project_id: str) -> List[CollaboratorModel]:
        """Gets a list of project collaborators.

        Args:
            project_id: Project ID.

        Returns:
            The list of project collaborators.

        Example:
            ```python
            client.get_project_collaborators("123e4567-e89b-12d3-a456-426614174000")
            ```
        """
        collaborators = cast(
            List[CollaboratorModel],
            self._request_json("GET", f"/collaborators/{project_id}"),
        )

        return collaborators

    def add_project_collaborator(
        self, project_id: str, username: str, role: ProjectCollaboratorRole
    ) -> CollaboratorModel:
        """Adds a project collaborator.

        Args:
            project_id: Project ID.
            username: username of the collaborator to be added
            role: the role of the collaborator. One of: `reader`, `reporter`, `editor`, `manager` or `admin`

        Returns:
            The added project collaborator.

        Example:
            ```python
            client.add_project_collaborator(
                project_id="123e4567-e89b-12d3-a456-426614174000",
                username="ninja_001",
                role=ProjectCollaboratorRole.EDITOR
            )
            ```
        """
        collaborator = cast(
            CollaboratorModel,
            self._request_json(
                "POST",
                f"/collaborators/{project_id}",
                {
                    "collaborator": username,
                    "role": role,
                },
            ),
        )

        return collaborator

    def remove_project_collaborator(self, project_id: str, username: str) -> None:
        """Removes a project collaborator.

        Args:
            project_id: Project ID.
            username: the username of the collaborator to be removed

        Example:
            ```python
            client.remove_project_collaborator(
                project_id="123e4567-e89b-12d3-a456-426614174000",
                username="ninja_007"
            )
            ```
        """
        self._request("DELETE", f"/collaborators/{project_id}/{username}")

    def patch_project_collaborators(
        self, project_id: str, username: str, role: ProjectCollaboratorRole
    ) -> CollaboratorModel:
        """Change an already existing project collaborator.

        Args:
            project_id: Project ID.
            username: the username of the collaborator to be patched
            role: the new role of the collaborator

        Returns:
            The updated project collaborator.

        Example:
            ```python
            client.patch_project_collaborators(
                project_id="123e4567-e89b-12d3-a456-426614174000",
                username="ninja_001",
                role=ProjectCollaboratorRole.MANAGER
            )
            ```
        """
        collaborator = cast(
            CollaboratorModel,
            self._request_json(
                "PATCH",
                f"/collaborators/{project_id}/{username}",
                {
                    "role": role,
                },
            ),
        )

        return collaborator

    def get_organization_members(
        self, organization: str
    ) -> List[OrganizationMemberModel]:
        """Gets a list of organization members.

        Args:
            organization: organization username

        Returns:
            The list of organization members.

        Example:
            ```python
            client.get_organization_members("My_Organization_Clan")
            ```
        """
        members = cast(
            List[OrganizationMemberModel],
            self._request_json("GET", f"/members/{organization}"),
        )

        return members

    def add_organization_member(
        self,
        organization: str,
        username: str,
        role: OrganizationMemberRole,
        is_public: bool,
    ) -> OrganizationMemberModel:
        """Adds an organization member.

        Args:
            organization: organization username
            username: username of the member to be added
            role: the role of the member. One of: `admin` or `member`.
            is_public: whether the membership should be public.

        Returns:
            The added organization member.

        Example:
            ```python
            client.add_organization_member(
                organization="My_Organization_Clan",
                username="ninja_001",
                role=OrganizationMemberRole.MEMBER,
                is_public=False
            )
            ```
        """
        member = cast(
            OrganizationMemberModel,
            self._request_json(
                "POST",
                f"/members/{organization}",
                {
                    "member": username,
                    "role": role,
                    "is_public": is_public,
                },
            ),
        )

        return member

    def remove_organization_members(self, project_id: str, username: str) -> None:
        """Removes an organization member.

        Args:
            project_id: Project ID.
            username: the username of the member to be removed

        Example:
            ```python
            client.remove_organization_members(
                organization="My_Organization_Clan",
                username="ninja_007"
            )
            ```
        """
        self._request("DELETE", f"/members/{project_id}/{username}")

    def patch_organization_members(
        self, project_id: str, username: str, role: OrganizationMemberRole
    ) -> OrganizationMemberModel:
        """Change an already existing organization member.

        Args:
            project_id: Project ID.
            username: the username of the member to be patched
            role: the new role of the member

        Returns:
            The updated organization member.

        Example:
            ```python
            client.patch_organization_members(
                organization="My_Organization_Clan",
                username="ninja_001",
                role=OrganizationMemberRole.ADMIN
            )
            ```
        """
        member = cast(
            OrganizationMemberModel,
            self._request_json(
                "PATCH",
                f"/members/{project_id}/{username}",
                {
                    "role": role,
                },
            ),
        )

        return member

    def get_organization_teams(self, organization: str) -> List[TeamModel]:
        """Gets a list of organization teams.

        Args:
            organization: The name of the organization.

        Returns:
            A list of TeamModel objects representing the organization's teams.

        Example:
            ```python
            teams = client.get_organization_teams(organization="My_Organization_Clan")
            for team in teams:
                print(team.team)
            ```
        """
        teams = cast(
            List[TeamModel],
            self._request_json("GET", f"organizations/{organization}/teams/"),
        )
        return teams

    def create_organization_team(self, organization: str, team_name: str) -> TeamModel:
        """Creates a new organization team.

        Args:
            organization: The name of the organization.
            team_name: The name of the new team.

        Returns:
            A TeamModel object representing the newly created team.

        Example:
            ```python
            client.create_organization_team(organization="My_Organization_Clan", team_name="surveyors")
            ```
        """
        team = cast(
            TeamModel,
            self._request_json(
                "POST",
                f"organizations/{organization}/teams/",
                {"team": team_name},
            ),
        )
        return team

    def get_organization_team(self, organization: str, team_name: str) -> TeamModel:
        """Gets an organization team by name.

        Args:
            organization: The name of the organization.
            team_name: The name of the team to retrieve.

        Returns:
            A TeamModel object representing the requested team.

        Example:
            ```python
            client.get_organization_team(organization="My_Organization_Clan", team_name="surveyors")
            ```
        """
        team = cast(
            TeamModel,
            self._request_json(
                "GET", f"organizations/{organization}/teams/{team_name}/"
            ),
        )
        return team

    def patch_organization_team(
        self, organization: str, team_name: str, new_team_name: str
    ) -> TeamModel:
        """Patches an organization team.

        Args:
            organization: The name of the organization.
            team_name: The current name of the team to modify.
            new_team_name: The new name for the team.

        Returns:
            A TeamModel object representing the updated team.

        Example:
            ```python
            client.patch_organization_team(organization="My_Organization_Clan", team_name="surveyors", new_team_name="field_surveyors")
            ```
        """
        team = cast(
            TeamModel,
            self._request_json(
                "PUT",
                f"organizations/{organization}/teams/{team_name}/",
                {
                    "team": new_team_name,
                },
            ),
        )
        return team

    def delete_organization_team(self, organization: str, team_name: str) -> None:
        """Deletes an organization team.

        Args:
            organization: The name of the organization.
            team_name: The name of the team to delete.

        Example:
            ```python
            client.delete_organization_team(organization="My_Organization_Clan", team_name="field_surveyors")
            ```
        """
        self._request("DELETE", f"organizations/{organization}/teams/{team_name}/")

    def get_organization_team_members(
        self, organization: str, team_name: str
    ) -> List[TeamMemberModel]:
        """Gets a list of organization team members.

        Args:
            organization: The name of the organization.
            team_name: The name of the team.

        Returns:
            A list of TeamMemberModel objects representing the team's members.

        Example:
            ```python
            members = client.get_organization_team_members(organization="My_Organization_Clan", team_name="admins")
            for member in members:
                print(member.member)
            ```
        """
        members = cast(
            List[TeamMemberModel],
            self._request_json(
                "GET", f"organizations/{organization}/teams/{team_name}/members/"
            ),
        )
        return members

    def add_organization_team_member(
        self, organization: str, team_name: str, member_username: str
    ) -> TeamMemberModel:
        """Adds an organization team member.

        Args:
            organization: The name of the organization.
            team_name: The name of the team.
            member_username: The username of the member to add.

        Returns:
            A TeamMemberModel object representing the newly added team member.

        Example:
            ```python
            client.add_organization_team_member(organization="My_Organization_Clan", team_name="surveyors", member_username="surveyor_007")
            ```
        """
        member = cast(
            TeamMemberModel,
            self._request_json(
                "POST",
                f"organizations/{organization}/teams/{team_name}/members/",
                {"member": member_username},
            ),
        )
        return member

    def remove_organization_team_member(
        self, organization: str, team_name: str, member_username: str
    ) -> None:
        """Removes an organization team member.

        Args:
            organization: The name of the organization.
            team_name: The name of the team.
            member_username: The username of the member to remove.

        Example:
            ```python
            client.delete_organization_team_member(organization="My_Organization_Clan", team_name="surveyors", member_username="surveyor_007")
            ```
        """
        self._request(
            "DELETE",
            f"organizations/{organization}/teams/{team_name}/members/{member_username}/",
        )

    def current_subscription(self, account: str) -> SubscriptionModel:
        """Gets the current subscription for the specified account.

        Args:
            account: The account name.
        """
        subscription = cast(
            SubscriptionModel,
            self._request_json("GET", f"subscriptions/{account}/current/"),
        )

        return subscription

    def _request_json(
        self,
        method: str,
        path: str,
        data: Any = None,
        params: Dict[str, str] = {},
        headers: Dict[str, str] = {},
        files: Optional[Dict[str, Any]] = None,
        stream: bool = False,
        skip_token: bool = False,
        allow_redirects=None,
        pagination: Pagination = Pagination(),
    ) -> Union[List, Dict]:
        result: Optional[Union[List, Dict]] = None
        is_empty_pagination = pagination.is_empty

        while True:
            resp = self._request(
                method,
                path,
                data,
                params,
                headers,
                files,
                stream,
                skip_token,
                allow_redirects,
                pagination,
            )

            payload = resp.json()

            if isinstance(payload, list):
                result = cast(List, result)

                if result:
                    result += payload
                else:
                    result = payload
            elif isinstance(payload, dict):
                result = cast(Dict, result)

                if result:
                    result = {**result, **payload}
                else:
                    result = payload
            else:
                raise NotImplementedError(
                    "Unsupported data type for paginated response."
                )

            if not is_empty_pagination:
                break

            next_url = resp.headers.get("X-Next-Page")
            if not next_url:
                break

            query_params = urlparse.parse_qs(urlparse.urlparse(next_url).query)
            pagination = Pagination(
                limit=int(query_params["limit"][0]),
                offset=int(query_params["offset"][0]),
            )

        return result

    def _request(
        self,
        method: str,
        path: str,
        data: Any = None,
        params: Dict[str, str] = {},
        headers: Dict[str, str] = {},
        files: Optional[Dict[str, Any]] = None,
        stream: bool = False,
        skip_token: bool = False,
        allow_redirects=None,
        pagination: Optional[Pagination] = None,
    ) -> requests.Response:
        method = method.upper()
        headers_copy = {**headers}

        assert self.url
        assert method != "GET" or not data, (
            "GET requests must not have `data` values passed, use `params` instead"
        )

        if allow_redirects is None:
            allow_redirects = method != "POST"

        if not skip_token and self.token:
            headers_copy["Authorization"] = f"token {self.token}"

        headers_copy["User-Agent"] = (
            f"sdk|py|{__version__} python-requests|{metadata.version('requests')}"
        )

        if not path.startswith("http"):
            if path.startswith("/"):
                path = path[1:]

            path = self.url + path

        path = add_trailing_slash_to_url(path)

        if pagination:
            limit = pagination.limit or DEFAULT_PAGINATION_LIMIT
            offset = pagination.offset or 0
            params = {
                **params,
                "limit": str(limit),
                "offset": str(offset),
            }

        request_params = {
            "method": method,
            "url": path,
            "data": data,
            "params": params,
            "headers": headers_copy,
            "files": files,
        }

        request = QfcRequest(**request_params)

        session_params = {
            # redirects from POST requests automagically turn into GET requests, so better forbid redirects
            "allow_redirects": allow_redirects,
        }

        if os.environ.get("ENVIRONMENT") == "test":
            return request.mock_response()

        prepared_request = self.session.prepare_request(request)

        # Merge environment settings into session
        settings = self.session.merge_environment_settings(
            url=prepared_request.url,
            proxies={},
            stream=stream,
            verify=self.verify_ssl,
            cert=None,
        )
        settings = settings | session_params  # type: ignore

        response = self.session.send(
            prepared_request,
            timeout=(self.connect_timeout, self.read_timeout),
            **settings,
        )

        if not allow_redirects and response.is_redirect:
            raise QfcRequestException(
                response,
                f"Unresolved redirect for {method} {response.url!r}: "
                f"{response.status_code} -> {response.headers.get('Location')!r}",
            )

        try:
            response.raise_for_status()
        except Exception as err:
            raise QfcRequestException(response) from err

        return response
