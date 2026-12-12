import abc
import itertools
import json as json_lib
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import requests

from vantage6.common.client.blob_storage import BlobStorageMixin
from vantage6.common.encryption import DummyCryptor, RSACryptor
from vantage6.common.enum import TaskStatus
from vantage6.common.exceptions import PublicKeyMismatchError
from vantage6.common.globals import (
    HQ_AUDIENCE_SCOPE,
    INTERVAL_MULTIPLIER,
    MAX_INTERVAL,
    STORE_AUDIENCE_SCOPE,
    STRING_ENCODING,
)

# python-keycloak is not installed in algorithm containers, which use this module
if TYPE_CHECKING:
    from keycloak import KeycloakOpenID

module_name = __name__.split(".")[1]
log = logging.getLogger(module_name)


@staticmethod
def _log_completion(task_id: int, start_time: float, log_animation: bool) -> None:
    """
    Log the completion message for a task.

    Parameters
    ----------
    task_id : int
        ID of the completed task.
    start_time : float
        The time when the task started.
    log_animation : bool
        Whether to log the message as an animation or a regular log.
    """
    elapsed_time = int(time.time() - start_time)
    message = f"Task {task_id} completed in {elapsed_time} seconds."

    if log_animation:
        print(f"\r{message}                     ")
    else:
        log.info(message)


@staticmethod
def _log_progress(
    task_id: int, start_time: float, log_animation: bool, animation_frame: str
) -> None:
    """
    Log the progress message for a task.

    Parameters
    ----------
    task_id : int
        ID of the task in progress.
    start_time : float
        The time when the task started.
    log_animation : bool
        Whether to log the message as an animation or a regular log.
    animation_frame : str
        The current frame of the animation.
    """
    elapsed_time = int(time.time() - start_time)
    message = f"{animation_frame} Waiting for task {task_id}... ({elapsed_time}s)"

    if log_animation:
        print(f"\r{message}", end="")
    else:
        log.info(message)


def all_pages(fetch: Callable[..., dict], **filters) -> dict:
    """Collect a paginated response without changing the caller's filters."""
    response = fetch(page=1, **filters)
    if not (response.get("links") or {}).get("next"):
        return response

    data = list(response["data"])
    for page in itertools.count(2):
        batch = fetch(page=page, **filters)
        data.extend(batch["data"])
        if not (batch.get("links") or {}).get("next"):
            break
    return {**response, "data": data, "links": {**response["links"], "next": None}}


class ClientBase(BlobStorageMixin):
    """Base class for all client implementations.

    Contains the basis for all other clients, e.g. UserClient, NodeClient and
    AlgorithmClient. This includes a basic interface to authenticate, send
    generic requests, create tasks and retrieve results.
    """

    def __init__(self, hq_url: str, auth_url: str | None = None) -> None:
        """Basic setup for the client

        Parameters
        ----------
        hq_url : str
            URL of the vantage6 HQ you want to connect to
        auth_url : str
            URL of the vantage6 authentication service you want to authenticate with
        """

        self.log = logging.getLogger(module_name)

        # HQ settings
        self.__hq_url = hq_url
        self.__auth_url = auth_url

        # tokens. HQ and algorithm stores each get their own token, so that a store
        # never receives a token it could use at HQ.
        self._access_token = None
        self._refresh_token = None
        self._store_access_token = None

        self.cryptor = None
        self.whoami = None

    @property
    def name(self) -> str:
        """
        Return the node's/client's name

        Returns
        -------
        str
            Name of the user or node
        """
        return self.whoami.name

    @property
    def headers(self) -> dict:
        """
        Defines headers that are sent with each request. This includes the
        authorization token.

        Returns
        -------
        dict
            Headers
        """
        if self._access_token:
            return {"Authorization": "Bearer " + self._access_token}
        else:
            return {}

    @property
    def store_headers(self) -> dict:
        """
        Headers that are sent with each request to an algorithm store. This includes
        the token for algorithm stores, but only if the selected store authenticates
        with the same Keycloak as HQ.

        Returns
        -------
        dict
            Headers
        """
        if self._store_access_token and self.store.uses_hq_keycloak:
            return {"Authorization": "Bearer " + self._store_access_token}
        else:
            return {}

    @property
    def token(self) -> str:
        """
        JWT Authorization token

        Returns
        -------
        str
            JWT token
        """
        return self._access_token

    @property
    def hq_url(self) -> str:
        """
        URL of the vantage6 HQ

        Returns
        -------
        str
            Host address of the vantage6 HQ
        """
        return self.__hq_url

    @property
    def auth_url(self) -> str:
        """
        URL of the vantage6 authentication service
        """
        return self.__auth_url

    def generate_path_to(self, endpoint: str, is_for_algorithm_store: bool) -> str:
        """Generate URL to endpoint using host, port and endpoint

        Parameters
        ----------
        endpoint : str
            Endpoint to which a fullpath needs to be generated
        is_for_algorithm_store : bool
            Whether the request is for the algorithm store or not

        Returns
        -------
        str
            URL to the endpoint
        """
        if not is_for_algorithm_store:
            base_path = self.hq_url
        else:
            try:
                base_path = self.store.url
            except AttributeError as exc:
                raise AttributeError(
                    "Algorithm store not set. Please set the algorithm store first with"
                    " `client.algorithm_store.set()`."
                ) from exc
        if endpoint.startswith("/"):
            path = base_path + endpoint
        else:
            path = base_path + "/" + endpoint

        return path

    def _request_all_pages(self, endpoint: str, params: dict | None = None) -> dict:
        """Fetch all pages from an endpoint, starting at page one."""

        def fetch(page: int) -> dict:
            return self.request(endpoint, params={**(params or {}), "page": page})

        return all_pages(fetch)

    def request(
        self,
        endpoint: str,
        json: dict | None = None,
        method: str = "get",
        params: dict | None = None,
        headers: dict | None = None,
        first_try: bool = True,
        retry: bool = True,
        attempts_on_timeout: int | None = None,
        is_for_algorithm_store: bool = False,
        silent_on_connection_error: bool = False,
    ) -> dict:
        """Create http(s) request to vantage6 HQ or algorithm store

        Parameters
        ----------
        endpoint : str
            API endpoint to call
        json : dict, optional
            payload, by default None
        method : str, optional
            Http verb, by default 'get'
        params : dict, optional
            URL parameters, by default None
        headers : dict, optional
            Additional headers to be sent with the request, by default None
        first_try : bool, optional
            Whether this is the first attempt of this request. Default True.
        retry: bool, optional
            Try request again after refreshing the token. Default True.
        attempts_on_timeout: int, optional
            Number of attempts to make when a timeout occurs. Default None
            which leads to unlimited amount of attempts.
        is_for_algorithm_store: bool, optional
            Whether the request is for the algorithm store. Default False.
        silent_on_connection_error: bool, optional
            Whether to suppress errors on generic connection errors. Default is False.

        Returns
        -------
        dict
            Dictionary containing response from HQ or algorithm store
        """
        store_valid = self.__check_algorithm_store_valid(is_for_algorithm_store)
        if not store_valid:
            return

        # get appropiate method
        rest_method = {
            "get": requests.get,
            "post": requests.post,
            "put": requests.put,
            "patch": requests.patch,
            "delete": requests.delete,
        }.get(method.lower(), requests.get)

        # send request
        url = self.generate_path_to(endpoint, is_for_algorithm_store)
        self.log.debug(f"Making request: {method.upper()} | {url} | {params}")

        # add additional headers if any are given
        auth_headers = self.store_headers if is_for_algorithm_store else self.headers
        headers = (headers or {}) | auth_headers

        timeout_attempts = 0
        while True:
            try:
                response = rest_method(url, json=json, headers=headers, params=params)
                break
            except requests.exceptions.ConnectionError as exc:
                # we can safely retry as this is a connection error. And we
                # keep trying (unless a max number of attempts is given)!
                timeout_attempts += 1
                if (
                    attempts_on_timeout is not None
                    and timeout_attempts > attempts_on_timeout
                ):
                    return {"msg": "Connection error"}
                if not silent_on_connection_error:
                    self.log.error("Connection error... Retrying")
                    self.log.info(exc)
                time.sleep(1)

        # TODO: should check for a non 2xx response
        if response.status_code > 210:
            self.log.error(f"Received response with error code: {response.status_code}")
            try:
                msg = response.json().get("msg", "")
                # remove dot at the end of the message if it is there to prevent double
                # dots in the log message
                msg = msg.removesuffix(".")
                self.log.error("msg: %s. Endpoint: %s", msg, endpoint)
                if response.json().get("errors"):
                    self.log.error("errors:" + str(response.json().get("errors")))
            except json_lib.JSONDecodeError:
                hq_or_algo_store = (
                    "HQ" if not is_for_algorithm_store else "algorithm store"
                )
                self.log.error(f"Did not find a message from {hq_or_algo_store}")
                self.log.error(response.content)

            if retry:
                if first_try:
                    self.obtain_new_token()
                    return self.request(
                        endpoint,
                        json,
                        method,
                        params,
                        headers,
                        first_try=False,
                        attempts_on_timeout=attempts_on_timeout,
                        is_for_algorithm_store=is_for_algorithm_store,
                    )
                else:
                    self.log.error("Nope, refreshing the token didn't fix it.")

        return response.json()

    def setup_encryption(self, private_key_file: str | None) -> None:
        """Use private key file to setup encryption of sensitive data.

        This function will use the private key file to setup encryption and decryption
        of task input and results. It needs to be called once per client in encrypted
        collaborations to ensure that the client can read and write encrypted data.

        A Cryptor object that handles encryption and decryption will be attached to the
        client, after verifying that the public key at HQ matches the provided
        private key. In case the HQ's public key does not match with the local
        public key, the local one is uploaded to HQ.

        Parameters
        ----------
        private_key_file : str | None
            File path of the private key file, or None if encryption is not enabled

        Raises
        ------
        AssertionError
            If the client is not authenticated
        PublicKeyMismatchError
            If HQ has a public key for the organization that does not belong to the
            private key
        """
        assert self._access_token, "Encryption can only be setup after authentication"
        assert self.whoami.organization_id, (
            "Organization unknown... Did you authenticate?"
        )

        if private_key_file is None:
            self.cryptor = DummyCryptor()
            return

        if isinstance(private_key_file, str):
            private_key_file = Path(private_key_file)

        cryptor = RSACryptor(private_key_file)

        # Check that the private key belongs to the public key that HQ has for the
        # organization. If HQ has no public key yet, upload it. If HQ has a different
        # one, do not replace it: the organization's other nodes and users use the
        # private key that belongs to it, and would no longer be able to decrypt data.
        organization = self.request(f"organization/{self.whoami.organization_id}")
        pub_key = organization.get("public_key")

        if not pub_key:
            self.request(
                f"organization/{self.whoami.organization_id}",
                method="patch",
                json={"public_key": cryptor.public_key_str},
            )
            self.log.info("The public key on HQ is updated!")
        elif cryptor.verify_public_key(pub_key):
            self.log.info("Public key matches HQ's public key! Good to go!")
        else:
            raise PublicKeyMismatchError(
                "The private key does not belong to the public key that HQ has for "
                "your organization. Use your organization's existing private key. "
                "To replace the organization's keypair on purpose, use "
                "'v6 node create-private-key --key-policy rotate_organization_key'."
            )

        self.cryptor = cryptor

    @abc.abstractmethod
    def authenticate(self) -> None:
        """Authenticate to vantage6 via keycloak."""
        return

    @abc.abstractmethod
    def obtain_new_token(self) -> None:
        """Obtain a new token.

        Depending on the type of entity authenticating, this may use a refresh token
        """
        return

    def _obtain_client_credentials_tokens(self, kc_openid: "KeycloakOpenID") -> None:
        """
        Get a token for HQ and a token for algorithm stores with the client
        credentials of a node or service account.

        Parameters
        ----------
        kc_openid : KeycloakOpenID
            Keycloak client of the node or service account
        """
        self._access_token = kc_openid.token(
            grant_type="client_credentials", scope=HQ_AUDIENCE_SCOPE
        )["access_token"]
        self._store_access_token = kc_openid.token(
            grant_type="client_credentials", scope=STORE_AUDIENCE_SCOPE
        )["access_token"]

    def _fetch_and_decrypt_run_data(
        self,
        run_data: str,
        blob_storage_used: bool = False,
    ) -> bytes:
        """Fetch and decrypt the run data of an algorithm run

        Decrypts the run's data (either input or result).
        If the data is stored in a blob storage,
        data will be fetched using the UUID reference.

        Parameters
        ----------
        run_data : str
            The run data to be fetched and decrypted. If it is a UUID, it will
            be used to download the data from blob storage.
        blob_storage_used : bool, optional
            Whether blob storage is used for the run data,
            by default False

        Returns
        -------
        bytes
            The decrypted run data

        Raises
        ------
        ValueError
            If the UUID is not valid or if decryption fails
        """
        if blob_storage_used:
            # If blob storage is used, the data is a UUID reference to the blob
            uuid = run_data
            self.log.debug(f"Parsing uuid from input: {uuid}")
            if isinstance(uuid, bytes):
                uuid = uuid.decode(STRING_ENCODING)
            uuid = uuid.strip("'\"")
            try:
                run_data = self._download_run_data_from_hq(uuid)
            except ValueError as e:
                self.log.error(f"Not a valid UUID: {uuid}")
                raise ValueError(f"Not a valid UUID: {uuid}", e)
        # Naming of this function is misleading, as it is also used to decrypt results
        return self._decrypt_run_data(run_data)

    def _decrypt_run_data(self, run_data_: str | bytes) -> bytes:
        """Helper to decrypt the run data of an algorithm run

        Keys are replaced, but object reference remains intact: changes are
        made *in-place*.

        Parameters
        ----------
        run_data_: str | bytes
            The encrypted algorithm run data (input or results)

        Returns
        -------
        bytes
            The decrypted algorithm run data

        Raises
        ------
        AssertionError
            Encryption has not been initialized
        """
        assert self.cryptor, "Encryption has not been initialized"
        cryptor = self.cryptor
        try:
            # TODO this only works when the runs belong to the
            # same organization... We should make different implementation
            # of get_results
            run_data_ = cryptor.decrypt(run_data_)

        except Exception:
            self.log.exception("Failed to decrypt run data.")

        return run_data_

    def _decrypt_field(self, data: dict, field: str, is_single_resource: bool) -> dict:
        """
        Wrapper function to decrypt and deserialize the a field of one or more
        resources

        This can be used to decrypt and deserialize data of algorithm runs.
        algorithm runs.

        Parameters
        ----------
        run_data : dict
            The data of which to decrypt a field
        field : str
            The field to decrypt and deserialize
        is_single_resource : bool
            Whether the data is of a single resource or a list of resources

        Returns
        -------
        dict
            Decrypted data on the algorithm run(s)
        """

        def _decrypt_and_decode(value: str, field: str, blob_storage_used: bool) -> str:
            decrypted = self._fetch_and_decrypt_run_data(value, blob_storage_used)
            if not isinstance(decrypted, bytes):
                self.log.error(
                    "The field %s is not properly encoded. Expected bytes, got %s.",
                    field,
                    type(decrypted),
                )
                if isinstance(decrypted, str):
                    self.log.error(
                        "Skipping decoding as string is detected for %s", field
                    )
                    return decrypted
            try:
                return decrypted.decode(STRING_ENCODING)
            except Exception:  # noqa: BLE001
                self.log.error(
                    "Failed to decode the field %s. Skipping decoding, "
                    "returning bytes object.",
                    field,
                )
                return decrypted

        if is_single_resource:
            if data.get(field):
                data[field] = _decrypt_and_decode(
                    data[field], field, data.get("blob_storage_used", False)
                )
        else:
            # for multiple resources, data is in a 'data' field of a dict
            for resource in data["data"]:
                if resource.get(field):
                    resource[field] = _decrypt_and_decode(
                        resource[field], field, resource.get("blob_storage_used", False)
                    )
        return data

    def __check_algorithm_store_valid(self, is_for_algorithm_store: bool) -> bool:
        """
        Check if the algorithm store is properly setup before handling algorithm store
        request

        Parameters
        ----------
        is_for_algorithm_store : bool
            Whether the request is for the algorithm store or not

        Returns
        -------
        bool
            Whether the algorithm store is properly setup
        """
        if is_for_algorithm_store:
            try:
                int(self.store.store_id)
                return True
            except AttributeError:
                self.log.error(
                    "Algorithm store not set. Please set the algorithm store first with"
                    " `client.store.set()`."
                )
                return False
        return True

    def wait_for_task_completion(
        self,
        request_func: Callable,
        task_id: int,
        interval: float = 1,
        log_animation: bool = True,
    ) -> None:
        """
        Utility function to wait for a task to complete.

        Parameters
        ----------
        request_func : Callable
            Function to make requests to HQ.
        task_id : int
            ID of the task to wait for.
        interval : float
            Initial interval in seconds between status checks.
        log_animation : bool
            Whether to log an animation (default: True). If False, logs will be
            written as separate lines.
        """
        start_time = time.time()
        animation = itertools.cycle(["|", "/", "-", "\\"])

        while True:
            response = request_func(f"task/{task_id}/status")
            status = response.get("status")

            if TaskStatus.has_finished(status):
                _log_completion(task_id, start_time, log_animation)
                break

            _log_progress(task_id, start_time, log_animation, next(animation))
            time.sleep(interval)
            interval = min(interval * INTERVAL_MULTIPLIER, MAX_INTERVAL)

    class SubClient:
        """
        Create sub groups of commands using this SubClient

        For example, the class `vantage6.client.subclients.study.Study` defines the
        commands that can be run on studies. These are accessible for the user as
        subclient: `client.study`.

        Parameters
        ----------
        parent : UserClient | AlgorithmClient
            The parent client
        """

        def __init__(self, parent) -> None:
            # If the parent has a parent, use that as the parent - we don't want
            # grandparents and so on.
            # TODO maybe this should ideally get a name of 'main_client' or something
            if hasattr(parent, "parent"):
                self.parent: ClientBase = parent.parent
            else:
                self.parent: ClientBase = parent

        @staticmethod
        def _clean_update_data(data: dict) -> dict:
            """
            Remove key-value pair where the value is equal to `None`

            Parameters
            ----------
            data: dict
                Items to filter

            Returns
            -------
            dict
                Input `data` but with the key-value pair where value is `None` removed
            """
            return {k: v for k, v in data.items() if v is not None}

    class AlgorithmStoreSubClientBase(SubClient):
        """
        Base subclient for pointing a client at a specific algorithm store, so that
        subsequent requests made with `is_for_algorithm_store=True` (see `request`)
        are routed to it.

        Shared by `UserClient`'s
        `vantage6.client.subclients.store.algorithm_store.AlgorithmStoreSubClient` and
        `NodeClient.AlgorithmStore` - both need to fetch the store's own record (e.g.
        from HQ) via `get()`, but each does so differently (e.g. the `UserClient`
        version applies field-filtering), so `get()` is left to subclasses. This base
        only holds what both share: remembering which store is selected.
        """

        def __init__(self, parent) -> None:
            super().__init__(parent)
            self.url = None
            self.store_id = None
            # only stores that authenticate with the same Keycloak as HQ get a token
            self.uses_hq_keycloak = False

        def get(self, id_: int) -> dict:
            """
            Fetch the algorithm store's own record. Must be implemented by
            subclasses.
            """
            raise NotImplementedError

        def set(self, id_: int) -> dict:
            """
            Select the algorithm store used for `is_for_algorithm_store=True`
            requests.

            Parameters
            ----------
            id_ : int
                The id of the algorithm store.

            Returns
            -------
            dict
                The algorithm store record, as returned by `get`.
            """
            store = self.get(id_)
            try:
                self.url = f"{store['url']}{store['api_path']}"
                self.store_id = id_
                self.uses_hq_keycloak = bool(store.get("uses_hq_keycloak"))
            except KeyError:
                self.parent.log.error("Algorithm store URL could not be set.")
            return store
