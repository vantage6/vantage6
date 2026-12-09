"""This module provides a client interface for the node to communicate with HQ."""

import datetime
import os
import time
from threading import Thread

from keycloak import KeycloakOpenID

from vantage6.common import WhoAmI
from vantage6.common.client.client_base import ClientBase
from vantage6.common.globals import (
    InstanceType,
    RequiredNodeEnvVars,
)


class NodeClient(ClientBase):
    """Node interface to vantage6 hub."""

    def __init__(
        self,
        node_account_name: str,
        api_key: str,
        hq_url: str,
        auth_url: str,
        auth_realm: str | None = None,
    ):
        """
        Initialize the node client.

        Parameters
        ----------
        node_account_name : str
            The name of the node account.
        api_key : str
            The API key of the node.
        hq_url : str
            The url of the HQ to connect to.
        auth_url : str
            The url of the authentication service.
        auth_realm : str, optional
            The Keycloak realm. Defaults to the KEYCLOAK_REALM environment variable.
        """
        super().__init__(hq_url=hq_url, auth_url=auth_url)

        self.node_account_name = node_account_name
        self.api_key = api_key

        # self.name = None
        self.collaboration_id = None
        self.whoami = None
        self.keycloak_client_id = None

        self.run = self.Run(self)
        self.algorithm_store = self.AlgorithmStore(self)
        # ClientBase.request()/generate_path_to() look up `self.store` for
        # `is_for_algorithm_store=True` requests (i.e. requests sent to the algorithm
        # store itself, rather than to HQ).
        self.store = self.algorithm_store
        self.column = self.Column(self)

        self.kc_openid = KeycloakOpenID(
            server_url=self.auth_url,
            realm_name=auth_realm
            or os.environ.get(RequiredNodeEnvVars.KEYCLOAK_REALM.value),
            client_id=f"{self.node_account_name}-node-client",
            client_secret_key=self.api_key,
        )
        self.token_validity_period = None

    def authenticate(self) -> None:
        """
        Authentication this node by using keycloak.
        """
        # get token from keycloak
        try:
            self.obtain_new_token()
        except Exception:
            self.log.exception("Getting token failed")
            raise

        # get info on how HQ sees this node
        node = self.request("node/me")

        name = node.get("name")
        self.collaboration_id = node.get("collaboration").get("id")

        organization_id = node.get("organization").get("id")
        organization = self.request(f"organization/{organization_id}")
        organization_name = organization.get("name")

        self.whoami = WhoAmI(
            type_=InstanceType.NODE.value,
            id_=node["id"],
            name=name,
            organization_id=organization_id,
            organization_name=organization_name,
        )

    def obtain_new_token(self) -> None:
        """Get new tokens: one for HQ and one for algorithm stores."""
        self.log.debug("Obtaining new token")
        self._obtain_client_credentials_tokens(self.kc_openid)
        # the HQ and store tokens may be valid for different periods: renew both before
        # the first one expires
        self.token_validity_period = min(
            token["exp"] - token["iat"] for token in self._decoded_tokens()
        )

    def _decoded_tokens(self) -> list[dict]:
        """Decode the HQ token and the algorithm store token."""
        return [
            self.kc_openid.decode_token(token)
            for token in (self._access_token, self._store_access_token)
        ]

    def auto_renew_token(self) -> None:
        """Start a thread that refreshes token before it expires."""
        # set up thread to refresh token
        t = Thread(target=self.__renew_token_worker, daemon=True)
        t.start()

    def __renew_token_worker(self) -> None:
        """Keep refreshing token to prevent it from expiring."""
        # set variable to start trying to refresh the token 3/4 of the time before
        # it expires
        period_start_refresh = self.token_validity_period / 4
        # set variable to sleep between refreshes - so that we have about 20 attempts
        # before the token expires
        interval_between_refreshes = period_start_refresh / 20
        token_expired = False
        while True:
            # get the time until the first of the tokens expires
            expiry_time = min(token["exp"] for token in self._decoded_tokens())
            time_until_expiry = expiry_time - time.time()
            if time_until_expiry < period_start_refresh:
                if time_until_expiry < 0 and not token_expired:
                    token_expired = True
                    self.log.error("Token has expired. Some requests may have failed!")
                    # if token expires, keycloak service is down, or internet connection
                    # of the node is down. We keep on trying to refresh the token but
                    # not too often.
                    interval_between_refreshes = 60  # 1 minute
                try:
                    self.obtain_new_token()
                    token_expired = False
                except Exception as e:  # noqa: BLE001
                    self.log.error("Getting new token failed: %s", e)
                    # sleep for a bit and then try again. HQ might be
                    # unreachable or internet connection down. We sleep so long that
                    # we should have about 20 attempts before the token expires.
                    time.sleep(interval_between_refreshes)
            else:
                time.sleep(int(time_until_expiry - period_start_refresh + 1))

    def request_token_for_container(self, task_id: int, image: str) -> dict:
        """Request a container-token at HQ.

        This token is used by algorithm containers that run on this
        node. These algorithms can then create subtasks and retrieve
        subresults.

        HQ performs a few checks (e.g. if the task you request the key for is in
        progress) before handing out this token.

        Parameters
        ----------
        task_id : int
            id from the task, which is going to use this container token
        image : str
            Docker image name of the task

        Returns
        -------
        dict
            The container token.
        """
        self.log.debug(
            "Requesting container token for task_id=%s and image=%s", task_id, image
        )
        return self.request(
            "/token/container", method="post", json={"task_id": task_id, "image": image}
        )

    class Run(ClientBase.SubClient):
        """Subclient for the run endpoint."""

        def list(
            self, state: str, include_task: bool, task_id: int | None = None
        ) -> dict | list:
            """
            Obtain algorithm runs.

            Parameters
            ----------
            state : str
                State of the desired algorithm runs.
            include_task : bool, optional
                Include the task
            task_id : int, optional
                ID of the task, by default None. If None, all tasks are
                returned.

            Returns
            -------
            dict | list
                The algorithm runs as json.
            """
            params = {"state": state, "node_id": self.parent.whoami.id_}
            if include_task:
                params["include"] = "task"
            if task_id:
                params["task_id"] = task_id
            run_data = self.parent.request(endpoint="run", params=params)

            if isinstance(run_data, str):
                self.parent.log.warning("Requesting algorithm runs failed")
                self.parent.log.warning(f"Fail message: {run_data}")
                return {}

            # if there are multiple pages of algorithm runs, get them all
            links = run_data.get("links")

            page = 1
            while links and links.get("next"):
                page += 1
                next_page = self.parent.request(
                    endpoint="run", params={**params, "page": page}
                )
                run_data["data"] += next_page["data"]
                links = next_page.get("links")

            # strip pagination links
            run_data = run_data["data"]

            # Multiple runs
            for run in run_data:
                run["arguments"] = self.parent._fetch_and_decrypt_run_data(
                    run["arguments"], run["blob_storage_used"]
                )

            return run_data

        def patch(self, id_: int, data: dict, init_org_id: int | None = None) -> dict:
            """
            Update the algorithm run data at HQ.

            Typically used for task status updates (started, finished, etc)

            Parameters
            ----------
            id_: int
                ID of the run to patch
            data: Dict
                Dictionary of fields that are to be patched
            init_org_id: int | None, optional
                Organization id of the origin of the task. This is required when
                `data` includes a result, because the result has to be encrypted
                specifically for that organization. It is not used otherwise.

            Returns
            -------
            dict
                The response from HQ
            """
            if "result" in data:
                self.parent.log.debug(
                    f"Retrieving public key from organization={init_org_id}"
                )

                org = self.parent.request(f"organization/{init_org_id}")
                public_key = None
                try:
                    public_key = org["public_key"]
                except KeyError:
                    self.parent.log.critical(
                        "Public key could not be retrieved... Does the "
                        "initiating organization belong to your organization?"
                    )

                self.parent.log.debug("Sending algorithm run update to HQ")
                blob_store_enabled = self.parent.check_if_blob_store_enabled()
                # If the result is a blob, it is not base64 encoded.
                data["result"] = self.parent.cryptor.encrypt_bytes_to_str(
                    data["result"],
                    public_key,
                    skip_base64_encoding_of_msg=blob_store_enabled,
                )
                # If blob store is enabled, stream the result to HQ, which
                # will stream it to the blob store and return the UUID reference to use.
                if blob_store_enabled:
                    result_uuid = self.parent._upload_run_data_to_hq(data["result"])
                    self.parent.log.debug(
                        f"Result uploaded to HQ with UUID: {result_uuid}"
                    )
                    data["result"] = result_uuid
            return self.parent.request(f"run/{id_}", json=data, method="patch")

    class AlgorithmStore(ClientBase.AlgorithmStoreSubClientBase):
        """Subclient for the algorithm store endpoint."""

        def get(self, id_) -> dict:
            """
            Obtain algorithm store from HQ.

            Parameters
            ----------
            id_ : int
                ID of the algorithm.

            Returns
            -------
            dict
                The algorithms as json.
            """
            return self.parent.request(f"algorithmstore/{id_}")

        def get_algorithm(self, image: str) -> dict | None:
            """
            Ask the algorithm store directly whether `image` is a registered,
            approved algorithm. Unlike `get`, this talks to the algorithm store
            server itself rather than to HQ's own record of it - use `set` first to
            select which store to query.

            Parameters
            ----------
            image : str
                URI of the image to look up in the store.

            Returns
            -------
            dict | None
                The algorithm as registered in the store, or None if the store could
                not confirm that this image is a registered, approved algorithm
                (including when the store could not be reached at all, or does not
                yet support node requests - callers should treat this as "could not
                verify", not just "not found").
            """
            response = self.parent.request(
                "algorithm",
                params={"image": image},
                is_for_algorithm_store=True,
                # don't retry indefinitely if the store is unreachable - a single
                # task's policy check should not be able to stall the node
                attempts_on_timeout=3,
                silent_on_connection_error=True,
            )
            data = (response or {}).get("data") or []
            return data[0] if data else None

    class Column(ClientBase.SubClient):
        """Subclient for the column endpoint."""

        def post(self, df_id: int, data: dict) -> dict:
            """
            Create a column at HQ.

            Parameters
            ----------
            df_id: int
                ID of the dataframe.
            data: dict
                Dictionary of fields that are to be patched

            Returns
            -------
            dict
                The response from HQ.
            """
            return self.parent.request(
                f"session/dataframe/{df_id}/column", method="post", json=data
            )

    def is_encrypted_collaboration(self) -> bool:
        """
        Check whether the encryption is enabled.

        End-to-end encryption is per collaboration managed at the HQ. It is important to
        note that the local configuration-file should allow explicitly for unencrpyted
        messages. This function returns the setting from HQ.

        Returns
        -------
        bool
            True if the collaboration is encrypted, False otherwise.
        """
        response = self.request(f"collaboration/{self.collaboration_id}")
        return response.get("encrypted") == 1

    def set_run_start_time(self, id_: int) -> None:
        """
        Sets the start time of the task at HQ.

        This is important as this will note that the task has been
        started, and is waiting for restuls.

        Parameters
        ----------
        id_ : int
            ID of the task.
        """
        self.run.patch(
            id_,
            data={"started_at": datetime.datetime.now(datetime.UTC).isoformat()},
        )

    def check_user_allowed_to_send_task(
        self,
        allowed_users: list[str | int],
        allowed_orgs: list[str | int],
        init_org_id: int,
        init_user_id: int,
    ) -> bool:
        """
        Check if the user is allowed to send a task to this node

        Parameters
        ----------
        allowed_users: list[str | int]
            List of allowed user IDs or usernames
        allowed_orgs: list[str | int]
            List of allowed organization IDs or names
        init_org_id: int
            ID of the organization that initiated the task
        init_user_id: int
            ID of the user that initiated the task

        Returns
        -------
        bool
            Whether or not the user is allowed to send a task to this node
        """
        # Because we can get both str and int values (also strings as ints)
        allowed_users = [str(user) for user in allowed_users]
        allowed_orgs = [str(org) for org in allowed_orgs]

        # check if task-initating user id is in allowed users
        if str(init_user_id) in allowed_users:
            return True

        # check if task-initiating org id is in allowed orgs
        if str(init_org_id) in allowed_orgs:
            return True

        # TODO it would be nicer to check all users in a single request
        # but that requires other multi-filter options in the API
        # TODO this option is now disabled since nodes do not have permission
        # to access user information. We need to decide if we want to give them
        # that permission for this.
        # ----------------------------------------------------------
        # check if task-initiating user name is in allowed users
        # for user in allowed_users:
        #     resp = self.request("user", params={"username": user})
        #     for d in resp.get("data", []):
        #         if d.get("username") == user and d.get("id") == init_user_id:
        #             return True

        # check if task-initiating org name is in allowed orgs
        #
        # Organization names are unique, so we expect at most one result per policy
        # entry and the first page of results is always enough. The exception is a
        # policy entry containing SQL LIKE wildcards (e.g. `%`), which the server
        # matches against multiple organizations - those cannot pass the exact name
        # comparison below anyway, so they are never allowed regardless of paging.
        for allowed_org in allowed_orgs:
            resp = self.request("organization", params={"name": allowed_org})
            if not resp or "data" not in resp:
                self.log.warning(
                    "Could not check organization policy '%s': unexpected response "
                    "from the server (%s). Task will not be allowed on this basis.",
                    allowed_org,
                    resp,
                )
                continue
            for org in resp["data"]:
                if org.get("name") == allowed_org and org.get("id") == init_org_id:
                    return True

        # not in any of the allowed users or orgs
        return False
